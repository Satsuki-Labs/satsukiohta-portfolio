package api

import (
	"database/sql"
	"log/slog"
	"net/http"
	"runtime/debug"
	"time"
)

// maxReads は、DB を同時に読むリクエスト数の上限。
// cmd/api の maxOpenConns（5）のうち 2 本を、/api/health と訪問者数の保存に残す。
const maxReads = 3

// API はポートフォリオサイトの HTTP API を構成する。
type API struct {
	db     *sql.DB
	logger *slog.Logger
	visits VisitRecorder
	now    func() time.Time
	launch time.Time
	reads  chan struct{}
}

// New は API インスタンスを生成する。
func New(db *sql.DB, logger *slog.Logger, visits VisitRecorder) *API {
	if logger == nil {
		logger = slog.Default()
	}
	return &API{
		db:     db,
		logger: logger,
		visits: visits,
		now:    time.Now,
		launch: launchDate,
		reads:  make(chan struct{}, maxReads),
	}
}

// Handler は全エンドポイントと共通ミドルウェアを組み込んだ http.Handler を返す。
func (a *API) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/health", a.handleHealth)
	mux.HandleFunc("POST /api/visit", a.handleVisit)
	mux.HandleFunc("GET /api/status", a.handleStatus)
	mux.HandleFunc("GET /api/metrics/{range}", a.handleMetrics)
	mux.HandleFunc("GET /api/deploys", a.handleDeploys)
	mux.HandleFunc("GET /api/slo", a.handleSLO)
	mux.HandleFunc("GET /api/incidents", a.handleIncidents)
	mux.HandleFunc("GET /api/visitors/{range}", a.handleVisitors)
	mux.HandleFunc("GET /api/requests/{range}", a.handleRequests)
	mux.HandleFunc("GET /api/defense/{range}", a.handleDefense)
	mux.HandleFunc("GET /api/honeypot/{range}", a.handleHoneypot)

	return a.recoverPanic(noStoreByDefault(mux))
}

// noStoreByDefault は、既定の Cache-Control として no-store を付与する。
// キャッシュを許可するエンドポイントは、ハンドラー側でこのヘッダーを上書きする。
func noStoreByDefault(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		next.ServeHTTP(w, r)
	})
}

// recoverPanic は、ハンドラー内の panic を捕捉してログに出力し、500 を返す。
// http.ErrAbortHandler は捕捉せずに再度 panic させる。
func (a *API) recoverPanic(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer func() {
			if rec := recover(); rec != nil {
				if rec == http.ErrAbortHandler {
					panic(rec)
				}
				a.logger.ErrorContext(
					r.Context(),
					"ハンドラーで panic が発生した",
					"panic", rec,
					"method", r.Method,
					"path", r.URL.Path,
					"stack", string(debug.Stack()),
				)
				w.Header().Set("Cache-Control", "no-store")
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusInternalServerError)
				_, _ = w.Write([]byte(`{"status":"error"}`))
			}
		}()
		next.ServeHTTP(w, r)
	})
}
