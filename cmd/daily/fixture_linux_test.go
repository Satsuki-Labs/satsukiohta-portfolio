package main

import (
	"compress/gzip"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

const (
	testKey     = "test-only-uptimerobot-key"
	monitorPath = "/monitors/1"
	statsPath   = monitorPath + "/stats/response-time"
	emptyStats  = `{"data_points":0,"time_series":[]}`

	cloudflareToken = "test-only-cloudflare-token"
	zoneID          = "test-only-zone"
	oneZone         = `{"zoneTag":"` + zoneID + `"}`
)

const minuteStats = `{"data_points":12,"time_series":[
 {"timestamp":"2001-01-19T23:58:00+09:00","value":295},
 {"timestamp":"2001-01-20T00:03:00+09:00","value":332},
 {"timestamp":"2001-01-20T00:08:00+09:00","value":252},
 {"timestamp":"2001-01-20T00:13:00+09:00","value":246},
 {"timestamp":"2001-01-20T00:18:00+09:00","value":246},
 {"timestamp":"2001-01-20T00:23:00+09:00","value":64},
 {"timestamp":"2001-01-20T00:24:00+09:00","value":96},
 {"timestamp":"2001-01-20T00:29:00+09:00","value":41},
 {"timestamp":"2001-01-20T00:34:00+09:00","value":114},
 {"timestamp":"2001-01-20T00:39:00+09:00","value":333},
 {"timestamp":"2001-01-20T00:44:00+09:00","value":153},
 {"timestamp":"2001-01-20T00:45:00+09:00","value":205} ]}`

const fiveMinuteStats = `{"data_points":11,"time_series":[
 {"timestamp":"2001-01-19T23:55:00+09:00","value":295},
 {"timestamp":"2001-01-20T00:00:00+09:00","value":332},
 {"timestamp":"2001-01-20T00:05:00+09:00","value":252},
 {"timestamp":"2001-01-20T00:10:00+09:00","value":246},
 {"timestamp":"2001-01-20T00:15:00+09:00","value":246},
 {"timestamp":"2001-01-20T00:20:00+09:00","value":80},
 {"timestamp":"2001-01-20T00:25:00+09:00","value":41},
 {"timestamp":"2001-01-20T00:30:00+09:00","value":114},
 {"timestamp":"2001-01-20T00:35:00+09:00","value":333},
 {"timestamp":"2001-01-20T00:40:00+09:00","value":153},
 {"timestamp":"2001-01-20T00:45:00+09:00","value":205} ]}`

// journal の各行は「時刻（マイクロ秒）、_TRANSPORT、出力する JSON」のタブ区切り。
const fakeJournalctl = `#!/bin/sh
set -eu
cd "$(dirname "$0")"
since=0 until=9999999999 lines=1000000 transport=
for arg; do
  case "$arg" in
    --quiet|--no-pager|--output=json|--output-fields=MESSAGE) ;;
    --since=@*) since="${arg#*@}" ;;
    --until=@*) until="${arg#*@}" ;;
    --lines=+*) lines="${arg#*+}" ;;
    _TRANSPORT=*) transport="${arg#*=}" ;;
    *) exit 1 ;;
  esac
done
if [ -f journal-warning ]; then cat journal-warning >&2; fi
awk -F '\t' -v since="$since" -v until="$until" -v lines="$lines" -v transport="$transport" \
  '$1 >= since * 1000000 && $1 <= until * 1000000 && (transport == "" || $2 == transport) && n++ < lines { print $3 }' journal
test ! -f journal-fail
`

type fixture struct {
	*testing.T
	config
	admin *pgx.Conn
	at    time.Time
	dir   string
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func setup(t *testing.T) *fixture {
	t.Helper()
	f := &fixture{T: t, config: defaults(), at: time.Date(2001, 1, 20, 7, 0, 0, 0, jst), dir: t.TempDir()}
	f.dsn = os.Getenv("PORTFOLIO_TEST_DSN")
	adminDSN := os.Getenv("PORTFOLIO_TEST_ADMIN_DSN")
	if f.dsn == "" || adminDSN == "" {
		t.Fatal("テスト専用 DB の PORTFOLIO_TEST_DSN と PORTFOLIO_TEST_ADMIN_DSN を指定してください")
	}
	db, err := pgx.Connect(t.Context(), f.dsn)
	must(t, err)
	var user string
	must(t, db.QueryRow(t.Context(), "SELECT current_user").Scan(&user))
	must(t, db.Close(t.Context()))
	if user != "portfolio_daily" {
		t.Fatal("portfolio_daily で実行してください")
	}
	f.admin, err = pgx.Connect(t.Context(), adminDSN)
	must(t, err)
	t.Cleanup(func() { f.admin.Close(context.Background()) })
	// 結合テストは専用 DB だけで実行し、既存の行があれば後片付けを登録する前に止める。
	f.check("SELECT NOT EXISTS(SELECT FROM daily_job_runs) AND NOT EXISTS(SELECT FROM response_time_samples)")
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_, err := f.admin.Exec(ctx, `DELETE FROM cloudflare_block_counts WHERE daily_job_run_id IN
 (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
 DELETE FROM cloudflare_status_counts WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
 DELETE FROM server_block_counts WHERE daily_job_run_id IN
 (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
 DELETE FROM nginx_request_duration_counts WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
 DELETE FROM daily_resource_usage WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
 DELETE FROM resource_usage_samples WHERE sampled_at >= '2000-12-01 00:00+09' AND sampled_at < '2001-02-01 00:00+09';
 DELETE FROM daily_availability WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
 DELETE FROM outage_events WHERE daily_job_run_id IN (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
 DELETE FROM response_time_samples WHERE sampled_at >= '2000-12-01 00:00+09' AND sampled_at < '2001-02-01 00:00+09';
 DELETE FROM daily_job_runs WHERE job_version=repeat('a',40) OR started_run_id IN
 (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40))`)
		if err != nil {
			t.Error(err)
		}
	})
	f.exe = filepath.Join(f.dir, "exe")
	must(t, os.Symlink(filepath.Join(f.dir, "bin", "portfolio-daily"), f.exe))
	f.write("VERSION", strings.Repeat("a", 40)+"\n")
	f.credentials = f.dir
	f.write("uptimerobot-api-key", testKey+"\n")
	f.write("cloudflare-api-token", cloudflareToken+"\n")
	f.notify = f.write("notify", `#!/bin/sh
set -eu
cd "$(dirname "$0")"
echo notify >> sent
cat >> message
test ! -f fail
`)
	f.ping = f.write("ping", `#!/bin/sh
set -eu
cd "$(dirname "$0")"
test "$1" = hc-ping-daily
echo ping >> sent
`)
	f.startDate = "2001-01-19"
	f.monitorID = "1"
	f.monitorURL = "https://monitor.invalid/api/health"
	f.resourceUsageStart, f.kernelLogStart, f.nginxLogStart = "none", "none", "none"
	f.httpRequestsStart, f.firewallEventsStart = "none", "none"
	f.honeypotStart = "none"
	f.nginxLogs = filepath.Join(f.dir, "nginx")
	must(t, os.Mkdir(f.nginxLogs, 0700))
	f.journalctl = f.write("journalctl", fakeJournalctl)
	f.write("journal", "")
	f.now = func(context.Context, *pgx.Conn) (time.Time, error) { return f.at.UTC(), nil }
	f.serve(nil)
	f.cloudflare(func(*http.Request, cloudflareQuery) string {
		f.Error("Cloudflare の API に接続しました")
		return ""
	})
	return f
}

func (f *fixture) write(name, body string) string {
	f.Helper()
	path := filepath.Join(f.dir, name)
	must(f.T, os.WriteFile(path, []byte(body), 0700))
	return path
}

func (f *fixture) read(name string) string {
	f.Helper()
	b, err := os.ReadFile(filepath.Join(f.dir, name))
	if os.IsNotExist(err) {
		return ""
	}
	must(f.T, err)
	return string(b)
}

func (f *fixture) sent(want string) {
	f.Helper()
	if got := strings.Join(strings.Fields(f.read("sent")), " "); got != want {
		f.Fatalf("送信結果 = %q, 期待値 = %q", got, want)
	}
}

func (f *fixture) check(expr string, args ...any) {
	f.Helper()
	var ok bool
	must(f.T, f.admin.QueryRow(f.Context(), expr, args...).Scan(&ok))
	if !ok {
		f.Fatalf("DB の内容が期待値と異なります: %s %v", expr, args)
	}
}

func (f *fixture) run(arg string, want int, extra ...task) {
	f.Helper()
	if got := execute(f.Context(), f.config, []string{arg}, extra...); got != want {
		f.Fatalf("%s の終了コード = %d, 期待値 = %d", arg, got, want)
	}
}

func (f *fixture) serve(custom func(http.ResponseWriter, *http.Request) bool) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.Header.Get("Authorization") != "Bearer "+testKey {
			f.Error("メソッドまたは認証ヘッダーが不正です")
			w.WriteHeader(401)
			return
		}
		q := r.URL.Query()
		switch r.URL.Path {
		case statsPath:
			from, e1 := time.Parse(time.RFC3339, q.Get("from"))
			to, e2 := time.Parse(time.RFC3339, q.Get("to"))
			if e1 != nil || e2 != nil || to.Sub(from) != day || q.Get("includeTimeSeries") != "true" {
				f.Error("応答時間の取得範囲が不正です")
			}
		case "/incidents":
			if q.Get("monitor_id") != "1" || q.Get("limit") != "200" || q.Get("type") != "Downtime" {
				f.Error("インシデントの取得条件が不正です")
			}
		case monitorPath:
		default:
			f.Errorf("想定外のパス: %s", r.URL.Path)
			w.WriteHeader(404)
			return
		}
		if custom != nil && custom(w, r) {
			return
		}
		switch r.URL.Path {
		case monitorPath:
			fmt.Fprintf(w, `{"url":%q}`, f.monitorURL)
		case statsPath:
			from, _ := time.Parse(time.RFC3339, q.Get("from"))
			fmt.Fprintf(w, `{"data_points":2,"time_series":[{"timestamp":%q,"value":100},{"timestamp":%q,"value":300}]}`,
				from.Add(6*time.Hour).Format(time.RFC3339), from.Add(8*time.Hour).Format(time.RFC3339))
		case "/incidents":
			fmt.Fprint(w, `{"data":[]}`)
		}
	}))
	f.Cleanup(server.Close)
	f.api = server.URL
}

func (f *fixture) respond(path string, status int, body string) {
	f.serve(func(w http.ResponseWriter, r *http.Request) bool {
		if r.URL.Path != path {
			return false
		}
		w.WriteHeader(status)
		fmt.Fprint(w, body)
		return true
	})
}

type cloudflareQuery struct {
	Query     string
	Variables struct{ Z, A, B, C, D string }
}

func (q cloudflareQuery) zones() bool  { return !strings.Contains(q.Query, "$z") }
func (q cloudflareQuery) events() bool { return strings.Contains(q.Query, "firewallEventsAdaptive") }

// cloudflare は、custom が返す文字列を応答にする。空文字列なら、ゾーンの一覧には 1 件を返し、統計には、翌日のリクエストが 1 件で、内訳のない応答を返す。
func (f *fixture) cloudflare(custom func(*http.Request, cloudflareQuery) string) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		var q cloudflareQuery
		if err != nil || json.Unmarshal(body, &q) != nil || r.Method != "POST" || r.Header.Get("Content-Type") != "application/json" ||
			r.Header.Get("Authorization") != "Bearer "+cloudflareToken || !q.zones() && q.Variables.Z != zoneID {
			f.Error("Cloudflare の API へのリクエストが不正です")
		}
		response := custom(r, q)
		if response == "" {
			response = zonesJSON(oneZone)
			if !q.zones() {
				response = statsJSON(1)
			}
		}
		fmt.Fprint(w, response)
	}))
	f.Cleanup(server.Close)
	f.cloudflareAPI = server.URL
}

func zonesJSON(zones ...string) string {
	return `{"data":{"viewer":{"zones":[` + strings.Join(zones, ",") + `]}},"errors":null}`
}

// statsJSON の nextDay は、翌日の 1:00 以降のリクエスト数。0 なら、統計がない期間と同じ空の一覧にする。
func statsJSON(nextDay int, rows ...string) string {
	next := ""
	if nextDay > 0 {
		next = fmt.Sprintf(`{"count":%d}`, nextDay)
	}
	list := strings.Join(rows, ",")
	return zonesJSON(`{"nextDay":[` + next + `],"statuses":[` + list + `],"events":[` + list + `]}`)
}

func statusJSON(status, count int) string {
	return fmt.Sprintf(`{"count":%d,"dimensions":{"edgeResponseStatus":%d}}`, count, status)
}

func eventJSON(action, source, country string, interval int) string {
	return fmt.Sprintf(`{"action":%q,"clientCountryName":%q,"sampleInterval":%d,"source":%q}`, action, country, interval, source)
}

func incidentJSON(id, start, end string) string {
	resolved := "null"
	if end != "" {
		resolved = fmt.Sprintf("%q", end+":00+09:00")
	}
	return fmt.Sprintf(`{"id":%q,"monitor":{"id":1},"startedAt":%q,"resolvedAt":%s}`, id, start+":00+09:00", resolved)
}

func (f *fixture) events(events ...string) {
	f.respond("/incidents", 200, `{"data":[`+strings.Join(events, ",")+`]}`)
}

func jstTime(s string) time.Time {
	at, err := time.ParseInLocation("2006-01-02T15:04:05", s, jst)
	if err != nil {
		panic(err)
	}
	return at
}

// nginx は、ログのファイルを作る。名前が .gz で終わるものは圧縮する。
func (f *fixture) nginx(name string, lines ...string) string {
	f.Helper()
	file, err := os.Create(filepath.Join(f.nginxLogs, name))
	must(f.T, err)
	defer file.Close()
	body := strings.Join(lines, "")
	if !strings.HasSuffix(name, ".gz") {
		_, err = file.WriteString(body)
		must(f.T, err)
		return file.Name()
	}
	gz := gzip.NewWriter(file)
	_, err = gz.Write([]byte(body))
	must(f.T, err)
	must(f.T, gz.Close())
	return file.Name()
}

func nginxLine(at, request, status, userAgent, seconds, verify string) string {
	return fmt.Sprintf(`- - [%s] "%s" %s 10 "-" "%s" rt=%s client_verify="%s" peer=-`+"\n",
		jstTime(at).UTC().Format("02/Jan/2006:15:04:05 -0700"), request, status, userAgent, seconds, verify)
}

func pageView(at string) string {
	return nginxLine(at, "GET / HTTP/1.1", "200", "Mozilla/5.0", "0.001", "SUCCESS")
}

func (f *fixture) journalRow(at, transport, row string) {
	f.Helper()
	file, err := os.OpenFile(filepath.Join(f.dir, "journal"), os.O_APPEND|os.O_WRONLY, 0)
	must(f.T, err)
	defer file.Close()
	_, err = fmt.Fprintf(file, "%d\t%s\t%s\n", jstTime(at).UnixMicro(), transport, row)
	must(f.T, err)
}

func (f *fixture) journal(at, transport string, message any) {
	f.Helper()
	row, err := json.Marshal(map[string]any{"__REALTIME_TIMESTAMP": fmt.Sprint(jstTime(at).UnixMicro()), "MESSAGE": message})
	must(f.T, err)
	f.journalRow(at, transport, string(row))
}

func (f *fixture) sample(at string, ms int) {
	f.Helper()
	_, err := f.admin.Exec(f.Context(), "INSERT INTO response_time_samples VALUES ($1,$2)", jstTime(at), ms)
	must(f.T, err)
}

func (f *fixture) usage(at string, cpu, memory, disk, load float64) {
	f.Helper()
	_, err := f.admin.Exec(f.Context(), "INSERT INTO resource_usage_samples VALUES ($1,$2,$3,$4,$5)", jstTime(at), cpu, memory, disk, load)
	must(f.T, err)
}
