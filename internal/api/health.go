package api

import (
	"context"
	"net/http"
	"time"
)

const healthCheckTimeout = 2 * time.Second

func (a *API) handleHealth(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), healthCheckTimeout)
	defer cancel()

	err := a.db.PingContext(ctx)

	w.Header().Set("Content-Type", "application/json")

	if err != nil {
		a.logger.ErrorContext(r.Context(), "DBに接続できない", "error", err)
		w.WriteHeader(http.StatusServiceUnavailable)
		w.Write([]byte(`{"status":"unavailable","failed":["database"]}`))
		return
	}

	w.Write([]byte(`{"status":"ok"}`))
}
