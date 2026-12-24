package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

const (
	httpRequestsTask   = "cloudflare_http_requests"
	firewallEventsTask = "cloudflare_firewall_events"

	maxEventRows = 10000
)

const (
	zonesQuery = `{viewer{zones{zoneTag}}}`

	statusesQuery = `query($z:string!,$a:Time!,$b:Time!,$c:Time!,$d:Time!){viewer{zones(filter:{zoneTag:$z}){
 nextDay:httpRequestsAdaptiveGroups(limit:1,filter:{datetime_geq:$c,datetime_lt:$d,clientRequestHTTPHost:"satsukiohta.dev"}){count}
 statuses:httpRequestsAdaptiveGroups(limit:10000,filter:{datetime_geq:$a,datetime_lt:$b,requestSource:"eyeball",clientRequestHTTPHost:"satsukiohta.dev",clientRequestPath_neq:"/api/health",userAgent_notlike:"%UptimeRobot%"}){count dimensions{edgeResponseStatus}}}}}`

	eventsQuery = `query($z:string!,$a:Time!,$b:Time!,$c:Time!,$d:Time!){viewer{zones(filter:{zoneTag:$z}){
 nextDay:httpRequestsAdaptiveGroups(limit:1,filter:{datetime_geq:$c,datetime_lt:$d,clientRequestHTTPHost_like:"%satsukiohta.dev%"}){count}
 events:firewallEventsAdaptive(limit:10000,filter:{datetime_geq:$a,datetime_lt:$b}){action source clientCountryName sampleInterval}}}}`
)

type cloudflare struct {
	config
	client      *http.Client
	token, zone string
	zoneErr     error
}

type zoneStats struct {
	Tag     string `json:"zoneTag"`
	NextDay []struct {
		Count int64 `json:"count"`
	} `json:"nextDay"`
	Statuses []struct {
		Count      int64 `json:"count"`
		Dimensions struct {
			Status *int `json:"edgeResponseStatus"`
		} `json:"dimensions"`
	} `json:"statuses"`
	Events []struct {
		Action   *string `json:"action"`
		Source   *string `json:"source"`
		Country  *string `json:"clientCountryName"`
		Interval int64   `json:"sampleInterval"`
	} `json:"events"`
}

func (c *cloudflare) query(ctx context.Context, query string, variables map[string]string) ([]zoneStats, error) {
	body, err := json.Marshal(map[string]any{"query": query, "variables": variables})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.cloudflareAPI, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", "portfolio-daily")
	var response struct {
		Data struct {
			Viewer struct {
				Zones []zoneStats `json:"zones"`
			} `json:"viewer"`
		} `json:"data"`
		Errors []struct {
			Path       []any `json:"path"`
			Extensions struct {
				Code string `json:"code"`
			} `json:"extensions"`
		} `json:"errors"`
	}
	if err := fetchJSON(c.client, req, c.token, "graphql", &response); err != nil {
		return nil, err
	}
	if len(response.Errors) > 0 {
		code, e := "api_error", response.Errors[0]
		if e.Extensions.Code == "authz" {
			code = "unauthorized"
		}
		// message にはゾーン ID が入るため、ログに出さない。
		return nil, &codedError{code, fmt.Errorf("graphql: code=%.64q path=%.64q", e.Extensions.Code, fmt.Sprint(e.Path))}
	}
	if response.Data.Viewer.Zones == nil {
		return nil, invalid("ゾーンの一覧がありません")
	}
	return response.Data.Viewer.Zones, nil
}

func (c *cloudflare) findZone(ctx context.Context) (string, error) {
	var err error
	if c.token, err = c.credential("cloudflare-api-token"); err != nil {
		return "", err
	}
	zones, err := c.query(ctx, zonesQuery, map[string]string{})
	if err != nil {
		return "", err
	}
	if len(zones) != 1 {
		return "", &codedError{"wrong_zone", fmt.Errorf("トークンで読めるゾーンが %d 個あります", len(zones))}
	}
	if zones[0].Tag == "" {
		return "", invalid("ゾーン ID がありません")
	}
	return zones[0].Tag, nil
}

// stats は、from 以上 to 未満の統計を取得する。
func (c *cloudflare) stats(ctx context.Context, query string, from, to time.Time) (zoneStats, error) {
	// ゾーンは最初の未処理日を処理するときに 1 回だけ調べ、失敗した場合は、そのエラーを残りの対象日にも使う。
	if c.zone == "" && c.zoneErr == nil {
		c.zone, c.zoneErr = c.findZone(ctx)
	}
	if c.zoneErr != nil {
		return zoneStats{}, c.zoneErr
	}
	zones, err := c.query(ctx, query, map[string]string{
		"z": c.zone, "a": from.UTC().Format(time.RFC3339), "b": to.UTC().Format(time.RFC3339),
		"c": to.Add(time.Hour).UTC().Format(time.RFC3339), "d": to.Add(day).UTC().Format(time.RFC3339)})
	if err != nil {
		return zoneStats{}, err
	}
	if len(zones) != 1 || zones[0].NextDay == nil {
		return zoneStats{}, invalid("ゾーンまたはリクエストの件数が不正です")
	}
	// 統計がまだない期間も、API はエラーにせず空の一覧を返す。
	// 監視のリクエストが 5 分ごとにあるため、翌日の 1:00 以降の統計が 1 件もなければ、対象日の統計もそろっていないとみなす。
	next := zones[0].NextDay
	if to.Sub(from) == day && (len(next) == 0 || next[0].Count < 1) {
		return zoneStats{}, &codedError{"not_measured", errors.New("対象日の翌日の 1:00 以降の統計がありません")}
	}
	return zones[0], nil
}

type statusCounts map[int]int64

func (c *cloudflare) countStatuses(ctx context.Context, date time.Time) (dayCounts, error) {
	z, err := c.stats(ctx, statusesQuery, date, date.Add(day))
	if err != nil {
		return nil, err
	}
	if z.Statuses == nil {
		return nil, invalid("ステータスコード別の件数がありません")
	}
	n := statusCounts{}
	for _, s := range z.Statuses {
		if s.Dimensions.Status == nil || s.Count < 1 {
			return nil, invalid("ステータスコードまたは件数が不正です")
		}
		n[*s.Dimensions.Status] += s.Count
	}
	return n, nil
}

func (n statusCounts) save(ctx context.Context, tx pgx.Tx, id int64, date time.Time) error {
	for status, count := range n {
		_, err := tx.Exec(ctx, `INSERT INTO cloudflare_status_counts
 (target_date,status_code,request_count,daily_job_run_id) VALUES ($1,$2,$3,$4)`, date, status, count, id)
		if err != nil {
			return dbError(err)
		}
	}
	return nil
}

type firewallEvent struct{ action, source, country string }

type eventCounts map[firewallEvent]int64

func (c *cloudflare) countEvents(ctx context.Context, date time.Time) (dayCounts, error) {
	n := eventCounts{}
	return n, c.addEvents(ctx, n, date, date.Add(day))
}

func (c *cloudflare) addEvents(ctx context.Context, n eventCounts, from, to time.Time) error {
	z, err := c.stats(ctx, eventsQuery, from, to)
	if err != nil {
		return err
	}
	// 上限を超えた分は、エラーにならずに切り捨てられる。ページ送りもないため、期間を半分にして取り直す。
	if len(z.Events) >= maxEventRows {
		middle := from.Add((to.Sub(from) / 2).Truncate(time.Second))
		if middle.Equal(from) {
			return invalid("1 秒間のイベントが取得の上限に達しました")
		}
		if err := c.addEvents(ctx, n, from, middle); err != nil {
			return err
		}
		return c.addEvents(ctx, n, middle, to)
	}
	if z.Events == nil {
		return invalid("イベントの一覧がありません")
	}
	for _, e := range z.Events {
		if e.Action == nil || e.Source == nil || e.Country == nil || e.Interval < 1 {
			return invalid("イベントの項目が不正です")
		}
		// 1 行は、サンプリングされた 1 つのイベントで、sampleInterval 個のイベントを代表する。
		n[firewallEvent{normalize(*e.Action), normalize(*e.Source), *e.Country}] += e.Interval
	}
	return nil
}

// normalize は、connectionclose と connectionClose のような表記の違いをそろえる。
func normalize(s string) string {
	return strings.ReplaceAll(strings.ToLower(s), "_", "")
}

func (n eventCounts) save(ctx context.Context, tx pgx.Tx, id int64, date time.Time) error {
	for e, count := range n {
		_, err := tx.Exec(ctx, `INSERT INTO cloudflare_block_counts
 (target_date,cloudflare_action,cloudflare_source,country,event_count,daily_job_run_id) VALUES ($1,$2,$3,$4,$5,$6)`,
			date, e.action, e.source, e.country, count, id)
		// 外部キー違反のエラーには値が入らないため、行を足せるよう、ここで値をログに出す。
		var pgErr *pgconn.PgError
		if errors.As(err, &pgErr) && pgErr.Code == "23503" {
			return &codedError{"unknown_value", fmt.Errorf("参照テーブルにない値です: action=%.64q source=%.64q country=%.64q（%s）",
				e.action, e.source, e.country, pgErr.ConstraintName)}
		}
		if err != nil {
			return dbError(err)
		}
	}
	return nil
}
