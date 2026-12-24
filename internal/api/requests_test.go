package api_test

import "testing"

func (f *readFixture) statusCount(run int64, date string, code, count int) {
	f.Helper()
	f.exec(`INSERT INTO cloudflare_status_counts (target_date,status_code,request_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4)`, date, code, count, run)
}

func TestRequests(t *testing.T) {
	t.Run("成功率は 5xx 以外の割合を期間の合計から計算し、失敗があれば切り捨てて 100% にしない", func(t *testing.T) {
		f := setupRead(t)
		run := f.runJob("cloudflare_http_requests", "2001-01-12", true)
		f.statusCount(run, "2001-01-12", 200, 999900)
		run = f.runJob("cloudflare_http_requests", "2001-01-18", true)
		f.statusCount(run, "2001-01-18", 200, 2)
		f.statusCount(run, "2001-01-18", 499, 3)
		f.statusCount(run, "2001-01-18", 500, 1)
		f.statusCount(run, "2001-01-18", 521, 4)
		run = f.runJob("cloudflare_http_requests", "2001-01-19", true)
		f.statusCount(run, "2001-01-19", 404, 90)

		// 100 件のうち 5 件が失敗。日ごとの割合（50% と 100%）の平均の 75% にはならない。
		days := weekDays("pending", "pending", "pending", "pending", "pending", "ok", "ok")
		days[5]["request_count"], days[5]["server_error_count"] = 10, 5
		days[6]["request_count"], days[6]["server_error_count"] = 90, 0
		checkJSON(t, f.get("/api/requests/7d")["success"], object{"success_percent": 95, "days": days})

		// 1,000,000 件のうち 5 件が失敗すると、99.9995%。
		success := f.get("/api/requests/30d")["success"].(object)
		checkJSON(t, success["success_percent"], 99.999)
	})
	t.Run("リクエストが 0 件なら、成功率を null にする", func(t *testing.T) {
		f := setupRead(t)
		f.runJob("cloudflare_http_requests", "2001-01-19", true)
		days := weekDays("not_started", "not_started", "not_started", "not_started", "not_started", "not_started", "ok")
		days[6]["request_count"], days[6]["server_error_count"] = 0, 0
		checkJSON(t, f.get("/api/requests/7d")["success"], object{"success_percent": nil, "days": days})
	})
	t.Run("処理時間は 12 区間の件数を返し、リクエストのない区間は 0 にする", func(t *testing.T) {
		f := setupRead(t)
		run := f.runJob("nginx_access_log", "2001-01-17", true)
		f.exec(`INSERT INTO nginx_request_duration_counts (target_date,duration_from_ms,request_count,daily_job_run_id) VALUES
			('2001-01-17',0,80,$1), ('2001-01-17',25,4,$1), ('2001-01-17',10000,1,$1)`, run)
		f.runJob("nginx_access_log", "2001-01-18", true)
		days := weekDays("not_started", "not_started", "not_started", "not_started", "ok", "ok", "pending")
		days[4]["request_counts"] = []int{80, 0, 0, 4, 0, 0, 0, 0, 0, 0, 0, 1}
		days[5]["request_counts"] = make([]int, 12)
		checkJSON(t, f.get("/api/requests/7d")["duration"], object{
			"duration_from_ms": []int{0, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000},
			"days":             days,
		})
	})
}
