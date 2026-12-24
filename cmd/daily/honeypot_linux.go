package main

import (
	"bytes"
	"context"
	"encoding/json"
	"encoding/json/jsontext"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

const honeypotTask = "honeypot"
const maxDayBytes = 10_000_000

var (
	readURL    = regexp.MustCompile(`^https://[A-Za-z0-9.-]+\.oci\.customer-oci\.com/p/[^\][:space:]"?#/]+/n/[^\][:space:]"?#/]+/b/portfolio-honeypot-transfer/o/$`)
	oracleCode = regexp.MustCompile(`^[A-Za-z]{1,64}$`)
	hpName     = regexp.MustCompile(`^[a-z0-9_.+-]{1,40}$`)
	hpCountry  = regexp.MustCompile(`^[A-Z]{2}$`)
)

func hpNetworkError(err error) error {
	// 元のエラーは URL かホスト名を含むので返さない。
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		return &codedError{"timeout", errors.New("ファイルの取得がタイムアウトしました")}
	}
	return &codedError{"network_error", errors.New("ファイルの取得に失敗しました")}
}

func (b *batch) honeypot(ctx context.Context, date time.Time) (dayCounts, error) {
	base, err := b.credential("honeypot-read-url")
	if err != nil || !readURL.MatchString(base) {
		return nil, &codedError{"credential_error", errors.New("読み取り URL が不正です")}
	}
	requestCtx, cancel := context.WithTimeout(ctx, b.requestTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(requestCtx, http.MethodGet, base+date.Format(time.DateOnly)+".json", nil)
	if err != nil {
		return nil, &codedError{"credential_error", errors.New("読み取り URL が不正です")}
	}
	// Location が不正でも、リダイレクトの応答自体を HTTP エラーとして扱う。
	res, err := b.honeypotTransport.RoundTrip(req)
	if err != nil {
		return nil, hpNetworkError(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		data, err := io.ReadAll(io.LimitReader(res.Body, 1024))
		if err != nil {
			return nil, hpNetworkError(err)
		}
		var obj map[string]json.RawMessage
		var code string
		if json.Unmarshal(data, &obj) != nil || json.Unmarshal(obj["code"], &code) != nil || !oracleCode.MatchString(code) {
			code = ""
		}
		reason := "http_error"
		switch res.StatusCode {
		case 401, 403, 404:
			reason = "url_unusable"
			if res.StatusCode == 404 && code == "ObjectNotFound" {
				reason = "file_missing"
			}
		}
		return nil, &codedError{reason, fmt.Errorf("HTTP %d code=%s", res.StatusCode, code)}
	}
	// 途中で切れた応答と正常な EOF を区別し、全対象日でバッファを再利用する。
	if b.hpBuffer == nil {
		b.hpBuffer = make([]byte, maxDayBytes+1)
	}
	buf := bytes.NewBuffer(b.hpBuffer[:0])
	_, err = io.Copy(bufWriter{buf}, io.LimitReader(res.Body, maxDayBytes+1))
	if buf.Len() > maxDayBytes {
		return nil, &codedError{"file_too_large", errors.New("本文の上限超過")}
	}
	if err != nil {
		return nil, hpNetworkError(err)
	}
	// 日次ジョブを始めた後に作られたファイルもあるので、取得した時点の時刻と比べる。
	n, err := decodeHoneypot(buf, date, b.now.Add(time.Since(b.startedAt)))
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil {
		return nil, err
	}
	b.pendingStatus = n.alerts(date, b.today)
	return n, nil
}

// bytes.Buffer.ReadFrom の先読みで、上限直前に容量が倍になるのを防ぐ。
type bufWriter struct{ io.Writer }

type hpStatus struct {
	generated                        string
	seconds                          int
	updated, reboot                  *string
	withCommands, unknown, unmatched int
	sizes                            []int
}
type hpSessionKey struct {
	country, network, bot, ssh string
	login                      bool
	types                      int
}
type hpPair struct{ a, b string }
type hpCounts struct {
	status                                              hpStatus
	version, total, failures, commandTotal, sourceTotal int
	withCommands, unknown, unmatched                    int
	sessions                                            map[hpSessionKey]int
	hours                                               [24]int
	attacks, commands                                   map[string]int
	pairs, sources                                      map[hpPair]int
	names                                               map[string]map[string]bool
}

func invalidFile(field string) error { return &codedError{"invalid_file", errors.New(field)} }

// フィールド名は完全一致で確認する。ログに使う名前は呼び出し側の定数だけにする。
func hpFields(raw []byte, field string, dest map[string]any) error {
	d := jsontext.NewDecoder(bytes.NewBuffer(raw))
	if t, err := d.ReadToken(); err != nil || t.Kind() != '{' {
		return invalidFile(field)
	}
	for d.PeekKind() != '}' {
		t, err := d.ReadToken()
		if err != nil {
			return invalidFile(field)
		}
		key := t.String()
		v, ok := dest[key]
		if !ok {
			return invalidFile("unknown_field")
		}
		value, err := d.ReadValue()
		if err != nil || (value.Kind() == 'n' && key != "packages_updated_on" && key != "reboot_required_since") || json.Unmarshal(value, v) != nil {
			return invalidFile(key)
		}
		delete(dest, key)
	}
	for missing := range dest {
		return invalidFile(missing)
	}
	return nil
}

func decodeHoneypot(buf *bytes.Buffer, date, now time.Time) (*hpCounts, error) {
	n := &hpCounts{sessions: make(map[hpSessionKey]int), attacks: make(map[string]int), commands: make(map[string]int), pairs: make(map[hpPair]int), sources: make(map[hpPair]int), names: make(map[string]map[string]bool)}
	// 外側では巨大なオブジェクトのキーを記憶しない。重複は全体と各行で個別に検出する。
	d := jsontext.NewDecoder(buf, jsontext.AllowDuplicateNames(true))
	if d.PeekKind() != '{' {
		return nil, invalidFile("json")
	}
	_, _ = d.ReadToken()
	fields := map[string]bool{"format_version": true, "target_date": true, "ruleset_version": true, "status": true, "sessions": true, "source_counts": true}
	var version int
	for d.PeekKind() != '}' {
		key, err := d.ReadValue()
		if err != nil {
			return nil, invalidFile("json")
		}
		var k string
		if len(key) > 128 || json.Unmarshal(key, &k) != nil || !fields[k] {
			return nil, invalidFile("unknown_field")
		}
		delete(fields, k)
		if k == "sessions" || k == "source_counts" {
			if d.PeekKind() != '[' {
				return nil, invalidFile(k)
			}
			_, _ = d.ReadToken()
			for d.PeekKind() != ']' {
				raw, err := d.ReadValue()
				if err != nil || len(raw) > 64<<10 {
					return nil, invalidFile(k)
				}
				if k == "sessions" {
					err = n.session(raw)
				} else {
					err = n.source(raw)
				}
				if err != nil {
					return nil, err
				}
			}
			if _, err := d.ReadToken(); err != nil {
				return nil, invalidFile(k)
			}
			continue
		}
		raw, err := d.ReadValue()
		if err != nil || len(raw) > 64<<10 {
			return nil, invalidFile(k)
		}
		switch k {
		case "format_version":
			if string(raw) != "1" {
				return nil, invalidFile(k)
			}
		case "target_date":
			var s string
			if json.Unmarshal(raw, &s) != nil || s != date.Format(time.DateOnly) {
				return nil, invalidFile(k)
			}
		case "ruleset_version":
			if json.Unmarshal(raw, &version) != nil || version < 1 || version > math.MaxInt32 {
				return nil, invalidFile(k)
			}
		case "status":
			s := &n.status
			if err := hpFields(raw, k, map[string]any{
				"generated_at": &s.generated, "accepting_seconds": &s.seconds,
				"packages_updated_on": &s.updated, "reboot_required_since": &s.reboot,
				"sessions_with_commands": &s.withCommands, "unknown_bot_family_sessions": &s.unknown,
				"unmatched_attack_type_sessions": &s.unmatched, "largest_unnamed_cluster_sizes": &s.sizes}); err != nil {
				return nil, err
			}
		}
	}
	if _, err := d.ReadToken(); err != nil {
		return nil, invalidFile("json")
	}
	if _, err := d.ReadToken(); err != io.EOF {
		return nil, invalidFile("json")
	}
	for k := range fields {
		return nil, invalidFile(k)
	}
	if n.total > 0 && version != n.version {
		return nil, invalidFile("ruleset_version")
	}
	n.version = version
	if n.sourceTotal > n.total || (n.total == 0) != (n.sourceTotal == 0) {
		return nil, invalidFile("source_counts")
	}
	return n, n.validateStatus(date, now)
}

func (n *hpCounts) name(field, value string, limit int) bool {
	pattern := hpName
	if field == "country" {
		pattern = hpCountry
	}
	if !pattern.MatchString(value) {
		return false
	}
	set := n.names[field]
	if set == nil {
		set = make(map[string]bool)
		n.names[field] = set
	}
	if !set[value] && len(set) >= limit {
		return false
	}
	set[value] = true
	return true
}

func (n *hpCounts) session(raw []byte) error {
	var k hpSessionKey
	var number, hour, version, failures int
	var types []string
	var commands []json.RawMessage
	if err := hpFields(raw, "sessions", map[string]any{
		"number": &number, "started_hour": &hour, "country": &k.country, "network_type": &k.network, "bot_family": &k.bot, "ssh_client": &k.ssh,
		"login_succeeded": &k.login, "login_failure_count": &failures, "ruleset_version": &version,
		"attack_types": &types, "commands": &commands,
	}); err != nil {
		return err
	}
	if number != n.total+1 {
		return invalidFile("number")
	}
	if hour < 0 || hour > 23 {
		return invalidFile("started_hour")
	}
	if version < 1 || version > math.MaxInt32 || n.total > 0 && version != n.version {
		return invalidFile("ruleset_version")
	}
	if failures < 0 || failures > math.MaxInt32-n.failures {
		return invalidFile("login_failure_count")
	}
	for field, value := range map[string]string{"country": k.country, "network_type": k.network, "bot_family": k.bot, "ssh_client": k.ssh} {
		if !n.name(field, value, 500) {
			return invalidFile(field)
		}
	}
	k.types = len(types)
	if k.types < 1 || k.types > 20 {
		return invalidFile("attack_types")
	}
	if n.sessions[k] == 0 && len(n.sessions) >= 10000 {
		return invalidFile("sessions")
	}
	for i, a := range types {
		if !n.name("attack_types", a, 50) || i > 0 && types[i-1] >= a || k.types > 1 && (a == "connection_only" || a == "login_only" || a == "other") {
			return invalidFile("attack_types")
		}
	}
	prev := ""
	for _, cmd := range commands {
		var name string
		var count int
		if err := hpFields(cmd, "commands", map[string]any{"name": &name, "count": &count}); err != nil {
			return err
		}
		if name <= prev || !n.name("name", name, 500) {
			return invalidFile("name")
		}
		if count < 1 || count > math.MaxInt32-n.commandTotal {
			return invalidFile("count")
		}
		n.commandTotal += count
		n.commands[name] += count
		prev = name
	}
	n.version = version
	n.total++
	n.failures += failures
	n.sessions[k]++
	n.hours[hour]++
	for i, a := range types {
		n.attacks[a]++
		for _, b := range types[i+1:] {
			n.pairs[hpPair{a, b}]++
		}
	}
	if k.login && len(commands) > 0 {
		n.withCommands++
		if k.bot == "unknown" {
			n.unknown++
		}
		if types[0] == "other" {
			n.unmatched++
		}
	}
	return nil
}

func (n *hpCounts) source(raw []byte) error {
	var k hpPair
	var count int
	if err := hpFields(raw, "source_counts", map[string]any{"days_seen_range": &k.a, "session_count_range": &k.b, "source_count": &count}); err != nil {
		return err
	}
	if !n.name("days_seen_range", k.a, 50) {
		return invalidFile("days_seen_range")
	}
	if !n.name("session_count_range", k.b, 50) {
		return invalidFile("session_count_range")
	}
	if count < 1 || count > math.MaxInt32-n.sourceTotal || n.sources[k] != 0 {
		return invalidFile("source_count")
	}
	n.sourceTotal += count
	n.sources[k] = count
	return nil
}

const hpUTC = "2006-01-02T15:04:05Z"

func (n *hpCounts) validateStatus(date, now time.Time) error {
	s := n.status
	generated, err := time.Parse(hpUTC, s.generated)
	if err != nil || generated.Format(hpUTC) != s.generated || generated.Before(date.Add(day+time.Hour)) || !generated.Before(now.Add(5*time.Minute)) {
		return invalidFile("generated_at")
	}
	if s.seconds < 0 || s.seconds > 86400 || s.seconds == 0 && n.total > 0 {
		return invalidFile("accepting_seconds")
	}
	if s.updated != nil {
		if _, err := parseDate(*s.updated); err != nil {
			return invalidFile("packages_updated_on")
		}
	}
	if s.reboot != nil {
		r, err := time.Parse(hpUTC, *s.reboot)
		if err != nil || r.Year() < 1 || r.Format(hpUTC) != *s.reboot || r.After(generated) {
			return invalidFile("reboot_required_since")
		}
	}
	if s.withCommands != n.withCommands {
		return invalidFile("sessions_with_commands")
	}
	if s.unknown != n.unknown {
		return invalidFile("unknown_bot_family_sessions")
	}
	if s.unmatched != n.unmatched {
		return invalidFile("unmatched_attack_type_sessions")
	}
	left := s.unknown
	for i, size := range s.sizes {
		if size < 1 || size > left || i > 0 && size > s.sizes[i-1] {
			return invalidFile("largest_unnamed_cluster_sizes")
		}
		left -= size
	}
	if len(s.sizes) > 5 || len(s.sizes) < 5 && left != 0 {
		return invalidFile("largest_unnamed_cluster_sizes")
	}
	return nil
}

func (n *hpCounts) save(ctx context.Context, tx pgx.Tx, id int64, date time.Time) error {
	// テーブル名とカラム名は固定。外部キー違反では該当カラムの検証済みの値だけを記録する。
	insert := func(table, columns string, values ...any) error {
		cols := strings.Split(columns, ",")
		params := make([]string, len(cols))
		for i := range cols {
			params[i] = fmt.Sprintf("$%d", i+3)
		}
		table = "honeypot_" + table
		_, err := tx.Exec(ctx, "INSERT INTO "+table+" (target_date,daily_job_run_id,"+columns+") VALUES ($1,$2,"+strings.Join(params, ",")+")", append([]any{date, id}, values...)...)
		var pg *pgconn.PgError
		if errors.As(err, &pg) && pg.Code == "23503" {
			for i, col := range cols {
				if pg.ConstraintName == table+"_"+col+"_fkey" {
					return &codedError{"unknown_value", fmt.Errorf("%s: %v", pg.ConstraintName, values[i])}
				}
			}
		}
		return dbError(err)
	}
	if err := insert("daily_summaries", "accepting_seconds,login_failure_count,ruleset_version", n.status.seconds, n.failures, n.version); err != nil {
		return err
	}
	for k, v := range n.sessions {
		if err := insert("session_counts", "country,network_type,bot_family,ssh_client,login_succeeded,attack_type_count,session_count", k.country, k.network, k.bot, k.ssh, k.login, k.types, v); err != nil {
			return err
		}
	}
	for hour, v := range n.hours {
		if v > 0 {
			if err := insert("hourly_session_counts", "hour,session_count", hour, v); err != nil {
				return err
			}
		}
	}
	for k, v := range n.attacks {
		if err := insert("attack_type_counts", "attack_type,session_count", k, v); err != nil {
			return err
		}
	}
	for k, v := range n.pairs {
		if err := insert("attack_type_pair_counts", "attack_type_a,attack_type_b,session_count", k.a, k.b, v); err != nil {
			return err
		}
	}
	for k, v := range n.commands {
		if err := insert("command_counts", "command_name,command_count", k, v); err != nil {
			return err
		}
	}
	for k, v := range n.sources {
		if err := insert("source_counts", "days_seen_range,session_count_range,source_count", k.a, k.b, v); err != nil {
			return err
		}
	}
	return nil
}
