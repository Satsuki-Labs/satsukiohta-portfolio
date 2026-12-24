package main

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const hpRow = `{"number":1,"started_hour":3,"country":"JP","network_type":"unknown","bot_family":"unknown","ssh_client":"other","ruleset_version":999999,"login_failure_count":2,"login_succeeded":true,"attack_types":["test_a","test_b","test_c"],"commands":[{"name":"other","count":3}]}`
const hpSource = `{"days_seen_range":"test_days","session_count_range":"test_sessions","source_count":1}`

func hpFile(date string, rows, sources string, commands int) string {
	sizes := "[]"
	if commands > 0 {
		sizes = fmt.Sprintf("[%d]", commands)
	}
	return fmt.Sprintf(`{"format_version":1,"target_date":%q,"ruleset_version":999999,
"status":{"generated_at":"%sT16:00:00Z","accepting_seconds":86400,"packages_updated_on":%q,"reboot_required_since":null,"sessions_with_commands":%d,"unknown_bot_family_sessions":%d,"unmatched_attack_type_sessions":0,"largest_unnamed_cluster_sizes":%s},
"sessions":[%s],"source_counts":[%s]}`, date, date, date, commands, commands, sizes, rows, sources)
}

type hpTestTransport struct{ dest *url.URL }

func (h hpTestTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	req := r.Clone(r.Context())
	req.URL.Scheme, req.URL.Host = h.dest.Scheme, h.dest.Host
	return (&http.Transport{DisableCompression: true, DisableKeepAlives: true}).RoundTrip(req)
}

type roundTrip func(*http.Request) (*http.Response, error)

func (f roundTrip) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

const testHost = "test-only.oci.customer-oci.com"
const testPath = "/p/test-secret/n/test-only/b/portfolio-honeypot-transfer/o/"

func hpSetup(t *testing.T, handler func(http.ResponseWriter, string)) *fixture {
	t.Helper()
	f := setup(t)
	f.monitorID = "none"
	f.honeypotStart = "2001-01-19"
	f.write("honeypot-read-url", "https://"+testHost+testPath)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || !strings.HasPrefix(r.URL.Path, testPath) || !strings.HasSuffix(r.URL.Path, ".json") {
			t.Error("読み取りリクエストが不正です")
			w.WriteHeader(400)
			return
		}
		handler(w, strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, testPath), ".json"))
	}))
	t.Cleanup(server.Close)
	dest, err := url.Parse(server.URL)
	must(t, err)
	f.honeypotTransport = hpTestTransport{dest}
	_, err = f.admin.Exec(t.Context(), `INSERT INTO honeypot_ruleset_versions VALUES (999999,'2001-01-01','{attack_types}','テスト');
INSERT INTO honeypot_attack_types VALUES ('test_a','A'),('test_b','B'),('test_c','C');
INSERT INTO honeypot_days_seen_ranges VALUES ('test_days','テスト');
INSERT INTO honeypot_session_count_ranges VALUES ('test_sessions','テスト');`)
	must(t, err)
	t.Cleanup(func() {
		_, err := f.admin.Exec(context.Background(), `DELETE FROM honeypot_session_counts WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
DELETE FROM honeypot_hourly_session_counts WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
DELETE FROM honeypot_attack_type_counts WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
DELETE FROM honeypot_attack_type_pair_counts WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
DELETE FROM honeypot_command_counts WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
DELETE FROM honeypot_source_counts WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
DELETE FROM honeypot_daily_summaries WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
DELETE FROM honeypot_ruleset_versions WHERE ruleset_version=999999;
DELETE FROM honeypot_attack_types WHERE attack_type IN ('test_a','test_b','test_c');
DELETE FROM honeypot_command_names WHERE command_name='test_new';
DELETE FROM honeypot_days_seen_ranges WHERE days_seen_range='test_days';
DELETE FROM honeypot_session_count_ranges WHERE session_count_range='test_sessions';`)
		if err != nil {
			t.Error(err)
		}
	})
	return f
}

func TestHoneypotImport(t *testing.T) {
	t.Run("同じ分類のセッションをまとめ、時間帯と全組み合わせとコマンドの合計を保存する", func(t *testing.T) {
		second := strings.NewReplacer(`"number":1`, `"number":2`, `"started_hour":3`, `"started_hour":5`).Replace(hpRow)
		third := strings.NewReplacer(`"number":1`, `"number":3`, `"test_a","test_b","test_c"`, `"login_only"`, `"login_succeeded":true`, `"login_succeeded":false`, `{"name":"other","count":3}`, "").Replace(hpRow)
		f := hpSetup(t, func(w http.ResponseWriter, date string) {
			fmt.Fprint(w, hpFile(date, hpRow+","+second+","+third, hpSource, 2))
		})
		f.run("auto", 0)
		f.check("SELECT count(*)=2 AND bool_and(country='JP' AND network_type='unknown' AND bot_family='unknown' AND ssh_client='other' AND ((login_succeeded AND attack_type_count=3 AND session_count=2) OR (NOT login_succeeded AND attack_type_count=1 AND session_count=1))) FROM honeypot_session_counts")
		f.check("SELECT count(*)=2 AND bool_and((hour=3 AND session_count=2) OR (hour=5 AND session_count=1)) FROM honeypot_hourly_session_counts")
		f.check("SELECT count(*)=4 AND bool_and(session_count=CASE WHEN attack_type='login_only' THEN 1 ELSE 2 END) FROM honeypot_attack_type_counts")
		f.check("SELECT count(*)=3 AND bool_and(session_count=2 AND attack_type_a IN ('test_a','test_b') AND attack_type_b IN ('test_b','test_c')) FROM honeypot_attack_type_pair_counts")
		f.check("SELECT count(*)=1 AND bool_and(command_name='other' AND command_count=6) FROM honeypot_command_counts")
		f.check("SELECT count(*)=1 AND bool_and(days_seen_range='test_days' AND session_count_range='test_sessions' AND source_count=1) FROM honeypot_source_counts")
		f.check("SELECT count(*)=1 AND bool_and(accepting_seconds=86400 AND login_failure_count=6 AND ruleset_version=999999) FROM honeypot_daily_summaries")
		f.sent("ping")
	})
	t.Run("参照値を追加した後は同じ日のファイルを取り込める", func(t *testing.T) {
		f := hpSetup(t, func(w http.ResponseWriter, date string) {
			fmt.Fprint(w, hpFile(date, strings.Replace(hpRow, "other\",\"count", "test_new\",\"count", 1), hpSource, 1))
		})
		f.run("auto", 0)
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE failure_reason='unknown_value'")
		f.check("SELECT NOT EXISTS(SELECT FROM honeypot_daily_summaries) AND NOT EXISTS(SELECT FROM honeypot_session_counts)")
		_, err := f.admin.Exec(t.Context(), "INSERT INTO honeypot_command_names VALUES ('test_new','テスト')")
		must(t, err)
		f.run("auto", 0)
		f.check("SELECT command_count=3 FROM honeypot_command_counts WHERE command_name='test_new'")
	})
}

func TestHoneypotFailure(t *testing.T) {
	for _, tc := range []struct {
		code   string
		status int
		body   string
	}{
		{"file_missing", 404, `{"code":"ObjectNotFound"}`}, {"url_unusable", 404, `{"code":"BucketNotFound"}`},
		{"url_unusable", 401, ""}, {"url_unusable", 403, ""}, {"http_error", 302, ""}, {"http_error", 500, `{"code":"` + testHost + `"}`},
		{"file_too_large", 200, strings.Repeat(" ", maxDayBytes+1)}, {"network_error", 200, "short"},
		{"invalid_file", 200, `{"private_field":"private_value"}`}, {"unknown_value", 200, strings.Replace(hpFile("2001-01-18", "", "", 0), "999999", "999998", 1)},
	} {
		t.Run(fmt.Sprintf("%s_%d", tc.code, tc.status), func(t *testing.T) {
			var journal bytes.Buffer
			old := log.Writer()
			log.SetOutput(&journal)
			defer log.SetOutput(old)
			f := hpSetup(t, func(w http.ResponseWriter, date string) {
				if date == "2001-01-19" {
					fmt.Fprint(w, hpFile(date, hpRow, hpSource, 1))
					return
				}
				if tc.code == "network_error" {
					w.Header().Set("Content-Length", "100")
				}
				if tc.status == 302 {
					w.Header().Set("Location", testPath+"2001-01-19.json")
				}
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.body)
			})
			f.honeypotStart = "2001-01-18"
			f.at = f.at.Add(3 * time.Hour)
			f.run("auto", 0)
			f.check("SELECT count(*)=1 FROM daily_job_runs WHERE target_date='2001-01-18' AND failure_reason=$1", tc.code)
			f.check("SELECT count(*)=1 FROM daily_job_runs WHERE target_date='2001-01-19' AND event='succeeded'")
			for _, table := range []string{"honeypot_session_counts", "honeypot_hourly_session_counts", "honeypot_attack_type_counts", "honeypot_attack_type_pair_counts", "honeypot_command_counts", "honeypot_source_counts", "honeypot_daily_summaries"} {
				f.check("SELECT count(*)>0 AND bool_and(target_date='2001-01-19') FROM " + table)
			}
			f.sent("notify ping")
			out := journal.String() + f.read("message")
			for _, secret := range []string{testHost, testPath, "test-secret", "private_field", "private_value", f.honeypotTransport.(hpTestTransport).dest.Host} {
				if strings.Contains(out, secret) {
					t.Fatal("ログか通知に非公開の情報が含まれています")
				}
			}
			if tc.code == "invalid_file" && !strings.Contains(journal.String(), "unknown_field") {
				t.Fatal("未知の項目が記録されていません")
			}
		})
	}
}

func TestHoneypotNotification(t *testing.T) {
	t.Run("前日だけ更新と再起動を通知し、空の日の確定値も保存して再通知しない", func(t *testing.T) {
		f := hpSetup(t, func(w http.ResponseWriter, date string) {
			body := hpFile(date, "", "", 0)
			if date == "2001-01-17" {
				body = hpFile(date, hpRow, hpSource, 1)
			}
			fmt.Fprint(w, strings.NewReplacer(`"packages_updated_on":"`+date+`"`, `"packages_updated_on":null`, `"reboot_required_since":null`, `"reboot_required_since":"2001-01-15T16:00:00Z"`).Replace(body))
		})
		f.honeypotStart = "2001-01-17"
		f.run("auto", 0)
		f.run("auto", 0)
		f.sent("notify ping ping")
		f.check("SELECT count(*)=3 FROM daily_job_runs WHERE event='succeeded'")
		f.check("SELECT count(*)=2 FROM honeypot_daily_summaries WHERE login_failure_count=0")
		msg := f.read("message")
		if strings.Contains(msg, "2001-01-17") || strings.Count(msg, "攻撃の記録:") != 2 || strings.Count(msg, "パッケージの更新:") != 1 || strings.Count(msg, "再起動待ち:") != 1 || !strings.Contains(msg, "4 件あります") {
			t.Fatal(msg)
		}
	})
	for _, fail := range []string{"1", "2"} {
		t.Run(fail+"通目が失敗しても両方送信しハートビートを止める", func(t *testing.T) {
			f := hpSetup(t, func(w http.ResponseWriter, date string) {
				if date == "2001-01-19" {
					fmt.Fprint(w, hpFile(date, "", "", 0))
					return
				}
				w.WriteHeader(404)
				fmt.Fprint(w, `{"code":"ObjectNotFound"}`)
			})
			f.at = f.at.Add(3 * time.Hour)
			f.honeypotStart = "2001-01-12"
			f.notify = f.write("notify", `#!/bin/sh
set -eu
cd "$(dirname "$0")"
echo notify >> sent
cat >> message
test "$(wc -l < sent)" -ne `+fail+"\n")
			f.run("auto", 1)
			f.sent("notify notify")
			f.check("SELECT count(*)=1 FROM honeypot_daily_summaries")
			f.check("SELECT (count(*)=1)=$1 FROM daily_job_runs WHERE failure_reason='expired'", fail == "2")
			msg := f.read("message")
			a, b := strings.Index(msg, "file_missing"), strings.Index(msg, "ハニーポットの状態を確認してください")
			if a < 0 || b < a {
				t.Fatal(msg)
			}
		})
	}
	t.Run("取得期限を過ぎても失敗履歴と通知とハートビートを残す", func(t *testing.T) {
		f := hpSetup(t, func(w http.ResponseWriter, date string) { time.Sleep(100 * time.Millisecond) })
		f.at = f.at.Add(3 * time.Hour)
		f.honeypotTimeout = 10 * time.Millisecond
		f.run("auto", 0)
		f.sent("notify ping")
		f.check("SELECT count(*)=1 FROM daily_job_runs WHERE failure_reason='timeout'")
	})
}

func TestHoneypotManual(t *testing.T) {
	f := hpSetup(t, func(w http.ResponseWriter, date string) { fmt.Fprint(w, hpFile(date, "", "", 0)) })
	f.at = jstTime("2027-02-20T10:00:00")
	f.monitorID = "1"
	f.serve(func(http.ResponseWriter, *http.Request) bool {
		t.Error("UptimeRobot に接続しました")
		return true
	})
	f.honeypotStart = "2027-02-20"
	f.run("2026-12-22", 0)
	f.at = jstTime("2027-01-23T10:00:00")
	f.run("2026-12-23", 0)
	f.at = jstTime("2027-02-20T10:00:00")
	f.check("SELECT count(*)=2 AND bool_and(task='honeypot') FROM daily_job_runs WHERE event='succeeded'")
	f.run("2026-12-21", 1)
	f.at = f.at.Add(-day)
	f.run("2026-12-21", 1)
	f.at = f.at.Add(2 * day)
	f.run("2026-12-22", 1)
	f.honeypotStart = "none"
	f.run("2026-12-23", 1)
	f.sent("")
}

func TestHoneypotDisabled(t *testing.T) {
	f := hpSetup(t, func(http.ResponseWriter, string) { t.Error("無効な処理が接続しました") })
	f.honeypotStart = "none"
	f.run("auto", 0)
	f.sent("ping")
	f.check("SELECT NOT EXISTS(SELECT FROM daily_job_runs)")
}

func TestHoneypotMessage(t *testing.T) {
	date := jstTime("2001-01-19T00:00:00")
	for _, expired := range [][]targetDay{nil, {{honeypotTask, date.Add(-day)}}} {
		for _, code := range []string{"file_missing", "url_unusable"} {
			body := message(date, []failure{{targetDay{honeypotTask, date}, code}}, expired)
			if strings.Contains(body, "Oracle による回収") != (code == "file_missing") {
				t.Fatal(body)
			}
			if strings.Contains(body, "対象日の 60 日後まで。ただし、ファイルは書き込みから 30 日で削除される") != (len(expired) > 0) {
				t.Fatal(body)
			}
		}
	}
	if body := message(date, nil, []targetDay{{honeypotTask, date}}); !strings.Contains(body, "対象日の 60 日後まで。ただし、ファイルは書き込みから 30 日で削除される") {
		t.Fatal(body)
	}
	for _, tc := range []struct {
		seconds         int
		updated, reboot string
		want            int
	}{
		{82801, "2001-01-18", "2001-01-18T16:00:00Z", 0},
		{82800, "2001-01-17", "2001-01-18T15:59:59Z", 3},
	} {
		n := hpCounts{total: 1, status: hpStatus{seconds: tc.seconds, generated: "2001-01-19T16:00:00Z", updated: &tc.updated, reboot: &tc.reboot}}
		if got := n.alerts(date, date.Add(day)); len(got) != tc.want {
			t.Fatal(got)
		}
	}
}

func TestHoneypotValidation(t *testing.T) {
	date := jstTime("2001-01-19T00:00:00")
	decode := func(body string) error {
		_, err := decodeHoneypot(bytes.NewBufferString(body), date, date.Add(day+7*time.Hour))
		return err
	}
	base := hpFile("2001-01-19", hpRow, hpSource, 1)
	must(t, decode(base))
	must(t, decode(base+strings.Repeat(" ", maxDayBytes-len(base))))
	large := strings.Repeat(" ", 64<<10)
	for _, tc := range []struct{ before, after string }{
		{`"format_version":1`, `"format_version":2`},
		{`"target_date":"2001-01-19"`, `"target_date":"2001-01-18"`},
		{`"ruleset_version":999999`, `"ruleset_version":0`},
		{`"ruleset_version":999999`, `"ruleset_version":1`},
		{`"status":{`, `"status":{` + large},
		{`"number":1`, large + `"number":1`},
		{`"source_count":1`, large + `"source_count":1`},
		{`"number":1`, `"number":2`},
		{`"number":1,`, ""},
		{`"number":1`, `"number":1,"number":1`},
		{`"started_hour":3`, `"started_hour":24`},
		{`"started_hour":3`, `"started_hour":null`},
		{`"country":"JP"`, `"country":"Jp"`},
		{`"network_type":"unknown"`, `"network_type":"A"`},
		{`"bot_family":"unknown"`, `"bot_family":""`},
		{`"ssh_client":"other"`, `"ssh_client":"` + strings.Repeat("a", 41) + `"`},
		{`"login_succeeded":true`, `"login_succeeded":1`},
		{`"login_failure_count":2`, `"login_failure_count":-1`},
		{`"login_failure_count":2`, `"login_failure_count":2147483648`},
		{`"test_a","test_b","test_c"`, ""},
		{`"test_a","test_b"`, `"test_b","test_a"`},
		{`"test_a"`, `"test_b"`},
		{`"test_a"`, `"other"`},
		{`"test_a"`, `"bad name"`},
		{`"test_a","test_b","test_c"`, `"a","b","c","d","e","f","g","h","i","j","k","l","m","n","o","p","q","r","s","t","u"`},
		{`"commands":[`, `"commands":[{"name":"z","count":1},`},
		{`"commands":[`, `"commands":[{"name":"other","count":1},`},
		{`"commands":[`, `"commands":[{"name":"a","count":2147483647},`},
		{`"count":3`, `"count":0`},
		{`"name":"other"`, `"name":"@"`},
		{`"count":3`, `"count":3,"private":1`},
		{"2001-01-19T16:00:00Z", "2001-01-19T15:59:59Z"},
		{"2001-01-19T16:00:00Z", "2001-01-19T22:05:00Z"},
		{"2001-01-19T16:00:00Z", "2001-01-19T16:00:00.0Z"},
		{"86400", "86401"}, {"86400", "0"},
		{`"packages_updated_on":"2001-01-19"`, `"packages_updated_on":"2001-02-30"`},
		{`"reboot_required_since":null`, `"reboot_required_since":"2001-01-19T16:00:01Z"`},
		{`"reboot_required_since":null,`, ""},
		{`"sessions_with_commands":1`, `"sessions_with_commands":2`},
		{`"unknown_bot_family_sessions":1`, `"unknown_bot_family_sessions":0`},
		{`"unmatched_attack_type_sessions":0`, `"unmatched_attack_type_sessions":1`},
		{"[1]", "[]"}, {"[1]", "[0,1]"}, {"[1]", "[2]"},
		{hpSource, ""}, {hpSource, hpSource + "," + hpSource},
		{`"source_count":1`, `"source_count":0`},
		{`"source_count":1`, `"source_count":2`},
		{`"test_days"`, `"D"`}, {`"test_sessions"`, `"S"`},
		{`"sessions":[`, `"sessions":[[],`},
		{`"source_counts":[`, `"source_counts":[null,`},
		{`"format_version":1,`, ""}, {`"format_version":1`, `"extra":true,"format_version":1`},
		{base, base + "{}"}, {base, base[:len(base)-1]},
	} {
		body := strings.Replace(base, tc.before, tc.after, 1)
		if body == base || reason(decode(body)) != "invalid_file" {
			t.Errorf("%s の検証に失敗しました", tc.before)
		}
	}
}

func TestHoneypotLimits(t *testing.T) {
	date := jstTime("2001-01-19T00:00:00")
	for field, limit := range map[string]int{"country": 500, "network_type": 500, "bot_family": 500, "ssh_client": 500, "attack_types": 50, "commands": 500, "days_seen_range": 50, "session_count_range": 50, "sessions": 10000} {
		t.Run(field, func(t *testing.T) {
			var rows, sources []string
			unknown := 0
			for i := 0; i <= limit; i++ {
				row := strings.Replace(hpRow, `"number":1`, fmt.Sprintf(`"number":%d`, i+1), 1)
				name := fmt.Sprintf("v%d", i)
				switch field {
				case "country":
					row = strings.Replace(row, "JP", string([]byte{byte('A' + i/26), byte('A' + i%26)}), 1)
				case "attack_types":
					row = strings.Replace(row, `"test_a","test_b","test_c"`, `"`+name+`"`, 1)
				case "commands":
					row = strings.Replace(row, `"name":"other"`, `"name":"`+name+`"`, 1)
				case "sessions":
					row = strings.NewReplacer(`"network_type":"unknown"`, fmt.Sprintf(`"network_type":"n%d"`, i/100), `"ssh_client":"other"`, fmt.Sprintf(`"ssh_client":"s%d"`, i%100)).Replace(row)
				case "days_seen_range":
					sources = append(sources, strings.Replace(hpSource, "test_days", name, 1))
				case "session_count_range":
					sources = append(sources, strings.Replace(hpSource, "test_sessions", name, 1))
				default:
					old := "unknown"
					if field == "ssh_client" {
						old = "other"
					}
					row = strings.Replace(row, fmt.Sprintf("%q:%q", field, old), fmt.Sprintf("%q:%q", field, name), 1)
				}
				rows = append(rows, row)
				if field != "bot_family" {
					unknown++
				}
				if i+1 < limit {
					continue
				}
				src := hpSource
				if len(sources) > 0 {
					src = strings.Join(sources, ",")
				}
				body := hpFile("2001-01-19", strings.Join(rows, ","), src, len(rows))
				if unknown == 0 {
					body = strings.NewReplacer(fmt.Sprintf(`"unknown_bot_family_sessions":%d`, len(rows)), `"unknown_bot_family_sessions":0`, fmt.Sprintf("[%d]", len(rows)), "[]").Replace(body)
				}
				_, err := decodeHoneypot(bytes.NewBufferString(body), date, date.Add(2*day))
				if i+1 == limit {
					must(t, err)
				} else if reason(err) != "invalid_file" {
					t.Fatal(err)
				}
			}
		})
	}
}

func TestHoneypotRead(t *testing.T) {
	date := jstTime("2001-01-19T00:00:00")
	dir := t.TempDir()
	credential := filepath.Join(dir, "honeypot-read-url")
	base := "https://" + testHost + testPath
	must(t, os.WriteFile(credential, []byte(base), 0600))
	b := batch{config: config{credentials: dir, requestTimeout: time.Second}, today: date.Add(day), now: date.Add(day + 7*time.Hour), startedAt: time.Now()}
	for _, tc := range []struct {
		name         string
		status       int
		body, reason string
	}{
		{"上限ちょうど", 200, hpFile("2001-01-19", hpRow, hpSource, 1), ""},
		{"エラー本文の上限", 404, strings.Repeat(" ", 1024) + `{"code":"ObjectNotFound"}`, "url_unusable"},
		{"想定外のコード", 404, `{"code":"private-field"}`, "url_unusable"},
		{"長すぎるコード", 500, `{"code":"` + strings.Repeat("a", 65) + `"}`, "http_error"},
		{"不正なリダイレクト先", 302, "", "http_error"},
		{"接続失敗", 0, "", "network_error"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != testPath+"2001-01-19.json" {
					t.Error("ファイル名が違います")
				}
				if tc.status == 302 {
					w.Header().Set("Location", "%")
				}
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.body)
				if tc.status == 200 {
					fmt.Fprint(w, strings.Repeat(" ", maxDayBytes-len(tc.body)))
				}
			}))
			defer server.Close()
			if tc.status == 0 {
				server.Close()
			}
			dest, err := url.Parse(server.URL)
			must(t, err)
			b.honeypotTransport = hpTestTransport{dest}
			_, err = b.honeypot(t.Context(), date)
			if tc.reason == "" {
				must(t, err)
				return
			}
			if reason(err) != tc.reason {
				t.Fatal(err)
			}
			for _, secret := range []string{testHost, testPath, dest.Host, "private-field", strings.Repeat("a", 65)} {
				if strings.Contains(err.Error(), secret) {
					t.Fatal("エラーに非公開の情報が含まれています")
				}
			}
		})
	}
	t.Run("日次ジョブを始めた後に作られたファイルを受け付ける", func(t *testing.T) {
		b := b
		b.now = date.Add(day + time.Hour)
		body := strings.Replace(hpFile("2001-01-19", hpRow, hpSource, 1), "T16:00:00Z", "T16:08:00Z", 1)
		b.honeypotTransport = roundTrip(func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body))}, nil
		})
		b.startedAt = time.Now()
		if _, err := b.honeypot(t.Context(), date); reason(err) != "invalid_file" {
			t.Fatal(err)
		}
		b.startedAt = time.Now().Add(-10 * time.Minute)
		_, err := b.honeypot(t.Context(), date)
		must(t, err)
	})
	t.Run("DNS のタイムアウトは timeout にし、ホスト名を出さない", func(t *testing.T) {
		b := b
		b.honeypotTransport = roundTrip(func(*http.Request) (*http.Response, error) {
			return nil, &net.DNSError{Err: "timeout", Name: testHost, IsTimeout: true}
		})
		_, err := b.honeypot(t.Context(), date)
		if reason(err) != "timeout" || strings.Contains(err.Error(), testHost) {
			t.Fatal(err)
		}
	})
	must(t, os.WriteFile(credential, []byte(strings.TrimSuffix(base, "/")), 0600))
	if _, err := b.honeypot(t.Context(), date); reason(err) != "credential_error" {
		t.Fatal(err)
	}
}
