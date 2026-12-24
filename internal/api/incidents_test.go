package api_test

import (
	"fmt"
	"testing"
	"time"
)

func (f *readFixture) addOutage(run int64, i int, down time.Time, recovered bool) object {
	f.Helper()
	var id int64
	err := f.admin.QueryRow(`INSERT INTO outage_events (event,occurred_at,incident_id,daily_job_run_id)
		VALUES ('down',$1,$2,$3) RETURNING outage_event_id`, down, fmt.Sprintf("test-%d", i), run).Scan(&id)
	if err != nil {
		f.Fatal(err)
	}
	want := object{"down_at": down.Format(time.RFC3339), "recovered_at": nil}
	if recovered {
		up := down.Add(30 * time.Second)
		f.exec(`INSERT INTO outage_events (event,occurred_at,down_event_id,daily_job_run_id)
			VALUES ('recovered',$1,$2,$3)`, up, id, run)
		want["recovered_at"] = up.Format(time.RFC3339)
	}
	return want
}

func TestIncidents(t *testing.T) {
	t.Run("ダウンと復旧を 1 件にまとめ、新しい順に 100 件まで返す", func(t *testing.T) {
		f := setupRead(t)
		run := f.runJob("uptimerobot", "2001-01-18", true)
		start := time.Date(2001, 1, 18, 9, 0, 0, 0, time.FixedZone("JST", 9*3600))
		// 101 件のうち最も古い 1 件は返らない。最後の 2 件は同じ時刻で、後から追加したほうが先になる。
		want := make([]object, 101)
		for i := range want {
			minutes := min(i, 99)
			want[100-i] = f.addOutage(run, i, start.Add(time.Duration(minutes)*time.Minute), i < 100)
		}
		// 応答全体を比べ、UptimeRobot のインシデントの ID などのほかの項目がないことも確かめる。
		checkJSON(t, f.get("/api/incidents"), object{
			"generated_at": generatedAt, "last_imported_date": "2001-01-18", "incidents": want[:100],
		})
	})
}
