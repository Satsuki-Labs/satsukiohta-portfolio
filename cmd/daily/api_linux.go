package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const uptimeRobotTask = "uptimerobot"

type uptimeRobot struct {
	config
	client      *http.Client
	id          uint64
	start       time.Time
	key         string
	sampleErr   error
	incidents   []incident
	incidentErr error
}

func newUptimeRobot(c config, id uint64, start time.Time) *uptimeRobot {
	return &uptimeRobot{config: c, id: id, start: start, client: c.httpClient()}
}

func (c config) httpClient() *http.Client {
	return &http.Client{
		Timeout:       c.requestTimeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

func (c config) credential(name string) (string, error) {
	if c.credentials == "" {
		return "", &codedError{"credential_error", errors.New("CREDENTIALS_DIRECTORY が未設定です")}
	}
	data, err := os.ReadFile(filepath.Join(c.credentials, name))
	if err != nil {
		return "", &codedError{"credential_error", err}
	}
	key := strings.TrimSpace(string(data))
	if key == "" || strings.ContainsAny(key, "\r\n") {
		return "", &codedError{"credential_error", errors.New("API キーが不正です")}
	}
	return key, nil
}

func invalid(detail string) error { return &codedError{"invalid_response", errors.New(detail)} }

func networkError(err error) error {
	// TCP 接続や TLS ハンドシェイクのタイムアウトは、context.DeadlineExceeded にならない。
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		return &codedError{"timeout", err}
	}
	return &codedError{"network_error", err}
}

func (u *uptimeRobot) get(ctx context.Context, path string, params url.Values, result any) error {
	endpoint := u.api + path
	if len(params) > 0 {
		endpoint += "?" + params.Encode()
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return err
	}
	return fetchJSON(u.client, req, u.key, path, result)
}

// fetchJSON は、応答の JSON を result に読み込む。name は、エラーに書く接続先の名前。
func fetchJSON(client *http.Client, req *http.Request, key, name string, result any) error {
	req.Header.Set("Authorization", "Bearer "+key)
	resp, err := client.Do(req)
	if err != nil {
		return networkError(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		code := "http_error"
		switch resp.StatusCode {
		case 401, 403:
			code = "unauthorized"
		case 429:
			code = "rate_limited"
		}
		return &codedError{code, fmt.Errorf("%s: HTTP %d", name, resp.StatusCode)}
	}
	const limit = 4 << 20
	body, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		return networkError(err)
	}
	if len(body) > limit {
		return invalid("応答が 4 MiB を超えました")
	}
	// 応答の本文や不正なフィールドの値はログに出さない。
	if err := json.Unmarshal(body, result); err != nil {
		return invalid(name + ": JSON の形式が不正です")
	}
	return nil
}

func (u *uptimeRobot) checkMonitor(ctx context.Context) error {
	var err error
	if u.key, err = u.credential("uptimerobot-api-key"); err != nil {
		return err
	}
	var mon struct {
		URL string `json:"url"`
	}
	if err := u.get(ctx, "/monitors/"+u.monitorID, nil, &mon); err != nil {
		return err
	}
	if mon.URL == "" {
		return invalid("監視先の URL がありません")
	}
	if mon.URL != u.monitorURL {
		return &codedError{"wrong_monitor", errors.New("監視先の URL が一致しません")}
	}
	return nil
}

type point struct {
	at time.Time
	ms int32
}

// points は、応答時間が null の計測を除いて返す。
func (u *uptimeRobot) points(ctx context.Context, from, to time.Time) ([]point, error) {
	var stats struct {
		Count  *int `json:"data_points"`
		Series []struct {
			Timestamp time.Time       `json:"timestamp"`
			Value     json.RawMessage `json:"value"`
		} `json:"time_series"`
	}
	params := url.Values{"from": {from.UTC().Format(time.RFC3339)}, "to": {to.UTC().Format(time.RFC3339)}, "includeTimeSeries": {"true"}}
	if err := u.get(ctx, "/monitors/"+u.monitorID+"/stats/response-time", params, &stats); err != nil {
		return nil, err
	}
	if stats.Count == nil || stats.Series == nil {
		return nil, invalid("応答時間の件数が不正です")
	}
	points := make([]point, 0, len(stats.Series))
	for _, p := range stats.Series {
		// value のキーがない計測は、null と区別してここでエラーにする。API の項目名が変わったときに、全件を黙って飛ばさないため。
		var ms *int32
		if p.Timestamp.IsZero() || json.Unmarshal(p.Value, &ms) != nil || (ms != nil && *ms < 0) {
			return nil, invalid("計測時刻または応答時間が不正です")
		}
		if ms != nil {
			points = append(points, point{p.Timestamp, *ms})
		}
	}
	// data_points が null の計測を数えるかは、API のドキュメントに書かれていない。
	if *stats.Count != len(stats.Series) && *stats.Count != len(points) {
		return nil, invalid("応答時間の件数が不正です")
	}
	return points, nil
}

type incident struct {
	id         string
	start, end time.Time
}

func (u *uptimeRobot) loadIncidents(ctx context.Context) ([]incident, error) {
	params := url.Values{"monitor_id": {strconv.FormatUint(u.id, 10)}, "type": {"Downtime"}, "limit": {"200"}}
	events := make([]incident, 0)
	for page := 1; page <= 3; page++ {
		var response struct {
			Data []struct {
				ID      string `json:"id"`
				Monitor struct {
					ID uint64 `json:"id"`
				} `json:"monitor"`
				Started  time.Time       `json:"startedAt"`
				Resolved json.RawMessage `json:"resolvedAt"`
			} `json:"data"`
			Next *string `json:"nextLink"`
		}
		if err := u.get(ctx, "/incidents", params, &response); err != nil {
			return nil, err
		}
		if response.Data == nil || len(response.Data) > 200 {
			return nil, invalid("インシデントの一覧が不正です")
		}
		for _, row := range response.Data {
			var end time.Time
			if row.ID == "" || row.Monitor.ID != u.id || row.Started.IsZero() || json.Unmarshal(row.Resolved, &end) != nil ||
				(string(row.Resolved) != "null" && end.Before(row.Started)) {
				return nil, invalid("インシデントの ID、モニターまたは日時が不正です")
			}
			events = append(events, incident{row.ID, row.Started, end})
		}
		if response.Next == nil {
			return events, nil
		}
		// 接続先やほかのクエリは API の応答から引き継がない。
		link, err := url.Parse(*response.Next)
		if err != nil || link.Query().Get("cursor") == "" {
			return nil, invalid("次のページの cursor がありません")
		}
		params.Set("cursor", link.Query().Get("cursor"))
	}
	return nil, invalid("インシデントが 3 ページを超えました")
}
