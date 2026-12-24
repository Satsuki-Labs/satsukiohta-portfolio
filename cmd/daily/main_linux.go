// portfolio-daily は監視データを取り込み、JST の日付ごとに集計する。
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/job"
	"github.com/jackc/pgx/v5"
)

var jst = time.FixedZone("JST", 9*60*60)

const day = 24 * time.Hour

type config struct {
	dsn, exe, credentials, notify, ping                               string
	api, monitorURL, monitorID, startDate                             string
	resourceUsageStart, kernelLogStart, nginxLogStart                 string
	cloudflareAPI, httpRequestsStart, firewallEventsStart             string
	nginxLogs, journalctl                                             string
	timeout, dbTimeout, retry, requestTimeout, sendTimeout, killGrace time.Duration
	logTimeout, manualLogTimeout, manualTimeout                       time.Duration
	cloudflareTimeout, manualCloudflareTimeout                        time.Duration
	honeypotStart                                                     string
	honeypotTransport                                                 http.RoundTripper
	honeypotTimeout, manualHoneypotTimeout                            time.Duration
	now                                                               func(context.Context, *pgx.Conn) (time.Time, error)
}

func defaults() config {
	return config{
		dsn:                     "host=/var/run/postgresql dbname=portfolio user=portfolio_daily",
		exe:                     "/proc/self/exe",
		credentials:             os.Getenv("CREDENTIALS_DIRECTORY"),
		notify:                  "/usr/local/sbin/portfolio-notify.sh",
		ping:                    "/usr/local/sbin/portfolio-ping.sh",
		api:                     "https://api.uptimerobot.com/v3",
		monitorURL:              "https://satsukiohta.dev/api/health",
		monitorID:               os.Getenv("UPTIMEROBOT_MONITOR_ID"),
		startDate:               os.Getenv("UPTIMEROBOT_START_DATE"),
		resourceUsageStart:      os.Getenv("RESOURCE_USAGE_START_DATE"),
		kernelLogStart:          os.Getenv("KERNEL_LOG_START_DATE"),
		nginxLogStart:           os.Getenv("NGINX_LOG_START_DATE"),
		cloudflareAPI:           "https://api.cloudflare.com/client/v4/graphql",
		httpRequestsStart:       os.Getenv("CLOUDFLARE_HTTP_REQUESTS_START_DATE"),
		firewallEventsStart:     os.Getenv("CLOUDFLARE_FIREWALL_EVENTS_START_DATE"),
		nginxLogs:               "/var/log/nginx",
		journalctl:              "/usr/bin/journalctl",
		timeout:                 12 * time.Minute,
		manualTimeout:           18 * time.Minute,
		dbTimeout:               10 * time.Second,
		retry:                   time.Second,
		requestTimeout:          30 * time.Second,
		sendTimeout:             time.Minute,
		killGrace:               3 * time.Second,
		logTimeout:              2 * time.Minute,
		manualLogTimeout:        3 * time.Minute,
		cloudflareTimeout:       time.Minute,
		manualCloudflareTimeout: 3 * time.Minute,
		honeypotStart:           os.Getenv("HONEYPOT_START_DATE"),
		honeypotTransport:       &http.Transport{DisableCompression: true, DisableKeepAlives: true},
		honeypotTimeout:         time.Minute,
		manualHoneypotTimeout:   3 * time.Minute,
		now: func(ctx context.Context, db *pgx.Conn) (time.Time, error) {
			var now time.Time
			err := db.QueryRow(ctx, "SELECT now()").Scan(&now)
			return now, err
		},
	}
}

func main() {
	log.SetFlags(0)
	os.Exit(execute(context.Background(), defaults(), os.Args[1:]))
}

func parseDate(s string) (time.Time, error) {
	d, err := time.ParseInLocation(time.DateOnly, s, jst)
	if err != nil || d.Year() < 1 {
		return time.Time{}, errors.New("日付の形式が不正です")
	}
	return d, nil
}

// startDate は、処理を無効にする none のとき、ゼロ値を返す。
func startDate(name, value string) (time.Time, error) {
	if value == "none" {
		return time.Time{}, nil
	}
	d, err := parseDate(value)
	if err != nil {
		return d, fmt.Errorf("%s が不正です", name)
	}
	return d, nil
}

func execute(ctx context.Context, c config, args []string, additional ...task) int {
	var target time.Time
	var err error
	if len(args) == 1 && args[0] != "auto" {
		target, err = parseDate(args[0])
	}
	if len(args) != 1 || err != nil {
		log.Print("使い方: portfolio-daily auto | YYYY-MM-DD")
		return 2
	}
	timeout := c.timeout
	if !target.IsZero() {
		timeout = c.manualTimeout
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	if err := run(ctx, c, target, additional); err != nil {
		log.Print(oneLine(err))
		return 1
	}
	return 0
}

func oneLine(err error) string {
	return strings.NewReplacer("\n", " ", "\r", " ").Replace(err.Error())
}

type task struct {
	name      string
	firstDate time.Time
	run       func(context.Context, pgx.Tx, int64, time.Time) error
}

func (t task) accepts(target, today time.Time) bool {
	first, limit := t.firstDate, 30
	if t.name == honeypotTask {
		first = time.Date(2026, 12, 22, 0, 0, 0, 0, jst)
		limit = 60
	}
	return !target.Before(first) && !target.Before(today.Add(-time.Duration(limit)*day))
}

type batch struct {
	config
	db         *pgx.Conn
	now, today time.Time
	// startedAt は now を取得したときの時計。経過時間を now に足して現在時刻を求める。
	startedAt time.Time
	version   string
	failures  []failure
	expired   []targetDay
	hpBuffer  []byte
	// pendingStatus は処理中の日の分。コミットした後に statusLines へ移す。
	pendingStatus, statusLines []string
}

func run(ctx context.Context, c config, target time.Time, additional []task) error {
	exe, err := os.Readlink(c.exe)
	if err != nil {
		return err
	}
	data, err := os.ReadFile(filepath.Join(filepath.Dir(exe), "..", "VERSION"))
	if err != nil {
		return err
	}
	b := batch{config: c, version: strings.TrimSuffix(string(data), "\n")}
	if !regexp.MustCompile("^[0-9a-f]{40}$").MatchString(b.version) {
		return errors.New("VERSION が不正です")
	}

	usageStart, err := startDate("RESOURCE_USAGE_START_DATE", c.resourceUsageStart)
	if err != nil {
		return err
	}
	kernelStart, err := startDate("KERNEL_LOG_START_DATE", c.kernelLogStart)
	if err != nil {
		return err
	}
	nginxStart, err := startDate("NGINX_LOG_START_DATE", c.nginxLogStart)
	if err != nil {
		return err
	}
	requestsStart, err := startDate("CLOUDFLARE_HTTP_REQUESTS_START_DATE", c.httpRequestsStart)
	if err != nil {
		return err
	}
	eventsStart, err := startDate("CLOUDFLARE_FIREWALL_EVENTS_START_DATE", c.firewallEventsStart)
	if err != nil {
		return err
	}
	hpStart, err := startDate("HONEYPOT_START_DATE", c.honeypotStart)
	if err != nil {
		return err
	}
	manual := !target.IsZero()

	var tasks []task
	var u *uptimeRobot
	if c.monitorID != "none" {
		id, idErr := strconv.ParseUint(c.monitorID, 10, 64)
		start, dateErr := parseDate(c.startDate)
		if idErr != nil || id == 0 || dateErr != nil {
			return errors.New("UptimeRobot のモニター ID または開始日が不正です")
		}
		u = newUptimeRobot(c, id, start)
		tasks = append(tasks, task{uptimeRobotTask, start, u.collect})
	}
	if !usageStart.IsZero() {
		tasks = append(tasks, task{resourceUsageTask, usageStart, collectResourceUsage})
	}
	logTimeout, cloudflareTimeout := c.logTimeout, c.cloudflareTimeout
	if manual {
		logTimeout, cloudflareTimeout = c.manualLogTimeout, c.manualCloudflareTimeout
	}
	if !kernelStart.IsZero() {
		tasks = append(tasks, logTask(kernelTask, kernelStart, logTimeout, c.countKernel))
	}
	// 外部からのアクセスで大きくなる Nginx のログは、カーネルのログの後に読む。
	if !nginxStart.IsZero() {
		tasks = append(tasks, logTask(nginxTask, nginxStart, logTimeout, c.countNginx))
	}
	cf := &cloudflare{config: c, client: c.httpClient()}
	if !requestsStart.IsZero() {
		tasks = append(tasks, limitedTask(httpRequestsTask, requestsStart, cloudflareTimeout, cf.countStatuses))
	}
	// 攻撃で大きくなるファイアウォールのイベントはステータスコードの後に取得する。
	if !eventsStart.IsZero() {
		tasks = append(tasks, limitedTask(firewallEventsTask, eventsStart, cloudflareTimeout, cf.countEvents))
	}
	tasks = append(tasks, additional...)
	if !hpStart.IsZero() {
		limit := c.honeypotTimeout
		if manual {
			limit = c.manualHoneypotTimeout
		}
		tasks = append(tasks, limitedTask(honeypotTask, hpStart, limit, b.honeypot))
	}
	if err := b.connect(ctx); err != nil {
		return err
	}
	defer func() { b.db.Close(ctx) }()
	now, err := c.now(ctx, b.db)
	if err != nil {
		return err
	}
	b.now, b.startedAt = now.In(jst), time.Now()
	b.today = time.Date(b.now.Year(), b.now.Month(), b.now.Day(), 0, 0, 0, 0, jst)
	if manual {
		if !target.Before(b.today) ||
			target.Equal(b.today.Add(-day)) && b.now.Hour() < 7 {
			return errors.New("指定日は取り込みの対象外です")
		}
		var eligible []task
		for _, t := range tasks {
			if t.accepts(target, b.today) {
				eligible = append(eligible, t)
			}
		}
		if len(eligible) == 0 {
			return errors.New("指定日に有効な処理がありません")
		}
		tasks = eligible
	}

	if u != nil && (!manual || (task{name: uptimeRobotTask, firstDate: u.start}).accepts(target, b.today)) {
		u.sampleErr = u.saveSamples(ctx, b.db, b.now)
		if u.sampleErr != nil {
			log.Printf("%s: %s", uptimeRobotTask, oneLine(u.sampleErr))
		}
	}
	if manual {
		return b.manual(ctx, tasks, target)
	}
	if b.now.Hour() < 7 {
		return b.send(ctx)
	}
	for _, t := range tasks {
		for date := b.today.Add(-7 * day); date.Before(b.today); date = date.Add(day) {
			if date.Before(t.firstDate) {
				continue
			}
			if err := b.process(ctx, t, date); err != nil {
				return err
			}
		}
		if b.now.Hour() >= 10 {
			if err := b.findExpired(ctx, t); err != nil {
				return err
			}
		}
	}
	if u != nil {
		if err := b.finishSamples(ctx, u); err != nil {
			return err
		}
	}
	if !usageStart.IsZero() {
		if err := b.deleteResourceUsageSamples(ctx); err != nil {
			return err
		}
	}
	return b.send(ctx)
}

func (b *batch) manual(ctx context.Context, tasks []task, target time.Time) error {
	for _, t := range tasks {
		if err := b.process(ctx, t, target); err != nil {
			return err
		}
	}
	if len(b.failures) > 0 {
		return errors.New("指定日の取り込みに失敗しました")
	}
	return nil
}

func (b *batch) send(ctx context.Context) error {
	send := func(body, script string, args ...string) error {
		sendCtx, cancel := context.WithTimeout(ctx, b.sendTimeout)
		defer cancel()
		return job.Script(sendCtx, b.killGrace, body, script, args...)
	}
	var err error
	if b.now.Hour() >= 10 && len(b.failures)+len(b.expired) > 0 {
		err = send(message(b.now, b.failures, b.expired), b.notify)
		if err == nil {
			err = b.recordExpired(ctx)
		}
	}
	if len(b.statusLines) > 0 {
		err = errors.Join(err, send(statusMessage(b.now, b.statusLines), b.notify))
	}
	if err != nil {
		return err
	}
	return send("", b.ping, "hc-ping-daily")
}

func (b *batch) recordExpired(ctx context.Context) error {
	for _, d := range b.expired {
		if _, err := b.db.Exec(ctx, `WITH started AS (
 INSERT INTO daily_job_runs(task,target_date,event,job_version) VALUES ($1,$2,'started',$3)
 RETURNING daily_job_run_id,task,target_date)
 INSERT INTO daily_job_runs(task,target_date,event,started_run_id,failure_reason)
 SELECT task,target_date,'failed',daily_job_run_id,'expired' FROM started`, d.name, d.date, b.version); err != nil {
			return err
		}
	}
	return nil
}

type codedError struct {
	code string
	err  error
}

func (e *codedError) Error() string { return fmt.Sprintf("%s: %v", e.code, e.err) }
func (e *codedError) Unwrap() error { return e.err }
func reason(err error) string {
	var e *codedError
	if errors.As(err, &e) {
		return e.code
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return "timeout"
	}
	return "internal_error"
}
