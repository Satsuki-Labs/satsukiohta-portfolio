package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"time"
)

const readTimeout = 3 * time.Second

var jst = time.FixedZone("JST", 9*60*60)

func toJST(t time.Time) time.Time {
	return t.In(jst).Truncate(time.Second)
}

func (a *API) beginRead(ctx context.Context) (*sql.Tx, func(), error) {
	select {
	case a.reads <- struct{}{}:
	case <-ctx.Done():
		return nil, nil, fmt.Errorf("読み取りの順番待ち: %w", ctx.Err())
	}
	tx, err := a.db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelRepeatableRead, ReadOnly: true})
	if err != nil {
		<-a.reads
		return nil, nil, err
	}
	return tx, func() {
		_ = tx.Rollback()
		<-a.reads
	}, nil
}

func (a *API) writeCached(w http.ResponseWriter, r *http.Request, maxAge time.Duration, body any) {
	data, err := json.Marshal(body)
	if err != nil {
		a.logger.ErrorContext(r.Context(), "応答を JSON に変換できない", "path", r.URL.Path, "error", err)
		writeError(w, http.StatusInternalServerError, `{"status":"error"}`)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", fmt.Sprintf("public, max-age=0, s-maxage=%d", maxAge/time.Second))
	_, _ = w.Write(data)
}

func writeError(w http.ResponseWriter, code int, body string) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_, _ = w.Write([]byte(body))
}

func writeNotFound(w http.ResponseWriter) {
	writeError(w, http.StatusNotFound, `{"status":"not_found"}`)
}

func (a *API) writeUnavailable(w http.ResponseWriter, r *http.Request, err error) {
	if r.Context().Err() != context.Canceled {
		a.logger.ErrorContext(r.Context(), "DB から読み取れない", "path", r.URL.Path, "error", err)
	}
	writeError(w, http.StatusServiceUnavailable, `{"status":"unavailable","failed":["database"]}`)
}

// 日ごとの集計は JST の前日まで。生データの区間は別に計算する。
func dateRange(now time.Time, period string, allowed ...string) (from, to time.Time, ok bool) {
	days := map[string]int{"1d": 1, "7d": 7, "30d": 30, "1y": 365}[period]
	if days == 0 || !slices.Contains(allowed, period) {
		return time.Time{}, time.Time{}, false
	}
	y, m, d := now.In(jst).Date()
	today := time.Date(y, m, d, 0, 0, 0, 0, jst)
	return today.AddDate(0, 0, -days), today.AddDate(0, 0, -1), true
}

type dayStatus struct {
	TargetDate string `json:"target_date"`
	Status     string `json:"status"`
}

type jobHistory struct {
	days         []dayStatus
	started      bool
	lastImported *string
}

func dailyStatuses(ctx context.Context, tx *sql.Tx, task string, from, to time.Time) (jobHistory, error) {
	var history jobHistory
	var first, last *time.Time
	err := tx.QueryRowContext(ctx, `
		SELECT min(target_date), max(target_date) FILTER (WHERE event = 'succeeded')
		FROM daily_job_runs WHERE task = $1`, task).Scan(&first, &last)
	if err != nil {
		return history, err
	}
	var firstDate string
	if first != nil {
		history.started = true
		firstDate = first.Format(time.DateOnly)
	}
	if last != nil {
		date := last.Format(time.DateOnly)
		history.lastImported = &date
	}
	rows, err := tx.QueryContext(ctx, `
		SELECT target_date FROM daily_job_runs
		WHERE task = $1 AND event = 'succeeded' AND target_date BETWEEN $2 AND $3`,
		task, from.Format(time.DateOnly), to.Format(time.DateOnly))
	if err != nil {
		return history, err
	}
	defer rows.Close()
	succeeded := make(map[string]bool)
	for rows.Next() {
		var date time.Time
		if err := rows.Scan(&date); err != nil {
			return history, err
		}
		succeeded[date.Format(time.DateOnly)] = true
	}
	if err := rows.Err(); err != nil {
		return history, err
	}
	// to は前日。日次ジョブはそこから 7 日分を再試行する。
	retryFrom := to.AddDate(0, 0, -6).Format(time.DateOnly)
	for d := from; !d.After(to); d = d.AddDate(0, 0, 1) {
		date := d.Format(time.DateOnly)
		status := "missing"
		switch {
		case !history.started || date < firstDate:
			status = "not_started"
		case succeeded[date]:
			status = "ok"
		case date >= retryFrom:
			status = "pending"
		}
		history.days = append(history.days, dayStatus{date, status})
	}
	return history, nil
}
