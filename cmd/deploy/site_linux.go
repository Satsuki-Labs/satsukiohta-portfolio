package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// 配信中のページの確認で読む上限。
const maxPage = 1 << 20

var commitMeta = regexp.MustCompile(`<meta name="commit" content="([^"]*)"`)

// socketGet は Unix ソケット経由で GET し、ステータスコードと本文を返す。
func (j *job) socketGet(ctx context.Context, socket, path string) (int, []byte, error) {
	client := &http.Client{Timeout: j.probeTimeout, CheckRedirect: noRedirect,
		Transport: &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", socket)
		}}}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://localhost"+path, nil)
	if err != nil {
		return 0, nil, err
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxPage))
	return resp.StatusCode, body, err
}

// checkNginx は、ページの状態に関係なく Nginx が応答することを確かめる。
// Nginx の停止を、リリースの不具合と判定しないために使う。
func (j *job) checkNginx(ctx context.Context) error {
	status, _, err := j.socketGet(ctx, j.nginxSocket, "/nginx-status")
	if err == nil && status != http.StatusNoContent {
		err = fmt.Errorf("/nginx-status: HTTP %d", status)
	}
	if err != nil {
		return fmt.Errorf("Nginx の応答を確認できないため、何も変えずに終了します: %w", err)
	}
	return nil
}

// siteCommit は、使用中のバージョンのページに入っているはずの commit を返す。
// site/ がないバージョン（サイトの配信を始める前のリリース）では空文字を返す。
func (j *job) siteCommit() (string, error) {
	current := filepath.Join(j.root, "current")
	if _, err := os.Stat(filepath.Join(current, "site")); errors.Is(err, os.ErrNotExist) {
		return "", nil
	} else if err != nil {
		return "", err
	}
	b, err := os.ReadFile(filepath.Join(current, "VERSION"))
	if err != nil {
		return "", err
	}
	commit := strings.TrimSuffix(string(b), "\n")
	if commit == "" {
		return "", errors.New("VERSION が空です")
	}
	return commit, nil
}

func (j *job) checkPage(ctx context.Context, commit string) error {
	status, body, err := j.socketGet(ctx, j.nginxSocket, "/")
	if err != nil {
		return err
	}
	if status != http.StatusOK {
		return fmt.Errorf("/: HTTP %d", status)
	}
	m := commitMeta.FindSubmatch(body)
	if m == nil {
		return errors.New("/ のページに commit がありません")
	}
	if string(m[1]) != commit {
		return fmt.Errorf("/ のページの commit が %q です。期待する値は %s です", m[1], commit)
	}
	return nil
}

func (j *job) assetsPath() string { return filepath.Join(j.root, "assets", "_astro") }

// assetNames は dir の下のファイルを相対パスで返す。dir がなければ空を返す。
func assetNames(dir string) ([]string, error) {
	var names []string
	err := filepath.WalkDir(dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			if path == dir && errors.Is(err, os.ErrNotExist) {
				return nil
			}
			return err
		}
		if d.IsDir() {
			return nil
		}
		name, err := filepath.Rel(dir, path)
		if err != nil {
			return err
		}
		names = append(names, name)
		return nil
	})
	return names, err
}

// installAssets は release の site/_astro/ のファイルを共通ディレクトリに足す。
// キャッシュに残った前のバージョンの HTML が参照するため、ほかのファイルは消さない。
func (j *job) installAssets(ctx context.Context, release string) error {
	src := filepath.Join(release, "site", "_astro")
	names, err := assetNames(src)
	if err != nil || len(names) == 0 {
		return err
	}
	for _, name := range names {
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := j.installAsset(filepath.Join(src, name), filepath.Join(j.assetsPath(), name)); err != nil {
			return err
		}
	}
	if err := syncTree(ctx, filepath.Dir(j.assetsPath())); err != nil {
		return err
	}
	return syncPath(j.root)
}

// installAsset は、同じ名前のファイルがあっても置き換える。書き換えられたファイルを残さないため。
func (j *job) installAsset(src, dst string) error {
	if err := os.MkdirAll(filepath.Dir(dst), 0755); err != nil {
		return err
	}
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	// 書き込み中のファイルを配信しないよう、_astro/ の外に作ってからリネームする。
	// 同時に動くジョブはないので名前を固定し、中断で残ったものは次の書き込みで上書きする。
	tmp, err := os.OpenFile(filepath.Join(filepath.Dir(j.assetsPath()), ".tmp"), os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	_, err = io.Copy(tmp, in)
	if err == nil {
		// umask によらず、Nginx が読めるようにする。
		err = tmp.Chmod(0644)
	}
	if err == nil {
		err = tmp.Sync()
	}
	if err := errors.Join(err, tmp.Close()); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), dst)
}

// pruneAssets は、残っているどのバージョンの site/_astro/ にもないファイルを共通ディレクトリから消す。
func (j *job) pruneAssets() error {
	versions, err := j.versions()
	if err != nil {
		return err
	}
	used := map[string]bool{}
	for _, v := range versions {
		names, err := assetNames(filepath.Join(j.releasePath(v.name), "site", "_astro"))
		if err != nil {
			return err
		}
		for _, name := range names {
			used[name] = true
		}
	}
	names, err := assetNames(j.assetsPath())
	if err != nil {
		return err
	}
	var errs []error
	for _, name := range names {
		if !used[name] {
			errs = append(errs, os.Remove(filepath.Join(j.assetsPath(), name)))
		}
	}
	return errors.Join(errs...)
}
