package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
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
	t.Run("復旧の行がないダウンがインシデントの一覧から消えたら、停止中とみなさずに失敗する", func(t *testing.T) {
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
	t.Run("停止している間の計測は、応答時間の平均、p95、件数に入れず、生データには残す。ダウンの 10 分前ちょうどの計測は入れず、復旧の時刻ちょうどの計測は入れる", func(t *testing.T) {
		f := setup(t)
		f.events(incidentJSON("a", "2001-01-19T14:00", "2001-01-19T14:30"))
		f.sample("2001-01-19T13:45:00", 200)
		f.sample("2001-01-19T13:50:00", 1)
		f.sample("2001-01-19T14:10:00", 1)
		f.sample("2001-01-19T14:25:00", 1)
		f.sample("2001-01-19T14:30:00", 600)
		f.run("auto", 0)
		f.check(`SELECT count(*)=1 FROM daily_availability WHERE target_date='2001-01-19' AND downtime_seconds=1800
 AND response_time_ms_avg=300 AND response_time_ms_p95=555 AND sample_count=4`)
		f.check("SELECT count(*)=7 FROM response_time_samples")
	})
	t.Run("翌日の 0:00 に始まったダウンでも、10 分前までの計測を外し、前日の停止秒数は変えない", func(t *testing.T) {
		f := setup(t)
		f.events(incidentJSON("a", "2001-01-20T00:00", "2001-01-20T00:03"), incidentJSON("b", "2001-01-20T00:05", ""))
		f.sample("2001-01-19T23:45:00", 500)
		f.sample("2001-01-19T23:50:00", 1)
		f.sample("2001-01-19T23:55:00", 1)
		f.run("auto", 0)
		f.check(`SELECT count(*)=1 FROM daily_availability WHERE target_date='2001-01-19' AND downtime_seconds=0
 AND response_time_ms_avg=300 AND response_time_ms_p95=480 AND sample_count=3`)
		f.check("SELECT count(*)=0 FROM outage_events")
	})
	t.Run("翌日の 0:05 に始まったダウンは前日の 23:55 の計測を外し、0:10 ちょうどなら外さない", func(t *testing.T) {
		for _, tc := range []struct {
			start string
			count int
			avg   int
		}{{"00:05", 3, 300}, {"00:10", 4, 400}} {
			t.Run(tc.start, func(t *testing.T) {
				f := setup(t)
				f.events(incidentJSON("a", "2001-01-20T"+tc.start, ""))
				f.sample("2001-01-19T23:50:00", 500)
				f.sample("2001-01-19T23:55:00", 700)
				f.run("auto", 0)
				f.check(`SELECT count(*)=1 FROM daily_availability WHERE target_date='2001-01-19' AND downtime_seconds=0
 AND sample_count=$1 AND response_time_ms_avg=$2`, tc.count, tc.avg)
				f.check("SELECT count(*)=0 FROM outage_events")
			})
		}
	})
	t.Run("後の日を先に取り込んだダウンが一覧から消えても、前日の計測はダウンの 10 分前から外す", func(t *testing.T) {
		f := setup(t)
		f.startDate = "2001-01-18"
		f.sample("2001-01-18T23:50:00", 500)
		f.sample("2001-01-18T23:55:00", 1)
		f.events(incidentJSON("a", "2001-01-19T00:05", ""))
		f.run("2001-01-19", 0)
		f.events()
		f.run("2001-01-18", 0)
		f.check(`SELECT count(*)=1 FROM daily_availability WHERE target_date='2001-01-18' AND downtime_seconds=0
 AND response_time_ms_avg=500 AND response_time_ms_p95=500 AND sample_count=1`)
	})
	t.Run("前日に始まったダウンが対象日の終わりまで復旧していない日は、平均と p95 を NULL、件数を 0 にして保存する", func(t *testing.T) {
		f := setup(t)
		f.events(incidentJSON("a", "2001-01-18T23:00", ""))
		f.run("auto", 0)
		f.check(`SELECT count(*)=1 FROM daily_availability WHERE target_date='2001-01-19' AND downtime_seconds=86400
 AND num_nulls(response_time_ms_avg,response_time_ms_p95)=2 AND sample_count=0`)
		f.check("SELECT count(*)=2 FROM response_time_samples")
	})
	t.Run("停止がない日は、応答時間が null の計測だけを飛ばし、残りの計測の平均、p95、件数を保存する", func(t *testing.T) {
		for _, count := range []int{2, 3} {
			t.Run(fmt.Sprintf("data_points=%d", count), func(t *testing.T) {
				f := setup(t)
				f.respond(statsPath, 200, fmt.Sprintf(`{"data_points":%d,"time_series":[
 {"timestamp":"2001-01-19T13:00:00+09:00","value":100},
 {"timestamp":"2001-01-19T14:00:00+09:00","value":null},
 {"timestamp":"2001-01-19T15:00:00+09:00","value":300}]}`, count))
				f.run("auto", 0)
				f.check(`SELECT count(*)=1 FROM daily_availability WHERE target_date='2001-01-19' AND downtime_seconds=0
 AND response_time_ms_avg=200 AND response_time_ms_p95=290 AND sample_count=2`)
				f.check("SELECT count(*)=2 FROM response_time_samples")
			})
		}
	})
	t.Run("分単位でも 5 分刻みでも同じ行になり、2 回取得しても行が増えない", func(t *testing.T) {
		for _, tc := range []struct {
			name   string
			bodies []string
		}{
			{"分単位", []string{minuteStats}},
			{"5 分刻み", []string{fiveMinuteStats}},
			{"分単位の後に 5 分刻み", []string{minuteStats, fiveMinuteStats}},
		} {
			t.Run(tc.name, func(t *testing.T) {
				f := setup(t)
				for _, body := range tc.bodies {
					f.at = jstTime("2001-01-20T00:47:00")
					if body == fiveMinuteStats {
						f.at = f.at.Add(12 * time.Hour)
					}
					f.respond(statsPath, 200, body)
					f.run("auto", 0)
				}
				f.check(`SELECT array_agg(sampled_at ORDER BY sampled_at)=ARRAY(
 SELECT generate_series('2001-01-19 23:55+09'::timestamptz,'2001-01-20 00:40+09','5 minutes'))
 AND array_agg(response_time_ms ORDER BY sampled_at)=ARRAY[295,332,252,246,246,80,41,114,333,153]
 FROM response_time_samples WHERE sampled_at < '2001-01-20 00:45+09'`)
			})
		}
	})
	t.Run("終わっていない 5 分の計測は次の回に保存し、ちょうど終わった 5 分は平均を四捨五入して保存する", func(t *testing.T) {
		f := setup(t)
		f.at = jstTime("2001-01-20T00:45:00")
		f.respond(statsPath, 200, `{"data_points":3,"time_series":[
 {"timestamp":"2001-01-20T00:41:00+09:00","value":152},
 {"timestamp":"2001-01-20T00:44:00+09:00","value":153},
 {"timestamp":"2001-01-20T00:45:00+09:00","value":205}]}`)
		f.run("auto", 0)
		f.check("SELECT count(*)=1 AND min(sampled_at)='2001-01-20 00:40+09' AND min(response_time_ms)=153 FROM response_time_samples")
		f.at = f.at.Add(5 * time.Minute)
		f.run("auto", 0)
		f.check(`SELECT count(*)=2 AND max(sampled_at)='2001-01-20 00:45+09'
 AND array_agg(response_time_ms ORDER BY sampled_at)=ARRAY[153,205] FROM response_time_samples`)
	})
	t.Run("実際の停止で、ダウンの 10 分前から復旧を含む 5 分までの計測をすべて外す", func(t *testing.T) {
		f := setup(t)
		f.at = jstTime("2001-01-20T00:50:00")
		f.respond(statsPath, 200, minuteStats)
		f.run("auto", 0)
		f.at = jstTime("2001-01-21T07:00:00")
		f.serve(func(w http.ResponseWriter, r *http.Request) bool {
			switch r.URL.Path {
			case statsPath:
				fmt.Fprint(w, emptyStats)
			case "/incidents":
				fmt.Fprint(w, `{"data":[{"id":"a","monitor":{"id":1},"startedAt":"2001-01-20T00:24:28+09:00","resolvedAt":"2001-01-20T00:39:44+09:00"}]}`)
			default:
				return false
			}
			return true
		})
		f.run("2001-01-20", 0)
		f.check(`SELECT count(*)=1 FROM daily_availability WHERE target_date='2001-01-20' AND downtime_seconds=916
 AND sample_count=5 AND response_time_ms_avg=237.60 AND response_time_ms_p95=316`)
	})
	t.Run("応答時間は、切り捨てた時刻が 23 時間 55 分前より新しい分だけを保存し、同じ時刻の行を増やさない", func(t *testing.T) {
		f := setup(t)
		f.respond(statsPath, 200, `{"data_points":4,"time_series":[
 {"timestamp":"2001-01-19T07:04:59+09:00","value":1},
 {"timestamp":"2001-01-19T07:05:00+09:00","value":2},
 {"timestamp":"2001-01-19T07:05:01+09:00","value":3},
 {"timestamp":"2001-01-19T07:10:00+09:00","value":4}]}`)
		f.run("auto", 0)
		f.run("auto", 0)
		f.check("SELECT count(*)=1 AND min(response_time_ms)=4 AND min(sampled_at)='2001-01-19 07:10+09' FROM response_time_samples")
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
			{"応答時間の欠落", statsPath, 200, `{"data_points":1,"time_series":[{"timestamp":"2001-01-19T00:00:00Z"}]}`, "invalid_response"},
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
 ('2000-12-20 23:55+09',1),('2000-12-21 23:55+09',2),('2000-12-22 00:00+09',3)`)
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

func TestDailyLogs(t *testing.T) {
	const old, noon = "2001-01-18T12:00:00", "2001-01-19T12:00:00"
	start := func(t *testing.T) *fixture {
		f := setup(t)
		f.monitorID = "none"
		return f
	}
	t.Run("使用率の 1 日分を集計し、平均、最大、p95、件数を保存する。前日の 23:59 と翌日の 0:00 の行は数えない", func(t *testing.T) {
		f := start(t)
		f.resourceUsageStart = "2001-01-19"
		f.usage("2001-01-18T23:59:00", 100, 100, 100, 100)
		f.usage("2001-01-19T00:00:00", 10, 20, 30, 1)
		f.usage("2001-01-19T23:59:00", 30, 60, 50, 3)
		f.usage("2001-01-20T00:00:00", 100, 100, 100, 100)
		f.run("auto", 0)
		f.check(`SELECT count(*)=1 FROM daily_resource_usage u JOIN daily_job_runs r USING(daily_job_run_id,target_date)
 WHERE r.task='resource_usage' AND r.event='started' AND u.target_date='2001-01-19'
 AND (cpu_percent_avg,cpu_percent_max,cpu_percent_p95)=(20,30,29)
 AND (memory_percent_avg,memory_percent_max,memory_percent_p95)=(40,60,58)
 AND (disk_percent_avg,disk_percent_max,disk_percent_p95)=(40,50,49)
 AND (load_average_avg,load_average_max,load_average_p95)=(2,3,2.9)
 AND sample_count=2 AND expected_sample_count=1440`)
		f.sent("ping")
	})
	t.Run("使用率の生データが 1 件もない日は、件数を 0、値を NULL にして保存する", func(t *testing.T) {
		f := start(t)
		f.resourceUsageStart = "2001-01-19"
		f.run("auto", 0)
		f.check(`SELECT count(*)=1 FROM daily_resource_usage WHERE target_date='2001-01-19' AND sample_count=0 AND expected_sample_count=1440
 AND num_nulls(cpu_percent_avg,cpu_percent_max,cpu_percent_p95,memory_percent_avg,memory_percent_max,memory_percent_p95,
 disk_percent_avg,disk_percent_max,disk_percent_p95,load_average_avg,load_average_max,load_average_p95)=12`)
	})
	t.Run("30 日を過ぎた使用率の生データは、確定値がある日の分だけを削除する", func(t *testing.T) {
		f := start(t)
		f.resourceUsageStart = "2000-12-19"
		f.run("2000-12-21", 0)
		f.at = f.at.Add(day)
		f.run("2000-12-22", 0)
		f.usage("2000-12-20T23:59:00", 1, 1, 1, 1)
		f.usage("2000-12-21T23:59:00", 2, 2, 2, 2)
		f.usage("2000-12-22T00:00:00", 3, 3, 3, 3)
		remaining := `SELECT array_agg(cpu_percent::int ORDER BY sampled_at)=$1::int[]
 FROM resource_usage_samples WHERE sampled_at<'2001-01-01 00:00+09'`
		f.resourceUsageStart = "none"
		f.run("auto", 0)
		f.check(remaining, []int32{1, 2, 3})
		f.resourceUsageStart = "2000-12-19"
		f.run("auto", 0)
		f.check(remaining, []int32{1, 3})
	})
	t.Run("Nginx のログは、2 つのファイルと圧縮したファイルにまたがる 1 日分を、JST の日付で数える", func(t *testing.T) {
		f := start(t)
		f.nginxLogStart = "2001-01-19"
		f.nginx("access.log", pageView("2001-01-19T23:59:59"), pageView("2001-01-20T00:00:00"))
		f.nginx("access.log.1", pageView("2001-01-19T09:00:00"), pageView(noon))
		f.nginx("access.log.2.gz", pageView("2001-01-18T23:59:59"), pageView("2001-01-19T00:00:00"))
		f.nginx("error.log", pageView(noon))
		f.run("auto", 0)
		f.check(`SELECT count(*)=1 FROM nginx_request_duration_counts c JOIN daily_job_runs r USING(daily_job_run_id,target_date)
 WHERE r.task='nginx_access_log' AND r.event='started' AND c.target_date='2001-01-19' AND duration_from_ms=0 AND request_count=4`)
		f.check("SELECT count(*)=1 FROM nginx_request_duration_counts")
	})
	t.Run("応答時間には、mTLS に成功した 2xx と 3xx だけを数え、監視と `/api/visit` を除く。区間の境目の値は、上の区間に入れる", func(t *testing.T) {
		f := start(t)
		f.nginxLogStart = "2001-01-19"
		lines := []string{pageView(old)}
		for _, seconds := range []string{"0.000", "0.004", "0.005", "0.999", "1.000", "9.999", "10.000", "123.456"} {
			lines = append(lines, nginxLine(noon, "GET /api/status?from=/api/visit HTTP/1.1", "200", "Mozilla/5.0", seconds, "SUCCESS"))
		}
		for _, status := range []string{"204", "304"} {
			lines = append(lines, nginxLine(noon, "GET /about/ HTTP/1.1", status, "-", "0.050", "SUCCESS"))
		}
		for _, status := range []string{"101", "404", "499", "502"} {
			lines = append(lines, nginxLine(noon, "GET / HTTP/1.1", status, "-", "0.100", "SUCCESS"))
		}
		lines = append(lines,
			nginxLine(noon, "GET / HTTP/1.1", "200", "-", "0.100", "NONE"),
			nginxLine(noon, "GET /api/health HTTP/1.1", "200", "-", "0.100", "SUCCESS"),
			nginxLine(noon, "GET /api/health?a=1 HTTP/1.1", "200", "-", "0.100", "SUCCESS"),
			nginxLine(noon, "POST /api/visit HTTP/1.1", "204", "-", "0.100", "SUCCESS"),
			nginxLine(noon, "GET / HTTP/1.1", "200", "Mozilla/5.0+(compatible; UptimeRobot/2.0)", "0.100", "SUCCESS"))
		f.nginx("access.log", lines...)
		f.run("auto", 0)
		f.check(`SELECT array_agg(duration_from_ms||':'||request_count ORDER BY duration_from_ms)=
 ARRAY['0:2','5:1','50:2','500:1','1000:1','5000:1','10000:2'] FROM nginx_request_duration_counts`)
		f.check("SELECT NOT EXISTS(SELECT FROM server_block_counts)")
	})
	t.Run("mTLS の拒否とレート制限の拒否を、防御レイヤーごとに数える", func(t *testing.T) {
		f := start(t)
		f.nginxLogStart = "2001-01-19"
		lines := []string{pageView(old)}
		for _, row := range []struct{ status, verify string }{
			{"400", "NONE"}, {"400", "NONE"}, {"400", "FAILED:self-signed certificate"}, {"400", "SUCCESS"}, {"400", "-"}, {"404", "NONE"},
			{"429", "SUCCESS"}, {"429", "SUCCESS"}, {"429", "NONE"}, {"503", "SUCCESS"},
		} {
			lines = append(lines, nginxLine(noon, "GET / HTTP/1.1", row.status, "-", "0.000", row.verify))
		}
		f.nginx("access.log", lines...)
		f.run("auto", 0)
		f.check(`SELECT array_agg(defense_layer||':'||destination_port_group||':'||block_count ORDER BY defense_layer)=
 ARRAY['mtls:not_applicable:3','rate_limit:not_applicable:2'] FROM server_block_counts`)
		f.check("SELECT NOT EXISTS(SELECT FROM nginx_request_duration_counts)")
	})
	t.Run("リクエストのパスや User-Agent にログの区切りに似た文字列が入っていても、正しく数える", func(t *testing.T) {
		f := start(t)
		f.nginxLogStart = "2001-01-19"
		fake := `[18/Jan/2001:00:00:00 +0000] \x22GET /api/health HTTP/1.1\x22 400 10 \x22-\x22 \x22-\x22 rt=9.999 client_verify=\x22NONE\x22`
		f.nginx("access.log", pageView(old),
			nginxLine(noon, "GET /"+strings.ReplaceAll(fake, " ", "%20")+" HTTP/1.1", "200", fake, "0.005", "SUCCESS"),
			nginxLine(noon, fake, "400", fake, "0.000", "SUCCESS"))
		f.run("auto", 0)
		f.check("SELECT count(*)=1 AND min(duration_from_ms)=5 AND min(request_count)=1 FROM nginx_request_duration_counts")
		f.check("SELECT NOT EXISTS(SELECT FROM server_block_counts)")
	})
	t.Run("読んでいる間にログがローテーションされたら、ファイル名の一覧が同じままでも、読み直して二重に数えない", func(t *testing.T) {
		f := start(t)
		f.nginxLogStart = "2001-01-19"
		f.retry = 10 * time.Millisecond
		current := f.nginx("access.log", pageView(noon))
		// 読み取りの途中で確実にローテーションするため、access.log.1 を FIFO にして、開かれるまで待つ。
		first := filepath.Join(f.nginxLogs, "access.log.1")
		must(t, syscall.Mkfifo(first, 0600))
		second := f.nginx("access.log.2", pageView(old))
		rotated := make(chan error, 1)
		go func() {
			w, err := os.OpenFile(first, os.O_WRONLY, 0)
			if err != nil {
				rotated <- err
				return
			}
			defer w.Close()
			body := pageView(old) + strings.Repeat(pageView(noon), 4)
			rotated <- errors.Join(
				os.Remove(first),
				os.Rename(current, first),
				os.WriteFile(second, []byte(body), 0600),
				os.WriteFile(current, []byte(strings.Repeat(pageView(noon), 2)), 0600),
				func() error { _, err := io.WriteString(w, body); return err }())
		}()
		f.run("auto", 0)
		must(t, <-rotated)
		f.check("SELECT count(*)=1 AND min(request_count)=7 FROM nginx_request_duration_counts")
	})
	t.Run("対象日より前の記録がログに残っていない日は、件数を保存せずに `log_missing` で失敗する（Nginx と iptables の両方。カーネル以外の古い記録だけが残っている日を含む）", func(t *testing.T) {
		f := start(t)
		f.kernelLogStart, f.nginxLogStart = "2001-01-19", "2001-01-19"
		f.nginx("access.log", pageView("2001-01-19T00:00:00"))
		empty := f.nginx("access.log.1")
		must(t, os.Chtimes(empty, jstTime(old), jstTime(old)))
		f.journal(old, "syslog", "session opened")
		f.journal("2001-01-19T00:00:00", "kernel", "portfolio-drop4 IN=ens4 OUT= PROTO=TCP SPT=1 DPT=22 SYN")
		f.run("auto", 0)
		f.check(`SELECT array_agg(task ORDER BY task)=ARRAY['kernel_log','nginx_access_log']
 FROM daily_job_runs WHERE failure_reason='log_missing' AND target_date='2001-01-19'`)
		f.check("SELECT NOT EXISTS(SELECT FROM server_block_counts) AND NOT EXISTS(SELECT FROM nginx_request_duration_counts)")
	})
	t.Run("形式に合わない行が 10 行までなら残りを数え、11 行あれば `invalid_log` で失敗する。どちらも行の内容をログに出さない。不正なリクエストの 400 の行と、`client_verify` が `-` の行は、何行あっても失敗にしない", func(t *testing.T) {
		valid := nginxLine(noon, "GET /secret-marker HTTP/1.1", "200", "-", "0.001", "SUCCESS")
		broken := []string{
			"secret-marker\n",
			strings.Replace(valid, `" 200`, " 200", 1),
			strings.Replace(valid, "/Jan/", "/secret-marker/", 1),
			strings.Replace(valid, " 200 ", " 20 ", 1),
			strings.Replace(valid, " 200 ", " 2x0 ", 1),
			strings.Replace(valid, "rt=0.001", "rt=-", 1),
			strings.Replace(valid, "rt=0.001 ", "", 1),
			strings.Replace(valid, "client_verify=", "secret-marker=", 1),
			strings.Repeat("secret-marker", maxLineBytes/10) + "\n",
			valid[:strings.Index(valid, " rt=")] + "\n",
			"\n",
		}
		for _, count := range []int{10, 11} {
			t.Run(fmt.Sprintf("%d行", count), func(t *testing.T) {
				f := start(t)
				f.kernelLogStart, f.nginxLogStart = "2001-01-19", "2001-01-19"
				lines := []string{pageView(old), valid}
				for range 20 {
					lines = append(lines,
						nginxLine(noon, "-", "400", "-", "0.000", "-"),
						nginxLine(noon, `\x16\x03\x01`, "400", "-", "0.000", ""),
						nginxLine(noon, "-", "000", "-", "0.000", "SUCCESS"),
						nginxLine(noon, "GET / HTTP/1.1", "200", "-", "0.000", "-"))
				}
				f.nginx("access.log", append(lines, broken[:count]...)...)
				f.journal(old, "kernel", "Linux version")
				f.journal(noon, "kernel", "portfolio-drop4 IN=ens4 PROTO=TCP DPT=22")
				f.journalRow(noon, "kernel", `{"MESSAGE":"secret-marker`)
				for range count - 1 {
					f.journalRow(noon, "kernel", `{"MESSAGE":"secret-marker`)
				}
				var output bytes.Buffer
				log.SetOutput(&output)
				defer log.SetOutput(os.Stderr)
				f.run("auto", 0)
				if strings.Contains(output.String(), "secret-marker") || !strings.Contains(output.String(), fmt.Sprintf("%d 行", count)) {
					t.Fatalf("ログの内容が不正です: %.1000s", output.String())
				}
				if count == 10 {
					f.check("SELECT count(*)=2 FROM daily_job_runs WHERE event='succeeded'")
					f.check("SELECT sum(request_count)=1 FROM nginx_request_duration_counts")
					f.check("SELECT count(*)=1 AND min(block_count)=1 AND min(destination_port_group)='22' FROM server_block_counts")
				} else {
					f.check("SELECT count(*)=2 FROM daily_job_runs WHERE failure_reason='invalid_log'")
					f.check("SELECT NOT EXISTS(SELECT FROM nginx_request_duration_counts) AND NOT EXISTS(SELECT FROM server_block_counts)")
				}
			})
		}
	})
	t.Run("iptables のログは、IPv4 と IPv6 を合わせて宛先ポート区分ごとに数え、ポートのないパケットと、ICMP のエラーの中のポートは `not_applicable` にする", func(t *testing.T) {
		f := start(t)
		f.kernelLogStart = "2001-01-19"
		drop4 := "portfolio-drop4 IN=ens4 OUT= SRC=- DST=- LEN=40 TTL=240 ID=1 "
		drop6 := "portfolio-drop6 IN=ens4 OUT= SRC=- DST=- LEN=60 HOPLIMIT=240 "
		f.journal("2001-01-18T23:59:59", "kernel", drop4+"PROTO=TCP SPT=1 DPT=22 SYN")
		f.journal("2001-01-19T00:00:00", "kernel", drop4+"PROTO=TCP SPT=1 DPT=22 SYN")
		for _, message := range []any{
			drop6 + "PROTO=TCP SPT=1 DPT=22 SYN",
			drop4 + "PROTO=TCP SPT=22 DPT=23 SYN",
			drop4 + "PROTO=TCP SPT=1 DPT=80 SYN",
			drop6 + "PROTO=TCP SPT=1 DPT=443 SYN",
			drop6 + "PROTO=UDP SPT=1 DPT=443 LEN=40",
			drop4 + "PROTO=TCP SPT=1 DPT=3389 SYN",
			drop4 + "PROTO=TCP SPT=1 DPT=2222 SYN",
			drop4 + "PROTO=UDP SPT=1 DPT=5060 LEN=40",
			drop4 + "PROTO=ICMP TYPE=8 CODE=0",
			drop4 + "FRAG:185 PROTO=UDP",
			drop6 + "FRAG:185 ID:1",
			drop4 + "PROTO=ICMP TYPE=5 CODE=1 [SRC=- DST=- PROTO=TCP SPT=1 DPT=22 ]",
			"usb 1-1: PROTO=TCP DPT=22",
			[]int{112, 111, 114, 116},
		} {
			f.journal(noon, "kernel", message)
		}
		f.journal(noon, "syslog", drop4+"PROTO=TCP SPT=1 DPT=22 SYN")
		f.journal("2001-01-20T00:00:00", "kernel", drop4+"PROTO=TCP SPT=1 DPT=22 SYN")
		f.run("auto", 0)
		f.check(`SELECT array_agg(destination_port_group||':'||block_count ORDER BY destination_port_group COLLATE "C")=
 ARRAY['22:2','23:1','3389:1','443:2','80:1','not_applicable:4','other:2']
 FROM server_block_counts JOIN daily_job_runs USING(daily_job_run_id,target_date)
 WHERE defense_layer='host_firewall' AND target_date='2001-01-19' AND task='kernel_log' AND event='started'`)
	})
	t.Run("ブロックが 1 件もない日は、件数の行を作らずに成功を記録する", func(t *testing.T) {
		f := start(t)
		f.kernelLogStart, f.nginxLogStart = "2001-01-19", "2001-01-19"
		f.nginx("access.log")
		rotated := f.nginx("access.log.1", pageView(old))
		must(t, os.Chtimes(rotated, jstTime(old), jstTime(old)))
		f.journal(old, "kernel", "Linux version")
		f.run("auto", 0)
		f.check("SELECT count(*)=2 FROM daily_job_runs WHERE event='succeeded' AND target_date='2001-01-19'")
		f.check("SELECT NOT EXISTS(SELECT FROM server_block_counts) AND NOT EXISTS(SELECT FROM nginx_request_duration_counts)")
	})
	t.Run("ログを開けないときと、`journalctl` が失敗したか警告を出したときは、`log_error` で失敗し、ほかの処理は続ける", func(t *testing.T) {
		for _, tc := range []struct {
			name, failed, succeeded string
			breakLog                func(*fixture)
		}{
			{"Nginx のログを開けない", "nginx_access_log", "kernel_log", func(f *fixture) {
				must(f.T, os.Chmod(filepath.Join(f.nginxLogs, "access.log"), 0))
			}},
			{"Nginx のログの圧縮が終わらない", "nginx_access_log", "kernel_log", func(f *fixture) {
				f.nginx("access.log.1", pageView(noon))
				f.nginx("access.log.1.gz", pageView(noon))
			}},
			{"journalctl が失敗した", "kernel_log", "nginx_access_log", func(f *fixture) { f.write("journal-fail", "") }},
			{"journalctl が警告を出した", "kernel_log", "nginx_access_log", func(f *fixture) {
				f.write("journal-warning", "Journal file is truncated, ignoring file.\n")
			}},
		} {
			t.Run(tc.name, func(t *testing.T) {
				f := start(t)
				f.kernelLogStart, f.nginxLogStart = "2001-01-19", "2001-01-19"
				f.nginx("access.log", pageView(old), pageView(noon))
				f.journal(old, "kernel", "Linux version")
				tc.breakLog(f)
				f.run("auto", 0)
				f.check("SELECT count(*)=1 FROM daily_job_runs WHERE task=$1 AND failure_reason='log_error'", tc.failed)
				f.check("SELECT count(*)=1 FROM daily_job_runs WHERE task=$1 AND event='succeeded'", tc.succeeded)
				f.sent("ping")
			})
		}
	})
	t.Run("開始日が `none` の処理は行わず、設定がないか形式が正しくなければ、何も実行せずに失敗で終わる", func(t *testing.T) {
		f := start(t)
		f.run("auto", 0)
		f.sent("ping")
		for _, setting := range []*string{&f.resourceUsageStart, &f.kernelLogStart, &f.nginxLogStart, &f.httpRequestsStart, &f.firewallEventsStart, &f.honeypotStart} {
			for _, value := range []string{"", "2001/01/19"} {
				*setting = value
				f.run("auto", 1)
			}
			*setting = "none"
		}
		f.check("SELECT NOT EXISTS(SELECT FROM daily_job_runs)")
		f.sent("ping")
	})
	t.Run("Nginx のログの読み取りが時間の上限を過ぎても、`timeout` を記録し、ほかの処理の結果を残して、Slack とハートビートを送る", func(t *testing.T) {
		f := setup(t)
		f.at = f.at.Add(3 * time.Hour)
		f.kernelLogStart, f.nginxLogStart = "2001-01-18", "2001-01-18"
		f.logTimeout = 2 * time.Second
		// 上限までに読み終わらない大きさのスパースファイルを置く。
		must(t, os.Truncate(f.nginx("access.log"), 1<<40))
		f.journal("2001-01-17T12:00:00", "kernel", "Linux version")
		f.journal(noon, "kernel", "portfolio-drop4 IN=ens4 PROTO=TCP DPT=22")
		f.run("auto", 0)
		f.check("SELECT count(*)=2 FROM daily_job_runs WHERE task='nginx_access_log' AND failure_reason='timeout'")
		f.check("SELECT count(*)=2 FROM daily_job_runs WHERE task='kernel_log' AND event='succeeded'")
		f.check("SELECT (SELECT count(*) FROM server_block_counts)=1 AND (SELECT count(*) FROM daily_availability)=1")
		f.sent("notify ping")
		if msg := f.read("message"); !strings.Contains(msg, "- Nginx のログ: 2001-01-18〜2001-01-19 / タイムアウト（timeout）\n") {
			t.Fatal(msg)
		}
	})
}
