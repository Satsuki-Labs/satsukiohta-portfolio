package main

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"time"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/job"
)

// 80% の前後で動くたびに通知しないよう、下回ったと判定する値を低くする。
const (
	diskHigh = 80
	diskLow  = 75
)

func (c config) alertDisk(ctx context.Context, s state, d diskUsage) error {
	high := !s.DiskAlerted && d.percent >= diskHigh
	if !high && !(s.DiskAlerted && d.percent < diskLow) {
		return nil
	}
	if err := job.Script(ctx, c.killGrace, diskMessage(high, time.Now(), d.percent, d.freeGiB), c.notify); err != nil {
		return err
	}
	s.DiskAlerted = high
	return c.save(s)
}

// removeLeftovers は、前回の実行が強制終了したときに残る、認証キーの入った一時ファイルを消す。
// 状態ファイルを残すため、systemd はこのディレクトリを片付けない。
func (c config) removeLeftovers() error {
	var errs []error
	for _, name := range []string{"portfolio-notify.*", "portfolio-ping.*"} {
		files, err := filepath.Glob(filepath.Join(filepath.Dir(c.state), name))
		errs = append(errs, err)
		for _, file := range files {
			errs = append(errs, os.Remove(file))
		}
	}
	return errors.Join(errs...)
}
