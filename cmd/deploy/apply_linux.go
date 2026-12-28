package main

import (
	"context"
	"errors"
	"fmt"
	"log"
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

// 未完了の開始の行は、次のデプロイの開始を記録するときに、同じトランザクションで failed にする。
// 先に failed にすると、ダウンロードや照合に失敗したときに復旧を続けられない。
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
	source := tmp
	if s.Manual {
		source = j.releasePath(target)
	}
	// 開始を記録した後に失敗すると、次回の実行のたびに API の再起動と通知を繰り返すため、先に配置する。
	if err := j.installAssets(ctx, source); err != nil {
		return "", fmt.Errorf("site/_astro/ の配置: %w", err)
	}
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
	current, err := j.current()
	if err != nil {
		return err
	}
	if s := j.state; s != nil {
		var started, ended bool
		if err := j.db.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM deploys WHERE deploy_id=$1 AND event='started'),
 EXISTS(SELECT 1 FROM deploys WHERE started_deploy_id=$1)`, s.ID).Scan(&started, &ended); err != nil {
			return err
		}
		// DB だけを以前の状態に復元すると起こる。どちらが正しいか判断できないため、何も変えずに終了する。
		if !started {
			return errors.New("deploy-state.json に対応する開始の行が deploys テーブルにありません。infra/server/deploy/README.md の「DB だけを復元した場合」に従って確認してください")
		}
		if !ended {
			target := j.releasePath(s.Target)
			if s.Phase == "rolling_back" || current != nil && *current == target {
				_, err := j.resume(ctx)
				return err
			}
			if !s.Manual {
				if err := os.RemoveAll(target); err != nil {
					return err
				}
				if err := syncPath(j.releasePath("")); err != nil {
					return err
				}
			}
		}
	}
	var interrupted bool
	if err := j.db.QueryRow(ctx, "SELECT EXISTS(SELECT 1"+unfinished+")").Scan(&interrupted); err != nil {
		return err
	}
	if !interrupted {
		return j.clear()
	}
	// ここに残るのは、切り替え前に中断したデプロイ。復旧待ちの間に始めたものなら、API が止まっているか、
	// 別のバージョンのまま残っていることがある。応答だけではバージョンを区別できないため、必ず再起動する。
	event := "failed"
	if current != nil {
		ready, err := j.restartCurrent(ctx)
		if err != nil {
			return err
		}
		if !ready {
			j.stalled = true
			return nil
		}
		// 前のバージョンの起動を確かめたので、復旧したことが通知される rolled_back にする。
		event = "rolled_back"
	}
	if err := syncPath(j.root); err != nil {
		return err
	}
	if _, err := j.db.Exec(ctx, "INSERT INTO deploys(event,started_deploy_id) SELECT $1,s.deploy_id"+unfinished, event); err != nil {
		return err
	}
	log.Printf("中断したデプロイを終了扱いにしました (%s)", event)
	return j.clear()
}

func (j *job) restartCurrent(ctx context.Context) (bool, error) {
	err := j.restart(ctx)
	if ctx.Err() != nil {
		return false, ctx.Err()
	}
	if errors.Is(err, errInterrupted) {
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
		if errors.Is(err, errInterrupted) {
			return "", err
		}
		log.Printf("%s の起動確認に失敗しました: %v", s.Target, err)
		if s.Previous == nil {
			j.unavailable = true
			if err := j.logFailure(); err != nil {
				return "戻り先なし", err
			}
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
	if errors.Is(err, errInterrupted) {
		return "", err
	}
	if err != nil {
		log.Printf("戻り先の起動確認に失敗しました: %v", err)
		j.unavailable = true
		if err := j.logFailure(); err != nil {
			return "復旧待ち", err
		}
		return "復旧待ち", nil
	}
	return "rolled_back", j.finish(ctx, "rolled_back")
}

// 手動の実行は journal に残らず送信対象外のため、定期実行が 1 回だけ failed を出す。
func (j *job) logFailure() error {
	if j.manual || j.state.FailureLogged {
		return nil
	}
	log.Printf("%s: failed", j.state.Target)
	j.state.FailureLogged = true
	return j.save(j.state)
}

func (j *job) finish(ctx context.Context, event string) error {
	s := j.state
	// 終了の記録だけが電源断後に残らないよう、先にリンクを永続化する。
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
	// 手動で戻す先を消さないよう、古いバージョンの削除は自動の実行だけで行う。
	if event == "succeeded" && !s.Manual && !j.manual {
		if err := j.prune(ctx); err != nil {
			log.Printf("古いバージョンの削除に失敗しました: %v", err)
		}
		if err := j.pruneAssets(); err != nil {
			log.Printf("使われなくなった静的ファイルの削除に失敗しました: %v", err)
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

var errInterrupted = errors.New("VM か Nginx が停止しているため、次回以降の実行で再開します")

func (j *job) restart(ctx context.Context) error {
	err := j.tryRestart(ctx)
	if err == nil || ctx.Err() != nil {
		return err
	}
	// VM の停止が始まると API の再起動は拒否される。リリースの不具合とは区別する。
	// 稼働中でも degraded などでは終了コードが 0 にならないため、出力だけで判断する。
	out, _ := exec.CommandContext(ctx, j.systemctl, "is-system-running").Output()
	switch strings.TrimSpace(string(out)) {
	case "", "stopping", "offline", "unknown":
		return errors.Join(errInterrupted, err)
	}
	// 実行の最初に確かめた後で Nginx が止まった場合も、リリースの不具合とは区別する。
	if nginxErr := j.checkNginx(ctx); nginxErr != nil {
		return errors.Join(errInterrupted, err, nginxErr)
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
	commit, err := j.siteCommit()
	if err != nil {
		return err
	}
	probe, cancel := context.WithTimeout(ctx, j.healthTimeout)
	defer cancel()
	ticker := time.NewTicker(j.interval)
	defer ticker.Stop()
	var last error
	for {
		err := j.checkHealthy(probe, commit)
		if err == nil {
			return nil
		}
		// 時間切れで中断した確認の結果より、その前の失敗の理由を残す。
		if last == nil || probe.Err() == nil {
			last = err
		}
		select {
		case <-probe.Done():
			return fmt.Errorf("時間内に起動を確認できませんでした: %w", last)
		case <-ticker.C:
		}
	}
}

func (j *job) checkHealthy(ctx context.Context, commit string) error {
	status, _, err := j.socketGet(ctx, j.socket, "/api/health")
	if err != nil {
		return err
	}
	if status != http.StatusOK {
		return fmt.Errorf("/api/health: HTTP %d", status)
	}
	if commit == "" {
		return nil
	}
	return j.checkPage(ctx, commit)
}
