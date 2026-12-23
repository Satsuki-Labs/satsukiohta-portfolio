package main

import (
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// user が 25%、idle が 75%。
var quarter = [8]uint64{250, 0, 0, 750}

func TestCPUとメモリの使用率は0から1の割合ではなく百分率で計算する(t *testing.T) {
	f := setup(t)
	f.runOK()
	f.tick(60, quarter)
	f.runOK()
	f.checkRows("25.00 75.00 50.00 1.25")
}

func TestCPUの使用率はiowaitを使用中に数えずstealを使用中に数える(t *testing.T) {
	f := setup(t)
	f.runOK()
	f.tick(60, [8]uint64{100, 0, 0, 500, 300, 0, 0, 100})
	f.runOK()
	f.checkRows("20.00 75.00 50.00 1.25")
}

func Test前回の値があれば使用率の行を1つ追加しハートビートを送る(t *testing.T) {
	f := setup(t)
	f.runOK()
	f.checkSent(0, 1)
	f.tick(60, quarter)
	f.runOK()
	f.checkRows("25.00 75.00 50.00 1.25")
	f.checkSent(0, 2)
}

func Test前回の値を使えないときは行を追加せずにハートビートを送り次の実行では追加する(t *testing.T) {
	for _, tc := range []struct {
		name    string
		prepare func(f *fixture)
	}{
		{"前回の値がない", func(f *fixture) { must(f.T, os.Remove(f.state)) }},
		{"状態ファイルを読めない", func(f *fixture) { f.write("state.json", "{") }},
		{"90秒を超えて古い", func(f *fixture) { f.tick(31, quarter) }},
		{"累積値の合計が減った", func(f *fixture) { f.cpu = [8]uint64{1, 1, 1, 9000, 200, 1, 1, 1}; f.tick(0, [8]uint64{}) }},
		{"iowaitの累積値が減った", func(f *fixture) { f.cpu[3] -= 750; f.cpu[4] -= 10; f.tick(0, [8]uint64{}) }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := setup(t)
			f.runOK()
			f.tick(60, quarter)
			tc.prepare(f)
			f.runOK()
			f.checkRows()
			f.checkSent(0, 2)
			f.tick(60, quarter)
			f.runOK()
			f.checkRows("25.00 75.00 50.00 1.25")
			f.checkSent(0, 3)
		})
	}
}

func Test前回から30秒未満のときは行を追加せず次の実行で前回の値からの平均を追加する(t *testing.T) {
	f := setup(t)
	f.runOK()
	f.tick(29, [8]uint64{200, 0, 0, 0})
	f.runOK()
	f.checkRows()
	f.checkSent(0, 2)
	f.tick(31, [8]uint64{50, 0, 0, 750})
	f.runOK()
	f.checkRows("25.00 75.00 50.00 1.25")
	f.checkSent(0, 3)
}

func TestDBに接続できないときはハートビートを送らずに失敗しディスクの通知は送る(t *testing.T) {
	f := setup(t)
	f.runOK()
	f.checkSent(0, 1)
	f.tick(60, quarter)
	f.setDisk(8500)
	f.dsn = "host=" + filepath.Join(f.dir, "none") + " dbname=portfolio"
	f.dbTimeout = 300 * time.Millisecond
	f.retry = 50 * time.Millisecond
	f.runError()
	f.checkRows()
	f.checkSent(1, 1)
}

func TestDBが再起動していても時間の上限までに接続できれば行を追加する(t *testing.T) {
	f := setup(t)
	f.runOK()
	f.tick(60, quarter)
	const socketDir = "/var/run/postgresql"
	link := filepath.Join(f.dir, "socket")
	if !strings.Contains(f.dsn, socketDir) {
		t.Fatalf("PORTFOLIO_TEST_DSN の host に %s を指定してください", socketDir)
	}
	f.dsn = strings.Replace(f.dsn, socketDir, link, 1)
	f.retry = 50 * time.Millisecond
	linked := make(chan error, 1)
	time.AfterFunc(300*time.Millisecond, func() { linked <- os.Symlink(socketDir, link) })
	f.runOK()
	must(t, <-linked)
	f.checkRows("25.00 75.00 50.00 1.25")
}

func Test同じ分の行があるときは行を増やさずに成功する(t *testing.T) {
	f := setup(t)
	f.runOK()
	f.waitMinute()
	f.tick(60, quarter)
	f.runOK()
	f.tick(60, [8]uint64{500, 0, 0, 500})
	f.runOK()
	f.checkRows("25.00 75.00 50.00 1.25")
	f.checkSent(0, 3)
}

func Testディスクの使用率が80パーセント以上になると1回だけ通知し75パーセント未満に下がると1回だけ通知する(t *testing.T) {
	f := setup(t)
	var messages [4]string
	for i, step := range []struct {
		used  uint64
		slack int
	}{
		{7999, 0}, {8000, 1}, {9000, 1}, {7999, 1}, {7500, 1}, {7499, 2}, {7999, 2}, {8000, 3},
	} {
		f.setDisk(step.used)
		f.runOK()
		f.checkSent(step.slack, i+1)
		if step.slack > 0 {
			messages[step.slack] = f.message()
		}
	}
	at := `\d{4}-\d{2}-\d{2} \d{2}:\d{2} JST`
	high := `<!channel> ⚠️ *[portfolio-web] ディスクの使用率が 80% 以上になりました*

prod の VM で、ディスクの使用率が 80.00% になりました（空き容量 2.0 GiB）。
いっぱいになると、PostgreSQL が書き込めなくなり、サイトの API にも影響が出ます。

余裕のあるうちに、下のメモを AI に渡して、原因の調査と空き容量の確保を進めてください（使用率がさらに上がっても、この通知は繰り返し届きません）。

` + "```" + `
日時: AT
対象: portfolio-web（prod の VM / Tailscale 経由の SSH）
ユニット: portfolio-metrics.service
結果: ディスクの使用率 80.00% / 空き容量 2.0 GiB
空き容量の確認: df -h /
使用量の内訳: sudo du -xh --max-depth=2 / | sort -h | tail -20
手順書: infra/server/metrics/README.md
` + "```" + `
`
	recovered := `[portfolio-web] ディスクの使用率が 75% 未満に下がりました（74.99% / 空き容量 2.4 GiB）
AT 時点の値です。対応は不要です。
`
	for i, want := range []string{high, recovered} {
		if got := regexp.MustCompile(at).ReplaceAllString(messages[i+1], "AT"); got != want {
			t.Fatalf("%d 件目の文面=%q、期待=%q", i+1, got, want)
		}
	}
}

func Test通知に失敗するとハートビートを送らずに失敗し次の実行でもう一度送る(t *testing.T) {
	f := setup(t)
	f.setDisk(8500)
	f.write("slack-down", "")
	f.runError()
	f.runError()
	f.checkSent(0, 0)
	must(t, os.Remove(filepath.Join(f.dir, "slack-down")))
	f.runOK()
	f.runOK()
	f.checkSent(1, 2)
}

func Test前回の強制終了で残った認証キーの一時ファイルを消し状態ファイルは残す(t *testing.T) {
	f := setup(t)
	f.runOK()
	f.write("portfolio-notify.x", "key")
	f.write("portfolio-ping.x", "key")
	f.tick(60, quarter)
	f.runOK()
	for _, name := range []string{"portfolio-notify.x", "portfolio-ping.x"} {
		if _, err := os.Stat(filepath.Join(f.dir, name)); !os.IsNotExist(err) {
			t.Fatalf("%s が残っています: %v", name, err)
		}
	}
	f.checkRows("25.00 75.00 50.00 1.25")
}

func Test通知とハートビートのスクリプトが終わらないときはタイムアウトして失敗し子プロセスも残らない(t *testing.T) {
	for _, name := range []string{"notify", "ping"} {
		t.Run(name, func(t *testing.T) {
			f := setup(t)
			f.setDisk(8500)
			f.sendTimeout = time.Second
			f.killGrace = time.Second
			// 子プロセスは SIGTERM を無視するので、SIGKILL を送らないと残る。
			f.writeScript(filepath.Join(f.dir, name), `trap 'rm secret; exit 143' TERM
touch secret
(trap '' TERM; exec sleep 60) &
echo $! > child
wait
`)
			f.runError()
			if _, err := os.Stat(filepath.Join(f.dir, "secret")); !os.IsNotExist(err) {
				t.Fatalf("スクリプトの trap が実行されていません: %v", err)
			}
			b, err := os.ReadFile(filepath.Join(f.dir, "child"))
			must(t, err)
			child, err := strconv.Atoi(strings.TrimSpace(string(b)))
			must(t, err)
			for end := time.Now().Add(5 * time.Second); !errors.Is(syscall.Kill(child, 0), syscall.ESRCH); time.Sleep(20 * time.Millisecond) {
				if time.Now().After(end) {
					t.Fatal("子プロセスが残っています")
				}
			}
		})
	}
}
