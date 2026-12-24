package api_test

import (
	"fmt"
	"testing"
	"time"
)

func (f *readFixture) addDeploy(i int, result string) object {
	f.Helper()
	start := time.Date(2001, 1, 19, 12, i, 0, 0, time.FixedZone("JST", 9*3600))
	var previous any
	if i > 0 {
		previous = fmt.Sprintf("%040x", i)
	}
	version := fmt.Sprintf("%040x", i+1)
	var id int64
	err := f.admin.QueryRow(`INSERT INTO deploys (event,occurred_at,previous_version,new_version)
		VALUES ('started',$1,$2,$3) RETURNING deploy_id`, start, previous, version).Scan(&id)
	if err != nil {
		f.Fatal(err)
	}
	want := object{"started_at": start.Format(time.RFC3339), "previous_version": previous, "new_version": version, "result": nil, "finished_at": nil}
	if result != "" {
		end := start.Add(12 * time.Second)
		f.exec(`INSERT INTO deploys (event,occurred_at,started_deploy_id) VALUES ($1,$2,$3)`, result, end, id)
		want["result"] = result
		want["finished_at"] = end.Format(time.RFC3339)
	}
	return want
}

func TestDeploys(t *testing.T) {
	t.Run("デプロイ履歴は、開始と終了を 1 件にまとめ、新しい順に 50 件まで返す", func(t *testing.T) {
		f := setupRead(t)
		first := f.addDeploy(0, "succeeded")
		checkJSON(t, f.get("/api/deploys"), object{"generated_at": generatedAt, "deploys": []object{first}})
		want := make([]object, 50)
		for i := 1; i <= 50; i++ {
			result := "succeeded"
			switch i {
			case 48:
				result = "failed"
			case 49:
				result = "rolled_back"
			case 50:
				result = ""
			}
			want[50-i] = f.addDeploy(i, result)
		}
		checkJSON(t, f.get("/api/deploys"), object{"generated_at": generatedAt, "deploys": want})
	})
	t.Run("デプロイ履歴がないときは、空の配列を返す", func(t *testing.T) {
		f := setupRead(t)
		checkJSON(t, f.get("/api/deploys"), object{"generated_at": generatedAt, "deploys": []object{}})
	})
}
