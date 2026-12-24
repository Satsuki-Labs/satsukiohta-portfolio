package api

import (
	"context"
	"database/sql"
	"net/http"
	"time"
)

// launchDate は、サイトを公開した日。訪問者数は、この日の分から返す。
// ゼロ値は公開の前を表す。公開したときに time.Date(年, 月, 日, 0, 0, 0, 0, jst) に変える。
var launchDate time.Time

type visitorCounts struct {
	PageViews     int       `json:"page_view_count"`
	Visitors      int       `json:"visitor_count"`
	LimitExceeded bool      `json:"visitor_limit_exceeded"`
	StartedAt     time.Time `json:"counting_started_at"`
}

type visitorDay struct {
	dayStatus
	*visitorCounts
}

// handleVisitors は、日ごとの表示数と訪問者数を返す。
func (a *API) handleVisitors(w http.ResponseWriter, r *http.Request) {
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

	days, err := visitorDays(ctx, tx, from, to, a.launch)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	body := periodBody(now, period, from, to)
	body["launch_date"] = nil
	if !a.launch.IsZero() {
		body["launch_date"] = a.launch.Format(time.DateOnly)
	}
	body["days"] = days
	a.writeCached(w, r, dailyMaxAge, body)
}

// visitorDays は、日ごとの訪問者数を返す。
// 訪問者数は日次ジョブが取り込まないので、status は履歴ではなく、公開した日と行の有無で判定する。
func visitorDays(ctx context.Context, tx *sql.Tx, from, to, launch time.Time) ([]visitorDay, error) {
	type row struct {
		date time.Time
		visitorCounts
	}
	rows, err := queryAll(ctx, tx, func(v *row) []any {
		return []any{&v.date, &v.PageViews, &v.Visitors, &v.LimitExceeded, &v.StartedAt}
	}, `
		SELECT target_date, page_view_count, visitor_count, visitor_limit_exceeded, counting_started_at
		FROM visitor_counts WHERE target_date BETWEEN $1 AND $2`,
		from.Format(time.DateOnly), to.Format(time.DateOnly))
	if err != nil {
		return nil, err
	}
	counts := make(map[string]*visitorCounts, len(rows))
	for _, v := range rows {
		v.StartedAt = toJST(v.StartedAt)
		counts[v.date.Format(time.DateOnly)] = &v.visitorCounts
	}
	var days []visitorDay
	for d := from; !d.After(to); d = d.AddDate(0, 0, 1) {
		day := visitorDay{dayStatus: dayStatus{d.Format(time.DateOnly), "missing"}}
		switch {
		case launch.IsZero() || d.Before(launch):
			day.Status = "not_started"
		case counts[day.TargetDate] != nil:
			day.Status = "ok"
			day.visitorCounts = counts[day.TargetDate]
		case d.Equal(to):
			day.Status = "pending"
		}
		days = append(days, day)
	}
	return days, nil
}
