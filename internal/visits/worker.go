package visits

import (
	"context"
	"time"
)

type pendingDay struct {
	counts
	replace  bool
	inserted bool
}

// storage は保存用の goroutine だけが使う。日付順に追加し、削除が済んだ日から外す。
type storage struct {
	cfg     Config
	pending []pendingDay
	failing bool
}

func (c *Counter) run(ctx context.Context, ready chan<- struct{}) {
	defer close(c.done)
	s := storage{cfg: c.cfg}
	s.restore(c)
	s.save(c, false)
	close(ready)

	ticker := time.NewTicker(c.cfg.SaveInterval)
	var retry <-chan time.Time
	for ctx.Err() == nil {
		if retry == nil && s.flush(ctx) {
			retry = time.After(c.cfg.RetryInterval)
		}
		select {
		case <-ctx.Done():
		case <-retry:
			retry = nil
		case <-ticker.C:
			if s.save(c, false) {
				retry = nil
			}
		case <-c.changed:
			if s.save(c, false) {
				retry = nil
			}
		}
	}
	ticker.Stop()
	// SQL はキャンセル済み。処理中の HTTP リクエストが終わるまで集計は続ける。
	<-c.finish
	s.save(c, true)
}

// save は新しく確定した日があれば true を返し、DB のリトライ待ちを解除する。
func (s *storage) save(c *Counter, final bool) bool {
	days, current := c.snapshot(final)
	for _, d := range days {
		s.pending = append(s.pending, pendingDay{counts: d, replace: true})
	}

	attempted := current != nil
	var saveErr error
	for i := range s.pending {
		p := &s.pending[i]
		if !p.replace {
			continue
		}
		// DB が停止していても前日以前の鍵とハッシュを残さない。
		attempted = true
		if err := s.write(stateFile{counts: p.counts}); err != nil {
			saveErr = err
			if !s.remove(s.path(p.Date)) {
				continue
			}
		}
		p.replace = false
	}
	if current != nil {
		if err := s.write(*current); err != nil {
			saveErr = err
			c.mu.Lock()
			c.dirty = true
			c.mu.Unlock()
		}
	}
	if attempted {
		s.reportSave(saveErr)
	}
	return len(days) > 0
}

// flush は未保存の行が残ったら true を返す。書き込み済みの日はファイル削除だけを再試行する。
func (s *storage) flush(ctx context.Context) bool {
	remaining := s.pending[:0]
	retry := false
	for _, p := range s.pending {
		if ctx.Err() != nil {
			remaining = append(remaining, p)
			continue
		}
		if !p.inserted {
			p.inserted = s.insert(ctx, p.counts)
		}
		if !p.inserted || !s.remove(s.path(p.Date)) {
			remaining = append(remaining, p)
			retry = retry || !p.inserted
		}
	}
	s.pending = remaining
	return retry
}

func (s *storage) insert(ctx context.Context, d counts) bool {
	queryCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	result, err := s.cfg.DB.ExecContext(queryCtx, `
INSERT INTO visitor_counts (target_date,page_view_count,visitor_count,visitor_limit_exceeded,counting_started_at)
VALUES ($1,$2,$3,$4,$5)
ON CONFLICT (target_date) DO NOTHING`, d.Date, d.Views, d.Visitors, d.Exceeded, d.Started)
	if err != nil {
		if ctx.Err() == nil {
			s.cfg.Logger.Error("訪問者数の DB 書き込みに失敗した", "date", d.Date, "error", err)
		}
		return false
	}
	if n, err := result.RowsAffected(); err == nil && n == 0 {
		s.cfg.Logger.Info("訪問者数の行がすでに存在する", "date", d.Date)
	}
	return true
}
