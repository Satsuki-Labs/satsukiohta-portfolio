package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

func Test新しいリリースだけを適用し結果を一度だけ通知する(t *testing.T) {
	f := setup(t)
	f.deploy(2)
	f.checkCurrent(2)
	f.checkEvents("started,succeeded")
	f.checkSent(1, 1)
	f.deploy(1)
	f.deploy(2)
	f.checkCurrent(2)
	f.checkVersions(2)
	f.checkEvents("started,succeeded")
	f.checkSent(1, 3)
}

func Test起動確認に失敗すると元に戻り同じリリースを再適用しない(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	f.failHealth(2)
	f.deploy(2)
	f.checkCurrent(1)
	f.checkEvents("started,succeeded,started,rolled_back")
	f.failHealth()
	f.runOK()
	f.checkCurrent(1)
	f.checkVersions(1, 2)
	f.checkEvents("started,succeeded,started,rolled_back")
	f.checkSent(2, 3)
}

func Test中断したデプロイを次回の実行で再開または終了扱いにする(t *testing.T) {
	for _, tc := range []struct {
		name, phase string
		switched    bool
		events      string
		current     int
	}{
		{"状態ファイルなし", "", false, "rolled_back,started,succeeded", 2},
		{"切り替え前", "applying", false, "rolled_back,started,succeeded", 2},
		{"切り替え後", "applying", true, "succeeded", 2},
		{"ロールバック中", "rolling_back", true, "rolled_back", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := setup(t)
			f.deploy(1)
			f.publish(2, "")
			var id int64
			must(t, f.db.QueryRow(t.Context(), `INSERT INTO deploys(event,previous_version,new_version)
 VALUES ('started',$1,$2) RETURNING deploy_id`, f.sha(1), f.sha(2)).Scan(&id))
			if tc.phase != "" {
				must(t, os.Mkdir(f.path(2), 0755))
				previous := f.path(1)
				b, err := json.Marshal(deployState{ID: id, Target: f.name(2), Previous: &previous, Phase: tc.phase})
				must(t, err)
				must(t, os.WriteFile(filepath.Join(f.root, "deploy-state.json"), b, 0600))
			}
			if tc.switched {
				must(t, os.Remove(filepath.Join(f.root, "current")))
				must(t, os.Symlink(f.path(2), filepath.Join(f.root, "current")))
			}
			f.runOK()
			f.checkCurrent(tc.current)
			f.checkEvents("started,succeeded,started," + tc.events)
			if _, err := os.Stat(filepath.Join(f.root, "deploy-state.json")); !os.IsNotExist(err) {
				t.Fatal("状態ファイルが残っています")
			}
		})
	}
}

func Test起動確認中のSIGTERMでは戻さず次回の実行で成功する(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	f.publish(2, "")
	probing := make(chan struct{}, 1)
	f.mu.Lock()
	f.probing = probing
	f.mu.Unlock()
	f.healthTimeout = 5 * time.Second
	done := make(chan error, 1)
	go func() { done <- runWithSignals(t.Context(), f.config, nil) }()
	select {
	case <-probing:
		must(t, syscall.Kill(os.Getpid(), syscall.SIGTERM))
	case err := <-done:
		t.Fatalf("起動確認の前に終了しました: %v", err)
	case <-time.After(10 * time.Second):
		t.Fatal("起動確認が始まりません")
	}
	if err := <-done; !errors.Is(err, context.Canceled) {
		t.Fatalf("中断されませんでした: %v", err)
	}
	f.checkCurrent(2)
	f.checkEvents("started,succeeded,started")
	f.mu.Lock()
	f.probing = nil
	f.mu.Unlock()
	f.runOK()
	f.checkCurrent(2)
	f.checkEvents("started,succeeded,started,succeeded")
}

func Test復旧待ちの間に始めた適用が中断しても使用中のバージョンを起動する(t *testing.T) {
	for _, saved := range []bool{true, false} {
		f := setup(t)
		f.deploy(1)
		var id int64
		must(t, f.db.QueryRow(t.Context(), `INSERT INTO deploys(event,previous_version,new_version)
 VALUES ('started',$1,$2) RETURNING deploy_id`, f.sha(1), f.sha(3)).Scan(&id))
		if saved {
			previous := f.path(1)
			b, err := json.Marshal(deployState{ID: id, Target: f.name(3), Previous: &previous, Phase: "applying"})
			must(t, err)
			must(t, os.WriteFile(filepath.Join(f.root, "deploy-state.json"), b, 0600))
		}
		// 前の回のロールバックに失敗し、API が止まっている状態にする。
		must(t, os.Remove(filepath.Join(f.root, "running")))
		f.failHealth(1)
		f.runError()
		f.checkEvents("started,succeeded,started")
		f.checkSent(1, 1)
		f.failHealth()
		must(t, os.Remove(filepath.Join(f.root, "running")))
		f.runOK()
		f.checkCurrent(1)
		f.checkEvents("started,succeeded,started,rolled_back")
		f.checkSent(2, 2)
	}
}

func Test終了を記録した後の中断ではAPIを再起動しない(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	var id int64
	must(t, f.db.QueryRow(t.Context(), "SELECT max(deploy_id) FROM deploys WHERE event='started'").Scan(&id))
	b, err := json.Marshal(deployState{ID: id, Target: f.name(1), Phase: "applying"})
	must(t, err)
	must(t, os.WriteFile(filepath.Join(f.root, "deploy-state.json"), b, 0600))
	must(t, os.Remove(f.systemctl))
	f.runOK()
	f.checkCurrent(1)
	f.checkEvents("started,succeeded")
	if _, err := os.Stat(filepath.Join(f.root, "deploy-state.json")); !os.IsNotExist(err) {
		t.Fatal("状態ファイルが残っています")
	}
}

func TestDBの復元で開始の記録が消えたら何も変えずに確認を求める(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	f.publish(2, "")
	previous := f.path(1)
	b, err := json.Marshal(deployState{ID: 1 << 60, Target: f.name(2), Previous: &previous, Phase: "applying"})
	must(t, err)
	state := filepath.Join(f.root, "deploy-state.json")
	must(t, os.WriteFile(state, b, 0600))
	f.runError()
	f.checkCurrent(1)
	f.checkVersions(1)
	f.checkEvents("started,succeeded")
	f.checkSent(1, 1)
	must(t, os.Remove(state))
	f.runOK()
	f.checkCurrent(2)
	f.checkSent(2, 2)
}

func Test切り替えの途中で中断していても手動でロールバックできる(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	f.deploy(2)
	f.deploy(3)
	var id int64
	must(t, f.db.QueryRow(t.Context(), `INSERT INTO deploys(event,previous_version,new_version)
 VALUES ('started',$1,$2) RETURNING deploy_id`, f.sha(3), f.sha(4)).Scan(&id))
	must(t, os.Mkdir(f.path(4), 0755))
	previous := f.path(3)
	b, err := json.Marshal(deployState{ID: id, Target: f.name(4), Previous: &previous, Phase: "applying"})
	must(t, err)
	must(t, os.WriteFile(filepath.Join(f.root, "deploy-state.json"), b, 0600))
	must(t, os.Remove(filepath.Join(f.root, "current")))
	must(t, os.Symlink(f.path(4), filepath.Join(f.root, "current")))
	f.runOK("rollback", f.name(1))
	f.checkCurrent(1)
	f.checkEvents(strings.Repeat("started,succeeded,", 4) + "started,succeeded")
	f.checkVersions(1, 2, 3, 4)
}

func TestVMの停止中に起動確認が失敗しても前に戻さない(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	f.failHealth(2)
	f.publish(2, "")
	system := filepath.Join(f.root, "system")
	must(t, os.WriteFile(system, []byte("stopping\n"), 0600))
	f.runError()
	f.checkCurrent(2)
	f.checkEvents("started,succeeded,started")
	must(t, os.WriteFile(system, []byte("running\n"), 0600))
	f.failHealth()
	f.runOK()
	f.checkCurrent(2)
	f.checkEvents("started,succeeded,started,succeeded")
}

func Test起動確認の途中でNginxが止まっても前に戻さない(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	f.publish(2, "")
	f.stopNginxAfterStart(2)
	f.runError()
	f.checkCurrent(2)
	f.checkEvents("started,succeeded,started")
	f.stopNginxAfterStart(0)
	f.runOK()
	f.checkCurrent(2)
	f.checkEvents("started,succeeded,started,succeeded")
}

func Test戻り先も応答しない間は復旧を続け修正版を適用できる(t *testing.T) {
	for _, method := range []string{"戻り先の復旧", "修正版の公開"} {
		t.Run(method, func(t *testing.T) {
			f := setup(t)
			f.deploy(1)
			f.failHealth(1, 2)
			f.publish(2, "")
			f.runError()
			f.checkCurrent(1)
			f.checkEvents("started,succeeded,started")
			f.checkSent(2, 1)
			f.publish(3, "SHA-256")
			f.runError()
			f.checkEvents("started,succeeded,started")
			f.checkSent(2, 1)
			if method == "戻り先の復旧" {
				f.failHealth(2)
				f.runError()
				f.checkCurrent(1)
				f.checkEvents("started,succeeded,started,rolled_back")
				f.checkSent(3, 1)
			} else {
				f.deploy(3)
				f.checkCurrent(3)
				f.checkEvents("started,succeeded,started,failed,started,succeeded")
				f.checkSent(3, 2)
			}
		})
	}
}

func Test戻り先がなくても次回の実行で起動できれば成功する(t *testing.T) {
	f := setup(t)
	f.failHealth(1)
	f.publish(1, "")
	f.runError()
	f.checkEvents("started")
	f.checkSent(1, 0)
	f.failHealth()
	f.runOK()
	f.checkCurrent(1)
	f.checkEvents("started,succeeded")
	f.checkSent(2, 1)
}

func Test必要なマイグレーションが適用済みのときだけ切り替える(t *testing.T) {
	f := setup(t)
	var applied int64
	must(t, f.db.QueryRow(t.Context(), "SELECT max(migration_number) FROM schema_migrations").Scan(&applied))
	f.publish(1, "")
	f.mu.Lock()
	*f.latestJSON.Migration = applied + 1
	f.mu.Unlock()
	f.runError()
	f.checkEvents("")
	f.checkVersions()
	f.checkSent(0, 0)
	f.mu.Lock()
	*f.latestJSON.Migration = applied
	f.mu.Unlock()
	f.runOK()
	f.checkCurrent(1)
	f.checkSent(1, 1)
}

func Test不正なアーカイブは配置せず通知も送らない(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	for _, defect := range []string{"SHA-256", "VERSION", "parent", "link", "count", "expanded", "download"} {
		t.Log(defect)
		f.publish(2, defect)
		f.runError()
		f.checkCurrent(1)
		f.checkVersions(1)
		f.checkEvents("started,succeeded")
		f.checkSent(1, 1)
	}
}

func Test通知に成功するまで結果を再送しハートビートを止める(t *testing.T) {
	f := setup(t)
	down := filepath.Join(f.root, "slack-down")
	must(t, os.WriteFile(down, nil, 0600))
	f.publish(1, "")
	f.runError()
	f.runError()
	f.checkSent(0, 0)
	must(t, os.Remove(down))
	f.runOK()
	f.runOK()
	f.checkSent(1, 2)
	b, err := os.ReadFile(filepath.Join(f.root, "messages"))
	must(t, err)
	if !strings.Contains(string(b), f.sha(1)) {
		t.Fatal("再送した通知に対象の commit がありません")
	}
}

func Test手動で戻したバージョンも含めて成功が新しい順に三つ残す(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	f.deploy(2)
	f.deploy(3)
	f.runOK("rollback", f.name(1))
	f.checkCurrent(1)
	f.checkSent(3, 3)
	f.runOK()
	f.checkCurrent(1)
	f.checkEvents(strings.Repeat("started,succeeded,", 3) + "started,succeeded")
	f.checkSent(4, 4)
	f.deploy(4)
	f.checkCurrent(4)
	f.checkVersions(1, 3, 4)
}

func Testページのcommitが違うと前のバージョンに戻る(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	f.publish(2, "page")
	f.runOK()
	f.checkCurrent(1)
	f.checkEvents("started,succeeded,started,rolled_back")
	f.checkSent(2, 2)
}

func Testサイトがないバージョンにも手動と自動の両方で戻せる(t *testing.T) {
	f := setup(t)
	f.deploy(1)
	// サイトの配信を始める前のリリースと同じ中身にする。
	must(t, os.RemoveAll(filepath.Join(f.path(1), "site")))
	f.deploy(2)
	f.runOK("rollback", f.name(1))
	f.checkCurrent(1)
	f.publish(3, "page")
	f.runOK()
	f.checkCurrent(1)
	f.checkEvents(strings.Repeat("started,succeeded,", 3) + "started,rolled_back")
}

func Test残っているバージョンが使う静的ファイルだけを共通ディレクトリに残す(t *testing.T) {
	f := setup(t)
	for n := 1; n <= 4; n++ {
		f.deploy(n)
	}
	f.checkVersions(2, 3, 4)
	entries, err := os.ReadDir(filepath.Join(f.root, "assets", "_astro"))
	must(t, err)
	var got []string
	for _, entry := range entries {
		got = append(got, entry.Name())
	}
	if want := []string{"2.css", "3.css", "4.css", "common.css"}; !slices.Equal(got, want) {
		t.Fatalf("_astro=%v、期待=%v", got, want)
	}
}

func Testアーカイブの照合に成功したときだけSHA256を出力する(t *testing.T) {
	commit := strings.Repeat("a", 40)
	var archiveBuf bytes.Buffer
	gz := gzip.NewWriter(&archiveBuf)
	tw := tar.NewWriter(gz)
	content := commit + "\n"
	must(t, tw.WriteHeader(&tar.Header{Name: "VERSION", Typeflag: tar.TypeReg, Size: int64(len(content)), Mode: 0644}))
	_, err := io.WriteString(tw, content)
	must(t, err)
	must(t, tw.Close())
	must(t, gz.Close())
	archiveBytes := archiveBuf.Bytes()
	sum := sha256.Sum256(archiveBytes)
	wantDigest := hex.EncodeToString(sum[:])

	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/site/portfolio-"+commit+".tar.gz" {
			w.Write(archiveBytes)
			return
		}
		http.NotFound(w, r)
	}))
	t.Cleanup(server.Close)

	transport := server.Client().Transport.(*http.Transport).Clone()
	transport.Proxy = nil
	j := &job{
		config: config{
			baseURL:        server.URL + "/site/",
			requestTimeout: 5 * time.Second,
			transport:      transport,
		},
	}

	origWriter := log.Writer()
	origFlags := log.Flags()
	t.Cleanup(func() {
		log.SetOutput(origWriter)
		log.SetFlags(origFlags)
	})
	log.SetFlags(0)

	t.Run("照合に成功したとき", func(t *testing.T) {
		var out bytes.Buffer
		log.SetOutput(&out)
		migration := int64(0)
		m := manifest{
			Release:   42,
			Commit:    commit,
			Size:      int64(len(archiveBytes)),
			SHA256:    wantDigest,
			Migration: &migration,
		}
		if err := j.download(t.Context(), m, t.TempDir()); err != nil {
			t.Fatalf("download に失敗しました: %v", err)
		}
		wantLine := fmt.Sprintf("42-%s: sha256 %s\n", commit, wantDigest)
		if out.String() != wantLine {
			t.Fatalf("出力=%q、期待=%q", out.String(), wantLine)
		}
	})

	t.Run("SHA-256が一致しないとき", func(t *testing.T) {
		var out bytes.Buffer
		log.SetOutput(&out)
		bad := sum
		bad[0] ^= 1
		migration := int64(0)
		m := manifest{
			Release:   42,
			Commit:    commit,
			Size:      int64(len(archiveBytes)),
			SHA256:    hex.EncodeToString(bad[:]),
			Migration: &migration,
		}
		if err := j.download(t.Context(), m, t.TempDir()); err == nil {
			t.Fatal("照合失敗のはずの download が成功しました")
		}
		if out.Len() != 0 {
			t.Fatalf("失敗時に出力がありました: %q", out.String())
		}
	})

	t.Run("サイズが一致しないとき", func(t *testing.T) {
		var out bytes.Buffer
		log.SetOutput(&out)
		migration := int64(0)
		m := manifest{
			Release:   42,
			Commit:    commit,
			Size:      int64(len(archiveBytes)) + 1,
			SHA256:    wantDigest,
			Migration: &migration,
		}
		if err := j.download(t.Context(), m, t.TempDir()); err == nil {
			t.Fatal("サイズ不一致のはずの download が成功しました")
		}
		if out.Len() != 0 {
			t.Fatalf("失敗時に出力がありました: %q", out.String())
		}
	})
}

func captureLog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	origWriter := log.Writer()
	origFlags := log.Flags()
	log.SetOutput(&buf)
	log.SetFlags(0)
	t.Cleanup(func() {
		log.SetOutput(origWriter)
		log.SetFlags(origFlags)
	})
	return &buf
}

func countLogLine(output, want string) int {
	count := 0
	for _, line := range strings.Split(output, "\n") {
		if line == want {
			count++
		}
	}
	return count
}

func Testロールバック失敗のログは一度だけ出て復旧後にrolled_backが出る(t *testing.T) {
	f := setup(t)
	buf := captureLog(t)
	f.deploy(1)
	f.failHealth(1, 2)
	f.publish(2, "")
	for range 3 {
		f.runError()
	}
	if got := countLogLine(buf.String(), f.name(2)+": failed"); got != 1 {
		t.Fatalf("failed 行=%d 件、期待=1 件\n%s", got, buf.String())
	}
	f.failHealth(2)
	f.runOK()
	if got := countLogLine(buf.String(), f.name(2)+": failed"); got != 1 {
		t.Fatalf("復旧後の failed 行=%d 件、期待=1 件\n%s", got, buf.String())
	}
	if got := countLogLine(buf.String(), f.name(2)+": rolled_back"); got != 1 {
		t.Fatalf("rolled_back 行=%d 件、期待=1 件\n%s", got, buf.String())
	}
}

func Test戻り先がないときのfailedログは一度だけ出る(t *testing.T) {
	f := setup(t)
	buf := captureLog(t)
	f.failHealth(1)
	f.publish(1, "")
	f.runError()
	f.runError()
	f.failHealth()
	f.runOK()
	if got := countLogLine(buf.String(), f.name(1)+": failed"); got != 1 {
		t.Fatalf("failed 行=%d 件、期待=1 件\n%s", got, buf.String())
	}
}

func TestSlack送信に失敗し続けてもfailedログは一度だけ出る(t *testing.T) {
	f := setup(t)
	buf := captureLog(t)
	f.deploy(1)
	must(t, os.WriteFile(filepath.Join(f.root, "slack-down"), nil, 0600))
	f.failHealth(1, 2)
	f.publish(2, "")
	for range 3 {
		f.runError()
	}
	if got := countLogLine(buf.String(), f.name(2)+": failed"); got != 1 {
		t.Fatalf("failed 行=%d 件、期待=1 件\n%s", got, buf.String())
	}
	f.checkSent(1, 1)
	must(t, os.Remove(filepath.Join(f.root, "slack-down")))
	f.failHealth(2)
	f.runOK()
}

func Test手動ロールバックの失敗は次の定期実行でfailedログが一度だけ出る(t *testing.T) {
	f := setup(t)
	buf := captureLog(t)
	f.deploy(1)
	f.deploy(2)
	f.failHealth(1, 2)
	if err := run(f.Context(), f.config, []string{"rollback", f.name(1)}); err == nil {
		t.Fatal("失敗するはずの手動ロールバックが成功しました")
	}
	if got := countLogLine(buf.String(), f.name(1)+": failed"); got != 0 {
		t.Fatalf("手動実行で failed 行が出ました: %d 件\n%s", got, buf.String())
	}
	f.runError()
	f.runError()
	if got := countLogLine(buf.String(), f.name(1)+": failed"); got != 1 {
		t.Fatalf("定期実行での failed 行=%d 件、期待=1 件\n%s", got, buf.String())
	}
	f.failHealth()
	f.runOK()
}

func Test成功と通常のロールバックではfailedログが出ない(t *testing.T) {
	f := setup(t)
	buf := captureLog(t)
	f.deploy(1)
	f.failHealth(2)
	f.deploy(2)
	if strings.Contains(buf.String(), ": failed") {
		t.Fatalf("不要な failed 行が出ました:\n%s", buf.String())
	}
	if got := countLogLine(buf.String(), f.name(1)+": succeeded"); got != 1 {
		t.Fatalf("succeeded 行=%d 件、期待=1 件", got)
	}
	if got := countLogLine(buf.String(), f.name(2)+": rolled_back"); got != 1 {
		t.Fatalf("rolled_back 行=%d 件、期待=1 件", got)
	}
}

func Test状態ファイルは6項目とfailure_logged付き7項目を読める(t *testing.T) {
	target := "1-" + strings.Repeat("a", 40)
	prev := "/opt/portfolio/releases/0-" + strings.Repeat("b", 40)
	base := fmt.Sprintf(`"deploy_id":1,"target":%q,"previous":%q,"phase":"rolling_back","manual":false,"alerted":false`, target, prev)

	s, err := parseState([]byte("{" + base + "}"))
	must(t, err)
	if s.FailureLogged {
		t.Fatal("6 項目のファイルで FailureLogged が true になりました")
	}
	for _, want := range []bool{false, true} {
		s, err = parseState([]byte(fmt.Sprintf("{%s,\"failure_logged\":%t}", base, want)))
		must(t, err)
		if s.FailureLogged != want {
			t.Fatalf("FailureLogged=%t、期待=%t", s.FailureLogged, want)
		}
	}
	invalid := []string{
		fmt.Sprintf(`{"deploy_id":1,"target":%q,"previous":%q,"phase":"rolling_back","manual":false}`, target, prev),
		"{" + base + `,"extra":true}`,
		"{" + base + `,"failure_logged":"true"}`,
		"{" + base + `,"failure_logged":null}`,
		"{" + base + `,"failure_logged":true,"extra":true}`,
	}
	for _, raw := range invalid {
		if _, err := parseState([]byte(raw)); err == nil {
			t.Fatalf("不正な状態ファイルを受け入れました: %s", raw)
		}
	}
}
