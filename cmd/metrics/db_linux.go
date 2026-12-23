package main

import (
	"context"
	"errors"
	"fmt"
	"log"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/job"
	"github.com/jackc/pgx/v5/pgconn"
)

func (c config) insert(ctx context.Context, cpu, memory, disk, load float64) error {
	ctx, cancel := context.WithTimeout(ctx, c.dbTimeout)
	defer cancel()
	db, err := job.Connect(ctx, c.dsn, c.retry)
	if err != nil {
		return fmt.Errorf("DB 接続: %w", err)
	}
	defer db.Close(ctx)
	// 追加できたのに応答を受け取れなかった場合と区別できないため、リトライしない。
	_, err = db.Exec(ctx, `INSERT INTO resource_usage_samples(cpu_percent,memory_percent,disk_percent,load_average)
 VALUES ($1,$2,$3,$4)`, cpu, memory, disk, load)
	var pgErr *pgconn.PgError
	if errors.As(err, &pgErr) && pgErr.Code == "23505" {
		log.Print("同じ分の行がすでにあるため、追加しませんでした")
		return nil
	}
	if err != nil {
		return fmt.Errorf("使用率の追加: %w", err)
	}
	return nil
}
