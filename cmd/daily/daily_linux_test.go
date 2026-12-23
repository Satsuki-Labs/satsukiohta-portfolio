package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

func TestDaily(t *testing.T) {
	t.Run("前日の分を取り込み、ダウン、復旧、応答時間、停止秒数、平均、p95 を保存して、ハートビートを送る", func(t *testing.T) {
		f := setup(t)
		f.events(incidentJSON("a", "2001-01-19T20:00", "2001-01-19T20:03"))
		f.run("auto", 0)
		f.check(`SELECT count(*)=1 FROM daily_availability a
 JOIN daily_job_runs s USING(daily_job_run_id,target_date)
 JOIN daily_job_runs ok ON ok.started_run_id=s.daily_job_run_id
 JOIN outage_events d ON d.daily_job_run_id=s.daily_job_run_id
 JOIN outage_events r ON r.down_event_id=d.outage_event_id AND r.daily_job_run_id=s.daily_job_run_id
 WHERE s.task='uptimerobot' AND s.event='started' AND s.job_version=repeat('a',40) AND ok.event='succeeded'
 AND a.target_date='2001-01-19' AND a.downtime_seconds=180 AND a.sample_count=2 AND a.expected_sample_count=288
 AND a.response_time_ms_avg=200 AND a.response_time_ms_p95=290
 AND d.incident_id='a' AND d.event='down' AND d.occurred_at='2001-01-19 20:00+09'
 AND r.event='recovered' AND r.occurred_at='2001-01-19 20:03+09'`)
		f.check("SELECT count(*)=2 AND sum(response_time_ms)=400 FROM response_time_samples")
		f.sent("ping")
	})
	t.Run("成功した日は、2 回目の起動では取り込まない", func(t *testing.T) {
		f := setup(t)
		f.run("auto", 0)
		f.serve(func(w http.ResponseWriter, r *http.Request) bool {
			if r.URL.Path == "/incidents" {
				t.Error("成功済みの日にインシデントを再取得しました")
			}
			return false
		})
		f.run("auto", 0)
		f.check("SELECT count(*)=2 AND count(*) FILTER (WHERE event='succeeded')=1 FROM daily_job_runs")
		f.sent("ping ping")
	})
	t.Run("直近 7 日の取り込めていない日だけを古い順に取り込み、開始日より前と 8 日前より古い日は取り込まない", func(t *testing.T) {
		f := setup(t)
		f.startDate = "2001-01-18"
		f.run("auto", 0)
		f.check("SELECT count(*)=2 AND min(target_date)='2001-01-18' FROM daily_availability")
		f.startDate = "2001-01-01"
		f.run("auto", 0)
		f.check(`SELECT array_agg(target_date ORDER BY daily_job_run_id)=
 ARRAY['2001-01-18','2001-01-19','2001-01-13','2001-01-14','2001-01-15','2001-01-16','2001-01-17']::date[]
 FROM daily_job_runs WHERE event='started'`)
		f.check("SELECT count(*)=7 FROM daily_availability")
	})
	t.Run("1 つの処理や 1 つの日が失敗しても、ほかの処理とほかの日は取り込む（ほかの処理には、テスト用の関数を kernel_log の名前で登録する）", func(t *testing.T) {
		f := setup(t)
		f.startDate = "2001-01-18"
		f.serve(func(w http.ResponseWriter, r *http.Request) bool {
			if r.URL.Path == statsPath && r.URL.Query().Get("from") == "2001-01-17T15:00:00Z" {
				w.WriteHeader(500)
				return true
			}
			return false
		})
		first, _ := parseDate(f.startDate)
		f.run("auto", 0, task{"kernel_log", first, func(context.Context, pgx.Tx, int64, time.Time) error { return nil }})
		f.check("SELECT count(*)=2 FROM daily_job_runs WHERE task='kernel_log' AND event='succeeded'")
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE target_date='2001-01-18' AND failure_reason='http_error'")
		f.check("SELECT count(*)=1 AND min(target_date)='2001-01-19' FROM daily_availability")
	})
	t.Run("失敗した日は理由のコードを記録し、確定値と件数を残さず、次の起動で取り込める", func(t *testing.T) {
		f := setup(t)
		first, _ := parseDate(f.startDate)
		fail := true
		kernel := task{"kernel_log", first, func(ctx context.Context, tx pgx.Tx, id int64, date time.Time) error {
			_, err := tx.Exec(ctx, `INSERT INTO server_block_counts VALUES ($1,'host_firewall','22',1,$2)`, date, id)
			if err != nil {
				return dbError(err)
			}
			if fail {
				return errors.New("テスト用の集計失敗")
			}
			return nil
		}}
		f.respond("/incidents", 500, "")
		f.run("auto", 0, kernel)
		f.check(`SELECT count(*)=2 AND bool_and((task='kernel_log' AND failure_reason='internal_error') OR
 (task='uptimerobot' AND failure_reason='http_error')) FROM daily_job_runs WHERE event='failed'`)
		f.check("SELECT NOT EXISTS(SELECT FROM daily_availability) AND NOT EXISTS(SELECT FROM server_block_counts)")
		fail = false
		f.serve(nil)
		f.run("auto", 0, kernel)
		f.check("SELECT count(*)=2 FROM daily_job_runs WHERE event='succeeded'")
		f.check("SELECT (SELECT count(*) FROM daily_availability)=1 AND (SELECT count(*) FROM server_block_counts)=1")
	})
	t.Run("対象日の翌日の 7:00 より前に起動したときは、確定値を作らず、応答時間だけを保存する", func(t *testing.T) {
		f := setup(t)
		f.at = f.at.Add(-time.Second)
		f.run("auto", 0)
		f.check("SELECT NOT EXISTS(SELECT FROM daily_availability) AND NOT EXISTS(SELECT FROM daily_job_runs) AND (SELECT count(*) FROM response_time_samples)=2")
		f.run("2001-01-19", 1)
		f.sent("ping")
	})
	t.Run("10 時より前の失敗では Slack に送らず、ハートビートだけを送る。10 時以降の失敗では、Slack に送った後にハートビートを送る", func(t *testing.T) {
		f := setup(t)
		f.respond("/incidents", 429, "")
		for range 3 {
			f.run("auto", 0)
			f.at = f.at.Add(time.Hour)
		}
		f.sent("ping ping ping")
		f.respond("/incidents", 403, "")
		f.run("auto", 0)
		f.sent("ping ping ping notify ping")
		msg := f.read("message")
		if !strings.Contains(msg, "unauthorized") || strings.Contains(msg, "rate_limited") {
			t.Fatalf("最後の失敗理由と異なる通知: %s", msg)
		}
	})
	t.Run("7 日を過ぎても取り込めていない日は、1 回だけ Slack に送る。VM が何日も止まっていた後でも漏れず、連続する日付は期間にまとめる", func(t *testing.T) {
		f := setup(t)
		f.at = f.at.Add(3 * time.Hour)
		f.startDate = "2001-01-01"
		f.run("auto", 0)
		f.check("SELECT count(*)=12 AND min(target_date)='2001-01-01' AND max(target_date)='2001-01-12' FROM daily_job_runs WHERE failure_reason='expired'")
		if msg := f.read("message"); !strings.Contains(msg, "2001-01-01〜2001-01-12") || strings.Count(msg, "- UptimeRobot") != 1 {
			t.Fatal(msg)
		}
		f.run("auto", 0)
		f.sent("notify ping ping")
		f.check("SELECT count(*)=12 FROM daily_job_runs WHERE failure_reason='expired'")
	})
	t.Run("Slack に送れないときは、ハートビートを送らずに失敗で終わる", func(t *testing.T) {
		f := setup(t)
		f.at = f.at.Add(3 * time.Hour)
		f.startDate = "2001-01-12"
		f.write("fail", "")
		f.run("auto", 1)
		f.sent("notify")
		f.check("SELECT count(*)=0 FROM daily_job_runs WHERE failure_reason='expired'")
	})
	t.Run("日をまたぐダウンは、それぞれの日に重なる秒数だけを数える。復旧していないダウンは 24:00 まで数え、重なるダウンは 1 回だけ数える", func(t *testing.T) {
		f := setup(t)
		f.startDate = "2001-01-18"
		f.events(
			incidentJSON("old", "2001-01-16T23:00", "2001-01-17T03:00"),
			incidentJSON("a", "2001-01-18T23:30", "2001-01-19T00:30"),
			incidentJSON("b", "2001-01-19T00:10", "2001-01-19T01:00"),
			incidentJSON("zero", "2001-01-19T12:00", "2001-01-19T12:00"),
			incidentJSON("c", "2001-01-19T22:00", ""),
			incidentJSON("future", "2001-01-20T00:00", ""))
		f.run("auto", 0)
		f.check("SELECT array_agg(downtime_seconds ORDER BY target_date)=ARRAY[1800,10800] FROM daily_availability")
		f.check("SELECT count(*)=7 FROM outage_events")
	})
	t.Run("間の日の取り込みに失敗して、後の日を先に取り込んでも、それぞれの日の停止秒数は正しい", func(t *testing.T) {
		f := setup(t)
		f.startDate = "2001-01-17"
		events := []string{incidentJSON("a", "2001-01-17T23:00", "2001-01-18T01:00"),
			incidentJSON("b", "2001-01-18T23:30", "2001-01-19T02:00")}
		f.events(events...)
		f.run("2001-01-17", 0)
		f.respond("/incidents", 500, "")
		f.run("2001-01-18", 1)
		f.events(events...)
		f.run("2001-01-19", 0)
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE target_date='2001-01-18' AND failure_reason='http_error'")
		f.check("SELECT array_agg(downtime_seconds ORDER BY target_date)=ARRAY[3600,7200] FROM daily_availability")
		f.run("auto", 0)
		f.check("SELECT array_agg(downtime_seconds ORDER BY target_date)=ARRAY[3600,5400,7200] FROM daily_availability")
		f.check("SELECT count(*)=4 FROM outage_events")
	})
	t.Run("復旧を保存していないダウンがインシデントの一覧から消えたら、停止中とみなさずに失敗する", func(t *testing.T) {
		f := setup(t)
		f.events(incidentJSON("a", "2001-01-19T23:50", ""))
		f.run("auto", 0)
		f.at = f.at.Add(day)
		f.events()
		f.run("auto", 0)
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE target_date='2001-01-20' AND failure_reason='invalid_response'")
		f.events(incidentJSON("a", "2001-01-19T23:50", "2001-01-20T00:30"))
		f.run("auto", 0)
		f.check("SELECT array_agg(downtime_seconds ORDER BY target_date)=ARRAY[600,1800] FROM daily_availability")
	})
	t.Run("応答時間は、23 時間 55 分前より新しい分だけを保存し（ちょうど 23 時間 55 分前は保存しない）、同じ時刻の行を増やさない", func(t *testing.T) {
		f := setup(t)
		f.respond(statsPath, 200, `{"data_points":3,"time_series":[
 {"timestamp":"2001-01-19T07:04:59+09:00","value":1},
 {"timestamp":"2001-01-19T07:05:00+09:00","value":2},
 {"timestamp":"2001-01-19T07:05:01+09:00","value":3}]}`)
		f.run("auto", 0)
		f.run("auto", 0)
		f.check("SELECT count(*)=1 AND min(response_time_ms)=3 AND min(sampled_at)='2001-01-19 07:05:01+09' FROM response_time_samples")
	})
	t.Run("応答時間を取得できない回は、前日の確定値を作らない。対象日がない開始日の当日も、10 時以降に当日の値が 1 件もなければ Slack に送る", func(t *testing.T) {
		f := setup(t)
		f.respond(statsPath, 500, "")
		f.run("auto", 0)
		f.check("SELECT count(*)=0 FROM daily_availability")
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE failure_reason='http_error'")
		f.at = f.at.Add(3 * time.Hour)
		f.run("auto", 0)
		f.sent("ping notify ping")
		if msg := f.read("message"); !strings.Contains(msg, "- UptimeRobot: 2001-01-19 / ") || strings.Count(msg, "- UptimeRobot") != 1 {
			t.Fatalf("前日の失敗だけが通知されていません: %s", msg)
		}
		f.startDate = "2001-01-20"
		f.run("auto", 0)
		f.sent("ping notify ping notify ping")
		if !strings.Contains(f.read("message"), "- UptimeRobot: 2001-01-20 / HTTP エラー（http_error）\n") {
			t.Fatal("開始日当日の失敗が通知されていません")
		}
		_, err := f.admin.Exec(t.Context(), "INSERT INTO response_time_samples VALUES ('2001-01-20 08:00+09',1)")
		must(t, err)
		f.run("auto", 0)
		f.sent("ping notify ping notify ping ping")
	})
	t.Run("モニターの監視先の URL が違うときは、wrong_monitor の失敗の履歴だけを残し、応答時間、ダウン・復旧、確定値を保存しない", func(t *testing.T) {
		f := setup(t)
		f.respond(monitorPath, 200, `{"url":"https://other.invalid/"}`)
		f.run("auto", 0)
		f.check("SELECT count(*)=2 AND count(*) FILTER(WHERE failure_reason='wrong_monitor')=1 FROM daily_job_runs")
		f.check("SELECT NOT EXISTS(SELECT FROM daily_availability) AND NOT EXISTS(SELECT FROM response_time_samples) AND NOT EXISTS(SELECT FROM outage_events)")
	})
	t.Run("モニターが計測していない日は、確定値を作らずに not_measured で失敗する", func(t *testing.T) {
		f := setup(t)
		f.respond(statsPath, 200, emptyStats)
		f.run("auto", 0)
		f.check("SELECT count(*)=0 FROM daily_availability")
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE failure_reason='not_measured'")
	})
	t.Run("401、429、500、タイムアウト、JSON でない応答、時刻の形式の誤り、別のモニターのインシデントは、決めた理由のコードで失敗する", func(t *testing.T) {

		for _, tc := range []struct {
			name, path string
			status     int
			body, code string
		}{
			{"認証", monitorPath, 401, "", "unauthorized"},
			{"回数制限", statsPath, 429, "", "rate_limited"},
			{"サーバーエラー", "/incidents", 500, "", "http_error"},
			{"タイムアウト", monitorPath, 0, "", "timeout"},
			{"JSON以外", statsPath, 200, "<html>", "invalid_response"},
			{"時刻", statsPath, 200, `{"data_points":1,"time_series":[{"timestamp":"yesterday","value":1}]}`, "invalid_response"},
			{"別のモニター", "/incidents", 200, `{"data":[{"id":"a","monitor":{"id":2},"startedAt":"2001-01-19T01:00:00Z","resolvedAt":null}]}`, "invalid_response"},
			{"復旧時刻の欠落", "/incidents", 200, `{"data":[{"id":"a","monitor":{"id":1},"startedAt":"2001-01-19T01:00:00Z"}]}`, "invalid_response"},
			{"復旧が先", "/incidents", 200, `{"data":[` + incidentJSON("a", "2001-01-19T12:00", "2001-01-19T11:00") + `]}`, "invalid_response"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				f := setup(t)
				if tc.status == 0 {
					f.requestTimeout = 100 * time.Millisecond
					f.serve(func(w http.ResponseWriter, r *http.Request) bool { <-r.Context().Done(); return true })
				} else {
					f.respond(tc.path, tc.status, tc.body)
				}
				f.run("auto", 0)
				f.check("SELECT count(*)=1 FROM daily_job_runs WHERE failure_reason=$1", tc.code)
				f.check("SELECT count(*)=0 FROM daily_availability")
			})
		}
	})
	t.Run("インシデントの一覧が 3 ページまでに分かれていてもすべて取り込み、4 ページ目があれば失敗にし、応答に書かれた別のホストには接続しない", func(t *testing.T) {

		for _, pages := range []int{3, 4} {
			t.Run(fmt.Sprintf("%dページ", pages), func(t *testing.T) {
				f := setup(t)
				other := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { t.Error("別のホストに接続しました") }))
				defer other.Close()
				var requests atomic.Int32
				f.serve(func(w http.ResponseWriter, r *http.Request) bool {
					if r.URL.Path != "/incidents" {
						return false
					}
					n := int(requests.Add(1))
					if r.URL.Query().Get("cursor") != []string{"", "", "a+b", "b/c", "last"}[n] {
						t.Error("cursor が一致しません")
					}
					next := ""
					if n < pages {
						next = fmt.Sprintf(`,"nextLink":"%s/elsewhere?monitor_id=2&cursor=%s"`, other.URL, []string{"", "a%2Bb", "b%2Fc", "last"}[n])
					}
					fmt.Fprintf(w, `{"data":[%s]%s}`, incidentJSON(fmt.Sprint(n), "2001-01-19T11:00", "2001-01-19T12:00"), next)
					return true
				})
				f.run("auto", 0)
				if requests.Load() != 3 {
					t.Fatalf("取得ページ数 = %d", requests.Load())
				}
				if pages == 3 {
					f.check("SELECT count(*)=6 FROM outage_events")
					f.check("SELECT count(*)=1 FROM daily_availability WHERE downtime_seconds=3600")
				} else {
					f.check("SELECT count(*)=1 FROM daily_job_runs WHERE failure_reason='invalid_response'")
					f.check("SELECT count(*)=0 FROM outage_events")
				}
			})
		}
	})
	t.Run("日付を指定した実行は、その日だけを取り込み、成功済みならスキップする。当日、開始日より前、30 日より前は拒否する。失敗したら終了コードが 1 で、Slack とハートビートは送らない", func(t *testing.T) {
		f := setup(t)
		f.startDate = "2001-01-10"
		f.run("2001-01-16", 0)
		f.run("2001-01-16", 0)
		f.run("2001-01-20", 1)
		f.run("2001-01-09", 1)
		f.startDate = "2000-12-01"
		f.run("2000-12-20", 1)
		f.run("2001-02-30", 2)
		f.check("SELECT count(*)=2 AND min(target_date)='2001-01-16' FROM daily_job_runs")
		f.check("SELECT count(*)=1 AND min(target_date)='2001-01-16' FROM daily_availability")
		f.at = f.at.Add(3 * time.Hour)
		f.respond(statsPath, 500, "")
		f.run("2001-01-17", 1)
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE target_date='2001-01-17' AND failure_reason='http_error'")
		f.sent("")
	})
	t.Run("モニターの ID が none なら何も取り込まずにハートビートを送り、値がなければ失敗で終わる", func(t *testing.T) {
		f := setup(t)
		f.monitorID = "none"
		f.startDate = ""
		f.run("auto", 0)
		f.monitorID = ""
		f.run("auto", 1)
		f.monitorID = "1"
		f.run("auto", 1)
		f.check("SELECT NOT EXISTS(SELECT FROM daily_job_runs) AND NOT EXISTS(SELECT FROM response_time_samples)")
		f.sent("ping")
	})
	t.Run("30 日を過ぎた応答時間は、確定値がある日の分だけを削除する", func(t *testing.T) {
		f := setup(t)
		f.startDate = "2000-12-19"
		f.run("2000-12-21", 0)
		f.at = f.at.Add(day)
		f.run("2000-12-22", 0)
		_, err := f.admin.Exec(t.Context(), `INSERT INTO response_time_samples VALUES
 ('2000-12-20 23:59+09',1),('2000-12-21 23:59+09',2),('2000-12-22 00:00+09',3)`)
		must(t, err)
		f.run("auto", 0)
		f.check(`SELECT array_agg(response_time_ms ORDER BY sampled_at)=ARRAY[1,3]
 FROM response_time_samples WHERE sampled_at<'2001-01-01 00:00+09'`)
	})
	t.Run("ほかの日次ジョブが動いている間は、何もせずに失敗で終わる", func(t *testing.T) {
		f := setup(t)
		entered := make(chan struct{})
		release := make(chan struct{})
		var calls atomic.Int32
		f.serve(func(w http.ResponseWriter, r *http.Request) bool {
			if calls.Add(1) == 1 {
				close(entered)
				<-release
			}
			return false
		})
		done := make(chan int, 1)
		go func() { done <- execute(t.Context(), f.config, []string{"auto"}) }()
		select {
		case <-entered:
		case code := <-done:
			t.Fatalf("先のジョブが終了しました: %d", code)
		case <-time.After(15 * time.Second):
			close(release)
			t.Fatal("先のジョブが起動しません")
		}
		code := execute(t.Context(), f.config, []string{"auto"})
		before := calls.Load()
		close(release)
		if first := <-done; code != 1 || first != 0 || before != 1 {
			t.Fatalf("先の終了コード=%d 後の終了コード=%d リクエスト=%d", first, code, before)
		}
		f.check("SELECT count(*)=2 FROM daily_job_runs")
		f.sent("ping")
	})
}
