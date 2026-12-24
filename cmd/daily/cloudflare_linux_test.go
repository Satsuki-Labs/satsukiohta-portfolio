package main

import (
	"bytes"
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestDailyCloudflare(t *testing.T) {
	const from, to = "2001-01-18T15:00:00Z", "2001-01-19T15:00:00Z"
	const nextFrom, nextTo = "2001-01-19T16:00:00Z", "2001-01-20T15:00:00Z"
	start := func(t *testing.T) *fixture {
		f := setup(t)
		f.monitorID = "none"
		return f
	}
	t.Run("ステータスコード別の件数を保存する。クエリの期間は、JST の 1 日にする", func(t *testing.T) {
		f := start(t)
		f.httpRequestsStart = "2001-01-19"
		f.cloudflare(func(_ *http.Request, q cloudflareQuery) string {
			if q.zones() {
				return ""
			}
			if q.events() || q.Variables.A != from || q.Variables.B != to || q.Variables.C != nextFrom || q.Variables.D != nextTo {
				t.Errorf("クエリが不正です: %+v", q)
			}
			return statsJSON(141, statusJSON(200, 27), statusJSON(403, 32), statusJSON(522, 30))
		})
		f.run("auto", 0)
		f.check(`SELECT array_agg(status_code||':'||request_count ORDER BY status_code)=ARRAY['200:27','403:32','522:30']
 FROM cloudflare_status_counts JOIN daily_job_runs USING(daily_job_run_id,target_date)
 WHERE task='cloudflare_http_requests' AND event='started' AND target_date='2001-01-19'`)
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE event='succeeded'")
		f.sent("ping")
	})
	t.Run("ブロック数は、行の数ではなく sampleInterval の合計を、アクション・検知元・国ごとに保存する", func(t *testing.T) {
		f := start(t)
		f.firewallEventsStart = "2001-01-19"
		f.cloudflare(func(_ *http.Request, q cloudflareQuery) string {
			if q.zones() {
				return ""
			}
			if !q.events() || q.Variables.A != from || q.Variables.B != to || q.Variables.C != nextFrom || q.Variables.D != nextTo {
				t.Errorf("クエリが不正です: %+v", q)
			}
			return statsJSON(821,
				eventJSON("block", "firewallmanaged", "US", 1),
				eventJSON("block", "firewallmanaged", "US", 10),
				eventJSON("block", "firewallmanaged", "US", 1),
				eventJSON("block", "firewallmanaged", "JP", 1),
				eventJSON("block", "firewallcustom", "US", 1),
				eventJSON("log", "firewallmanaged", "US", 1))
		})
		f.run("auto", 0)
		f.check(`SELECT array_agg(concat_ws(':',cloudflare_action,cloudflare_source,country,event_count) ORDER BY cloudflare_action,cloudflare_source,country)=
 ARRAY['block:firewallcustom:US:1','block:firewallmanaged:JP:1','block:firewallmanaged:US:12','log:firewallmanaged:US:1']
 FROM cloudflare_block_counts JOIN daily_job_runs USING(daily_job_run_id,target_date)
 WHERE task='cloudflare_firewall_events' AND event='started' AND target_date='2001-01-19'`)
		f.sent("ping")
	})
	t.Run("アクションと検知元は、大文字と小文字、_ の違いをそろえて 1 つの行にまとめる", func(t *testing.T) {
		f := start(t)
		f.firewallEventsStart = "2001-01-19"
		f.cloudflare(func(_ *http.Request, q cloudflareQuery) string {
			if q.zones() {
				return ""
			}
			return statsJSON(1,
				eventJSON("connectionclose", "firewallcustom", "US", 1),
				eventJSON("connectionClose", "firewallCustom", "US", 1),
				eventJSON("CONNECTION_CLOSE", "firewall_custom", "US", 1))
		})
		f.run("auto", 0)
		f.check(`SELECT count(*)=1 AND min(cloudflare_action)='connectionclose' AND min(cloudflare_source)='firewallcustom'
 AND min(event_count)=3 FROM cloudflare_block_counts`)
	})
	t.Run("取得した行が上限に達したら、期間を分けて取り直し、二重に数えない", func(t *testing.T) {
		f := start(t)
		f.firewallEventsStart = "2001-01-19"
		first := jstTime("2001-01-19T00:00:00")
		f.cloudflare(func(_ *http.Request, q cloudflareQuery) string {
			if q.zones() {
				return ""
			}
			a, e1 := time.Parse(time.RFC3339, q.Variables.A)
			b, e2 := time.Parse(time.RFC3339, q.Variables.B)
			if e1 != nil || e2 != nil {
				t.Errorf("期間が不正です: %+v", q.Variables)
			}
			// 0:00 から 5 秒ごとに 15,000 件。期間を分ける 12:00 ちょうどにもある。
			var rows []string
			for i := 0; i < 15000 && len(rows) < 10000; i++ {
				if at := first.Add(time.Duration(i) * 5 * time.Second); !at.Before(a) && at.Before(b) {
					rows = append(rows, eventJSON("block", "firewallcustom", "US", 1))
				}
			}
			// 分けた期間の応答では、翌日の統計がなくても、not_measured にしない。
			nextDay := 0
			if b.Sub(a) == day {
				nextDay = 1
			}
			return statsJSON(nextDay, rows...)
		})
		f.run("auto", 0)
		f.check("SELECT count(*)=1 AND min(event_count)=15000 FROM cloudflare_block_counts")
	})
	t.Run("ブロックが 1 件もない日は、件数の行を作らずに成功を記録する", func(t *testing.T) {
		f := start(t)
		f.firewallEventsStart = "2001-01-19"
		f.cloudflare(func(*http.Request, cloudflareQuery) string { return "" })
		f.run("auto", 0)
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE event='succeeded' AND target_date='2001-01-19'")
		f.check("SELECT NOT EXISTS(SELECT FROM cloudflare_block_counts)")
	})
	t.Run("翌日の 1:00 以降の統計がなければ、対象日の統計があっても、何も保存せずに not_measured で失敗する", func(t *testing.T) {
		f := start(t)
		f.httpRequestsStart, f.firewallEventsStart = "2001-01-19", "2001-01-19"
		f.cloudflare(func(_ *http.Request, q cloudflareQuery) string {
			if q.zones() {
				return ""
			}
			if q.events() {
				return statsJSON(0, eventJSON("block", "firewallcustom", "US", 1))
			}
			return statsJSON(0, statusJSON(200, 1))
		})
		f.run("auto", 0)
		f.check(`SELECT array_agg(task ORDER BY task)=ARRAY['cloudflare_firewall_events','cloudflare_http_requests']
 FROM daily_job_runs WHERE failure_reason='not_measured' AND target_date='2001-01-19'`)
		f.check("SELECT NOT EXISTS(SELECT FROM daily_job_runs WHERE event='succeeded')")
		f.check("SELECT NOT EXISTS(SELECT FROM cloudflare_status_counts) AND NOT EXISTS(SELECT FROM cloudflare_block_counts)")
	})
	t.Run("参照テーブルにない値が来た日は、何も保存せずに unknown_value で失敗し、その値を journal に残す。ほかの日の取り込みは続ける", func(t *testing.T) {
		long := strings.Repeat("x", 65)
		for _, tc := range []struct{ name, event, logged, constraint string }{
			{"アクション", eventJSON("newAction", "firewallCustom", "US", 1), `action="newaction"`, "cloudflare_block_counts_cloudflare_action_fkey"},
			{"検知元", eventJSON("block", long, "US", 1), `source="` + long[:64] + `"`, "cloudflare_block_counts_cloudflare_source_fkey"},
			{"国", eventJSON("block", "firewallCustom", "?\n", 1), `country="?\n"`, "cloudflare_block_counts_country_fkey"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				f := start(t)
				f.firewallEventsStart = "2001-01-18"
				f.cloudflare(func(_ *http.Request, q cloudflareQuery) string {
					if q.zones() {
						return ""
					}
					known := eventJSON("block", "firewallcustom", "JP", 1)
					if q.Variables.A == from {
						return statsJSON(1, known)
					}
					return statsJSON(1, known, tc.event)
				})
				var output bytes.Buffer
				log.SetOutput(&output)
				defer log.SetOutput(os.Stderr)
				f.run("auto", 0)
				if !strings.Contains(output.String(), tc.logged) || !strings.Contains(output.String(), tc.constraint) {
					t.Fatalf("ログの内容が不正です: %s", output.String())
				}
				f.check("SELECT count(*)=1 AND min(target_date)='2001-01-18' FROM daily_job_runs WHERE failure_reason='unknown_value'")
				f.check("SELECT count(*)=1 AND min(target_date)='2001-01-19' FROM cloudflare_block_counts")
			})
		}
	})
	t.Run("errors がある応答は、extensions.code の有無にかかわらず、データが入っていても失敗にし、メッセージを journal に残さない", func(t *testing.T) {
		for _, tc := range []struct{ name, extensions, code string }{
			{"権限がない", `,"extensions":{"code":"authz"}`, "unauthorized"},
			{"ほかの code", `,"extensions":{"code":"budget"}`, "api_error"},
			{"code がない", "", "api_error"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				f := start(t)
				f.httpRequestsStart, f.firewallEventsStart = "2001-01-19", "2001-01-19"
				f.cloudflare(func(_ *http.Request, q cloudflareQuery) string {
					if q.zones() {
						return ""
					}
					data := statsJSON(1, statusJSON(200, 1))
					if q.events() {
						data = statsJSON(1, eventJSON("block", "firewallcustom", "US", 1))
					}
					return strings.Replace(data, `"errors":null`,
						fmt.Sprintf(`"errors":[{"message":"secret-marker","path":["viewer","zones","0"]%s}]`, tc.extensions), 1)
				})
				var output bytes.Buffer
				log.SetOutput(&output)
				defer log.SetOutput(os.Stderr)
				f.run("auto", 0)
				if strings.Contains(output.String(), "secret-marker") || !strings.Contains(output.String(), "viewer zones 0") {
					t.Fatalf("ログの内容が不正です: %s", output.String())
				}
				f.check("SELECT count(*)=2 FROM daily_job_runs WHERE failure_reason=$1", tc.code)
				f.check("SELECT NOT EXISTS(SELECT FROM cloudflare_status_counts) AND NOT EXISTS(SELECT FROM cloudflare_block_counts)")
			})
		}
	})
	t.Run("読めるゾーンが 1 つでなければ、wrong_zone で失敗する", func(t *testing.T) {
		for _, zones := range [][]string{{}, {oneZone, `{"zoneTag":"other"}`}} {
			t.Run(fmt.Sprintf("%d個", len(zones)), func(t *testing.T) {
				f := start(t)
				f.httpRequestsStart, f.firewallEventsStart = "2001-01-18", "2001-01-18"
				f.cloudflare(func(_ *http.Request, q cloudflareQuery) string {
					if !q.zones() {
						t.Error("統計を取得しました")
					}
					return zonesJSON(zones...)
				})
				f.run("auto", 0)
				f.check("SELECT count(*)=4 FROM daily_job_runs WHERE failure_reason='wrong_zone'")
				f.check("SELECT NOT EXISTS(SELECT FROM daily_job_runs WHERE event='succeeded')")
			})
		}
	})
	t.Run("Cloudflare の取得が時間の上限を過ぎても、timeout を記録し、ほかの処理の結果を残して、Slack とハートビートを送る", func(t *testing.T) {
		f := setup(t)
		f.at = f.at.Add(3 * time.Hour)
		f.httpRequestsStart, f.firewallEventsStart = "2001-01-18", "2001-01-18"
		f.cloudflareTimeout = 2 * time.Second
		f.cloudflare(func(r *http.Request, q cloudflareQuery) string {
			if q.zones() {
				return ""
			}
			if !q.events() {
				<-r.Context().Done()
				return ""
			}
			return statsJSON(1, eventJSON("block", "firewallcustom", "US", 1))
		})
		f.run("auto", 0)
		f.check("SELECT count(*)=2 FROM daily_job_runs WHERE task='cloudflare_http_requests' AND failure_reason='timeout'")
		f.check("SELECT count(*)=2 FROM daily_job_runs WHERE task='cloudflare_firewall_events' AND event='succeeded'")
		f.check("SELECT (SELECT count(*) FROM cloudflare_block_counts)=2 AND (SELECT count(*) FROM daily_availability)=1")
		f.sent("notify ping")
		if msg := f.read("message"); !strings.Contains(msg, "- Cloudflare のステータスコード別の件数: 2001-01-18〜2001-01-19 / タイムアウト（timeout）\n") {
			t.Fatal(msg)
		}
	})
	t.Run("開始日が none の処理は API に接続せず、トークンがなくても失敗しない", func(t *testing.T) {
		f := start(t)
		must(t, os.Remove(filepath.Join(f.dir, "cloudflare-api-token")))
		f.run("auto", 0)
		f.check("SELECT NOT EXISTS(SELECT FROM daily_job_runs)")
		f.sent("ping")
	})
}
