// portfolio-metrics は本番 VM の使用率を読み取り、DB に 1 行追加する。
package main

import (
	"context"
	"errors"
	"log"
	"os"
	"strings"
	"syscall"
	"time"

	"github.com/Satsuki-Labs/satsukiohta-portfolio/internal/job"
)

type config struct {
	proc, state, dsn                         string
	notify, ping                             string
	statfs                                   func(string, *syscall.Statfs_t) error
	dbTimeout, retry, sendTimeout, killGrace time.Duration
}

func defaults() config {
	return config{
		proc:        "/proc",
		state:       "/run/portfolio-metrics/state.json",
		dsn:         "host=/var/run/postgresql dbname=portfolio user=portfolio_metrics",
		notify:      "/usr/local/sbin/portfolio-notify.sh",
		ping:        "/usr/local/sbin/portfolio-ping.sh",
		statfs:      syscall.Statfs,
		dbTimeout:   10 * time.Second,
		retry:       time.Second,
		sendTimeout: 35 * time.Second,
		killGrace:   3 * time.Second,
	}
}

func main() {
	log.SetFlags(0)
	err := errors.New("引数は受け付けません")
	if len(os.Args) == 1 {
		err = run(context.Background(), defaults())
	}
	if err != nil {
		log.Print(strings.NewReplacer("\n", " ", "\r", " ").Replace(err.Error()))
		os.Exit(1)
	}
}

func run(ctx context.Context, c config) error {
	cleanErr := c.removeLeftovers()
	cpu, cpuErr := c.readCPU()
	memory, memoryErr := c.readMemory()
	disk, diskErr := c.readDisk()
	load, loadErr := c.readFirst("loadavg")
	readErr := errors.Join(cpuErr, memoryErr, diskErr, loadErr)

	s, loadStateErr := c.loadState()
	var saveErr, insertErr, alertErr error
	// 前回から間もないときは前回の値を残し、次の定期実行で 1 分の平均を計算できるようにする。
	if cpuErr == nil && !tooSoon(s.CPU, cpu) {
		percent, ok := cpuPercent(s.CPU, cpu)
		s.CPU = &cpu
		// 追加に失敗しても次の分から再開できるよう、DB に接続する前に保存する。
		saveErr = c.save(s)
		if ok && readErr == nil {
			insertErr = c.insert(ctx, percent, memory, disk.percent, load)
		}
	}
	send, cancel := context.WithTimeout(ctx, c.sendTimeout)
	defer cancel()
	// ディスクがいっぱいで DB が止まったときにも知らせるため、追加に失敗しても通知する。
	if diskErr == nil {
		alertErr = c.alertDisk(send, s, disk)
	}
	if err := errors.Join(cleanErr, readErr, loadStateErr, saveErr, insertErr, alertErr); err != nil {
		return err
	}
	return job.Script(send, c.killGrace, "", c.ping, "hc-ping-metrics")
}
