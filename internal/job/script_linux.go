package job

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"time"
)

// Script はスクリプトを子プロセスとして実行し、期限を過ぎたらプロセスグループごと停止する。
func Script(ctx context.Context, killGrace time.Duration, body, path string, args ...string) error {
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
	for end := time.Now().Add(killGrace); alive && time.Now().Before(end); {
		time.Sleep(20 * time.Millisecond)
		alive = syscall.Kill(group, 0) == nil
	}
	if alive {
		syscall.Kill(group, syscall.SIGKILL)
	}
	<-done
	return fmt.Errorf("%s %v: 時間内に終わらないため停止しました: %w", path, args, ctx.Err())
}
