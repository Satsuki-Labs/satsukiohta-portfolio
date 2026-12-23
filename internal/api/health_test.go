package api_test

import (
	"database/sql"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"

	_ "github.com/jackc/pgx/v5/stdlib"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/api"
)

func openTestDB(t *testing.T, dsn string) *sql.DB {
	t.Helper()
	db, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatalf("DB の初期化に失敗した: %v", err)
	}
	t.Cleanup(func() {
		_ = db.Close()
	})
	return db
}

func openUnreachableDB(t *testing.T) (*sql.DB, string) {
	t.Helper()
	emptyDir := t.TempDir()
	dsn := "host=" + quoteDSNValue(emptyDir) + " dbname=portfolio"
	return openTestDB(t, dsn), emptyDir
}

func quoteDSNValue(v string) string {
	if !strings.ContainsAny(v, " \t\n\r'\\") {
		return v
	}
	escaped := strings.ReplaceAll(v, `\`, `\\`)
	escaped = strings.ReplaceAll(escaped, `'`, `\'`)
	return "'" + escaped + "'"
}

func newDiscardLogger() *slog.Logger {
	return slog.New(slog.NewTextHandler(io.Discard, nil))
}

func TestHealth(t *testing.T) {
	dsn := os.Getenv("PORTFOLIO_TEST_DSN")
	if dsn == "" {
		t.Fatal("環境変数 PORTFOLIO_TEST_DSN が未設定です（例: host=/var/run/postgresql dbname=portfolio）")
	}

	logger := newDiscardLogger()
	db := openTestDB(t, dsn)

	t.Run("DB に接続できるとき、200 と status ok を返す", func(t *testing.T) {
		handler := api.New(db, logger, nil).Handler()
		req := httptest.NewRequest(http.MethodGet, "/api/health", nil)
		rec := httptest.NewRecorder()

		handler.ServeHTTP(rec, req)

		if rec.Code != http.StatusOK {
			t.Fatalf("ステータスコードが想定と異なる: got=%d, want=%d, body=%q", rec.Code, http.StatusOK, rec.Body.String())
		}

		var got map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
			t.Fatalf("応答を JSON としてデコードできない: %v (body=%q)", err, rec.Body.String())
		}
		want := map[string]any{
			"status": "ok",
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("応答の JSON が想定と異なる: got=%#v, want=%#v", got, want)
		}
	})

	t.Run("DB に接続できないとき、503 と接続できなかった確認先の名前を返す", func(t *testing.T) {
		badDB, _ := openUnreachableDB(t)
		handler := api.New(badDB, logger, nil).Handler()
		req := httptest.NewRequest(http.MethodGet, "/api/health", nil)
		rec := httptest.NewRecorder()

		handler.ServeHTTP(rec, req)

		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("ステータスコードが想定と異なる: got=%d, want=%d, body=%q", rec.Code, http.StatusServiceUnavailable, rec.Body.String())
		}

		var got map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil {
			t.Fatalf("応答を JSON としてデコードできない: %v (body=%q)", err, rec.Body.String())
		}
		want := map[string]any{
			"status": "unavailable",
			"failed": []any{"database"},
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("応答の JSON が想定と異なる: got=%#v, want=%#v", got, want)
		}
	})

	t.Run("DB に接続できないとき、応答にエラーの内容を含めない", func(t *testing.T) {
		badDB, emptyDir := openUnreachableDB(t)
		handler := api.New(badDB, logger, nil).Handler()
		req := httptest.NewRequest(http.MethodGet, "/api/health", nil)
		rec := httptest.NewRecorder()

		handler.ServeHTTP(rec, req)

		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("ステータスコードが想定と異なる: got=%d, want=%d, body=%q", rec.Code, http.StatusServiceUnavailable, rec.Body.String())
		}

		lowerBody := strings.ToLower(rec.Body.String())
		forbidden := []string{
			strings.ToLower(emptyDir),
			"dial",
			"connect",
			"no such file",
		}
		for _, word := range forbidden {
			if strings.Contains(lowerBody, word) {
				t.Errorf("応答に内部エラーの文字列 %q が含まれている: body=%q", word, rec.Body.String())
			}
		}
	})

	t.Run("成功と失敗のどちらの応答も、JSON で返しキャッシュさせない", func(t *testing.T) {
		badDB, _ := openUnreachableDB(t)
		cases := []struct {
			name       string
			db         *sql.DB
			wantStatus int
		}{
			{name: "成功", db: db, wantStatus: http.StatusOK},
			{name: "失敗", db: badDB, wantStatus: http.StatusServiceUnavailable},
		}

		for _, tc := range cases {
			handler := api.New(tc.db, logger, nil).Handler()
			req := httptest.NewRequest(http.MethodGet, "/api/health", nil)
			rec := httptest.NewRecorder()

			handler.ServeHTTP(rec, req)

			if rec.Code != tc.wantStatus {
				t.Errorf("%s: ステータスコードが想定と異なる: got=%d, want=%d", tc.name, rec.Code, tc.wantStatus)
			}
			contentType := rec.Header().Get("Content-Type")
			if !strings.HasPrefix(contentType, "application/json") {
				t.Errorf("%s: Content-Type が application/json で始まっていない: got=%q", tc.name, contentType)
			}
			cacheControl := rec.Header().Get("Cache-Control")
			if cacheControl != "no-store" {
				t.Errorf("%s: Cache-Control が no-store ではない: got=%q", tc.name, cacheControl)
			}
		}
	})

	t.Run("GET 以外のメソッドには 405 を返す", func(t *testing.T) {
		handler := api.New(db, logger, nil).Handler()
		req := httptest.NewRequest(http.MethodPost, "/api/health", nil)
		rec := httptest.NewRecorder()

		handler.ServeHTTP(rec, req)

		if rec.Code != http.StatusMethodNotAllowed {
			t.Fatalf("ステータスコードが想定と異なる: got=%d, want=%d", rec.Code, http.StatusMethodNotAllowed)
		}
		cacheControl := rec.Header().Get("Cache-Control")
		if cacheControl != "no-store" {
			t.Fatalf("Cache-Control が no-store ではない: got=%q", cacheControl)
		}
	})

	t.Run("登録していないパスには 404 を返し、キャッシュさせない", func(t *testing.T) {
		handler := api.New(db, logger, nil).Handler()
		req := httptest.NewRequest(http.MethodGet, "/api/unknown", nil)
		rec := httptest.NewRecorder()

		handler.ServeHTTP(rec, req)

		if rec.Code != http.StatusNotFound {
			t.Fatalf("ステータスコードが想定と異なる: got=%d, want=%d", rec.Code, http.StatusNotFound)
		}
		cacheControl := rec.Header().Get("Cache-Control")
		if cacheControl != "no-store" {
			t.Fatalf("Cache-Control が no-store ではない: got=%q", cacheControl)
		}
	})
}
