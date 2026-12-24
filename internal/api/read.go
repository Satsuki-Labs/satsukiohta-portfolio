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

const (
	readTimeout = 3 * time.Second
	// 日次の確定値は 1 日に 1 回しか変わらない。
	dailyMaxAge = time.Hour
)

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

// periodBody は、日ごとの値を返す応答に共通の項目を作る。
func periodBody(now time.Time, period string, from, to time.Time) map[string]any {
	return map[string]any{
		"generated_at": toJST(now),
		"range":        period,
		"from_date":    from.Format(time.DateOnly),
		"to_date":      to.Format(time.DateOnly),
	}
}

// queryAll は、SQL の結果をすべて読み取る。行がなければ空のスライスを返す。
// dest は、SELECT のカラムと同じ順に、T の読み取り先を返す。
func queryAll[T any](ctx context.Context, tx *sql.Tx, dest func(*T) []any, query string, args ...any) ([]T, error) {
	rows, err := tx.QueryContext(ctx, query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	all := []T{}
	for rows.Next() {
		var v T
		if err := rows.Scan(dest(&v)...); err != nil {
			return nil, err
		}
		all = append(all, v)
	}
	return all, rows.Err()
}

// okDays は、確定値を日ごとの status と合わせるために、status が ok の日から days の添字を引く map を作る。
func okDays(days []dayStatus) map[string]int {
	index := make(map[string]int, len(days))
	for i, day := range days {
		if day.Status == "ok" {
			index[day.TargetDate] = i
		}
	}
	return index
}

// percentFloor は、total に対する part の割合を、小数第 3 位までで切り捨てる。
func percentFloor(part, total int64) float64 {
	// 0.001% 単位の整数で切り捨ててから百分率に戻す。
	return float64(part*100000/total) / 1000
}

// jobHistory は、日次ジョブの 1 つの処理の履歴。
// first は最も古い対象日で、履歴がなければ nil。
type jobHistory struct {
	days         []dayStatus
	first        *time.Time
	lastImported *string
}

// importedRange は、履歴の最も古い対象日と、取り込みに成功した最新の対象日を返す。
func importedRange(ctx context.Context, tx *sql.Tx, task string) (jobHistory, error) {
	var history jobHistory
	var last *time.Time
	err := tx.QueryRowContext(ctx, `
		SELECT min(target_date), max(target_date) FILTER (WHERE event = 'succeeded')
		FROM daily_job_runs WHERE task = $1`, task).Scan(&history.first, &last)
	if err != nil {
		return history, err
	}
	if last != nil {
		date := last.Format(time.DateOnly)
		history.lastImported = &date
	}
	return history, nil
}

func dailyStatuses(ctx context.Context, tx *sql.Tx, task string, from, to time.Time) (jobHistory, error) {
	history, err := importedRange(ctx, tx, task)
	if err != nil {
		return history, err
	}
	var firstDate string
	if history.first != nil {
		firstDate = history.first.Format(time.DateOnly)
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
		case history.first == nil || date < firstDate:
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
