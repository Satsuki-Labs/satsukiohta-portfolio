package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"time"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/job"
	"github.com/jackc/pgx/v5"
)

func (b *batch) connect(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, b.dbTimeout)
	defer cancel()
	db, err := job.Connect(ctx, b.dsn, b.retry)
	if err != nil {
		return err
	}
	var locked bool
	err = db.QueryRow(ctx, "SELECT pg_try_advisory_lock(hashtext('portfolio-daily'))").Scan(&locked)
	if err != nil || !locked {
		db.Close(ctx)
		if err != nil {
			return err
		}
		return errors.New("ほかの日次ジョブが実行中です")
	}
	b.db = db
	return nil
}

func (b *batch) findExpired(ctx context.Context, t task) error {
	rows, err := b.db.Query(ctx, `SELECT $2::date + i AS d
 FROM generate_series(0, $3::date - $2::date - 1) AS i
 WHERE NOT EXISTS (SELECT FROM daily_job_runs
 WHERE task=$1 AND target_date=$2::date+i AND (event='succeeded' OR failure_reason='expired'))
 ORDER BY d`, t.name, t.firstDate, b.today.Add(-7*day))
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var d time.Time
		if err := rows.Scan(&d); err != nil {
			return err
		}
		b.expired = append(b.expired, targetDay{t.name, time.Date(d.Year(), d.Month(), d.Day(), 0, 0, 0, 0, jst)})
	}
	return rows.Err()
}

func dbError(err error) error {
	if err == nil {
		return nil
	}
	return &codedError{"db_error", err}
}

func (b *batch) process(ctx context.Context, t task, date time.Time) error {
	var id int64
	err := b.db.QueryRow(ctx, `INSERT INTO daily_job_runs(task,target_date,event,job_version)
 SELECT $1,$2,'started',$3 WHERE NOT EXISTS (
 SELECT FROM daily_job_runs WHERE task=$1 AND target_date=$2 AND event='succeeded')
 RETURNING daily_job_run_id`, t.name, date, b.version).Scan(&id)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil
	}
	if err != nil {
		return err
	}

	b.pendingStatus = nil
	err = b.importDay(ctx, t, id, date)
	if err != nil {
		log.Printf("%s %s: %s", t.name, date.Format(time.DateOnly), oneLine(err))
		// COMMIT の応答が失われた場合は再接続し、同じ開始行に成功が記録されていれば失敗を追加しない。
		if b.db.IsClosed() {
			if err := b.connect(ctx); err != nil {
				return err
			}
		}
		code := reason(err)
		tag, err := b.db.Exec(ctx, `INSERT INTO daily_job_runs(task,target_date,event,started_run_id,failure_reason)
 VALUES ($1,$2,'failed',$3,$4) ON CONFLICT (started_run_id) DO NOTHING`, t.name, date, id, code)
		if err != nil {
			return err
		}
		if tag.RowsAffected() == 1 {
			b.failures = append(b.failures, failure{targetDay{t.name, date}, code})
			return nil
		}
		var succeeded bool
		if err := b.db.QueryRow(ctx, "SELECT event='succeeded' FROM daily_job_runs WHERE started_run_id=$1", id).Scan(&succeeded); err != nil {
			return err
		}
		if !succeeded {
			return fmt.Errorf("開始 ID %d の終了履歴が不正です", id)
		}
	}
	for _, line := range b.pendingStatus {
		log.Print(line)
	}
	b.statusLines = append(b.statusLines, b.pendingStatus...)
	log.Printf("%s %s", t.name, date.Format(time.DateOnly))
	return nil
}

func (b *batch) importDay(ctx context.Context, t task, id int64, date time.Time) error {
	tx, err := b.db.Begin(ctx)
	if err != nil {
		return dbError(err)
	}
	defer tx.Rollback(ctx)
	if err := t.run(ctx, tx, id, date); err != nil {
		return err
	}
	_, err = tx.Exec(ctx, `INSERT INTO daily_job_runs(task,target_date,event,started_run_id)
 VALUES ($1,$2,'succeeded',$3)`, t.name, date, id)
	if err != nil {
		return dbError(err)
	}
	return dbError(tx.Commit(ctx))
}
