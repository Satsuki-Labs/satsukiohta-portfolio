package api

import (
	"context"
	"database/sql"
	"net/http"
	"time"
)

type resourceSample struct {
	SampledAt time.Time `json:"sampled_at"`
	CPU       float64   `json:"cpu_percent"`
	Memory    float64   `json:"memory_percent"`
	Disk      float64   `json:"disk_percent"`
	Load      float64   `json:"load_average"`
}

type monthSummary struct {
	Month    string   `json:"month"`
	Target   float64  `json:"target_percent"`
	Uptime   *float64 `json:"uptime_percent"`
	Measured int      `json:"measured_days"`
	Pending  int      `json:"pending_days"`
	Missing  int      `json:"missing_days"`
}

type outageEvent struct {
	Event      string    `json:"event"`
	OccurredAt time.Time `json:"occurred_at"`
}

func (a *API) handleStatus(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), readTimeout)
	defer cancel()
	tx, done, err := a.beginRead(ctx)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	defer done()

	now := a.now().In(jst)
	usage, err := latestSample(ctx, tx, now)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	first := time.Date(now.Year(), now.Month(), 1, 0, 0, 0, 0, jst)
	yesterday := now.AddDate(0, 0, -1)
	history, err := dailyStatuses(ctx, tx, "uptimerobot", first, yesterday)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	month, err := monthlyAvailability(ctx, tx, first, yesterday, history)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	event, err := lastOutage(ctx, tx)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	deploys, err := listDeploys(ctx, tx, 1)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	var last *deploy
	if len(deploys) > 0 {
		last = &deploys[0]
	}

	var uptime *int64
	if seconds, err := serverUptime(); err != nil {
		a.logger.ErrorContext(r.Context(), "サーバーの稼働時間を取得できない", "error", err)
	} else {
		uptime = &seconds
	}
	at := toJST(now)
	a.writeCached(w, r, time.Minute, map[string]any{
		"generated_at":          at,
		"health_check":          map[string]any{"status": "ok", "checked_at": at},
		"server_uptime_seconds": uptime,
		"resource_usage":        usage,
		"current_month":         month,
		"last_deploy":           last,
		"outage":                map[string]any{"last_imported_date": history.lastImported, "last_event": event},
	})
}

func latestSample(ctx context.Context, tx *sql.Tx, now time.Time) (*resourceSample, error) {
	var s resourceSample
	err := tx.QueryRowContext(ctx, `
		SELECT sampled_at, cpu_percent, memory_percent, disk_percent, load_average
		FROM resource_usage_samples WHERE sampled_at BETWEEN $1 AND $2
		ORDER BY sampled_at DESC LIMIT 1`, now.Add(-5*time.Minute), now).
		Scan(&s.SampledAt, &s.CPU, &s.Memory, &s.Disk, &s.Load)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	s.SampledAt = toJST(s.SampledAt)
	return &s, nil
}

func monthlyAvailability(ctx context.Context, tx *sql.Tx, from, to time.Time, history jobHistory) (*monthSummary, error) {
	if !history.started {
		return nil, nil
	}
	m := monthSummary{Month: from.Format("2006-01"), Target: 99.5}
	for _, day := range history.days {
		switch day.Status {
		case "ok":
			m.Measured++
		case "pending":
			m.Pending++
		case "missing":
			m.Missing++
		}
	}
	if m.Measured > 0 {
		var down int64
		err := tx.QueryRowContext(ctx, `
			SELECT sum(downtime_seconds) FROM daily_availability
			WHERE target_date BETWEEN $1 AND $2`, from.Format(time.DateOnly), to.Format(time.DateOnly)).Scan(&down)
		if err != nil {
			return nil, err
		}
		total := int64(m.Measured) * 86400
		// 0.001% 単位の整数で切り捨ててから百分率に戻す。
		percent := float64((total-down)*100000/total) / 1000
		m.Uptime = &percent
	}
	return &m, nil
}

func lastOutage(ctx context.Context, tx *sql.Tx) (*outageEvent, error) {
	var e outageEvent
	err := tx.QueryRowContext(ctx, `
		SELECT event, occurred_at FROM outage_events
		ORDER BY occurred_at DESC, outage_event_id DESC LIMIT 1`).Scan(&e.Event, &e.OccurredAt)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	e.OccurredAt = toJST(e.OccurredAt)
	return &e, nil
}
