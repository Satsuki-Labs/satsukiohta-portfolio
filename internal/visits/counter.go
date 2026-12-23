// Package visits は JST の日付ごとにページ表示数と訪問者数を集計する。
package visits

import (
	"context"
	"crypto/rand"
	"database/sql"
	"log/slog"
	"sync"
	"time"
)

var jst = time.FixedZone("JST", 9*60*60)

const keySize = 32

// Config は集計と保存の設定。DB 以外はゼロ値で既定値を使う。
type Config struct {
	Dir           string
	DB            *sql.DB
	Logger        *slog.Logger
	Now           func() time.Time
	SaveInterval  time.Duration
	RetryInterval time.Duration
	Limit         int
}

// counts は日付が変わった後も保持する集計値。鍵とハッシュを含めない。
type counts struct {
	Date     string    `json:"target_date"`
	Views    int       `json:"page_view_count"`
	Visitors int       `json:"visitor_count"`
	Exceeded bool      `json:"visitor_limit_exceeded"`
	Started  time.Time `json:"counting_started_at"`
}

type day struct {
	counts
	key []byte
	ids map[visitorID]struct{}
}

func newDay(now time.Time) day {
	key := make([]byte, keySize)
	rand.Read(key)
	return day{
		counts: counts{Date: now.Format(time.DateOnly), Started: now},
		key:    key,
		ids:    make(map[visitorID]struct{}),
	}
}

// Counter はリクエストからの更新と保存用のスナップショット作成だけを排他制御する。
type Counter struct {
	cfg        Config
	mu         sync.Mutex
	today      day
	dirty      bool
	closedDays []counts
	changed    chan struct{}
	cancel     context.CancelFunc
	finish     chan struct{}
	done       chan struct{}
}

// New はファイルを復元してから集計を受け付ける。ctx のキャンセルで定期処理と SQL を止める。
func New(ctx context.Context, cfg Config) *Counter {
	if cfg.Dir == "" {
		cfg.Dir = "/run/portfolio-visits"
	}
	if cfg.Logger == nil {
		cfg.Logger = slog.Default()
	}
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	if cfg.SaveInterval <= 0 {
		cfg.SaveInterval = 10 * time.Second
	}
	if cfg.RetryInterval <= 0 {
		cfg.RetryInterval = time.Minute
	}
	if cfg.Limit <= 0 {
		cfg.Limit = 100_000
	}

	ctx, cancel := context.WithCancel(ctx)
	c := &Counter{
		cfg:     cfg,
		changed: make(chan struct{}, 1),
		cancel:  cancel,
		finish:  make(chan struct{}),
		done:    make(chan struct{}),
	}
	ready := make(chan struct{})
	go c.run(ctx, ready)
	<-ready
	return c
}

// Record は本文やヘッダーの値を保持せず、メモリ上の集計だけを更新する。
func (c *Counter) Record(ip, userAgent string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.rotate() {
		select {
		case c.changed <- struct{}{}:
		default:
		}
	}
	d := &c.today
	d.Views++
	c.dirty = true
	id := visitorHash(d.key, ip, userAgent)
	if _, seen := d.ids[id]; seen {
		return
	}
	if d.Visitors >= c.cfg.Limit {
		d.Exceeded = true
		return
	}
	d.ids[id] = struct{}{}
	d.Visitors++
}

// rotate はロック中に呼ぶ。時計が戻っても前の日の集計を再開しない。
func (c *Counter) rotate() bool {
	now := c.cfg.Now().In(jst)
	if now.Format(time.DateOnly) <= c.today.Date {
		return false
	}
	c.closedDays = append(c.closedDays, c.today.counts)
	c.today = newDay(now)
	c.dirty = true
	return true
}

// Close は HTTP サーバーの終了後に一度だけ呼び、最後のリクエストまでファイルに保存する。
func (c *Counter) Close() {
	c.cancel()
	close(c.finish)
	<-c.done
}

func (c *Counter) snapshot(final bool) ([]counts, *stateFile) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.rotate()
	days := c.closedDays
	c.closedDays = nil
	if !c.dirty && !final {
		return days, nil
	}
	c.dirty = false
	d := &c.today
	hashes := make([]byte, 0, len(d.ids)*len(visitorID{}))
	for id := range d.ids {
		hashes = append(hashes, id[:]...)
	}
	return days, &stateFile{counts: d.counts, Key: d.key, Hashes: &hashes}
}
