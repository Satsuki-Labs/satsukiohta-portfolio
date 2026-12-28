package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const (
	stagedPrefix        = ".staged-"
	backupReuseWindow   = 24 * time.Hour
	backupRetryCooldown = 6 * time.Hour
)

type migrationState struct {
	Target              string     `json:"target"`
	BackupSucceededAt   *time.Time `json:"backup_succeeded_at,omitempty"`
	BackupFailedAt      *time.Time `json:"backup_failed_at,omitempty"`
	ConsecutiveFailures int        `json:"consecutive_failures"`
	Alerted             bool       `json:"alerted"`
}

type migrationAlert struct {
	state  *migrationState
	latest manifest
	reason string
}

type migrationError struct {
	err       error
	countable bool
	reason    string
}

func (e *migrationError) Error() string { return e.err.Error() }
func (e *migrationError) Unwrap() error { return e.err }

type unitBackupStatus struct {
	result   string
	exitCode string
	exitAt   time.Time
}

func (j *job) currentTime() time.Time {
	if j.now != nil {
		return j.now()
	}
	return time.Now()
}

func (j *job) stagedPath(target string) string {
	return j.releasePath(stagedPrefix + target)
}

func (j *job) migrationStatePath() string {
	return filepath.Join(j.root, "migration-state.json")
}

func (j *job) currentMigration(ctx context.Context) (int64, error) {
	var migration int64
	err := j.db.QueryRow(ctx, "SELECT COALESCE(max(migration_number),0) FROM schema_migrations").Scan(&migration)
	return migration, err
}

func parseMigrationState(b []byte) (*migrationState, error) {
	var s migrationState
	if err := json.Unmarshal(b, &s); err != nil {
		return nil, err
	}
	if !versionPattern.MatchString(s.Target) || s.ConsecutiveFailures < 0 {
		return nil, errors.New("migration-state.json の形式が不正です")
	}
	return &s, nil
}

func (j *job) loadMigrationState(target string) *migrationState {
	b, err := os.ReadFile(j.migrationStatePath())
	if errors.Is(err, os.ErrNotExist) {
		return &migrationState{Target: target}
	}
	if err != nil {
		log.Printf("migration-state.json を読み込めないため初期状態から始めます: %v", err)
		return &migrationState{Target: target}
	}
	s, err := parseMigrationState(b)
	if err != nil {
		log.Printf("migration-state.json の内容が不正なため初期状態から始めます: %v", err)
		return &migrationState{Target: target}
	}
	if s.Target != target {
		return &migrationState{Target: target}
	}
	return s
}

func (j *job) saveMigrationState(s *migrationState) error {
	b, err := json.Marshal(s)
	if err != nil {
		return err
	}
	return atomicWrite(j.migrationStatePath(), b)
}

func (j *job) clearMigrationState() error {
	err := os.Remove(j.migrationStatePath())
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	return syncPath(j.root)
}

// supersededBy は、name（<番号>-<SHA>）が公開中のリリースに置き換えられたかを返す。
// GitHub Pages の CDN は、公開の後もしばらく古い latest.json を返すことがある。
// 公開中より番号が大きいものは、処理中のリリースなので置き換えられたとみなさない。
func supersededBy(name, target string, release int64) bool {
	if name == target {
		return false
	}
	number, _, _ := strings.Cut(name, "-")
	n, err := strconv.ParseInt(number, 10, 64)
	return err != nil || n <= release
}

// cleanupOtherStaged は、公開中のリリースに置き換えられた .staged-* と migration-state.json を削除する。
func (j *job) cleanupOtherStaged(target string, release int64) error {
	entries, err := os.ReadDir(j.releasePath(""))
	if err != nil {
		return err
	}
	removed := false
	for _, entry := range entries {
		name := entry.Name()
		if staged, ok := strings.CutPrefix(name, stagedPrefix); ok && supersededBy(staged, target, release) {
			if err := os.RemoveAll(j.releasePath(name)); err != nil {
				return err
			}
			removed = true
		}
	}
	if removed {
		if err := syncPath(j.releasePath("")); err != nil {
			return err
		}
	}
	b, err := os.ReadFile(j.migrationStatePath())
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		log.Printf("migration-state.json を読み込めないため削除します: %v", err)
		return j.clearMigrationState()
	}
	s, err := parseMigrationState(b)
	if err != nil {
		log.Printf("migration-state.json の内容が不正なため削除します: %v", err)
		return j.clearMigrationState()
	}
	if supersededBy(s.Target, target, release) {
		return j.clearMigrationState()
	}
	return nil
}

// prepareRelease は、ステージ済みのディレクトリがあればそれを返し、なければダウンロードと検証を行う。
func (j *job) prepareRelease(ctx context.Context, latest manifest, target string) (string, bool, func(), error) {
	staged := j.stagedPath(target)
	info, err := os.Lstat(staged)
	if err == nil {
		if info.IsDir() {
			return staged, true, func() {}, nil
		}
		if err := os.Remove(staged); err != nil {
			return "", false, func() {}, err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", false, func() {}, err
	}

	tmp, err := os.MkdirTemp(j.releasePath(""), ".tmp-")
	if err != nil {
		return "", false, func() {}, err
	}
	cleanup := func() { _ = os.RemoveAll(tmp) }
	if err := j.download(ctx, latest, tmp); err != nil {
		cleanup()
		return "", false, func() {}, err
	}
	if info, err := os.Stat(filepath.Join(tmp, "site", "index.html")); err != nil {
		cleanup()
		return "", false, func() {}, fmt.Errorf("アーカイブのページを確認できません: %w", err)
	} else if !info.Mode().IsRegular() {
		cleanup()
		return "", false, func() {}, errors.New("アーカイブの site/index.html が通常ファイルではありません")
	}
	return tmp, false, cleanup, nil
}

// stageRelease は、検証済みの一時ディレクトリを .staged-<番号>-<SHA> に移動して残す。
func (j *job) stageRelease(ctx context.Context, tmp, target string) (string, error) {
	staged := j.stagedPath(target)
	if err := syncTree(ctx, tmp); err != nil {
		return "", err
	}
	if err := os.Rename(tmp, staged); err != nil {
		return "", err
	}
	if err := syncPath(j.releasePath("")); err != nil {
		return "", err
	}
	return staged, nil
}

func (j *job) backupStatus(ctx context.Context) (unitBackupStatus, error) {
	out, err := exec.CommandContext(ctx, j.systemctl,
		"show", "portfolio-backup.service",
		"-p", "Result", "-p", "ExecMainStatus", "-p", "ExecMainExitTimestamp",
		"--timestamp=unix").Output()
	if err != nil {
		return unitBackupStatus{}, err
	}
	return parseBackupStatus(string(out)), nil
}

func parseBackupStatus(out string) unitBackupStatus {
	var st unitBackupStatus
	for _, line := range strings.Split(out, "\n") {
		line = strings.TrimSpace(line)
		if k, v, ok := strings.Cut(line, "="); ok {
			switch k {
			case "Result":
				st.result = v
			case "ExecMainStatus":
				st.exitCode = v
			case "ExecMainExitTimestamp":
				if strings.HasPrefix(v, "@") {
					if sec, err := strconv.ParseInt(v[1:], 10, 64); err == nil && sec > 0 {
						st.exitAt = time.Unix(sec, 0).UTC()
					}
				}
			}
		}
	}
	return st
}

func (j *job) ensureBackup(ctx context.Context, s *migrationState) error {
	now := j.currentTime().UTC()
	if s.BackupSucceededAt != nil {
		elapsed := now.Sub(*s.BackupSucceededAt)
		if elapsed >= 0 && elapsed < backupReuseWindow {
			return nil
		}
	}
	if s.BackupFailedAt != nil {
		elapsed := now.Sub(*s.BackupFailedAt)
		if elapsed >= 0 && elapsed < backupRetryCooldown {
			st, err := j.backupStatus(ctx)
			if ctx.Err() != nil {
				return ctx.Err()
			}
			// systemctl reset-failed は、失敗した実行の Result も success に戻すため、終了コードも確かめる。
			if err == nil && st.result == "success" && st.exitCode == "0" && !st.exitAt.IsZero() &&
				st.exitAt.Unix() >= s.BackupFailedAt.Unix() &&
				now.Sub(st.exitAt) < backupReuseWindow {
				t := st.exitAt.UTC()
				s.BackupSucceededAt = &t
				s.BackupFailedAt = nil
				return j.saveMigrationState(s)
			}
			jst := time.FixedZone("JST", 9*3600)
			return &migrationError{
				err: fmt.Errorf("前回のバックアップ失敗から 6 時間経過していないためバックアップを省略します（失敗時刻: %s）",
					s.BackupFailedAt.In(jst).Format("2006-01-02 15:04:05 MST")),
				countable: false,
			}
		}
	}

	before, _ := j.backupStatus(ctx)
	err := j.command(ctx, "", j.systemctl, "--no-ask-password", "start", "portfolio-backup.service")
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if err == nil {
		t := j.currentTime().UTC()
		s.BackupSucceededAt = &t
		s.BackupFailedAt = nil
		return j.saveMigrationState(s)
	}

	st, stErr := j.backupStatus(ctx)
	if ctx.Err() != nil {
		return ctx.Err()
	}
	// 終了時刻が変わっていなければ、バックアップは動いていない（ユニットが未配置、polkit の拒否など）。
	if stErr != nil || st.result == "success" || st.exitAt.Equal(before.exitAt) {
		return &migrationError{
			err:       fmt.Errorf("バックアップのユニットを開始できませんでした: %w", err),
			countable: true,
			reason:    "バックアップのユニットを開始できませんでした",
		}
	}
	t := j.currentTime().UTC()
	s.BackupFailedAt = &t
	if saveErr := j.saveMigrationState(s); saveErr != nil {
		return errors.Join(err, saveErr)
	}
	return &migrationError{
		err:       fmt.Errorf("バックアップに失敗しました (Result=%s): %w", st.result, err),
		countable: false,
	}
}

func (j *job) execMigrateScript(ctx context.Context, migDir string) error {
	cmd := exec.CommandContext(ctx, j.migrate, "--dir", migDir)
	cmd.Stdout = os.Stderr
	cmd.Stderr = os.Stderr
	err := cmd.Run()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if err != nil {
		return &migrationError{
			err:       fmt.Errorf("マイグレーションの適用に失敗しました: %w", err),
			countable: true,
			reason:    "マイグレーション SQL の適用に失敗しました",
		}
	}
	return nil
}

func (j *job) runMigration(ctx context.Context, target string, latest manifest, migDir string, before int64) error {
	s := j.loadMigrationState(target)
	if err := j.ensureBackup(ctx, s); err != nil {
		return j.handleMigrationFailure(ctx, latest, s, err)
	}
	if err := j.execMigrateScript(ctx, migDir); err != nil {
		return j.handleMigrationFailure(ctx, latest, s, err)
	}
	after, err := j.currentMigration(ctx)
	if err != nil {
		return err
	}
	if after < *latest.Migration {
		return j.handleMigrationFailure(ctx, latest, s, &migrationError{
			err:       fmt.Errorf("マイグレーション %04d まで必要ですが %04d までしか適用されていません", *latest.Migration, after),
			countable: true,
			reason:    "マイグレーション SQL の適用に失敗しました",
		})
	}
	if before+1 == after {
		log.Printf("マイグレーション %04d を適用しました", after)
	} else if after > before {
		log.Printf("マイグレーション %04d〜%04d を適用しました", before+1, after)
	}
	return j.clearMigrationState()
}

func (j *job) handleMigrationFailure(ctx context.Context, latest manifest, s *migrationState, err error) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	var me *migrationError
	if !errors.As(err, &me) || !me.countable {
		return err
	}
	s.ConsecutiveFailures++
	if saveErr := j.saveMigrationState(s); saveErr != nil {
		return errors.Join(err, saveErr)
	}
	if s.ConsecutiveFailures >= 2 && !s.Alerted {
		j.migrationAlert = &migrationAlert{
			state:  s,
			latest: latest,
			reason: me.reason,
		}
	}
	return err
}

func (j *job) sendMigrationAlert(ctx context.Context, a *migrationAlert) error {
	title := "⚠️ *[portfolio-web] マイグレーションを適用できませんでした。新しいバージョンに切り替えていません*"
	target := fmt.Sprintf("#%d %s", a.latest.Release, a.latest.Commit[:7])
	url := "https://github.com/Satsuki-Labs/satsukiohta-portfolio/commit/" + a.latest.Commit
	at := j.currentTime().In(time.FixedZone("JST", 9*3600)).Format("2006-01-02 15:04:05 MST")
	message := fmt.Sprintf(
		"<!channel> %s\n\n```\n日時: %s\n対象: portfolio-web（prod の VM / Tailscale 経由の SSH）\nバージョン: %s\n理由: %s\nユニット: portfolio-deploy.service\nログ確認: sudo journalctl -u portfolio-deploy.service -n 50 --no-pager\n```\n%s",
		title, at, target, a.reason, url,
	)
	if err := j.command(ctx, message+"\n", j.notify); err != nil {
		return err
	}
	a.state.Alerted = true
	return j.saveMigrationState(a.state)
}
