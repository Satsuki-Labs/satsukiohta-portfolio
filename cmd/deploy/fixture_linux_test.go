package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

type fixture struct {
	*testing.T
	config
	db         *pgx.Conn
	firstID    int64
	prefix     string
	mu         sync.Mutex
	latestJSON manifest
	archive    []byte
	unhealthy  map[string]bool
	nginxDown  string
	probing    chan struct{}
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func setup(t *testing.T) *fixture {
	t.Helper()
	c := defaults()
	c.dsn = os.Getenv("PORTFOLIO_TEST_DSN")
	if c.dsn == "" {
		t.Fatal("テスト専用 DB の PORTFOLIO_TEST_DSN を指定してください")
	}
	// テスト名を含む一時パスでは、Unix ソケットの長さ制限を超えることがある。
	dir, err := os.MkdirTemp("", "deploy-")
	must(t, err)
	t.Cleanup(func() { must(t, os.RemoveAll(dir)) })
	c.root = dir
	c.socket = filepath.Join(c.root, "api.sock")
	c.nginxSocket = filepath.Join(c.root, "nginx.sock")
	c.healthTimeout = 300 * time.Millisecond
	c.interval = 15 * time.Millisecond
	c.probeTimeout = 150 * time.Millisecond
	c.systemctl = filepath.Join(c.root, "systemctl")
	c.notify = filepath.Join(c.root, "notify")
	c.ping = filepath.Join(c.root, "ping")
	must(t, os.Mkdir(filepath.Join(c.root, "releases"), 0755))
	must(t, os.WriteFile(c.systemctl, []byte(`#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "$*" in
is-system-running) cat system ;;
"--no-ask-password reset-failed portfolio-api.service") touch reset ;;
"--no-ask-password restart portfolio-api.service") rm reset; readlink current > running ;;
*) exit 1 ;;
esac
`), 0755))
	must(t, os.WriteFile(filepath.Join(c.root, "system"), []byte("running\n"), 0600))
	must(t, os.WriteFile(c.notify, []byte(`#!/bin/sh
set -eu
cd "$(dirname "$0")"
test ! -f slack-down
cat >> messages
echo sent >> slack
`), 0755))
	must(t, os.WriteFile(c.ping, []byte(`#!/bin/sh
set -eu
test "$1" = hc-ping-deploy
echo sent >> "$(dirname "$0")/heartbeats"
`), 0755))
	db, err := pgx.Connect(t.Context(), c.dsn)
	must(t, err)
	t.Cleanup(func() { db.Close(context.Background()) })
	var user string
	f := &fixture{T: t, config: c, db: db, unhealthy: map[string]bool{}}
	must(t, db.QueryRow(t.Context(), "SELECT current_user,COALESCE(max(deploy_id),0) FROM deploys").Scan(&user, &f.firstID))
	if user != "portfolio_deploy" {
		t.Fatal("portfolio_deploy で実行してください")
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		// 失敗でテストが中断しても、後続のケースに未完了の行を持ち越さない。
		tag, err := db.Exec(ctx, "INSERT INTO deploys(event,started_deploy_id) SELECT 'failed',s.deploy_id"+unfinished+" AND s.deploy_id>$1", f.firstID)
		if err != nil || tag.RowsAffected() != 0 {
			t.Errorf("未完了の開始行: %d 件 (%v)", tag.RowsAffected(), err)
		}
	})
	var prefix [16]byte
	rand.Read(prefix[:])
	f.prefix = fmt.Sprintf("%x", prefix)
	pages := httptest.NewTLSServer(http.HandlerFunc(f.servePages))
	t.Cleanup(pages.Close)
	f.baseURL = pages.URL + "/site/"
	f.transport = pages.Client().Transport.(*http.Transport).Clone()
	f.transport.Proxy = nil
	f.listen(c.socket, f.serveAPI)
	f.listen(c.nginxSocket, f.serveNginx)
	return f
}

func (f *fixture) listen(socket string, handler http.HandlerFunc) {
	f.Helper()
	listener, err := net.Listen("unix", socket)
	must(f.T, err)
	server := &http.Server{Handler: handler}
	go server.Serve(listener)
	f.Cleanup(func() { server.Close() })
}

func (f *fixture) servePages(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	switch {
	case r.URL.Path == "/site/latest.json":
		json.NewEncoder(w).Encode(f.latestJSON)
	case r.URL.Path == "/site/portfolio-"+f.latestJSON.Commit+".tar.gz":
		w.Write(f.archive)
	default:
		http.NotFound(w, r)
	}
}

func (f *fixture) serveAPI(w http.ResponseWriter, r *http.Request) {
	// 再起動されるまでは、前に起動したバージョンのまま応答する。
	target, err := f.running()
	if err != nil || r.Method != "GET" || r.URL.Path != "/api/health" {
		http.NotFound(w, r)
		return
	}
	f.mu.Lock()
	bad := f.unhealthy[filepath.Base(target)]
	probing := f.probing
	f.mu.Unlock()
	if probing != nil {
		select {
		case probing <- struct{}{}:
		default:
		}
		<-r.Context().Done()
		return
	}
	if bad {
		http.Error(w, "unavailable", 503)
		return
	}
	w.WriteHeader(200)
}

// serveNginx は Nginx の確認用ソケットと同じく、current が指すバージョンのページを返す。
// nginxDown のバージョンが起動した後は、Nginx の停止の代わりに、すべて 502 を返す。
func (f *fixture) serveNginx(w http.ResponseWriter, r *http.Request) {
	target, _ := f.running()
	f.mu.Lock()
	down := filepath.Base(target) == f.nginxDown
	f.mu.Unlock()
	if down {
		http.Error(w, "down", http.StatusBadGateway)
		return
	}
	switch r.URL.Path {
	case "/nginx-status":
		w.WriteHeader(http.StatusNoContent)
	case "/":
		b, err := os.ReadFile(filepath.Join(f.root, "current", "site", "index.html"))
		if err != nil {
			http.NotFound(w, r)
			return
		}
		w.Write(b)
	default:
		http.NotFound(w, r)
	}
}

func (f *fixture) running() (string, error) {
	b, err := os.ReadFile(filepath.Join(f.root, "running"))
	return strings.TrimSpace(string(b)), err
}

func (f *fixture) failHealth(numbers ...int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.unhealthy = map[string]bool{}
	for _, n := range numbers {
		f.unhealthy[f.name(n)] = true
	}
}

func (f *fixture) stopNginxAfterStart(n int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.nginxDown = f.name(n)
}

func (f *fixture) sha(n int) string  { return fmt.Sprintf("%s%08x", f.prefix, n) }
func (f *fixture) name(n int) string { return fmt.Sprintf("%d-%s", n, f.sha(n)) }
func (f *fixture) path(n int) string { return filepath.Join(f.root, "releases", f.name(n)) }

func (f *fixture) publish(n int, defect string) {
	f.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	var b bytes.Buffer
	level := gzip.BestSpeed
	if defect == "download" {
		level = gzip.NoCompression
	}
	gz, err := gzip.NewWriterLevel(&b, level)
	must(f.T, err)
	tw := tar.NewWriter(gz)
	add := func(name, content string, kind byte) {
		must(f.T, tw.WriteHeader(&tar.Header{Name: name, Typeflag: kind, Size: int64(len(content)), Mode: 0777}))
		_, err := io.WriteString(tw, content)
		must(f.T, err)
	}
	version := f.sha(n)
	if defect == "VERSION" {
		version = f.sha(n + 1)
	}
	add("VERSION", version+"\n", tar.TypeReg)
	add("bin/", "", tar.TypeDir)
	add("bin/portfolio-api", "api", tar.TypeReg)
	page := f.sha(n)
	if defect == "page" {
		page = f.sha(n + 1)
	}
	add("site/index.html", `<meta name="commit" content="`+page+`">`, tar.TypeReg)
	add("site/_astro/common.css", "common", tar.TypeReg)
	add(fmt.Sprintf("site/_astro/%d.css", n), "page", tar.TypeReg)
	switch defect {
	case "parent":
		add("bin/../escape", "bad", tar.TypeReg)
	case "link":
		must(f.T, tw.WriteHeader(&tar.Header{Name: "link", Typeflag: tar.TypeSymlink, Linkname: "VERSION"}))
	case "count":
		for i := 0; i < maxEntries-5; i++ {
			add("empty/", "", tar.TypeDir)
		}
	case "expanded", "download":
		// 単体のファイルは上限内でも、先に入れたファイルとの合計が上限を超える。
		size := maxExpanded
		if defect == "download" {
			size = maxDownload
		}
		must(f.T, tw.WriteHeader(&tar.Header{Name: "large", Typeflag: tar.TypeReg, Size: int64(size)}))
		block := make([]byte, 1<<20)
		for written := 0; written < size; written += len(block) {
			_, err := tw.Write(block)
			must(f.T, err)
		}
	}
	must(f.T, tw.Close())
	must(f.T, gz.Close())
	f.archive = b.Bytes()
	digest := sha256.Sum256(f.archive)
	if defect == "SHA-256" {
		digest[0] ^= 1
	}
	migration := int64(0)
	f.latestJSON = manifest{Release: int64(n), Commit: f.sha(n), Size: int64(b.Len()), SHA256: fmt.Sprintf("%x", digest), Migration: &migration}
}

func (f *fixture) runOK(args ...string) {
	f.Helper()
	must(f.T, run(f.Context(), f.config, args))
}

func (f *fixture) runError() {
	f.Helper()
	if err := run(f.Context(), f.config, nil); err == nil {
		f.Fatal("失敗するはずの自動デプロイが成功しました")
	}
}

func (f *fixture) deploy(n int) { f.Helper(); f.publish(n, ""); f.runOK() }

func (f *fixture) checkCurrent(n int) {
	f.Helper()
	got, err := os.Readlink(filepath.Join(f.root, "current"))
	must(f.T, err)
	if got != f.path(n) {
		f.Fatalf("current=%s、期待=%s", got, f.path(n))
	}
	running, err := f.running()
	must(f.T, err)
	if running != f.path(n) {
		f.Fatalf("起動中=%s、期待=%s", running, f.path(n))
	}
}

func (f *fixture) checkEvents(want string) {
	f.Helper()
	var got string
	must(f.T, f.db.QueryRow(f.Context(), `SELECT COALESCE(string_agg(event,',' ORDER BY deploy_id),'')
 FROM deploys WHERE deploy_id>$1`, f.firstID).Scan(&got))
	if got != want {
		f.Fatalf("履歴=%s、期待=%s", got, want)
	}
}

func (f *fixture) checkVersions(numbers ...int) {
	f.Helper()
	entries, err := os.ReadDir(filepath.Join(f.root, "releases"))
	must(f.T, err)
	if len(entries) != len(numbers) {
		f.Fatalf("releases=%v、期待=%v", entries, numbers)
	}
	for _, n := range numbers {
		info, err := os.Stat(f.path(n))
		must(f.T, err)
		if !info.IsDir() {
			f.Fatalf("%s がディレクトリではありません", f.name(n))
		}
	}
}

func (f *fixture) checkSent(slack, heartbeats int) {
	f.Helper()
	for name, want := range map[string]int{"slack": slack, "heartbeats": heartbeats} {
		b, err := os.ReadFile(filepath.Join(f.root, name))
		if err != nil && !os.IsNotExist(err) {
			f.Fatal(err)
		}
		if got := strings.Count(string(b), "sent\n"); got != want {
			f.Fatalf("%s=%d 件、期待=%d 件", name, got, want)
		}
	}
}
