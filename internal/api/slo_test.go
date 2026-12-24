package api_test

import (
	"testing"
	"time"
)

func TestSLO(t *testing.T) {
	t.Run("稼働率とエラーバジェットは暦月で計算し、計測を始めた月は残りの日数で、使い切った月は負の値で返す", func(t *testing.T) {
		f := setupRead(t)
		f.availability("2000-12-30", 1000)
		f.availability("2000-12-31", 0)
		f.availability("2001-01-01", 0)
		f.availability("2001-01-19", 300)
		checkJSON(t, f.get("/api/slo")["months"], []object{
			{"month": "2000-12", "uptime_percent": 99.421, "downtime_seconds": 1000,
				"error_budget_seconds": 864, "error_budget_remaining_seconds": -136,
				"measured_days": 2, "pending_days": 0, "missing_days": 0},
			{"month": "2001-01", "uptime_percent": 99.826, "downtime_seconds": 300,
				"error_budget_seconds": 13392, "error_budget_remaining_seconds": 13092,
				"measured_days": 2, "pending_days": 6, "missing_days": 11},
		})
	})
	t.Run("計測を始める前は、月の一覧を空にし、すべての日を not_started にする", func(t *testing.T) {
		f := setupRead(t)
		body := f.get("/api/slo")
		days := make([]object, 365)
		for i := range days {
			date := time.Date(2000, 1, 21+i, 0, 0, 0, 0, time.UTC).Format(time.DateOnly)
			days[i] = object{"target_date": date, "status": "not_started"}
		}
		checkJSON(t, body, object{"generated_at": generatedAt, "target_percent": 99.5, "months": []object{}, "days": days})
	})
	t.Run("応答時間の計測がない日も、停止秒数は返す", func(t *testing.T) {
		f := setupRead(t)
		f.availability("2001-01-18", 86400)
		id := f.runJob("uptimerobot", "2001-01-19", true)
		f.exec(`INSERT INTO daily_availability (target_date,downtime_seconds,response_time_ms_avg,response_time_ms_p95,
			sample_count,expected_sample_count,daily_job_run_id) VALUES ('2001-01-19',60,312.4,447.25,287,288,$1)`, id)
		days := f.get("/api/slo")["days"].([]any)
		checkJSON(t, days[363:], []object{
			{"target_date": "2001-01-18", "status": "ok", "downtime_seconds": 86400,
				"response_time_ms_avg": nil, "response_time_ms_p95": nil, "sample_count": 0, "expected_sample_count": 288},
			{"target_date": "2001-01-19", "status": "ok", "downtime_seconds": 60,
				"response_time_ms_avg": 312.4, "response_time_ms_p95": 447.25, "sample_count": 287, "expected_sample_count": 288},
		})
	})
}
