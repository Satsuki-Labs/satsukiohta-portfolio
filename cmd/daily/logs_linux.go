package main

import (
	"bufio"
	"context"
	"errors"
	"io"
	"log"
	"time"

	"github.com/jackc/pgx/v5"
)

const (
	maxLineBytes    = 256 << 10
	maxInvalidLines = 10
)

type block struct{ layer, portGroup string }

// logCounts は、1 日分のログから数えた件数。
type logCounts struct {
	durations map[int64]int
	blocks    map[block]int
	invalid   int
	older     bool // 対象日より前の記録が残っているか
}

func newLogCounts() logCounts {
	return logCounts{durations: map[int64]int{}, blocks: map[block]int{}}
}

func logError(err error) error {
	if err == nil || errors.Is(err, context.DeadlineExceeded) {
		return err
	}
	return &codedError{"log_error", err}
}

// dayCounts は、1 日分の件数。
type dayCounts interface {
	save(context.Context, pgx.Tx, int64, time.Time) error
}

// limitedTask は、全対象日の読み取りや取得を、合わせて limit 以内に制限する。
func limitedTask(name string, first time.Time, limit time.Duration, count func(context.Context, time.Time) (dayCounts, error)) task {
	var deadline time.Time
	return task{name, first, func(ctx context.Context, tx pgx.Tx, id int64, date time.Time) error {
		if deadline.IsZero() {
			deadline = time.Now().Add(limit)
		}
		// 期限を過ぎても失敗の履歴を保存できるよう、DB の操作には元の ctx を使う。
		readCtx, cancel := context.WithDeadline(ctx, deadline)
		defer cancel()
		n, err := count(readCtx, date)
		if err != nil {
			return err
		}
		return n.save(ctx, tx, id, date)
	}}
}

func logTask(name string, first time.Time, limit time.Duration, count func(context.Context, time.Time) (logCounts, error)) task {
	return limitedTask(name, first, limit, func(ctx context.Context, date time.Time) (dayCounts, error) {
		n, err := count(ctx, date)
		if err != nil {
			return nil, logError(err)
		}
		if n.invalid > 0 {
			log.Printf("%s %s: 形式に合わない行が %d 行あります", name, date.Format(time.DateOnly), n.invalid)
		}
		if n.invalid > maxInvalidLines {
			return nil, &codedError{"invalid_log", errors.New("形式に合わない行が上限を超えました")}
		}
		if !n.older {
			return nil, &codedError{"log_missing", errors.New("対象日より前の記録がログに残っていません")}
		}
		return n, nil
	})
}

func (n logCounts) save(ctx context.Context, tx pgx.Tx, id int64, date time.Time) error {
	for from, count := range n.durations {
		_, err := tx.Exec(ctx, `INSERT INTO nginx_request_duration_counts
 (target_date,duration_from_ms,request_count,daily_job_run_id) VALUES ($1,$2,$3,$4)`, date, from, count, id)
		if err != nil {
			return dbError(err)
		}
	}
	for b, count := range n.blocks {
		_, err := tx.Exec(ctx, `INSERT INTO server_block_counts
 (target_date,defense_layer,destination_port_group,block_count,daily_job_run_id) VALUES ($1,$2,$3,$4,$5)`,
			date, b.layer, b.portGroup, count, id)
		if err != nil {
			return dbError(err)
		}
	}
	return nil
}

// eachLine は、r を 1 行ずつ fn に渡す。maxLineBytes を超えた行は、内容の代わりに nil を渡す。
func eachLine(ctx context.Context, r io.Reader, fn func([]byte)) error {
	br := bufio.NewReaderSize(r, maxLineBytes)
	long := false
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		line, err := br.ReadSlice('\n')
		if err == bufio.ErrBufferFull {
			long = true
			continue
		}
		if err != nil && err != io.EOF {
			return err
		}
		if long {
			fn(nil)
		} else if len(line) > 0 {
			fn(line)
		}
		if err == io.EOF {
			return nil
		}
		long = false
	}
}
