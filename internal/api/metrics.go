package api

import (
	"context"
	"database/sql"
	"net/http"
	"time"
)

type metrics struct {
	CPUAvg    *float64 `json:"cpu_percent_avg"`
	CPUMax    *float64 `json:"cpu_percent_max"`
	MemoryAvg *float64 `json:"memory_percent_avg"`
	MemoryMax *float64 `json:"memory_percent_max"`
	DiskAvg   *float64 `json:"disk_percent_avg"`
	DiskMax   *float64 `json:"disk_percent_max"`
	LoadAvg   *float64 `json:"load_average_avg"`
	LoadMax   *float64 `json:"load_average_max"`
}

type bucket struct {
	At    time.Time `json:"bucket_at"`
	Count int       `json:"sample_count"`
	metrics
}

type dailyValues struct {
	metrics
	CPUP95    *float64 `json:"cpu_percent_p95"`
	MemoryP95 *float64 `json:"memory_percent_p95"`
	DiskP95   *float64 `json:"disk_percent_p95"`
	LoadP95   *float64 `json:"load_average_p95"`
}

type dailyMetrics struct {
	dayStatus
	Count    *int `json:"sample_count,omitempty"`
	Expected *int `json:"expected_sample_count,omitempty"`
	*dailyValues
}

func (a *API) handleMetrics(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), readTimeout)
	defer cancel()
	now := a.now()
	period := r.PathValue("range")
	from, to, ok := dateRange(now, period, "1d", "7d", "30d", "1y")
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

	body := map[string]any{"generated_at": toJST(now), "range": period}
	maxAge := time.Minute
	if period == "1d" || period == "7d" {
		width, count := 5*time.Minute, 288
		if period == "7d" {
			width, count = time.Hour, 168
		}
		body["bucket_seconds"] = int(width / time.Second)
		body["expected_sample_count"] = int(width / time.Minute)
		body["buckets"], err = usageBuckets(ctx, tx, now, width, count)
	} else {
		// 確定値は 1 日に 1 回しか変わらない。
		maxAge = time.Hour
		body["from_date"] = from.Format(time.DateOnly)
		body["to_date"] = to.Format(time.DateOnly)
		body["days"], err = usageDays(ctx, tx, from, to)
	}
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	a.writeCached(w, r, maxAge, body)
}

func usageBuckets(ctx context.Context, tx *sql.Tx, now time.Time, width time.Duration, count int) ([]bucket, error) {
	first := now.In(jst).Truncate(width).Add(-time.Duration(count-1) * width)
	rows, err := tx.QueryContext(ctx, `
		SELECT date_bin($1::int * interval '1 second', sampled_at, $2::timestamptz), count(*),
		       round(avg(cpu_percent), 2), max(cpu_percent),
		       round(avg(memory_percent), 2), max(memory_percent),
		       round(avg(disk_percent), 2), max(disk_percent),
		       round(avg(load_average), 2), max(load_average)
		FROM resource_usage_samples WHERE sampled_at BETWEEN $2 AND $3
		GROUP BY 1`, int(width/time.Second), first, now)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	buckets := make([]bucket, count)
	for i := range buckets {
		buckets[i].At = first.Add(time.Duration(i) * width)
	}
	for rows.Next() {
		var b bucket
		if err := rows.Scan(&b.At, &b.Count, &b.CPUAvg, &b.CPUMax, &b.MemoryAvg, &b.MemoryMax,
			&b.DiskAvg, &b.DiskMax, &b.LoadAvg, &b.LoadMax); err != nil {
			return nil, err
		}
		b.At = toJST(b.At)
		buckets[b.At.Sub(first)/width] = b
	}
	return buckets, rows.Err()
}

func usageDays(ctx context.Context, tx *sql.Tx, from, to time.Time) ([]dailyMetrics, error) {
	history, err := dailyStatuses(ctx, tx, "resource_usage", from, to)
	if err != nil {
		return nil, err
	}
	days := make([]dailyMetrics, len(history.days))
	byDate := make(map[string]*dailyMetrics, len(days))
	for i, day := range history.days {
		days[i].dayStatus = day
		byDate[day.TargetDate] = &days[i]
	}
	rows, err := tx.QueryContext(ctx, `
		SELECT target_date, sample_count, expected_sample_count,
		       cpu_percent_avg, cpu_percent_max, cpu_percent_p95,
		       memory_percent_avg, memory_percent_max, memory_percent_p95,
		       disk_percent_avg, disk_percent_max, disk_percent_p95,
		       load_average_avg, load_average_max, load_average_p95
		FROM daily_resource_usage WHERE target_date BETWEEN $1 AND $2`,
		from.Format(time.DateOnly), to.Format(time.DateOnly))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var date time.Time
		var count, expected int
		var v dailyValues
		if err := rows.Scan(&date, &count, &expected,
			&v.CPUAvg, &v.CPUMax, &v.CPUP95, &v.MemoryAvg, &v.MemoryMax, &v.MemoryP95,
			&v.DiskAvg, &v.DiskMax, &v.DiskP95, &v.LoadAvg, &v.LoadMax, &v.LoadP95); err != nil {
			return nil, err
		}
		day := byDate[date.Format(time.DateOnly)]
		if count == 0 {
			day.Status = "missing"
		} else if day.Status == "ok" {
			day.dailyValues = &v
		} else {
			continue
		}
		day.Count, day.Expected = &count, &expected
	}
	return days, rows.Err()
}
