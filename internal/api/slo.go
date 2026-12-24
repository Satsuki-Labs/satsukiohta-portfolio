package api

import (
	"context"
	"database/sql"
	"net/http"
	"time"
)

const (
	// targetPercent は、稼働率の目標。
	targetPercent = 99.5
	// errorBudgetPerDay は、1 日あたりのエラーバジェットの秒数（86,400 秒の 0.5%）。
	errorBudgetPerDay = 432
	sloMonths         = 12
)

// availability は、1 日分の停止秒数と応答時間。
// 応答時間の計測がない日は、平均と 95 パーセンタイルが null になる。
type availability struct {
	Downtime int64    `json:"downtime_seconds"`
	Avg      *float64 `json:"response_time_ms_avg"`
	P95      *float64 `json:"response_time_ms_p95"`
	Count    int      `json:"sample_count"`
	Expected int      `json:"expected_sample_count"`
}

type availabilityDay struct {
	dayStatus
	*availability
}

type sloMonth struct {
	Month           string   `json:"month"`
	Uptime          *float64 `json:"uptime_percent"`
	Downtime        int64    `json:"downtime_seconds"`
	Budget          int64    `json:"error_budget_seconds"`
	BudgetRemaining int64    `json:"error_budget_remaining_seconds"`
	Measured        int      `json:"measured_days"`
	Pending         int      `json:"pending_days"`
	Missing         int      `json:"missing_days"`
}

// handleSLO は、月ごとの稼働率とエラーバジェットと、日ごとの停止秒数と応答時間を返す。
func (a *API) handleSLO(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), readTimeout)
	defer cancel()
	tx, done, err := a.beginRead(ctx)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	defer done()

	now := a.now()
	// 前日までの 365 日には、当月までの 12 か月の、前日までの日がすべて入る。
	from, to, _ := dateRange(now, "1y", "1y")
	history, err := dailyStatuses(ctx, tx, "uptimerobot", from, to)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	days, err := availabilityDays(ctx, tx, history.days)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	a.writeCached(w, r, dailyMaxAge, map[string]any{
		"generated_at":   toJST(now),
		"target_percent": targetPercent,
		"months":         monthlySLO(now, history.first, days),
		"days":           days,
	})
}

// availabilityDays は、日ごとの status に、死活監視の確定値を合わせる。
func availabilityDays(ctx context.Context, tx *sql.Tx, statuses []dayStatus) ([]availabilityDay, error) {
	days := make([]availabilityDay, len(statuses))
	if len(statuses) == 0 {
		return days, nil
	}
	for i, status := range statuses {
		days[i].dayStatus = status
	}
	type row struct {
		date time.Time
		availability
	}
	rows, err := queryAll(ctx, tx, func(v *row) []any {
		return []any{&v.date, &v.Downtime, &v.Avg, &v.P95, &v.Count, &v.Expected}
	}, `
		SELECT target_date, downtime_seconds, response_time_ms_avg, response_time_ms_p95,
		       sample_count, expected_sample_count
		FROM daily_availability WHERE target_date BETWEEN $1 AND $2`,
		statuses[0].TargetDate, statuses[len(statuses)-1].TargetDate)
	if err != nil {
		return nil, err
	}
	index := okDays(statuses)
	for _, v := range rows {
		if i, ok := index[v.date.Format(time.DateOnly)]; ok {
			days[i].availability = &v.availability
		}
	}
	return days, nil
}

// monthlySLO は、計測を始めた月から当月までの、最大 12 か月分を古い順に返す。
// first は計測を始めた日で、計測を始める前は nil。
func monthlySLO(now time.Time, first *time.Time, days []availabilityDay) []sloMonth {
	months := []sloMonth{}
	if first == nil {
		return months
	}
	firstMonth := first.Format("2006-01")
	y, current, _ := now.In(jst).Date()
	for i := sloMonths - 1; i >= 0; i-- {
		month := time.Date(y, current-time.Month(i), 1, 0, 0, 0, 0, jst)
		m, down := monthlyAvailability(month, days)
		if m.Month < firstMonth {
			continue
		}
		budgetDays := month.AddDate(0, 1, -1).Day()
		if m.Month == firstMonth {
			budgetDays -= first.Day() - 1
		}
		budget := int64(budgetDays) * errorBudgetPerDay
		months = append(months, sloMonth{
			Month:           m.Month,
			Uptime:          m.Uptime,
			Downtime:        down,
			Budget:          budget,
			BudgetRemaining: budget - down,
			Measured:        m.Measured,
			Pending:         m.Pending,
			Missing:         m.Missing,
		})
	}
	return months
}
