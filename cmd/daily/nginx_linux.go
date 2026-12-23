package main

import (
	"compress/gzip"
	"context"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

const nginxTask = "nginx_access_log"

var (
	nginxLogName   = regexp.MustCompile(`^access\.log(\.[0-9]+(\.gz)?)?$`)
	durationBounds = []int64{0, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000}
	errRotated     = errors.New("ログがローテーションの途中か、読み取り中に変わりました")
)

func (c config) countNginx(ctx context.Context, date time.Time) (logCounts, error) {
	for attempt := 1; ; attempt++ {
		n, err := c.readNginx(ctx, date)
		if !errors.Is(err, errRotated) || attempt == 3 {
			return n, err
		}
		select {
		case <-ctx.Done():
			return n, ctx.Err()
		case <-time.After(c.retry):
		}
	}
}

func (c config) readNginx(ctx context.Context, date time.Time) (logCounts, error) {
	n := newLogCounts()
	before, err := c.listNginxLogs()
	if err != nil {
		return n, err
	}
	for name, info := range before {
		if info.ModTime().Before(date) {
			n.older = n.older || info.Size() > 0
			continue
		}
		if err := c.readNginxFile(ctx, name, func(line []byte) { n.addNginx(line, date) }); err != nil {
			return n, fmt.Errorf("%s: %w", name, err)
		}
	}
	after, err := c.listNginxLogs()
	if err == nil && !maps.EqualFunc(before, after, os.SameFile) {
		err = errRotated
	}
	return n, err
}

func (c config) listNginxLogs() (map[string]os.FileInfo, error) {
	entries, err := os.ReadDir(c.nginxLogs)
	if err != nil {
		return nil, err
	}
	files := map[string]os.FileInfo{}
	for _, e := range entries {
		if !nginxLogName.MatchString(e.Name()) {
			continue
		}
		info, err := e.Info()
		if errors.Is(err, os.ErrNotExist) {
			return nil, errRotated
		}
		if err != nil {
			return nil, err
		}
		files[e.Name()] = info
	}
	for name := range files {
		// 圧縮が終わるまでは、圧縮前と圧縮後のファイルに同じ行が入っている。
		if _, ok := files[name+".gz"]; ok {
			return nil, errRotated
		}
	}
	return files, nil
}

func (c config) readNginxFile(ctx context.Context, name string, fn func([]byte)) error {
	f, err := os.Open(filepath.Join(c.nginxLogs, name))
	if errors.Is(err, os.ErrNotExist) {
		return errRotated
	}
	if err != nil {
		return err
	}
	defer f.Close()
	var r io.Reader = f
	if strings.HasSuffix(name, ".gz") {
		r, err = gzip.NewReader(f)
		if err == io.EOF || err == io.ErrUnexpectedEOF {
			return errRotated
		}
		if err != nil {
			return err
		}
	}
	err = eachLine(ctx, r, fn)
	if err == io.ErrUnexpectedEOF {
		return errRotated
	}
	return err
}

// addNginx は、log_format portfolio の 1 行を数える。
func (n *logCounts) addNginx(line []byte, date time.Time) {
	// リクエストやヘッダーに含まれる " は、Nginx が \x22 に置き換えて出力する。
	f := strings.Split(string(line), `"`)
	_, stamp, _ := strings.Cut(f[0], "[")
	at, err := time.Parse("02/Jan/2006:15:04:05 -0700", strings.TrimSuffix(stamp, "] "))
	if err == nil && (at.Before(date) || !at.Before(date.Add(day))) {
		n.older = n.older || at.Before(date)
		return
	}
	if err != nil || len(f) != 9 {
		n.invalid++
		return
	}
	request, userAgent, verify := f[1], f[5], f[7]
	response, result := strings.Fields(f[2]), strings.Fields(f[6])
	if len(response) == 0 || !isStatus(response[0]) || len(result) != 2 || result[1] != "client_verify=" {
		n.invalid++
		return
	}
	ms, ok := parseMillis(result[0])
	if !ok {
		n.invalid++
		return
	}

	status := response[0]
	switch {
	case status == "400" && (strings.HasPrefix(verify, "NONE") || strings.HasPrefix(verify, "FAILED")):
		n.blocks[block{"mtls", "not_applicable"}]++
	case status == "429" && verify == "SUCCESS":
		n.blocks[block{"rate_limit", "not_applicable"}]++
	case (status[0] == '2' || status[0] == '3') && verify == "SUCCESS":
		if strings.Contains(userAgent, "UptimeRobot") {
			return
		}
		if parts := strings.Fields(request); len(parts) > 1 {
			path, _, _ := strings.Cut(parts[1], "?")
			if path == "/api/health" || path == "/api/visit" {
				return
			}
		}
		i, found := slices.BinarySearch(durationBounds, ms)
		if !found {
			i--
		}
		n.durations[durationBounds[i]]++
	}
}

func isStatus(s string) bool {
	_, err := strconv.ParseUint(s, 10, 16)
	return err == nil && len(s) == 3
}

// parseMillis は、小数点以下が 3 桁の秒数（rt=1.234）をミリ秒に変換する。
func parseMillis(s string) (int64, bool) {
	s, ok := strings.CutPrefix(s, "rt=")
	seconds, fraction, found := strings.Cut(s, ".")
	if !ok || !found || seconds == "" || len(fraction) != 3 {
		return 0, false
	}
	ms, err := strconv.ParseUint(seconds+fraction, 10, 63)
	return int64(ms), err == nil
}
