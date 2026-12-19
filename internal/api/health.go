package api

import (
	"net/http"
	"time"
)

const healthCheckTimeout = 2 * time.Second

func (a *API) handleHealth(w http.ResponseWriter, r *http.Request) {
	// TODO: 実装する
	http.Error(w, "not implemented", http.StatusNotImplemented)
}
