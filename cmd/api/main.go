package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	_ "github.com/jackc/pgx/v5/stdlib"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/api"
	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/visits"
)

const (
	defaultSocketPath = "/run/portfolio-api/api.sock"
	// API のキャンセルが DB に届かなくても、5 秒で SQL を打ち切る。
	defaultDSN = "host=/var/run/postgresql dbname=portfolio statement_timeout=5000"

	maxOpenConns    = 5
	maxIdleConns    = 2
	connMaxIdleTime = 5 * time.Minute
	connMaxLifetime = 30 * time.Minute

	readHeaderTimeout = 5 * time.Second
	readTimeout       = 10 * time.Second
	writeTimeout      = 15 * time.Second
	idleTimeout       = 75 * time.Second
	maxHeaderBytes    = 16 << 10
	shutdownTimeout   = 10 * time.Second
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()

	logger := slog.New(slog.NewTextHandler(os.Stderr, nil))
	if err := run(ctx, logger); err != nil {
		logger.Error("API サーバーの実行に失敗した", "error", err)
		os.Exit(1)
	}
}

func run(ctx context.Context, logger *slog.Logger) error {
	socketPath := envOrDefault("PORTFOLIO_API_SOCKET", defaultSocketPath)
	dsn := envOrDefault("PORTFOLIO_API_DSN", defaultDSN)

	db, err := sql.Open("pgx", dsn)
	if err != nil {
		return fmt.Errorf("DB ハンドルの初期化に失敗した: %w", err)
	}
	defer func() {
		if closeErr := db.Close(); closeErr != nil {
			logger.Error("DB 接続のクローズに失敗した", "error", closeErr)
		}
	}()

	db.SetMaxOpenConns(maxOpenConns)
	db.SetMaxIdleConns(maxIdleConns)
	db.SetConnMaxIdleTime(connMaxIdleTime)
	db.SetConnMaxLifetime(connMaxLifetime)

	ln, err := listenUnixSocket(socketPath)
	if err != nil {
		return err
	}
	defer func() {
		_ = ln.Close()
	}()

	counter := visits.New(ctx, visits.Config{
		Dir:    os.Getenv("PORTFOLIO_API_VISITS_DIR"),
		DB:     db,
		Logger: logger,
	})
	defer counter.Close()

	srv := &http.Server{
		Handler:           api.New(db, logger, counter).Handler(),
		ReadHeaderTimeout: readHeaderTimeout,
		ReadTimeout:       readTimeout,
		WriteTimeout:      writeTimeout,
		IdleTimeout:       idleTimeout,
		MaxHeaderBytes:    maxHeaderBytes,
		ErrorLog:          slog.NewLogLogger(logger.Handler(), slog.LevelError),
	}

	serveErr := make(chan error, 1)
	go func() {
		err := srv.Serve(ln)
		if err != nil && !errors.Is(err, http.ErrServerClosed) {
			serveErr <- err
			return
		}
		serveErr <- nil
	}()

	logger.Info("API サーバーを起動した", "socket", socketPath)

	select {
	case err := <-serveErr:
		if err != nil {
			return fmt.Errorf("HTTP サーバーの待ち受けに失敗した: %w", err)
		}
		return nil
	case <-ctx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
		defer cancel()

		if err := srv.Shutdown(shutdownCtx); err != nil {
			return fmt.Errorf("HTTP サーバーの終了処理に失敗した: %w", err)
		}
		if err := <-serveErr; err != nil {
			return fmt.Errorf("HTTP サーバーの待ち受けに失敗した: %w", err)
		}
		return nil
	}
}

func envOrDefault(key, defaultValue string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return defaultValue
}

func listenUnixSocket(path string) (net.Listener, error) {
	if info, err := os.Lstat(path); err == nil {
		if info.Mode().Type() != os.ModeSocket {
			return nil, fmt.Errorf("ソケットのパスにソケット以外のファイルが存在する: %s", path)
		}
		if err := os.Remove(path); err != nil {
			return nil, fmt.Errorf("古いソケットの削除に失敗した: %w", err)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, fmt.Errorf("ソケットの確認に失敗した: %w", err)
	}

	ln, err := net.Listen("unix", path)
	if err != nil {
		return nil, fmt.Errorf("Unix ドメインソケットの待ち受けに失敗した: %w", err)
	}

	if err := os.Chmod(path, 0o666); err != nil {
		_ = ln.Close()
		return nil, fmt.Errorf("ソケットのパーミッション変更に失敗した: %w", err)
	}

	return ln, nil
}
