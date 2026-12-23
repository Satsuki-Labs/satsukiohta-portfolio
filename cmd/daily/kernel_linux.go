package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os/exec"
	"strconv"
	"strings"
	"time"
)

const kernelTask = "kernel_log"

func (c config) countKernel(ctx context.Context, date time.Time) (logCounts, error) {
	n := newLogCounts()
	err := c.readJournal(ctx, func(line []byte) { n.addKernel(line, date) },
		fmt.Sprintf("--since=@%d", date.Unix()), fmt.Sprintf("--until=@%d", date.Add(day).Unix()))
	if err != nil {
		return n, err
	}
	err = c.readJournal(ctx, func(line []byte) {
		at, _, ok := parseJournal(line)
		n.older = ok && at.Before(date)
	}, "--lines=+1")
	return n, err
}

func (c config) readJournal(ctx context.Context, fn func([]byte), args ...string) error {
	args = append([]string{"--quiet", "--no-pager", "--output=json", "--output-fields=MESSAGE"}, args...)
	// -k は現在の起動の分だけを返すため使わない。
	cmd := exec.CommandContext(ctx, c.journalctl, append(args, "_TRANSPORT=kernel")...)
	var stderr headBuffer
	cmd.Stderr = &stderr
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}
	readErr := eachLine(ctx, stdout, fn)
	stdout.Close()
	waitErr := cmd.Wait()
	if err := ctx.Err(); err != nil {
		return err
	}
	// 壊れた journal のファイルがあると、警告だけを出し、そのファイルを飛ばして正常終了する。
	if len(stderr) > 0 {
		return fmt.Errorf("journalctl: %s", stderr)
	}
	if readErr != nil {
		return readErr
	}
	return waitErr
}

// headBuffer は、先頭の 1 KiB だけを残す。
type headBuffer []byte

func (b *headBuffer) Write(p []byte) (int, error) {
	*b = append(*b, p[:min(len(p), 1<<10-len(*b))]...)
	return len(p), nil
}

// parseJournal は、JSON として読めない行で false を返す。文字列でない MESSAGE は空文字列にする。
func parseJournal(line []byte) (time.Time, string, bool) {
	var entry struct {
		Message   json.RawMessage `json:"MESSAGE"`
		Timestamp string          `json:"__REALTIME_TIMESTAMP"`
	}
	if json.Unmarshal(line, &entry) != nil {
		return time.Time{}, "", false
	}
	us, err := strconv.ParseInt(entry.Timestamp, 10, 64)
	if err != nil {
		return time.Time{}, "", false
	}
	var message string
	if json.Unmarshal(entry.Message, &message) != nil {
		message = ""
	}
	return time.UnixMicro(us), message, true
}

func (n *logCounts) addKernel(line []byte, date time.Time) {
	at, message, ok := parseJournal(line)
	if !ok {
		n.invalid++
		return
	}
	// --until は、指定した時刻ちょうどの行も返す。
	if at.Before(date) || !at.Before(date.Add(day)) ||
		!strings.HasPrefix(message, "portfolio-drop4 ") && !strings.HasPrefix(message, "portfolio-drop6 ") {
		return
	}
	// ICMP のエラーでは、元のパケットのプロトコルとポートが角かっこの中に入る。
	header, _, _ := strings.Cut(message, "[")
	var proto, port string
	found := false
	for field := range strings.FieldsSeq(header) {
		if v, ok := strings.CutPrefix(field, "PROTO="); ok {
			proto, found = v, true
		} else if v, ok := strings.CutPrefix(field, "DPT="); ok {
			port = v
		}
	}
	if !found {
		n.invalid++
		return
	}
	group := "not_applicable"
	if (proto == "TCP" || proto == "UDP") && port != "" {
		switch port {
		case "22", "23", "80", "443", "3389":
			group = port
		default:
			group = "other"
		}
	}
	n.blocks[block{"host_firewall", group}]++
}
