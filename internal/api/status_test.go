package api_test

import (
	"runtime"
	"testing"
	"time"
)

func (f *readFixture) availability(date string, down int) int64 {
	f.Helper()
	id := f.runJob("uptimerobot", date, true)
	f.exec(`INSERT INTO daily_availability (target_date,downtime_seconds,sample_count,expected_sample_count,daily_job_run_id)
		VALUES ($1,$2,0,288,$3)`, date, down, id)
	return id
}

func TestStatus(t *testing.T) {
	t.Run("現在の要約に、最新の使用率、当月の稼働率、最後のデプロイ、最後のダウンか復旧を返す", func(t *testing.T) {
		f := setupRead(t)
		f.exec(`INSERT INTO resource_usage_samples (sampled_at,cpu_percent,memory_percent,disk_percent,load_average) VALUES
			('2001-01-20 11:59+09',50,60,70,1),
			('2001-01-20 03:02+00',1.23,45.6,7.89,0.5)`)
		f.availability("2001-01-10", 120)
		id := f.availability("2001-01-18", 0)
		f.runJob("uptimerobot", "2001-01-19", false)
		f.exec(`INSERT INTO outage_events (event,occurred_at,incident_id,daily_job_run_id)
			VALUES ('down','2001-01-17 16:02:03.456+00','test',$1)`, id)
		f.exec(`INSERT INTO outage_events (event,occurred_at,down_event_id,daily_job_run_id)
			SELECT 'recovered',occurred_at,outage_event_id,daily_job_run_id FROM outage_events WHERE incident_id='test'`)
		f.addDeploy(0, "succeeded")
		latest := f.addDeploy(1, "rolled_back")
		body := f.get("/api/status")
		seconds := body["server_uptime_seconds"]
		if runtime.GOOS == "linux" {
			if n, ok := seconds.(float64); !ok || n < 0 || n != float64(int64(n)) {
				t.Fatalf("サーバーの稼働秒数が不正: %v", seconds)
			}
		} else if seconds != nil {
			t.Fatalf("未対応の OS で稼働時間が返った: %v", seconds)
		}
		checkJSON(t, body, object{
			"generated_at": generatedAt, "health_check": object{"status": "ok", "checked_at": generatedAt},
			"server_uptime_seconds": seconds,
			"resource_usage":        object{"sampled_at": "2001-01-20T12:02:00+09:00", "cpu_percent": 1.23, "memory_percent": 45.6, "disk_percent": 7.89, "load_average": 0.5},
			"current_month":         object{"month": "2001-01", "target_percent": 99.5, "uptime_percent": 99.93, "measured_days": 2, "pending_days": 6, "missing_days": 2},
			"last_deploy":           latest,
			"outage":                object{"last_imported_date": "2001-01-18", "last_event": object{"event": "recovered", "occurred_at": "2001-01-18T01:02:03+09:00"}},
		})
	})
	t.Run("停止があった月の稼働率は、切り捨てて 100% にしない", func(t *testing.T) {
		f := setupRead(t)
		f.availability("2000-12-31", 86400)
		f.availability("2001-01-17", 1)
		f.availability("2001-01-18", 0)
		f.availability("2001-01-19", 0)
		checkJSON(t, f.get("/api/status")["current_month"], object{
			"month": "2001-01", "target_percent": 99.5, "uptime_percent": 99.999,
			"measured_days": 3, "pending_days": 4, "missing_days": 12,
		})
	})
	t.Run("月と日は日本時間で区切り、UTC ではまだ前日の時刻でも、当月と前日を正しく返す", func(t *testing.T) {
		f := setupRead(t)
		f.api.SetNow(func() time.Time { return time.Date(2001, 1, 31, 16, 0, 0, 0, time.UTC) })
		f.availability("2001-01-19", 0)
		checkJSON(t, f.get("/api/status")["current_month"], object{
			"month": "2001-02", "target_percent": 99.5, "uptime_percent": nil,
			"measured_days": 0, "pending_days": 0, "missing_days": 0,
		})
		body := f.get("/api/metrics/30d")
		checkJSON(t, []any{body["from_date"], body["to_date"]}, []string{"2001-01-02", "2001-01-31"})
	})
	t.Run("5 分以内の計測、当月の確定値、デプロイ、ダウンの記録がないときは、その項目を null にする", func(t *testing.T) {
		f := setupRead(t)
		f.exec(`INSERT INTO resource_usage_samples (sampled_at,cpu_percent,memory_percent,disk_percent,load_average)
			VALUES ('2001-01-20 11:58+09',1,2,3,0)`)
		body := f.get("/api/status")
		for _, key := range []string{"resource_usage", "current_month", "last_deploy"} {
			if v, ok := body[key]; !ok || v != nil {
				t.Errorf("%s がないか null ではない: %v", key, v)
			}
		}
		checkJSON(t, body["outage"], object{"last_imported_date": nil, "last_event": nil})
		f.availability("2000-12-31", 0)
		body = f.get("/api/status")
		checkJSON(t, body["current_month"], object{"month": "2001-01", "target_percent": 99.5, "uptime_percent": nil,
			"measured_days": 0, "pending_days": 7, "missing_days": 12})
		checkJSON(t, body["outage"], object{"last_imported_date": "2000-12-31", "last_event": nil})
	})
}
