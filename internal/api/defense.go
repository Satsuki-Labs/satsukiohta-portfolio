package api

import (
	"cmp"
	"context"
	"database/sql"
	"net/http"
	"slices"
	"time"
)

// layerTasks は、防御レイヤーのブロック数を取り込む、日次ジョブの処理名。
var layerTasks = map[string]string{
	"host_firewall": "kernel_log",
	"mtls":          "nginx_access_log",
	"rate_limit":    "nginx_access_log",
}

type blockDay struct {
	dayStatus
	Count *int64 `json:"block_count,omitempty"`
}

type portBlocks struct {
	Port  string `json:"destination_port_group"`
	Name  string `json:"display_name"`
	Count int64  `json:"block_count"`
}

// defenseLayer は、1 つの防御レイヤーのブロック数。
// 期間の最後の日に取得できるか、取得可否の行がなければ、UnavailableReason が null になる。
type defenseLayer struct {
	Layer             string       `json:"defense_layer"`
	Name              string       `json:"display_name"`
	UnavailableReason *string      `json:"unavailable_reason"`
	Days              []blockDay   `json:"days"`
	Ports             []portBlocks `json:"ports"`
}

type sourceBlocks struct {
	Source string `json:"cloudflare_source"`
	Name   string `json:"display_name"`
	Count  int64  `json:"block_count"`
}

type countryBlocks struct {
	Country string `json:"country"`
	Name    string `json:"display_name"`
	Count   int64  `json:"block_count"`
}

type cloudflareDefense struct {
	Days      []blockDay      `json:"days"`
	Sources   []sourceBlocks  `json:"sources"`
	Countries []countryBlocks `json:"countries"`
}

// layerPeriod は、防御レイヤーのブロック数を取得できるかどうか。from の日から当てはまる。
type layerPeriod struct {
	layer     string
	from      time.Time
	available bool
	reason    *string
}

// handleDefense は、本番環境のサーバーと Cloudflare でのブロック数を返す。
func (a *API) handleDefense(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), readTimeout)
	defer cancel()
	now := a.now()
	period := r.PathValue("range")
	from, to, ok := dateRange(now, period, "7d", "30d", "1y")
	if !ok {
		writeNotFound(w)
		return
	}
	tx, done, err := a.beginRead(ctx)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	defer done()

	layers, err := serverBlocks(ctx, tx, from, to)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	cloudflare, err := cloudflareBlocks(ctx, tx, from, to)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	body := periodBody(now, period, from, to)
	body["server"] = map[string]any{"layers": layers}
	body["cloudflare"] = cloudflare
	a.writeCached(w, r, dailyMaxAge, body)
}

// blockDays は、日ごとの status から、status が ok の日を 0 件にした一覧を作る。
func blockDays(statuses []dayStatus) []blockDay {
	days := make([]blockDay, len(statuses))
	for i, status := range statuses {
		days[i].dayStatus = status
		if status.Status == "ok" {
			days[i].Count = new(int64)
		}
	}
	return days
}

// serverBlocks は、本番環境のサーバーでのブロック数を、防御レイヤーごとに返す。
func serverBlocks(ctx context.Context, tx *sql.Tx, from, to time.Time) ([]defenseLayer, error) {
	layers, err := queryAll(ctx, tx, func(v *defenseLayer) []any {
		return []any{&v.Layer, &v.Name}
	}, `
		SELECT defense_layer, display_name FROM defense_layers
		WHERE display_as IS NULL ORDER BY defense_layer COLLATE "C"`)
	if err != nil {
		return nil, err
	}
	periods, err := queryAll(ctx, tx, func(v *layerPeriod) []any {
		return []any{&v.layer, &v.from, &v.available, &v.reason}
	}, `
		SELECT defense_layer, effective_date, is_available, unavailable_reason
		FROM defense_layer_availability WHERE effective_date <= $1
		ORDER BY effective_date DESC`, to.Format(time.DateOnly))
	if err != nil {
		return nil, err
	}
	imported := make(map[string][]dayStatus)
	for _, task := range layerTasks {
		if imported[task] != nil {
			continue
		}
		history, err := dailyStatuses(ctx, tx, task, from, to)
		if err != nil {
			return nil, err
		}
		imported[task] = history.days
	}
	type row struct {
		date  time.Time
		layer string
		portBlocks
	}
	rows, err := queryAll(ctx, tx, func(v *row) []any {
		return []any{&v.date, &v.layer, &v.Port, &v.Name, &v.Count}
	}, `
		SELECT c.target_date, COALESCE(l.display_as, l.defense_layer),
		       p.destination_port_group, p.display_name, sum(c.block_count)
		FROM server_block_counts AS c
		JOIN defense_layers AS l ON l.defense_layer = c.defense_layer
		JOIN destination_port_groups AS o ON o.destination_port_group = c.destination_port_group
		JOIN destination_port_groups AS p
		  ON p.destination_port_group = COALESCE(o.display_as, o.destination_port_group)
		WHERE c.target_date BETWEEN $1 AND $2
		GROUP BY 1, 2, 3, 4`, from.Format(time.DateOnly), to.Format(time.DateOnly))
	if err != nil {
		return nil, err
	}

	for i := range layers {
		layer := &layers[i]
		statuses, reason := layerStatuses(layer.Layer, periods, imported[layerTasks[layer.Layer]], from, to)
		layer.UnavailableReason = reason
		layer.Days = blockDays(statuses)
		layer.Ports = []portBlocks{}
		index := okDays(statuses)
		for _, v := range rows {
			day, ok := index[v.date.Format(time.DateOnly)]
			if !ok || v.layer != layer.Layer {
				continue
			}
			*layer.Days[day].Count += v.Count
			port := slices.IndexFunc(layer.Ports, func(p portBlocks) bool { return p.Port == v.Port })
			if port < 0 {
				layer.Ports = append(layer.Ports, v.portBlocks)
			} else {
				layer.Ports[port].Count += v.Count
			}
		}
		slices.SortFunc(layer.Ports, func(a, b portBlocks) int {
			return cmp.Or(cmp.Compare(b.Count, a.Count), cmp.Compare(a.Port, b.Port))
		})
	}
	return layers, nil
}

// layerStatuses は、防御レイヤーの日ごとの status と、期間の最後の日に取得できない理由を返す。
// periods は新しい順に並べる。取得できない日を 0 件と区別するため、日次ジョブの履歴より先に見る。
// imported は日次ジョブの履歴で、対応する処理がない防御レイヤーでは nil。
func layerStatuses(layer string, periods []layerPeriod, imported []dayStatus, from, to time.Time) ([]dayStatus, *string) {
	var statuses []dayStatus
	var reason *string
	for d := from; !d.After(to); d = d.AddDate(0, 0, 1) {
		date := d.Format(time.DateOnly)
		status := "not_started"
		reason = nil
		current := slices.IndexFunc(periods, func(p layerPeriod) bool {
			return p.layer == layer && p.from.Format(time.DateOnly) <= date
		})
		switch {
		case current < 0:
		case !periods[current].available:
			status = "unavailable"
			reason = periods[current].reason
		case imported != nil:
			status = imported[len(statuses)].Status
		}
		statuses = append(statuses, dayStatus{date, status})
	}
	return statuses, reason
}

// cloudflareBlocks は、Cloudflare でのブロック数を返す。ブロックするアクションだけを数える。
func cloudflareBlocks(ctx context.Context, tx *sql.Tx, from, to time.Time) (cloudflareDefense, error) {
	var defense cloudflareDefense
	history, err := dailyStatuses(ctx, tx, "cloudflare_firewall_events", from, to)
	if err != nil {
		return defense, err
	}
	fromDate, toDate := from.Format(time.DateOnly), to.Format(time.DateOnly)
	type row struct {
		date  time.Time
		count int64
	}
	rows, err := queryAll(ctx, tx, func(v *row) []any {
		return []any{&v.date, &v.count}
	}, `
		SELECT c.target_date, sum(c.event_count)
		FROM cloudflare_block_counts AS c
		JOIN cloudflare_actions AS a ON a.cloudflare_action = c.cloudflare_action
		WHERE a.is_block AND c.target_date BETWEEN $1 AND $2
		GROUP BY c.target_date`, fromDate, toDate)
	if err != nil {
		return defense, err
	}
	defense.Days = blockDays(history.days)
	index := okDays(history.days)
	for _, v := range rows {
		if i, ok := index[v.date.Format(time.DateOnly)]; ok {
			*defense.Days[i].Count = v.count
		}
	}
	defense.Sources, err = queryAll(ctx, tx, func(v *sourceBlocks) []any {
		return []any{&v.Source, &v.Name, &v.Count}
	}, `
		SELECT s.cloudflare_source, s.display_name, sum(c.event_count)
		FROM cloudflare_block_counts AS c
		JOIN cloudflare_actions AS a ON a.cloudflare_action = c.cloudflare_action
		JOIN cloudflare_sources AS o ON o.cloudflare_source = c.cloudflare_source
		JOIN cloudflare_sources AS s ON s.cloudflare_source = COALESCE(o.display_as, o.cloudflare_source)
		WHERE a.is_block AND c.target_date BETWEEN $1 AND $2
		GROUP BY s.cloudflare_source
		ORDER BY 3 DESC, s.cloudflare_source COLLATE "C"`, fromDate, toDate)
	if err != nil {
		return defense, err
	}
	defense.Countries, err = queryAll(ctx, tx, func(v *countryBlocks) []any {
		return []any{&v.Country, &v.Name, &v.Count}
	}, `
		SELECT n.country, n.display_name, sum(c.event_count)
		FROM cloudflare_block_counts AS c
		JOIN cloudflare_actions AS a ON a.cloudflare_action = c.cloudflare_action
		JOIN countries AS o ON o.country = c.country
		JOIN countries AS n ON n.country = COALESCE(o.display_as, o.country)
		WHERE a.is_block AND c.target_date BETWEEN $1 AND $2
		GROUP BY n.country
		ORDER BY 3 DESC, n.country COLLATE "C"`, fromDate, toDate)
	return defense, err
}
