package api

import (
	"context"
	"database/sql"
	"net/http"
	"slices"
	"time"
)

// durationFromMS は、処理時間の区間の下限（ミリ秒）。
// nginx_request_duration_counts の CHECK 制約と同じ値にする。
var durationFromMS = [12]int{0, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000}

type requestCounts struct {
	Total        int64 `json:"request_count"`
	ServerErrors int64 `json:"server_error_count"`
}

type requestDay struct {
	dayStatus
	*requestCounts
}

// requestSuccess は、訪問者のリクエストの成功率。リクエストが 0 件なら Percent が null になる。
type requestSuccess struct {
	Percent *float64     `json:"success_percent"`
	Days    []requestDay `json:"days"`
}

type durationDay struct {
	dayStatus
	Counts *[len(durationFromMS)]int `json:"request_counts,omitempty"`
}

// handleRequests は、訪問者のリクエストの成功率と、本番環境の Nginx の処理時間の分布を返す。
func (a *API) handleRequests(w http.ResponseWriter, r *http.Request) {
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

	success, err := successRate(ctx, tx, from, to)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	durations, err := durationDays(ctx, tx, from, to)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	body := periodBody(now, period, from, to)
	body["success"] = success
	body["duration"] = map[string]any{"duration_from_ms": durationFromMS, "days": durations}
	a.writeCached(w, r, dailyMaxAge, body)
}

// successRate は、期間の合計から計算した 5xx 以外の割合と、日ごとの件数を返す。
func successRate(ctx context.Context, tx *sql.Tx, from, to time.Time) (requestSuccess, error) {
	var success requestSuccess
	history, err := dailyStatuses(ctx, tx, "cloudflare_http_requests", from, to)
	if err != nil {
		return success, err
	}
	type row struct {
		date time.Time
		requestCounts
	}
	rows, err := queryAll(ctx, tx, func(v *row) []any {
		return []any{&v.date, &v.Total, &v.ServerErrors}
	}, `
		SELECT target_date, sum(request_count),
		       coalesce(sum(request_count) FILTER (WHERE status_code BETWEEN 500 AND 599), 0)
		FROM cloudflare_status_counts WHERE target_date BETWEEN $1 AND $2
		GROUP BY target_date`, from.Format(time.DateOnly), to.Format(time.DateOnly))
	if err != nil {
		return success, err
	}
	success.Days = make([]requestDay, len(history.days))
	for i, day := range history.days {
		success.Days[i].dayStatus = day
		if day.Status == "ok" {
			success.Days[i].requestCounts = &requestCounts{}
		}
	}
	index := okDays(history.days)
	var sum requestCounts
	for _, v := range rows {
		if i, ok := index[v.date.Format(time.DateOnly)]; ok {
			*success.Days[i].requestCounts = v.requestCounts
			sum.Total += v.Total
			sum.ServerErrors += v.ServerErrors
		}
	}
	if sum.Total > 0 {
		percent := percentFloor(sum.Total-sum.ServerErrors, sum.Total)
		success.Percent = &percent
	}
	return success, nil
}

// durationDays は、処理時間の区間ごとのリクエスト数を返す。リクエストのない区間は 0 にする。
func durationDays(ctx context.Context, tx *sql.Tx, from, to time.Time) ([]durationDay, error) {
	history, err := dailyStatuses(ctx, tx, "nginx_access_log", from, to)
	if err != nil {
		return nil, err
	}
	type row struct {
		date          time.Time
		fromMS, count int
	}
	rows, err := queryAll(ctx, tx, func(v *row) []any {
		return []any{&v.date, &v.fromMS, &v.count}
	}, `
		SELECT target_date, duration_from_ms, request_count
		FROM nginx_request_duration_counts WHERE target_date BETWEEN $1 AND $2`,
		from.Format(time.DateOnly), to.Format(time.DateOnly))
	if err != nil {
		return nil, err
	}
	days := make([]durationDay, len(history.days))
	for i, day := range history.days {
		days[i].dayStatus = day
		if day.Status == "ok" {
			days[i].Counts = new([len(durationFromMS)]int)
		}
	}
	index := okDays(history.days)
	for _, v := range rows {
		if i, ok := index[v.date.Format(time.DateOnly)]; ok {
			days[i].Counts[slices.Index(durationFromMS[:], v.fromMS)] = v.count
		}
	}
	return days, nil
}
