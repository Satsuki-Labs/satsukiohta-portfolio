package api_test

import (
	"testing"
	"time"
)

func TestMetrics(t *testing.T) {
	t.Run("期間の中の日をすべて返し、値がない日を、計測前、確定前、取り込めなかった日に分ける", func(t *testing.T) {
		f := setupRead(t)
		f.runJob("uptimerobot", "2000-12-19", true)
		id := f.runJob("resource_usage", "2001-01-10", true)
		f.exec(`INSERT INTO daily_resource_usage (
			target_date,cpu_percent_avg,cpu_percent_max,cpu_percent_p95,
			memory_percent_avg,memory_percent_max,memory_percent_p95,
			disk_percent_avg,disk_percent_max,disk_percent_p95,
			load_average_avg,load_average_max,load_average_p95,
			sample_count,expected_sample_count,daily_job_run_id)
			VALUES ('2001-01-10',1,3,2,4,6,5,7,9,8,0.1,0.3,0.2,100,1440,$1)`, id)
		id = f.runJob("resource_usage", "2001-01-11", true)
		f.exec(`INSERT INTO daily_resource_usage (target_date,sample_count,expected_sample_count,daily_job_run_id)
			VALUES ('2001-01-11',0,1440,$1)`, id)
		f.runJob("resource_usage", "2001-01-13", false)

		days := checkDays(t, f.get("/api/metrics/30d"), "30d", "2000-12-21", 30)
		for i, got := range days {
			date := time.Date(2000, 12, 21+i, 0, 0, 0, 0, time.UTC).Format(time.DateOnly)
			want := object{"target_date": date, "status": "not_started"}
			switch {
			case date == "2001-01-10":
				want = object{"target_date": date, "status": "ok", "sample_count": 100, "expected_sample_count": 1440,
					"cpu_percent_avg": 1, "cpu_percent_max": 3, "cpu_percent_p95": 2,
					"memory_percent_avg": 4, "memory_percent_max": 6, "memory_percent_p95": 5,
					"disk_percent_avg": 7, "disk_percent_max": 9, "disk_percent_p95": 8,
					"load_average_avg": 0.1, "load_average_max": 0.3, "load_average_p95": 0.2}
			case date == "2001-01-11":
				want = object{"target_date": date, "status": "missing", "sample_count": 0, "expected_sample_count": 1440}
			case date == "2001-01-12":
				want["status"] = "missing"
			case date >= "2001-01-13":
				want["status"] = "pending"
			}
			checkJSON(t, got, want)
		}
	})
	t.Run("1y は 365 日分を返す", func(t *testing.T) {
		f := setupRead(t)
		days := checkDays(t, f.get("/api/metrics/1y"), "1y", "2000-01-21", 365)
		for i, got := range days {
			date := time.Date(2000, 1, 21+i, 0, 0, 0, 0, time.UTC).Format(time.DateOnly)
			checkJSON(t, got, object{"target_date": date, "status": "not_started"})
		}
	})
	t.Run("1d は 5 分ごとに 288 区間を返し、計測のない区間は件数を 0、値を null にする", func(t *testing.T) {
		f := setupRead(t)
		f.exec(`INSERT INTO resource_usage_samples (sampled_at,cpu_percent,memory_percent,disk_percent,load_average) VALUES
			('2001-01-19 12:04+09',90,90,90,9),
			('2001-01-19 12:05+09',1,2,3,0.1),
			('2001-01-20 12:00+09',4,5,6,0.2),
			('2001-01-20 12:03+09',4.01,5.03,6.05,0.21)`)
		checkBuckets(t, f.get("/api/metrics/1d"), "1d", "2001-01-19T12:05:00+09:00", 5, 288, map[int]object{
			0: {"sample_count": 1, "cpu_percent_avg": 1, "cpu_percent_max": 1, "memory_percent_avg": 2, "memory_percent_max": 2,
				"disk_percent_avg": 3, "disk_percent_max": 3, "load_average_avg": 0.1, "load_average_max": 0.1},
			287: {"sample_count": 2, "cpu_percent_avg": 4.01, "cpu_percent_max": 4.01, "memory_percent_avg": 5.02, "memory_percent_max": 5.03,
				"disk_percent_avg": 6.03, "disk_percent_max": 6.05, "load_average_avg": 0.21, "load_average_max": 0.21},
		})
	})
	t.Run("7d は 1 時間ごとに 168 区間を返し、1 回だけ高かった値が最大に残る", func(t *testing.T) {
		f := setupRead(t)
		f.exec(`INSERT INTO resource_usage_samples (sampled_at,cpu_percent,memory_percent,disk_percent,load_average) VALUES
			('2001-01-13 13:00+09',3,6,9,0.3),
			('2001-01-13 13:30+09',99,90,18,3),
			('2001-01-13 13:59+09',3,6,9,0.3)`)
		checkBuckets(t, f.get("/api/metrics/7d"), "7d", "2001-01-13T13:00:00+09:00", 60, 168, map[int]object{
			0: {"sample_count": 3, "cpu_percent_avg": 35, "cpu_percent_max": 99, "memory_percent_avg": 34, "memory_percent_max": 90,
				"disk_percent_avg": 12, "disk_percent_max": 18, "load_average_avg": 1.2, "load_average_max": 3},
		})
	})
}

func checkDays(t *testing.T, body object, period, from string, count int) []any {
	t.Helper()
	days, ok := body["days"].([]any)
	if !ok || len(days) != count {
		t.Fatalf("日数が不正: %d", len(days))
	}
	delete(body, "days")
	checkJSON(t, body, object{"generated_at": generatedAt, "range": period, "from_date": from, "to_date": "2001-01-19"})
	return days
}

func checkBuckets(t *testing.T, body object, period, first string, minutes, count int, values map[int]object) {
	t.Helper()
	buckets, ok := body["buckets"].([]any)
	if !ok || len(buckets) != count {
		t.Fatalf("区間数が不正: %d", len(buckets))
	}
	delete(body, "buckets")
	checkJSON(t, body, object{"generated_at": generatedAt, "range": period, "bucket_seconds": minutes * 60, "expected_sample_count": minutes})
	at, err := time.Parse(time.RFC3339, first)
	if err != nil {
		t.Fatal(err)
	}
	for i, got := range buckets {
		want := values[i]
		if want == nil {
			want = object{"sample_count": 0, "cpu_percent_avg": nil, "cpu_percent_max": nil,
				"memory_percent_avg": nil, "memory_percent_max": nil, "disk_percent_avg": nil, "disk_percent_max": nil,
				"load_average_avg": nil, "load_average_max": nil}
		}
		want["bucket_at"] = at.Format(time.RFC3339)
		checkJSON(t, got, want)
		at = at.Add(time.Duration(minutes) * time.Minute)
	}
}
