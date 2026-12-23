package main

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

type fixture struct {
	*testing.T
	config
	dir    string
	admin  *pgx.Conn
	start  time.Time
	cpu    [8]uint64
	uptime float64
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func setup(t *testing.T) *fixture {
	t.Helper()
	dir := t.TempDir()
	f := &fixture{T: t, config: defaults(), dir: dir, cpu: [8]uint64{1000, 100, 500, 8000, 200, 10, 20, 30}, uptime: 1000}
	f.dsn = os.Getenv("PORTFOLIO_TEST_DSN")
	adminDSN := os.Getenv("PORTFOLIO_TEST_ADMIN_DSN")
	if f.dsn == "" || adminDSN == "" {
		t.Fatal("テスト専用 DB の PORTFOLIO_TEST_DSN と PORTFOLIO_TEST_ADMIN_DSN を指定してください")
	}
	f.proc = dir
	f.state = filepath.Join(dir, "state.json")
	f.notify = filepath.Join(dir, "notify")
	f.ping = filepath.Join(dir, "ping")
	f.writeScript(f.notify, `test ! -f slack-down
cat > message
echo sent >> slack
`)
	f.writeScript(f.ping, `test "$1" = hc-ping-metrics
echo sent >> heartbeats
`)
	f.write("meminfo", "MemTotal:       1000 kB\nMemFree:         100 kB\nMemAvailable:    250 kB\n")
	f.write("loadavg", "1.25 0.50 0.25 1/100 1234\n")
	f.setDisk(5000)
	f.tick(0, [8]uint64{})

	db, err := pgx.Connect(t.Context(), f.dsn)
	must(t, err)
	var user string
	must(t, db.QueryRow(t.Context(), "SELECT current_user").Scan(&user))
	must(t, db.Close(t.Context()))
	if user != "portfolio_metrics" {
		t.Fatal("portfolio_metrics で実行してください")
	}
	f.admin, err = pgx.Connect(t.Context(), adminDSN)
	must(t, err)
	t.Cleanup(func() { f.admin.Close(context.Background()) })
	must(t, f.admin.QueryRow(t.Context(), "SELECT date_trunc('minute',now())").Scan(&f.start))
	f.deleteRows()
	t.Cleanup(f.deleteRows)
	return f
}

func (f *fixture) deleteRows() {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if _, err := f.admin.Exec(ctx, "DELETE FROM resource_usage_samples WHERE sampled_at>=$1", f.start); err != nil {
		f.Errorf("使用率の行を削除できません: %v", err)
	}
}

func (f *fixture) write(name, content string) {
	f.Helper()
	must(f.T, os.WriteFile(filepath.Join(f.dir, name), []byte(content), 0600))
}

func (f *fixture) writeScript(path, body string) {
	f.Helper()
	must(f.T, os.WriteFile(path, []byte("#!/bin/sh\nset -eu\ncd \"$(dirname \"$0\")\"\n"+body), 0755))
}

// tick は、時間を進めて CPU の累積値を増やす。guest は user に含まれる値なので、同じ値にする。
func (f *fixture) tick(seconds float64, delta [8]uint64) {
	f.Helper()
	f.uptime += seconds
	values := make([]string, len(f.cpu))
	for i := range f.cpu {
		f.cpu[i] += delta[i]
		values[i] = fmt.Sprint(f.cpu[i])
	}
	f.write("stat", fmt.Sprintf("cpu  %s %d 0\ncpu0 1 1 1 1 1 1 1 1 1 0\nctxt 1\n", strings.Join(values, " "), f.cpu[0]))
	f.write("uptime", fmt.Sprintf("%.2f 1.00\n", f.uptime))
}

// setDisk は、使用率が used ÷ 100（%）になるようにする。500 ブロックは root 用の予約分。
func (f *fixture) setDisk(used uint64) {
	f.statfs = func(path string, fs *syscall.Statfs_t) error {
		if path != "/" {
			return syscall.ENOENT
		}
		*fs = syscall.Statfs_t{Blocks: 10500, Bfree: 10500 - used, Bavail: 10000 - used, Bsize: 1 << 20, Frsize: 1 << 20}
		return nil
	}
}

// waitMinute は、続けて追加する行が別の分にならないよう、分の終わりを避ける。
func (f *fixture) waitMinute() {
	f.Helper()
	var second float64
	must(f.T, f.admin.QueryRow(f.Context(), "SELECT extract(second FROM clock_timestamp())::float8").Scan(&second))
	if second >= 50 {
		time.Sleep(time.Duration((60.1 - second) * float64(time.Second)))
	}
}

func (f *fixture) runOK() {
	f.Helper()
	must(f.T, run(f.Context(), f.config))
}

func (f *fixture) runError() {
	f.Helper()
	if err := run(f.Context(), f.config); err == nil {
		f.Fatal("失敗するはずの実行が成功しました")
	}
}

func (f *fixture) checkRows(want ...string) {
	f.Helper()
	rows, err := f.admin.Query(f.Context(), `SELECT concat_ws(' ',cpu_percent,memory_percent,disk_percent,load_average)
 FROM resource_usage_samples WHERE sampled_at>=$1 ORDER BY sampled_at`, f.start)
	must(f.T, err)
	got, err := pgx.CollectRows(rows, pgx.RowTo[string])
	must(f.T, err)
	if strings.Join(got, ",") != strings.Join(want, ",") {
		f.Fatalf("使用率の行=%v、期待=%v", got, want)
	}
}

func (f *fixture) checkSent(slack, heartbeats int) {
	f.Helper()
	for name, want := range map[string]int{"slack": slack, "heartbeats": heartbeats} {
		b, err := os.ReadFile(filepath.Join(f.dir, name))
		if err != nil && !os.IsNotExist(err) {
			f.Fatal(err)
		}
		if got := strings.Count(string(b), "sent\n"); got != want {
			f.Fatalf("%s=%d 件、期待=%d 件", name, got, want)
		}
	}
}

func (f *fixture) message() string {
	f.Helper()
	b, err := os.ReadFile(filepath.Join(f.dir, "message"))
	must(f.T, err)
	return string(b)
}
