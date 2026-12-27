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
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
)

const (
	maxJSON     = 4 << 10
	maxDownload = 64 << 20
	maxExpanded = 256 << 20
	maxEntries  = 10000
)

type manifest struct {
	Release   int64  `json:"release"`
	Commit    string `json:"commit"`
	SHA256    string `json:"sha256"`
	Size      int64  `json:"size"`
	Migration *int64 `json:"migration"`
}

func (j *job) fetch(ctx context.Context, name string, limit int64, w io.Writer) (int64, error) {
	base, err := url.Parse(j.baseURL)
	if err != nil || base.Scheme != "https" || base.Host == "" || base.User != nil {
		return 0, errors.New("公開元には HTTPS の URL を指定してください")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, base.JoinPath(name).String(), nil)
	if err != nil {
		return 0, err
	}
	client := &http.Client{Transport: j.transport, Timeout: j.requestTimeout, CheckRedirect: noRedirect}
	resp, err := client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return 0, fmt.Errorf("%s: HTTP %d", name, resp.StatusCode)
	}
	n, err := io.Copy(w, io.LimitReader(resp.Body, limit+1))
	if n > limit {
		return 0, fmt.Errorf("%s が %d バイトを超えています", name, limit)
	}
	return n, err
}

func (j *job) latest(ctx context.Context) (manifest, error) {
	var m manifest
	var b bytes.Buffer
	if _, err := j.fetch(ctx, "latest.json", maxJSON, &b); err != nil {
		return m, err
	}
	if err := json.Unmarshal(b.Bytes(), &m); err != nil {
		return m, fmt.Errorf("latest.json: %w", err)
	}
	if m.Release < 1 || m.Size < 1 || m.Migration == nil || *m.Migration < 0 ||
		!regexp.MustCompile(`^[0-9a-f]{40}$`).MatchString(m.Commit) ||
		!regexp.MustCompile(`^[0-9a-f]{64}$`).MatchString(m.SHA256) {
		return m, errors.New("latest.json の形式が不正です")
	}
	return m, nil
}

func (j *job) download(ctx context.Context, m manifest, dir string) error {
	f, err := os.CreateTemp(dir, ".archive-")
	if err != nil {
		return err
	}
	defer f.Close()
	// 開いたまま unlink し、展開するファイルと名前が衝突せず、閉じた時点で消えるようにする。
	if err := os.Remove(f.Name()); err != nil {
		return err
	}
	hash := sha256.New()
	n, err := j.fetch(ctx, "portfolio-"+m.Commit+".tar.gz", maxDownload, io.MultiWriter(f, hash))
	if err != nil {
		return err
	}
	digest := hex.EncodeToString(hash.Sum(nil))
	if n != m.Size || digest != m.SHA256 {
		return errors.New("アーカイブのサイズまたは SHA-256 が一致しません")
	}
	log.Printf("%d-%s: sha256 %s", m.Release, m.Commit, digest)
	if _, err = f.Seek(0, io.SeekStart); err != nil {
		return err
	}
	if err := extract(ctx, f, dir); err != nil {
		return fmt.Errorf("アーカイブの展開: %w", err)
	}
	version, err := os.Open(filepath.Join(dir, "VERSION"))
	if err != nil {
		return err
	}
	defer version.Close()
	b, err := io.ReadAll(io.LimitReader(version, 42))
	if err != nil {
		return err
	}
	if strings.TrimSuffix(string(b), "\n") != m.Commit {
		return errors.New("VERSION と commit が一致しません")
	}
	return os.Chmod(dir, 0755)
}

func extract(ctx context.Context, src io.Reader, dir string) error {
	gz, err := gzip.NewReader(src)
	if err != nil {
		return err
	}
	defer gz.Close()
	// tar のヘッダーや末尾のパディングだけで読み続けることも防ぐ。
	raw := &io.LimitedReader{R: gz, N: maxExpanded + maxEntries*1024 + 10240 + 1}
	tr := tar.NewReader(raw)
	remaining := int64(maxExpanded)
	for count := 0; ; count++ {
		if err := ctx.Err(); err != nil {
			return err
		}
		h, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		if count >= maxEntries {
			return errors.New("ファイル数が上限を超えています")
		}
		if !filepath.IsLocal(h.Name) || slices.Contains(strings.Split(h.Name, "/"), "..") {
			return fmt.Errorf("不正なパスです: %q", h.Name)
		}
		name := filepath.Clean(h.Name)
		path := filepath.Join(dir, name)
		switch h.Typeflag {
		case tar.TypeDir:
			if err := os.MkdirAll(path, 0755); err != nil {
				return err
			}
		case tar.TypeReg:
			if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
				return err
			}
			mode := os.FileMode(0644)
			if strings.HasPrefix(name, "bin/") {
				mode = 0755
			}
			f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
			if err != nil {
				return err
			}
			n, copyErr := io.Copy(f, io.LimitReader(tr, remaining+1))
			closeErr := f.Close()
			if copyErr != nil {
				return copyErr
			}
			if closeErr != nil {
				return closeErr
			}
			remaining -= n
			if remaining < 0 {
				return errors.New("展開後のサイズが上限を超えています")
			}
		default:
			return fmt.Errorf("通常ファイルとディレクトリ以外が含まれています: %q", h.Name)
		}
	}
	// gzip のチェックサムまで読み、tar の終端以降はゼロ埋めだけを許可する。
	var buf [4096]byte
	for {
		n, err := raw.Read(buf[:])
		if raw.N == 0 || len(bytes.Trim(buf[:n], "\x00")) != 0 {
			return errors.New("tar の末尾が不正です")
		}
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
	}
}
