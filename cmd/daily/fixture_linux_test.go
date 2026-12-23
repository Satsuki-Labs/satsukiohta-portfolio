package main

import (
	"context"
	"fmt"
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
)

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
		_, err := f.admin.Exec(ctx, `DELETE FROM server_block_counts WHERE daily_job_run_id IN
 (SELECT daily_job_run_id FROM daily_job_runs WHERE job_version=repeat('a',40));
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
	f.now = func(context.Context, *pgx.Conn) (time.Time, error) { return f.at.UTC(), nil }
	f.serve(nil)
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
