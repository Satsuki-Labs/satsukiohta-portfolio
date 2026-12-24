package api_test

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"testing"
	"time"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/api"
)

const generatedAt = "2001-01-20T12:03:20+09:00"

type object = map[string]any

type readFixture struct {
	*testing.T
	db, admin *sql.DB
	api       *api.API
	handler   http.Handler
}

func setupRead(t *testing.T) *readFixture {
	t.Helper()
	dsn, adminDSN := os.Getenv("PORTFOLIO_TEST_DSN"), os.Getenv("PORTFOLIO_TEST_ADMIN_DSN")
	if dsn == "" || adminDSN == "" {
		t.Fatal("専用 DB の PORTFOLIO_TEST_DSN と PORTFOLIO_TEST_ADMIN_DSN を指定してください")
	}
	db, admin := openTestDB(t, dsn), openTestDB(t, adminDSN)
	var role string
	if err := db.QueryRow("SELECT current_user").Scan(&role); err != nil {
		t.Fatal(err)
	}
	if role != "portfolio_api" {
		t.Fatal("portfolio_api で接続してください")
	}
	var empty bool
	err := admin.QueryRow(`SELECT NOT EXISTS(SELECT FROM resource_usage_samples)
		AND NOT EXISTS(SELECT FROM daily_resource_usage)
		AND NOT EXISTS(SELECT FROM daily_job_runs)
		AND NOT EXISTS(SELECT FROM daily_availability)
		AND NOT EXISTS(SELECT FROM outage_events)
		AND NOT EXISTS(SELECT FROM deploys)
		AND NOT EXISTS(SELECT FROM visitor_counts WHERE target_date < '2026-12-24')
		AND NOT EXISTS(SELECT FROM nginx_request_duration_counts)
		AND NOT EXISTS(SELECT FROM server_block_counts)
		AND NOT EXISTS(SELECT FROM cloudflare_status_counts)
		AND NOT EXISTS(SELECT FROM cloudflare_block_counts)
		AND NOT EXISTS(SELECT FROM honeypot_session_counts)
		AND NOT EXISTS(SELECT FROM honeypot_hourly_session_counts)
		AND NOT EXISTS(SELECT FROM honeypot_attack_type_counts)
		AND NOT EXISTS(SELECT FROM honeypot_attack_type_pair_counts)
		AND NOT EXISTS(SELECT FROM honeypot_command_counts)
		AND NOT EXISTS(SELECT FROM honeypot_source_counts)
		AND NOT EXISTS(SELECT FROM honeypot_daily_summaries)
		AND NOT EXISTS(SELECT FROM defense_layer_availability WHERE effective_date < '2026-12-24')`).Scan(&empty)
	if err != nil {
		t.Fatal(err)
	}
	if !empty {
		t.Fatal("既存の行があります。空のテスト専用 DB を使ってください")
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_, err := admin.ExecContext(ctx, `
			DELETE FROM resource_usage_samples WHERE sampled_at BETWEEN '2001-01-13 00:00+09' AND '2001-01-21 00:00+09';
			DELETE FROM daily_resource_usage WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM daily_availability WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM visitor_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM nginx_request_duration_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM server_block_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM cloudflare_status_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM cloudflare_block_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM defense_layer_availability WHERE effective_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM destination_port_groups WHERE destination_port_group = 'test';
			DELETE FROM honeypot_session_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM honeypot_hourly_session_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM honeypot_attack_type_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM honeypot_attack_type_pair_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM honeypot_command_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM honeypot_source_counts WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM honeypot_daily_summaries WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM honeypot_attack_types WHERE attack_type LIKE 'test-%';
			DELETE FROM honeypot_bot_families WHERE bot_family LIKE 'test-%';
			DELETE FROM honeypot_command_names WHERE command_name LIKE 'test-%';
			DELETE FROM honeypot_days_seen_ranges WHERE days_seen_range LIKE 'test-%';
			DELETE FROM honeypot_session_count_ranges WHERE session_count_range LIKE 'test-%';
			DELETE FROM honeypot_ruleset_versions WHERE ruleset_version BETWEEN 1000001 AND 1000003;
			DELETE FROM outage_events WHERE occurred_at BETWEEN '2001-01-01 00:00+09' AND '2001-01-20 00:00+09';
			DELETE FROM daily_job_runs WHERE target_date BETWEEN '2000-12-01' AND '2001-01-19';
			DELETE FROM deploys WHERE occurred_at BETWEEN '2001-01-19 00:00+09' AND '2001-01-20 00:00+09'`)
		if err != nil {
			t.Error(err)
		}
	})
	a := api.New(db, newDiscardLogger(), &recordedVisit{})
	a.SetNow(func() time.Time { return time.Date(2001, 1, 20, 3, 3, 20, 987654321, time.UTC) })
	return &readFixture{t, db, admin, a, a.Handler()}
}

func (f *readFixture) exec(query string, args ...any) {
	f.Helper()
	if _, err := f.admin.Exec(query, args...); err != nil {
		f.Fatal(err)
	}
}

func (f *readFixture) runJob(task, date string, success bool) int64 {
	f.Helper()
	var id int64
	err := f.admin.QueryRow(`INSERT INTO daily_job_runs (task,target_date,event,job_version)
		VALUES ($1,$2,'started',repeat('a',40)) RETURNING daily_job_run_id`, task, date).Scan(&id)
	if err != nil {
		f.Fatal(err)
	}
	if success {
		f.exec(`INSERT INTO daily_job_runs (task,target_date,event,started_run_id)
			VALUES ($1,$2,'succeeded',$3)`, task, date, id)
	}
	return id
}

func request(h http.Handler, method, path string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, nil)
	if method == http.MethodPost {
		r.Header.Set("X-Real-IP", "2001:db8::1")
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func getJSON(t *testing.T, h http.Handler, path string, code int) object {
	t.Helper()
	cache := "no-store"
	if code == 200 {
		cache = "public, max-age=0, s-maxage=3600"
		switch path {
		case "/api/status", "/api/metrics/1d", "/api/metrics/7d":
			cache = "public, max-age=0, s-maxage=60"
		case "/api/deploys":
			cache = "public, max-age=0, s-maxage=300"
		}
	}
	w := request(h, http.MethodGet, path)
	if w.Code != code || w.Header().Get("Content-Type") != "application/json" || w.Header().Get("Cache-Control") != cache {
		t.Fatalf("%s の応答が不正: %d, %v, %.200s", path, w.Code, w.Header(), w.Body.String())
	}
	var body object
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	return body
}

func (f *readFixture) get(path string) object {
	f.Helper()
	return getJSON(f.T, f.handler, path, 200)
}

func checkJSON(t *testing.T, got, want any) {
	t.Helper()
	// 数値の型を JSON のデコード結果にそろえる。
	data, err := json.Marshal(want)
	if err != nil {
		t.Fatal(err)
	}
	var expected any
	if err := json.Unmarshal(data, &expected); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, expected) {
		t.Fatalf("応答が想定と異なる: 実際=%v, 期待値=%s", got, data)
	}
}

func TestRead(t *testing.T) {
	t.Run("受け付けない期間には 404 を返し、キャッシュさせない", func(t *testing.T) {
		h := api.New(nil, newDiscardLogger(), nil).Handler()
		for _, period := range []string{"2d", "1m", "365d"} {
			checkJSON(t, getJSON(t, h, "/api/metrics/"+period, 404), object{"status": "not_found"})
		}
		for _, path := range []string{"/api/visitors/", "/api/requests/", "/api/defense/", "/api/honeypot/"} {
			for _, period := range []string{"1d", "2d", "1m", "365d"} {
				checkJSON(t, getJSON(t, h, path+period, 404), object{"status": "not_found"})
			}
		}
	})
	paths := []string{"/api/status", "/api/metrics/1d", "/api/deploys",
		"/api/slo", "/api/incidents", "/api/visitors/7d", "/api/requests/7d", "/api/defense/7d", "/api/honeypot/7d"}
	t.Run("時刻は日本時間で返す", func(t *testing.T) {
		f := setupRead(t)
		for _, path := range paths {
			checkJSON(t, f.get(path)["generated_at"], generatedAt)
		}
	})
	t.Run("成功の応答は、決めた時間だけ Cloudflare にキャッシュさせ、ブラウザには毎回確かめさせる", func(t *testing.T) {
		f := setupRead(t)
		for _, path := range append(paths, "/api/metrics/7d", "/api/metrics/30d", "/api/metrics/1y",
			"/api/visitors/30d", "/api/visitors/1y", "/api/requests/30d", "/api/requests/1y", "/api/defense/30d", "/api/defense/1y",
			"/api/honeypot/30d", "/api/honeypot/1y") {
			t.Run(path, func(t *testing.T) {
				getJSON(t, f.handler, path, 200)
			})
		}
	})
	t.Run("DB に接続できないときは 503 を返し、キャッシュさせず、エラーの内容を応答に含めない", func(t *testing.T) {
		db, _ := openUnreachableDB(t)
		h := api.New(db, newDiscardLogger(), nil).Handler()
		for _, path := range paths {
			t.Run(path, func(t *testing.T) {
				checkJSON(t, getJSON(t, h, path, 503), object{"status": "unavailable", "failed": []string{"database"}})
			})
		}
	})
	t.Run("読み取りが上限まで集中し、訪問者数を DB に書き込んでいる間も、/api/health と /api/visit は応答し、その後は読み取りも回復する", checkReadLimit)
}

func checkReadLimit(t *testing.T) {
	f := setupRead(t)
	f.db.SetMaxOpenConns(5)
	conn, err := f.db.Conn(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	tx, err := f.admin.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	if _, err := tx.Exec("LOCK TABLE resource_usage_samples IN ACCESS EXCLUSIVE MODE"); err != nil {
		t.Fatal(err)
	}

	const n = 10
	type result struct {
		code    int
		elapsed time.Duration
	}
	results := make(chan result, n)
	start := time.Now()
	for range n {
		go func() {
			sent := time.Now()
			w := request(f.handler, "GET", "/api/metrics/1d")
			results <- result{w.Code, time.Since(sent)}
		}()
	}
	for {
		var waiting int
		err := tx.QueryRow(`SELECT count(*) FROM pg_locks
			WHERE database = (SELECT oid FROM pg_database WHERE datname = current_database())
			AND relation = 'resource_usage_samples'::regclass AND mode = 'AccessShareLock' AND NOT granted`).Scan(&waiting)
		if err != nil {
			t.Fatal(err)
		}
		if waiting == 3 {
			break
		}
		if waiting > 3 || time.Since(start) > 2*time.Second {
			t.Fatalf("ロック待ちが 3 件にならない: %d 件", waiting)
		}
		time.Sleep(10 * time.Millisecond)
	}
	if w := request(f.handler, "GET", "/api/health"); w.Code != 200 {
		t.Errorf("health の応答が不正: %d", w.Code)
	}
	if w := request(f.handler, "POST", "/api/visit"); w.Code != 204 {
		t.Errorf("visit の応答が不正: %d", w.Code)
	}
	timeout := time.After(time.Until(start.Add(5 * time.Second)))
	for range n {
		select {
		case r := <-results:
			if r.code != 503 || r.elapsed > 5*time.Second {
				t.Errorf("読み取りの応答が不正: %d, %v", r.code, r.elapsed)
			}
		case <-timeout:
			t.Fatal("読み取りが 5 秒以内に終了しなかった")
		}
	}
	if err := tx.Rollback(); err != nil {
		t.Fatal(err)
	}
	// 同時に読める数より多く送り、タイムアウトした読み取りの枠がすべて空いたことを確かめる。
	for range 4 {
		getJSON(t, f.handler, "/api/metrics/1d", 200)
	}
}
