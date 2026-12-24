package api_test

import (
	"testing"
	"time"
)

func TestVisitors(t *testing.T) {
	t.Run("訪問者数は公開した日の分から返し、それより前の日は、行があっても not_started にする", func(t *testing.T) {
		f := setupRead(t)
		f.api.SetLaunchDate(time.Date(2001, 1, 15, 0, 0, 0, 0, time.FixedZone("JST", 9*3600)))
		f.exec(`INSERT INTO visitor_counts (target_date,page_view_count,visitor_count,visitor_limit_exceeded,counting_started_at) VALUES
			('2001-01-14',9,8,false,'2001-01-14 00:00+09'),
			('2001-01-15',120,45,false,'2001-01-15 00:00+09'),
			('2001-01-17',200000,100000,true,'2001-01-17 01:02:03.456+00')`)
		checkJSON(t, f.get("/api/visitors/7d"), object{
			"generated_at": generatedAt, "range": "7d", "from_date": "2001-01-13", "to_date": "2001-01-19", "launch_date": "2001-01-15",
			"days": []object{
				{"target_date": "2001-01-13", "status": "not_started"},
				{"target_date": "2001-01-14", "status": "not_started"},
				{"target_date": "2001-01-15", "status": "ok", "page_view_count": 120, "visitor_count": 45,
					"visitor_limit_exceeded": false, "counting_started_at": "2001-01-15T00:00:00+09:00"},
				{"target_date": "2001-01-16", "status": "missing"},
				{"target_date": "2001-01-17", "status": "ok", "page_view_count": 200000, "visitor_count": 100000,
					"visitor_limit_exceeded": true, "counting_started_at": "2001-01-17T10:02:03+09:00"},
				{"target_date": "2001-01-18", "status": "missing"},
				{"target_date": "2001-01-19", "status": "pending"},
			},
		})
	})
	t.Run("公開の前は、訪問者数の行があっても、すべての日を not_started にする", func(t *testing.T) {
		f := setupRead(t)
		f.api.SetLaunchDate(time.Time{})
		f.exec(`INSERT INTO visitor_counts (target_date,page_view_count,visitor_count,visitor_limit_exceeded,counting_started_at)
			VALUES ('2001-01-19',2,1,false,'2001-01-19 00:00+09')`)
		checkJSON(t, f.get("/api/visitors/7d"), object{
			"generated_at": generatedAt, "range": "7d", "from_date": "2001-01-13", "to_date": "2001-01-19", "launch_date": nil,
			"days": weekDays("not_started", "not_started", "not_started", "not_started", "not_started", "not_started", "not_started"),
		})
	})
}

// weekDays は、2001-01-13 から 2001-01-19 までの、status だけの期待値を作る。
func weekDays(statuses ...string) []object {
	days := make([]object, len(statuses))
	for i, status := range statuses {
		date := time.Date(2001, 1, 13+i, 0, 0, 0, 0, time.UTC).Format(time.DateOnly)
		days[i] = object{"target_date": date, "status": status}
	}
	return days
}
