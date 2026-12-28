// portfolio-deploy は公開されたリリースを取得して API とサイトを切り替える。
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5"
)

type config struct {
	baseURL, root, socket, nginxSocket, dsn                            string
	systemctl, notify, ping, migrate                                   string
	requestTimeout, healthTimeout, interval, probeTimeout, lockTimeout time.Duration
	transport                                                          *http.Transport
	now                                                                func() time.Time
}

func defaults() config {
	return config{
		baseURL:        "https://satsuki-labs.github.io/satsukiohta-portfolio/",
		root:           "/opt/portfolio",
		socket:         "/run/portfolio-api/api.sock",
		nginxSocket:    "/run/portfolio-nginx-check.sock",
		dsn:            "host=/var/run/postgresql dbname=portfolio user=portfolio_deploy",
		systemctl:      "/usr/bin/systemctl",
		notify:         "/usr/local/sbin/portfolio-notify.sh",
		ping:           "/usr/local/sbin/portfolio-ping.sh",
		migrate:        "/usr/local/sbin/portfolio-migrate.sh",
		requestTimeout: 120 * time.Second,
		healthTimeout:  30 * time.Second,
		interval:       time.Second,
		probeTimeout:   3 * time.Second,
		lockTimeout:    60 * time.Second,
		transport:      &http.Transport{DisableCompression: true},
		now:            time.Now,
	}
}

func main() {
	log.SetFlags(0)
	cfg := defaults()
	if base, ok := os.LookupEnv("PORTFOLIO_DEPLOY_BASE_URL"); ok {
		cfg.baseURL = base
	}
	if err := runWithSignals(context.Background(), cfg, os.Args[1:]); err != nil {
		if errors.Is(err, context.Canceled) && len(os.Args) == 1 {
			return
		}
		log.Print(strings.NewReplacer("\n", " ", "\r", " ").Replace(err.Error()))
		os.Exit(1)
	}
}

func runWithSignals(parent context.Context, cfg config, args []string) error {
	ctx, stop := signal.NotifyContext(parent, os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
	defer stop()
	return run(ctx, cfg, args)
}

type job struct {
	config
	db             *pgx.Conn
	state          *deployState
	notified       int64
	manual         bool
	migrationAlert *migrationAlert
	// 起動を試して失敗した場合だけ通知する。配置の失敗とは区別する。
	unavailable bool
	// 切り替え前に中断し、使用中のバージョンも応答しないときは、通知せずにハートビートだけを止める。
	stalled bool
}

func run(ctx context.Context, c config, args []string) error {
	manual := len(args) != 0
	if manual && (len(args) != 2 || args[0] != "rollback" || !versionPattern.MatchString(args[1])) {
		return errors.New("使い方: portfolio-deploy [rollback <番号>-<SHA>]")
	}
	lock, err := os.OpenFile(filepath.Join(c.root, ".lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	wait, cancel := context.WithTimeout(ctx, c.lockTimeout)
	defer cancel()
	for {
		err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if err == nil {
			break
		}
		if !errors.Is(err, syscall.EWOULDBLOCK) {
			return err
		}
		if !manual {
			return nil
		}
		select {
		case <-wait.Done():
			return fmt.Errorf("ロックを取得できませんでした。ほかのデプロイが実行中の可能性があります: %w", wait.Err())
		case <-time.After(100 * time.Millisecond):
		}
	}
	j := &job{config: c, manual: manual}
	// 状態ファイルや DB を変えたり API を再起動したりする前に確かめる。
	if err := j.checkNginx(ctx); err != nil {
		return fmt.Errorf("何も変えずに終了します: %w", err)
	}
	j.db, err = pgx.Connect(ctx, c.dsn)
	if err != nil {
		return fmt.Errorf("DB 接続: %w", err)
	}
	defer j.db.Close(context.Background())
	if err = j.loadState(ctx); err != nil {
		return err
	}
	if manual {
		// 中断したデプロイの戻り先を上書きしないよう、先に完了させるか終了扱いにする。
		if err := j.recover(ctx); err != nil {
			return err
		}
		info, err := os.Lstat(j.releasePath(args[1]))
		if err != nil {
			return err
		}
		if !info.IsDir() {
			return errors.New("指定されたバージョンはディレクトリではありません")
		}
		result, err := j.apply(ctx, args[1], "")
		if err != nil {
			return err
		}
		if result != "succeeded" {
			return fmt.Errorf("%s への切り替えに失敗しました (%s)", args[1], result)
		}
		fmt.Printf("%s への切り替えに成功しました。\n", args[1])
		return nil
	}
	defer c.transport.CloseIdleConnections()
	deployErr := j.update(ctx)
	if ctx.Err() != nil {
		return ctx.Err()
	}
	notifyErr := j.sendNotifications(ctx)
	if err := errors.Join(deployErr, notifyErr); err != nil {
		return err
	}
	if j.state != nil || j.stalled {
		return errors.New("未完了のデプロイがあります")
	}
	return j.command(ctx, "", j.ping, "hc-ping-deploy")
}

func (j *job) update(ctx context.Context) error {
	entries, err := os.ReadDir(j.releasePath(""))
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if entry.IsDir() && strings.HasPrefix(entry.Name(), ".tmp-") {
			if err := os.RemoveAll(j.releasePath(entry.Name())); err != nil {
				return err
			}
		}
	}
	if err := j.recover(ctx); err != nil {
		return err
	}
	// 前のバージョンも起動しない場合は、修正版による復旧を試す。
	latest, err := j.latest(ctx)
	if err != nil {
		return err
	}
	target := fmt.Sprintf("%d-%s", latest.Release, latest.Commit)
	if err := j.cleanupOtherStaged(target, int64(latest.Release)); err != nil {
		return err
	}
	versions, err := j.versions()
	if err != nil {
		return err
	}
	for _, v := range versions {
		if v.number >= latest.Release {
			return nil
		}
	}
	workDir, isStaged, cleanupTmp, err := j.prepareRelease(ctx, latest, target)
	if err != nil {
		return err
	}
	defer cleanupTmp()

	migration, err := j.currentMigration(ctx)
	if err != nil {
		return err
	}
	if migration >= *latest.Migration {
		if err := j.clearMigrationState(); err != nil {
			return err
		}
	} else {
		if !isStaged {
			workDir, err = j.stageRelease(ctx, workDir, target)
			if err != nil {
				return err
			}
		}
		migDir := filepath.Join(workDir, "db", "migrations")
		info, err := os.Lstat(migDir)
		if err != nil || !info.IsDir() {
			return fmt.Errorf("未適用のマイグレーションがありますが、アーカイブに db/migrations/ がありません（適用済み: %04d、必要: %04d）", migration, *latest.Migration)
		}
		if err := j.runMigration(ctx, target, latest, migDir, migration); err != nil {
			return err
		}
	}
	_, err = j.apply(ctx, target, workDir)
	return err
}
