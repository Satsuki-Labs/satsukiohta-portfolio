package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

var versionPattern = regexp.MustCompile(`^([0-9]+)-([0-9a-f]{40})$`)

type version struct {
	name, sha string
	number    int64
}

func (j *job) releasePath(name string) string { return filepath.Join(j.root, "releases", name) }

func (j *job) versions() ([]version, error) {
	entries, err := os.ReadDir(j.releasePath(""))
	if err != nil {
		return nil, err
	}
	var versions []version
	for _, entry := range entries {
		m := versionPattern.FindStringSubmatch(entry.Name())
		if !entry.IsDir() || m == nil {
			continue
		}
		n, err := strconv.ParseInt(m[1], 10, 64)
		if err != nil {
			return nil, err
		}
		versions = append(versions, version{entry.Name(), m[2], n})
	}
	return versions, nil
}

func (j *job) current() (*string, error) {
	target, err := os.Readlink(filepath.Join(j.root, "current"))
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if !filepath.IsAbs(target) {
		target = filepath.Join(j.root, target)
	}
	target = filepath.Clean(target)
	return &target, nil
}

func (j *job) switchLink(target string) error {
	// 同じファイルシステムの中で一時リンクを作り、current をアトミックに置き換える。
	tmp, err := os.MkdirTemp(j.releasePath(""), ".tmp-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	link := filepath.Join(tmp, "current")
	if err := os.Symlink(target, link); err != nil {
		return err
	}
	return os.Rename(link, filepath.Join(j.root, "current"))
}

func syncPath(path string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Sync()
}

func atomicWrite(path string, data []byte) error {
	dir := filepath.Dir(path)
	f, err := os.CreateTemp(dir, ".tmp-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err != nil {
		return err
	} else if closeErr != nil {
		return closeErr
	}
	if err = os.Rename(f.Name(), path); err != nil {
		return err
	}
	return syncPath(dir)
}

type deployState struct {
	ID            int64   `json:"deploy_id"`
	Target        string  `json:"target"`
	Previous      *string `json:"previous"`
	Phase         string  `json:"phase"`
	Manual        bool    `json:"manual"`
	Alerted       bool    `json:"alerted"`
	FailureLogged bool    `json:"failure_logged,omitempty"`
}

func (j *job) statePath() string { return filepath.Join(j.root, "deploy-state.json") }

func (j *job) save(s *deployState) error {
	b, err := json.Marshal(s)
	if err != nil {
		return err
	}
	if err = atomicWrite(j.statePath(), b); err != nil {
		return err
	}
	j.state = s
	return nil
}

func (j *job) clear() error {
	if j.state == nil {
		return nil
	}
	if err := os.Remove(j.statePath()); err != nil {
		return err
	}
	j.state = nil
	j.unavailable = false
	return syncPath(j.root)
}

func parseState(b []byte) (*deployState, error) {
	var s deployState
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(b, &s); err != nil {
		return nil, err
	}
	if err := json.Unmarshal(b, &fields); err != nil {
		return nil, err
	}
	_, hasFailureLogged := fields["failure_logged"]
	expectedFields := 6
	if hasFailureLogged {
		expectedFields = 7
	}
	if s.ID < 1 || !versionPattern.MatchString(s.Target) ||
		(s.Phase != "applying" && s.Phase != "rolling_back") ||
		(s.Phase == "rolling_back" && s.Previous == nil) ||
		(s.Previous != nil && !filepath.IsAbs(*s.Previous)) ||
		fields["previous"] == nil || len(fields) != expectedFields ||
		!isBool(fields["manual"]) || !isBool(fields["alerted"]) ||
		(hasFailureLogged && !isBool(fields["failure_logged"])) {
		return nil, errors.New("deploy-state.json の形式が不正です")
	}
	return &s, nil
}

func isBool(raw json.RawMessage) bool {
	return bytes.Equal(raw, []byte("true")) || bytes.Equal(raw, []byte("false"))
}

// 両方のファイルを読めることを確かめるまでは、notified-id も配置も変えない。
func (j *job) loadState(ctx context.Context) error {
	b, err := os.ReadFile(j.statePath())
	if err == nil {
		if j.state, err = parseState(b); err != nil {
			return err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	b, err = os.ReadFile(filepath.Join(j.root, "notified-id"))
	missing := errors.Is(err, os.ErrNotExist)
	if !missing {
		if err != nil {
			return err
		}
		j.notified, err = strconv.ParseInt(strings.TrimSuffix(string(b), "\n"), 10, 64)
		if err != nil || j.notified < 0 {
			return errors.New("notified-id の形式が不正です")
		}
	}
	var maxID int64
	if err := j.db.QueryRow(ctx, "SELECT COALESCE(max(deploy_id),0) FROM deploys").Scan(&maxID); err != nil {
		return err
	}
	if j.notified > maxID {
		log.Printf("notified-id を %d から DB の最大 ID %d に戻します", j.notified, maxID)
	}
	if missing || j.notified > maxID {
		return j.markNotified(maxID)
	}
	return nil
}

func (j *job) markNotified(id int64) error {
	if err := atomicWrite(filepath.Join(j.root, "notified-id"), []byte(fmt.Sprintln(id))); err != nil {
		return err
	}
	j.notified = id
	return nil
}
