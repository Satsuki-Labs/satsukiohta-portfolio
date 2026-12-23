package visits_test

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/visits"
)

var jst = time.FixedZone("JST", 9*60*60)

type testDay struct {
	cfg     visits.Config
	db      *sql.DB
	start   time.Time
	clock   atomic.Int64
	counter *visits.Counter
}

func setup(t *testing.T, db *sql.DB) *testDay {
	t.Helper()
	// API には DELETE 権限がないため、登録済みの最終日より後を使う。
	var date time.Time
	if err := db.QueryRow("SELECT COALESCE(MAX(target_date), DATE '2030-01-01') + 1 FROM visitor_counts").Scan(&date); err != nil {
		t.Fatal(err)
	}
	d := &testDay{db: db, start: time.Date(date.Year(), date.Month(), date.Day(), 23, 59, 0, 0, jst)}
	d.clock.Store(d.start.Unix())
	d.cfg = visits.Config{
		Dir:           t.TempDir(),
		DB:            db,
		Logger:        slog.New(slog.NewTextHandler(io.Discard, nil)),
		Now:           func() time.Time { return time.Unix(d.clock.Load(), 0).UTC() },
		SaveInterval:  20 * time.Millisecond,
		RetryInterval: 50 * time.Millisecond,
	}
	t.Cleanup(d.stop)
	return d
}

func (d *testDay) run() *visits.Counter {
	d.counter = visits.New(context.Background(), d.cfg)
	return d.counter
}

func (d *testDay) stop() {
	if d.counter != nil {
		d.counter.Close()
		d.counter = nil
	}
}

func (d *testDay) midnight() time.Time {
	next := d.start.Add(time.Minute)
	d.clock.Store(next.Unix())
	return next
}

func (d *testDay) path(at time.Time) string {
	return filepath.Join(d.cfg.Dir, at.Format(time.DateOnly)+".json")
}

func waitFor(t *testing.T, what string, ready func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !ready() {
		if time.Now().After(deadline) {
			t.Fatalf("%sを待ってタイムアウトした", what)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

type totals struct {
	Views    int       `json:"page_view_count"`
	Visitors int       `json:"visitor_count"`
	Exceeded bool      `json:"visitor_limit_exceeded"`
	Started  time.Time `json:"counting_started_at"`
}

func (d *testDay) row(t *testing.T, at time.Time) totals {
	t.Helper()
	var got totals
	waitFor(t, "訪問者数の行", func() bool {
		err := d.db.QueryRow(`
SELECT page_view_count,visitor_count,visitor_limit_exceeded,counting_started_at
FROM visitor_counts WHERE target_date=$1`, at.Format(time.DateOnly)).Scan(&got.Views, &got.Visitors, &got.Exceeded, &got.Started)
		if errors.Is(err, sql.ErrNoRows) {
			return false
		}
		if err != nil {
			t.Fatal(err)
		}
		return true
	})
	got.Started = got.Started.In(jst)
	return got
}

func check(t *testing.T, got, want totals) {
	t.Helper()
	if got != want {
		t.Fatalf("集計値が異なる: got=%+v, want=%+v", got, want)
	}
}

func readFile(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func saved(t *testing.T, path string) totals {
	t.Helper()
	var got totals
	if err := json.Unmarshal(readFile(t, path), &got); err != nil {
		t.Fatal(err)
	}
	got.Started = got.Started.In(jst)
	return got
}

func waitRemoved(t *testing.T, path string) {
	t.Helper()
	waitFor(t, "集計ファイルの削除", func() bool {
		_, err := os.Stat(path)
		return errors.Is(err, os.ErrNotExist)
	})
}

// 接続を復旧する前に、書き込みが失敗したことをエラーログで確認する。
type errorLog struct{ written atomic.Bool }

func (l *errorLog) Write(p []byte) (int, error) {
	l.written.Store(true)
	return len(p), nil
}

func TestCounter(t *testing.T) {
	dsn := os.Getenv("PORTFOLIO_TEST_DSN")
	if dsn == "" {
		t.Fatal("環境変数 PORTFOLIO_TEST_DSN が未設定です")
	}
	db, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	var role string
	if err := db.QueryRow("SELECT current_user").Scan(&role); err != nil {
		t.Fatal(err)
	}
	if role != "portfolio_api" {
		t.Fatal("portfolio_api で接続してください")
	}

	const ip, agent = "10.0.0.1", "Example Browser"

	t.Run("同じ訪問者が 2 回表示すると、表示数は 2、訪問者数は 1 になる", func(t *testing.T) {
		d := setup(t, db)
		c := d.run()
		c.Record(ip, agent)
		c.Record(ip, agent)
		d.midnight()
		check(t, d.row(t, d.start), totals{2, 1, false, d.start})
	})

	t.Run("日付が変わると前の日の行が追加され、同じ訪問者も新しい日の 1 人として数える", func(t *testing.T) {
		d := setup(t, db)
		d.cfg.SaveInterval = time.Hour
		c := d.run()
		c.Record(ip, agent)
		next := d.midnight()
		c.Record(ip, agent)
		check(t, d.row(t, d.start), totals{1, 1, false, d.start})
		waitRemoved(t, d.path(d.start))
		check(t, saved(t, d.path(next)), totals{1, 1, false, next})
	})

	t.Run("訪問者が 0 人の日も、0 の行が追加される", func(t *testing.T) {
		d := setup(t, db)
		d.run()
		d.midnight()
		check(t, d.row(t, d.start), totals{0, 0, false, d.start})
	})

	t.Run("起動し直しても数と開始時刻が続き、同じ訪問者を二重に数えない", func(t *testing.T) {
		d := setup(t, db)
		d.run().Record(ip, agent)
		d.stop()
		d.clock.Add(30)
		d.run().Record(ip, agent)
		d.midnight()
		check(t, d.row(t, d.start), totals{2, 1, false, d.start})
	})

	t.Run("止まっている間に日付が変わっても、起動すると前の日の行が追加される", func(t *testing.T) {
		d := setup(t, db)
		d.run().Record(ip, agent)
		d.stop()
		d.midnight()
		d.run()
		check(t, d.row(t, d.start), totals{1, 1, false, d.start})
		waitRemoved(t, d.path(d.start))
	})

	// Unix ドメインソケットのパス長に収まるよう、長いサブテスト名を含まない場所を使う。
	socketDir := t.TempDir()
	t.Run("日付が変わった後に DB に書き込めない間も、前の日の鍵とハッシュはファイルに残らず、起動し直した後に DB に書き込めるようになると、元の数の行が追加されてファイルが消える", func(t *testing.T) {
		d := setup(t, db)
		cfg, err := pgx.ParseConfig(dsn)
		if err != nil {
			t.Fatal(err)
		}
		name := fmt.Sprintf(".s.PGSQL.%d", cfg.Port)
		socket := filepath.Join(cfg.Host, name)
		cfg.Host = socketDir
		cfg.Fallbacks = nil
		offline := stdlib.OpenDB(*cfg)
		defer offline.Close()
		defer d.stop()
		d.cfg.DB = offline
		var log errorLog
		d.cfg.Logger = slog.New(slog.NewTextHandler(&log, &slog.HandlerOptions{Level: slog.LevelError}))
		if err := offline.Ping(); err == nil {
			t.Fatal("空のディレクトリで DB に接続できた")
		}
		d.run().Record(ip, agent)
		d.stop()
		d.run().Record(ip, agent)
		d.midnight()
		path := d.path(d.start)
		waitFor(t, "日付変更後の書き込みエラー", log.written.Load)
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(readFile(t, path), &fields); err != nil {
			t.Fatal(err)
		}
		if len(fields) != 5 || fields["key"] != nil || fields["hashes"] != nil {
			t.Fatal("前日分に集計値以外の項目が残っている")
		}
		check(t, saved(t, path), totals{2, 1, false, d.start})
		d.stop()
		log.written.Store(false)
		d.run()
		waitFor(t, "再起動後の書き込みエラー", log.written.Load)
		if err := os.Symlink(socket, filepath.Join(socketDir, name)); err != nil {
			t.Fatal(err)
		}
		check(t, d.row(t, d.start), totals{2, 1, false, d.start})
		waitRemoved(t, path)
	})

	t.Run("上限を超えた訪問者は表示数にだけ数え、超えたことは起動し直しても行に残る", func(t *testing.T) {
		d := setup(t, db)
		d.cfg.Limit = 1
		c := d.run()
		c.Record(ip, agent)
		c.Record(ip, agent)
		d.stop()
		check(t, saved(t, d.path(d.start)), totals{2, 1, false, d.start})
		d.run().Record("10.0.0.2", agent)
		d.stop()
		d.run()
		d.midnight()
		check(t, d.row(t, d.start), totals{3, 1, true, d.start})
	})

	t.Run("すでに行がある日は、行を変えずにファイルを消す", func(t *testing.T) {
		d := setup(t, db)
		d.run().Record(ip, agent)
		d.stop()
		_, err := db.Exec(`INSERT INTO visitor_counts
(target_date,page_view_count,visitor_count,visitor_limit_exceeded,counting_started_at)
VALUES ($1,7,3,true,$2)`, d.start.Format(time.DateOnly), d.start)
		if err != nil {
			t.Fatal(err)
		}
		d.midnight()
		d.run()
		waitRemoved(t, d.path(d.start))
		check(t, d.row(t, d.start), totals{7, 3, true, d.start})
	})

	t.Run("壊れたファイルがあっても起動し、今日の分は新しく数え始める", func(t *testing.T) {
		d := setup(t, db)
		today := d.path(d.start)
		previous := d.path(d.start.AddDate(0, 0, -1))
		for _, path := range []string{today, previous, today + ".tmp"} {
			if err := os.WriteFile(path, []byte("{"), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		d.run().Record(ip, agent)
		waitRemoved(t, previous)
		waitRemoved(t, today+".tmp")
		d.midnight()
		check(t, d.row(t, d.start), totals{1, 1, false, d.start})
	})

	t.Run("時計が前の日に戻った状態で起動し直しても、先の日の集計を引き継ぐ", func(t *testing.T) {
		d := setup(t, db)
		d.run().Record(ip, agent)
		d.stop()
		d.clock.Store(d.start.AddDate(0, 0, -1).Unix())
		d.run().Record(ip, agent)
		d.stop()
		d.clock.Store(d.start.Unix())
		d.run().Record(ip, agent)
		d.midnight()
		check(t, d.row(t, d.start), totals{3, 1, false, d.start})
	})

	t.Run("集計が確定した日より前に時計が戻った状態で起動しても、確定した数を変えず、次の日の分として数える", func(t *testing.T) {
		d := setup(t, db)
		offline, err := sql.Open("pgx", dsn)
		if err != nil {
			t.Fatal(err)
		}
		if err := offline.Close(); err != nil {
			t.Fatal(err)
		}
		d.cfg.DB = offline
		previous := d.start.AddDate(0, 0, -1)
		d.clock.Store(previous.Unix())
		d.run().Record(ip, agent)
		d.stop()
		// 前の日の鍵とハッシュが残ったままの状態を、最後の起動の前に再現する。
		withKey := readFile(t, d.path(previous))
		d.clock.Store(d.start.Unix())
		c := d.run()
		c.Record(ip, agent)
		c.Record(ip, agent)
		d.stop()
		next := d.midnight()
		d.run()
		d.stop()
		if err := os.Remove(d.path(next)); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(d.path(previous), withKey, 0o600); err != nil {
			t.Fatal(err)
		}
		d.clock.Store(previous.Unix())
		d.run().Record(ip, agent)
		d.stop()
		check(t, saved(t, d.path(previous)), totals{1, 1, false, previous})
		check(t, saved(t, d.path(d.start)), totals{2, 1, false, d.start})
		check(t, saved(t, d.path(next)), totals{1, 1, false, next})
	})

	t.Run("DB にもファイルにも書き込めない状態で起動し直しても、書き込み待ちの日のファイルは消えない", func(t *testing.T) {
		d := setup(t, db)
		offline, err := sql.Open("pgx", dsn)
		if err != nil {
			t.Fatal(err)
		}
		if err := offline.Close(); err != nil {
			t.Fatal(err)
		}
		d.cfg.DB = offline
		d.run().Record(ip, agent)
		d.stop()
		d.midnight()
		d.run()
		d.stop()
		path := d.path(d.start)
		// 一時ファイルと同じ名前の、空でないディレクトリを置いて、書き込みを失敗させる。
		if err := os.MkdirAll(filepath.Join(path+".tmp", "x"), 0o700); err != nil {
			t.Fatal(err)
		}
		d.run()
		d.stop()
		check(t, saved(t, path), totals{1, 1, false, d.start})
	})

	t.Run("ファイルは所有者だけが読み書きでき、IP アドレスと User-Agent を含まない", func(t *testing.T) {
		d := setup(t, db)
		d.run().Record(ip, agent)
		path := d.path(d.start)
		waitFor(t, "表示数の定期保存", func() bool { return saved(t, path).Views == 1 })
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if info.Mode().Perm() != 0o600 {
			t.Fatalf("ファイルの権限が不正: %o", info.Mode().Perm())
		}
		data := readFile(t, path)
		if bytes.Contains(data, []byte(ip)) || bytes.Contains(data, []byte(agent)) {
			t.Fatal("IP アドレスまたは User-Agent が保存された")
		}
	})

	t.Run("日付の切り替えと同時に届いた訪問も、前後の日のどちらかに漏れなく数える", func(t *testing.T) {
		d := setup(t, db)
		c := d.run()
		const requests = 500
		start := make(chan struct{})
		var wg sync.WaitGroup
		c.Record(ip, agent)
		for range requests {
			wg.Go(func() {
				<-start
				c.Record(ip, agent)
			})
		}
		close(start)
		next := d.midnight()
		c.Record(ip, agent)
		wg.Wait()
		before := d.row(t, d.start)
		d.stop()
		after := saved(t, d.path(next))
		if before.Views+after.Views != requests+2 || before.Views < 1 || after.Views < 1 || before.Visitors != 1 || after.Visitors != 1 {
			t.Fatalf("日付をまたいだ集計値が不正: 前日=%+v, 翌日=%+v", before, after)
		}
	})
}
