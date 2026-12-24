package api

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
)

// deploy は、デプロイ 1 回分の開始と結果。
type deploy struct{}

// listDeploys は、デプロイの履歴を新しい順に limit 件まで返す。
func listDeploys(ctx context.Context, tx *sql.Tx, limit int) ([]deploy, error) {
	// TODO: 実装する
	return nil, errors.New("not implemented")
}

// handleDeploys は、デプロイの履歴を返す。
func (a *API) handleDeploys(w http.ResponseWriter, r *http.Request) {
	// TODO: 実装する
	http.Error(w, "not implemented", http.StatusNotImplemented)
}
