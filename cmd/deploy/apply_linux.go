package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
)

const unfinished = `
 FROM deploys s
 WHERE s.event='started'
 AND NOT EXISTS (SELECT 1 FROM deploys e WHERE e.started_deploy_id=s.deploy_id)`

// 修正版を配置できる段階まで、復旧中の started は残します。
func (j *job) begin(ctx context.Context, s *deployState) error {
	var previous *string
	if s.Previous != nil {
		if m := versionPattern.FindStringSubmatch(filepath.Base(*s.Previous)); m != nil {
			previous = &m[2]
		}
	}
	sha := versionPattern.FindStringSubmatch(s.Target)[2]
	return pgx.BeginFunc(ctx, j.db, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, "INSERT INTO deploys(event,started_deploy_id) SELECT 'failed',s.deploy_id"+unfinished); err != nil {
			return err
		}
		return tx.QueryRow(ctx, `INSERT INTO deploys(event,previous_version,new_version)
 VALUES ('started',$1,$2) RETURNING deploy_id`, previous, sha).Scan(&s.ID)
	})
}

func (j *job) apply(ctx context.Context, target, tmp string) (string, error) {
	previous, err := j.current()
	if err != nil {
		return "", err
	}
	s := &deployState{Target: target, Previous: previous, Phase: "applying", Manual: tmp == ""}
	if err := j.begin(ctx, s); err != nil {
		return "", err
	}
	j.unavailable, j.stalled = false, false
	if err := j.save(s); err != nil {
		return "", err
	}
	if !s.Manual {
		if err := syncTree(ctx, tmp); err != nil {
			return "", err
		}
		if err := os.Rename(tmp, j.releasePath(target)); err != nil {
			return "", err
		}
		if err := syncPath(j.releasePath("")); err != nil {
			return "", err
		}
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if err := j.switchLink(j.releasePath(target)); err != nil {
		return "", err
	}
	return j.resume(ctx)
}

func syncTree(ctx context.Context, dir string) error {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, e := range entries {
		if err := ctx.Err(); err != nil {
			return err
		}
		path := filepath.Join(dir, e.Name())
		if e.IsDir() {
			err = syncTree(ctx, path)
		} else {
			err = syncPath(path)
		}
		if err != nil {
			return err
		}
	}
	return syncPath(dir)
}

func (j *job) recover(ctx context.Context) error {
	s := j.state
	var id int64
	pending, switched := false, true
	if s != nil {
		id = s.ID
		if err := j.db.QueryRow(ctx, "SELECT EXISTS(SELECT 1"+unfinished+" AND s.deploy_id=$1)", id).Scan(&pending); err != nil {
			return err
		}
	}
	if pending && s.Phase == "applying" {
		current, err := j.current()
		if err != nil {
			return err
		}
		target := j.releasePath(s.Target)
		switched = current != nil && *current == target
		if !switched && !s.Manual {
			if err := os.RemoveAll(target); err != nil {
				return err
			}
			if err := syncPath(j.releasePath("")); err != nil {
				return err
			}
		}
	}
	var orphan bool
	if err := j.db.QueryRow(ctx, "SELECT EXISTS(SELECT 1"+unfinished+" AND s.deploy_id<>$1)", id).Scan(&orphan); err != nil {
		return err
	}
	if s == nil && !orphan {
		return nil
	}
	if !pending || !switched {
		// 復旧待ちの間に始めた適用が中断すると、API が止まっているか、別のバージョンのまま残ることがあります。
		// 応答だけではバージョンを区別できないため、記録を片付ける前に必ず再起動します。
		ready, err := j.restartCurrent(ctx)
		if err != nil {
			return err
		}
		if !ready {
			j.stalled = true
			return nil
		}
	}
	if s != nil && !pending {
		if err := j.clear(); err != nil {
			return err
		}
	}
	// 状態ファイルと対応しない開始行は、切り替え前の中断として片付けます。
	if _, err := j.db.Exec(ctx, "INSERT INTO deploys(event,started_deploy_id) SELECT 'failed',s.deploy_id"+unfinished+" AND s.deploy_id<>$1", id); err != nil {
		return err
	}
	if !pending {
		return nil
	}
	if !switched {
		return j.finish(ctx, "failed")
	}
	_, err := j.resume(ctx)
	return err
}

// まだ何も配置していないときは成功とみなします。
func (j *job) restartCurrent(ctx context.Context) (bool, error) {
	current, err := j.current()
	if err != nil || current == nil {
		return err == nil, err
	}
	err = j.restart(ctx)
	if ctx.Err() != nil {
		return false, ctx.Err()
	}
	if errors.Is(err, errStopping) {
		return false, err
	}
	if err != nil {
		log.Printf("使用中のバージョンの起動確認に失敗しました: %v", err)
	}
	return err == nil, nil
}

func (j *job) resume(ctx context.Context) (string, error) {
	s := j.state
	if s.Phase == "applying" {
		err := j.restart(ctx)
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		if err == nil {
			return "succeeded", j.finish(ctx, "succeeded")
		}
		if errors.Is(err, errStopping) {
			return "", err
		}
		log.Printf("%s の起動確認に失敗しました: %v", s.Target, err)
		if s.Previous == nil {
			j.unavailable = true
			return "戻り先なし", nil
		}
		s.Phase = "rolling_back"
		if err := j.save(s); err != nil {
			return "", err
		}
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if err := j.switchLink(*s.Previous); err != nil {
		return "", err
	}
	err := j.restart(ctx)
	if ctx.Err() != nil {
		return "", ctx.Err()
	}
	if errors.Is(err, errStopping) {
		return "", err
	}
	if err != nil {
		log.Printf("戻り先の起動確認に失敗しました: %v", err)
		j.unavailable = true
		return "復旧待ち", nil
	}
	return "rolled_back", j.finish(ctx, "rolled_back")
}

func (j *job) finish(ctx context.Context, event string) error {
	s := j.state
	// 終了の記録だけが電源断後に残らないよう、先にリンクを永続化します。
	if err := syncPath(j.root); err != nil {
		return err
	}
	if _, err := j.db.Exec(ctx, "INSERT INTO deploys(event,started_deploy_id) VALUES ($1,$2)", event, s.ID); err != nil {
		return err
	}
	log.Printf("%s: %s", s.Target, event)
	if err := j.clear(); err != nil {
		return err
	}
	// 手動で戻す先を消さないよう、整理は自動の実行だけで行います。
	if event == "succeeded" && !s.Manual && !j.manual {
		if err := j.prune(ctx); err != nil {
			log.Printf("古いバージョンの整理に失敗しました: %v", err)
		}
	}
	return nil
}

func (j *job) prune(ctx context.Context) error {
	rows, err := j.db.Query(ctx, `SELECT s.new_version FROM deploys e
 JOIN deploys s ON s.deploy_id=e.started_deploy_id WHERE e.event='succeeded'
 GROUP BY s.new_version ORDER BY max(e.deploy_id) DESC LIMIT 3`)
	if err != nil {
		return err
	}
	keep, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil {
		return err
	}
	versions, err := j.versions()
	if err != nil {
		return err
	}
	for _, v := range versions {
		if !slices.Contains(keep, v.sha) {
			if err := os.RemoveAll(j.releasePath(v.name)); err != nil {
				log.Printf("古いバージョンを削除できません: %v", err)
			}
		}
	}
	return nil
}

func (j *job) command(ctx context.Context, body, path string, args ...string) error {
	cmd := exec.CommandContext(ctx, path, args...)
	cmd.Stdin = strings.NewReader(body)
	cmd.Stderr = os.Stderr
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("%s %v: %w", path, args, err)
	}
	return nil
}

func noRedirect(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }

var errStopping = errors.New("VM の停止中のため、次の回に続けます")

func (j *job) restart(ctx context.Context) error {
	err := j.tryRestart(ctx)
	if err == nil || ctx.Err() != nil {
		return err
	}
	// VM の停止が始まると API の再起動は拒否されます。リリースの不具合とは区別します。
	// 稼働中でも degraded などでは終了コードが 0 にならないため、出力だけで判断します。
	out, _ := exec.CommandContext(ctx, j.systemctl, "is-system-running").Output()
	switch strings.TrimSpace(string(out)) {
	case "", "stopping", "offline", "unknown":
		return errors.Join(errStopping, err)
	}
	return err
}

func (j *job) tryRestart(ctx context.Context) error {
	for _, verb := range []string{"reset-failed", "restart"} {
		if err := j.command(ctx, "", j.systemctl, "--no-ask-password", verb, "portfolio-api.service"); err != nil {
			return err
		}
	}
	return j.waitHealthy(ctx)
}

func (j *job) waitHealthy(ctx context.Context) error {
	probe, cancel := context.WithTimeout(ctx, j.healthTimeout)
	defer cancel()
	client := &http.Client{Timeout: j.probeTimeout, CheckRedirect: noRedirect,
		Transport: &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", j.socket)
		}}}
	ticker := time.NewTicker(j.interval)
	defer ticker.Stop()
	for {
		req, err := http.NewRequestWithContext(probe, http.MethodGet, "http://localhost/api/health", nil)
		if err != nil {
			return err
		}
		resp, err := client.Do(req)
		if err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return nil
			}
		}
		select {
		case <-probe.Done():
			return errors.New("/api/health が時間内に 200 を返しませんでした")
		case <-ticker.C:
		}
	}
}
