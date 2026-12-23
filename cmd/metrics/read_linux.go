package main

import (
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
)

// 前回からの時間がこの範囲にないと、1 分の平均とみなせない（秒）。
const (
	minAge = 30
	maxAge = 90
)

type cpuTimes struct {
	Total  uint64  `json:"total"`
	Idle   uint64  `json:"idle"`
	Uptime float64 `json:"uptime"`
}

type diskUsage struct {
	percent, freeGiB float64
}

func round(v float64) float64 { return math.Round(v*100) / 100 }

// readLine は、先頭の項目が label の行の、残りの項目を返す。
func (c config) readLine(file, label string) ([]string, error) {
	b, err := os.ReadFile(filepath.Join(c.proc, file))
	if err != nil {
		return nil, err
	}
	for line := range strings.Lines(string(b)) {
		if f := strings.Fields(line); len(f) > 1 && f[0] == label {
			return f[1:], nil
		}
	}
	return nil, fmt.Errorf("%s に %s の値がありません", file, label)
}

func (c config) readFirst(file string) (float64, error) {
	b, err := os.ReadFile(filepath.Join(c.proc, file))
	if err != nil {
		return 0, err
	}
	f := strings.Fields(string(b))
	if len(f) == 0 {
		return 0, fmt.Errorf("%s が空です", file)
	}
	v, err := strconv.ParseFloat(f[0], 64)
	if err != nil {
		return 0, fmt.Errorf("%s: %w", file, err)
	}
	return v, nil
}

func (c config) readCPU() (cpuTimes, error) {
	var t cpuTimes
	f, err := c.readLine("stat", "cpu")
	if err != nil {
		return t, err
	}
	// guest と guest_nice は user と nice に含まれているので、先頭の 8 つだけを使う。
	if len(f) < 8 {
		return t, errors.New("stat の cpu の値が足りません")
	}
	for i, s := range f[:8] {
		v, err := strconv.ParseUint(s, 10, 64)
		if err != nil {
			return t, fmt.Errorf("stat: %w", err)
		}
		t.Total += v
		if i == 3 || i == 4 { // idle と iowait
			t.Idle += v
		}
	}
	if t.Total == 0 {
		return t, errors.New("stat の cpu の合計が 0 です")
	}
	t.Uptime, err = c.readFirst("uptime")
	return t, err
}

// tooSoon は、適用や手動での実行により、前回から間もないときに true を返す。
func tooSoon(prev *cpuTimes, now cpuTimes) bool {
	return prev != nil && now.Uptime >= prev.Uptime && now.Uptime-prev.Uptime < minAge
}

// cpuPercent は、前回の値から 1 分の使用率を計算できないときに false を返す。
func cpuPercent(prev *cpuTimes, now cpuTimes) (float64, bool) {
	if prev == nil || now.Uptime < prev.Uptime || now.Uptime-prev.Uptime > maxAge ||
		now.Total <= prev.Total || now.Idle < prev.Idle {
		return 0, false
	}
	total, idle := now.Total-prev.Total, now.Idle-prev.Idle
	if idle > total {
		return 0, false
	}
	return round(100 * float64(total-idle) / float64(total)), true
}

func (c config) readMemory() (float64, error) {
	var v [2]uint64
	for i, label := range []string{"MemTotal:", "MemAvailable:"} {
		f, err := c.readLine("meminfo", label)
		if err != nil {
			return 0, err
		}
		if v[i], err = strconv.ParseUint(f[0], 10, 64); err != nil {
			return 0, fmt.Errorf("meminfo: %w", err)
		}
	}
	total, available := v[0], v[1]
	if total == 0 || available > total {
		return 0, fmt.Errorf("meminfo の値が不正です (MemTotal=%d, MemAvailable=%d)", total, available)
	}
	return round(100 * float64(total-available) / float64(total)), nil
}

func (c config) readDisk() (diskUsage, error) {
	var fs syscall.Statfs_t
	if err := c.statfs("/", &fs); err != nil {
		return diskUsage{}, fmt.Errorf("statfs: %w", err)
	}
	if fs.Bfree > fs.Blocks || fs.Blocks-fs.Bfree+fs.Bavail == 0 {
		return diskUsage{}, fmt.Errorf("statfs の値が不正です (Blocks=%d, Bfree=%d, Bavail=%d)", fs.Blocks, fs.Bfree, fs.Bavail)
	}
	used := fs.Blocks - fs.Bfree
	return diskUsage{
		percent: round(100 * float64(used) / float64(used+fs.Bavail)),
		// ブロック数の単位は Bsize ではなく Frsize。
		freeGiB: float64(fs.Bavail) * float64(fs.Frsize) / (1 << 30),
	}, nil
}
