package api

import (
	"context"
	"database/sql"
	"net/http"
	"time"
)

const (
	deploysLimit  = 50
	deploysMaxAge = 5 * time.Minute
)

// deploy は、デプロイ 1 回分の開始と結果。
// 終了の記録がないときは、FinishedAt と Result が null になる。
type deploy struct {
	StartedAt       time.Time  `json:"started_at"`
	FinishedAt      *time.Time `json:"finished_at"`
	Result          *string    `json:"result"`
	PreviousVersion *string    `json:"previous_version"`
	NewVersion      string     `json:"new_version"`
}

// listDeploys は、デプロイの履歴を新しい順に limit 件まで返す。
func listDeploys(ctx context.Context, tx *sql.Tx, limit int) ([]deploy, error) {
	rows, err := tx.QueryContext(ctx, `
	SELECT s.occurred_at, f.occurred_at, f.event, s.previous_version, s.new_version
	FROM deploys AS s
	LEFT JOIN deploys AS f ON f.started_deploy_id = s.deploy_id
	WHERE s.event = 'started'
	ORDER BY s.deploy_id DESC
	LIMIT $1`, limit)

	if err != nil {
		return nil, err
	}
	defer rows.Close()

	deploys := []deploy{}
	for rows.Next() {
		var d deploy
		if err := rows.Scan(&d.StartedAt, &d.FinishedAt, &d.Result, &d.PreviousVersion, &d.NewVersion); err != nil {
			return nil, err
		}
		d.StartedAt = toJST(d.StartedAt)
		if d.FinishedAt != nil {
			*d.FinishedAt = toJST(*d.FinishedAt)
		}
		deploys = append(deploys, d)
	}
	return deploys, rows.Err()
}

// handleDeploys は、デプロイの履歴を返す。
func (a *API) handleDeploys(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), readTimeout)
	defer cancel()

	tx, done, err := a.beginRead(ctx)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	defer done()

	deploys, err := listDeploys(ctx, tx, deploysLimit)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}

	a.writeCached(w, r, deploysMaxAge, struct {
		GeneratedAt time.Time `json:"generated_at"`
		Deploys     []deploy  `json:"deploys"`
	}{toJST(a.now()), deploys})
}
