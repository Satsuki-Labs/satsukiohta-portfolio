package main

import (
	"context"
	_ "embed"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
)

const resourceUsageTask = "resource_usage"

//go:embed resource_usage.sql
var resourceUsageSQL string

func collectResourceUsage(ctx context.Context, tx pgx.Tx, id int64, date time.Time) error {
	_, err := tx.Exec(ctx, resourceUsageSQL, date, date, date.Add(day), id)
	return dbError(err)
}

func (b *batch) deleteResourceUsageSamples(ctx context.Context) error {
	// 30 日前の日は、日付を指定して取り込めるため残す。
	_, err := b.db.Exec(ctx, `DELETE FROM resource_usage_samples WHERE sampled_at < $1
 AND (sampled_at AT TIME ZONE 'Asia/Tokyo')::date IN (SELECT target_date FROM daily_resource_usage)`, b.today.Add(-30*day))
	if err != nil {
		return fmt.Errorf("使用率の生データの削除: %w", err)
	}
	return nil
}
