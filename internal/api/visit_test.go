package api_test

import (
	"bytes"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/api"
)

type recordedVisit struct {
	ip, agent string
	count     int
}

func (v *recordedVisit) Record(ip, agent string) {
	v.ip, v.agent = ip, agent
	v.count++
}

func TestVisit(t *testing.T) {
	t.Run("ビーコンを受け取ると、数えて 204 を本文なしで返し、キャッシュさせない", func(t *testing.T) {
		for _, tc := range []struct{ header, ip, agent string }{
			{"2001:0db8::1", "2001:db8::1", "Example Browser"},
			{"10.0.0.1", "10.0.0.1", ""},
		} {
			var visit recordedVisit
			req := httptest.NewRequest(http.MethodPost, "/api/visit", nil)
			req.Header.Set("X-Real-IP", tc.header)
			req.Header.Set("User-Agent", tc.agent)
			rec := httptest.NewRecorder()
			api.New(nil, newDiscardLogger(), &visit).Handler().ServeHTTP(rec, req)
			if rec.Code != 204 || rec.Body.Len() != 0 || rec.Header().Get("Cache-Control") != "no-store" {
				t.Errorf("応答が不正: status=%d, 本文の長さ=%d, Cache-Control=%q", rec.Code, rec.Body.Len(), rec.Header().Get("Cache-Control"))
			}
			if visit.count != 1 || visit.ip != tc.ip || visit.agent != tc.agent {
				t.Error("正規化した IP アドレスと User-Agent で 1 回記録されなかった")
			}
		}
	})

	t.Run("X-Real-IP がないか不正なときは、数えずに 400 を返す", func(t *testing.T) {
		for _, header := range []string{"", "invalid-address"} {
			var visit recordedVisit
			var logs bytes.Buffer
			logger := slog.New(slog.NewTextHandler(&logs, nil))
			req := httptest.NewRequest(http.MethodPost, "/api/visit", nil)
			if header != "" {
				req.Header.Set("X-Real-IP", header)
			}
			req.Header.Set("User-Agent", "Example Browser")
			rec := httptest.NewRecorder()
			api.New(nil, logger, &visit).Handler().ServeHTTP(rec, req)
			if visit.count != 0 || rec.Code != 400 || rec.Body.String() != `{"status":"bad_request"}` || rec.Header().Get("Content-Type") != "application/json" {
				t.Errorf("不正なリクエストへの応答または集計が不正: status=%d, 件数=%d", rec.Code, visit.count)
			}
			if !strings.Contains(logs.String(), "level=ERROR") || strings.Contains(logs.String(), "invalid-address") || strings.Contains(logs.String(), "Example Browser") {
				t.Error("エラーログがないかヘッダーの値を含んでいる")
			}
		}
	})

	t.Run("POST 以外のメソッドには 405 を返す", func(t *testing.T) {
		var visit recordedVisit
		h := api.New(nil, newDiscardLogger(), &visit).Handler()
		for _, method := range []string{"GET", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"} {
			req := httptest.NewRequest(method, "/api/visit", nil)
			req.Header.Set("X-Real-IP", "10.0.0.1")
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if rec.Code != 405 || visit.count != 0 {
				t.Errorf("%s: status=%d, 件数=%d", method, rec.Code, visit.count)
			}
		}
	})
}
