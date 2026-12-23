// Package job は定期実行するジョブの共通処理を提供する。
package job

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"
)

// Connect は、接続に成功するか期限を過ぎるまでリトライする。
func Connect(ctx context.Context, dsn string, retry time.Duration) (*pgx.Conn, error) {
	for {
		db, err := pgx.Connect(ctx, dsn)
		if err == nil {
			return db, nil
		}
		select {
		case <-ctx.Done():
			return nil, err
		case <-time.After(retry):
		}
	}
}
