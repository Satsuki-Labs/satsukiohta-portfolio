package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

func (c config) insert(ctx context.Context, cpu, memory, disk, load float64) error {
	ctx, cancel := context.WithTimeout(ctx, c.dbTimeout)
	defer cancel()
	db, err := c.connect(ctx)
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

func (c config) connect(ctx context.Context) (*pgx.Conn, error) {
	for {
		db, err := pgx.Connect(ctx, c.dsn)
		if err == nil {
			return db, nil
		}
		select {
		case <-ctx.Done():
			return nil, err
		case <-time.After(c.retry):
		}
	}
}
