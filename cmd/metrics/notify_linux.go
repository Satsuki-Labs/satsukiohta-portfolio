package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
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
	if err := c.script(ctx, diskMessage(high, time.Now(), d.percent, d.freeGiB), c.notify); err != nil {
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

func (c config) script(ctx context.Context, body, path string, args ...string) error {
	cmd := exec.Command(path, args...)
	cmd.Stdin = strings.NewReader(body)
	cmd.Stderr = os.Stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case err := <-done:
		if err != nil {
			return fmt.Errorf("%s %v: %w", path, args, err)
		}
		return nil
	case <-ctx.Done():
	}
	// 先に SIGTERM を送り、認証キーの入った一時ファイルをスクリプトの trap に消させる。
	group := -cmd.Process.Pid
	alive := syscall.Kill(group, syscall.SIGTERM) == nil
	for end := time.Now().Add(c.killGrace); alive && time.Now().Before(end); {
		time.Sleep(20 * time.Millisecond)
		alive = syscall.Kill(group, 0) == nil
	}
	if alive {
		syscall.Kill(group, syscall.SIGKILL)
	}
	<-done
	return fmt.Errorf("%s %v: 時間内に終わらないため停止しました: %w", path, args, ctx.Err())
}
