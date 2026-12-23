package api

import (
	"net/http"
	"net/netip"
)

// VisitRecorder は 1 回のページ表示を記録する。
type VisitRecorder interface {
	Record(ip, userAgent string)
}

func (a *API) handleVisit(w http.ResponseWriter, r *http.Request) {
	ip, err := netip.ParseAddr(r.Header.Get("X-Real-IP"))
	if err != nil {
		a.logger.ErrorContext(r.Context(), "訪問者の X-Real-IP がないか不正な値だった")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte(`{"status":"bad_request"}`))
		return
	}
	a.visits.Record(ip.String(), r.UserAgent())
	w.WriteHeader(http.StatusNoContent)
}
