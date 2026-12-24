package api

import (
	"context"
	"net/http"
	"time"
)

const incidentsLimit = 100

// incident は、1 回分のダウンと復旧。復旧の記録がなければ RecoveredAt が null になる。
type incident struct {
	DownAt      time.Time  `json:"down_at"`
	RecoveredAt *time.Time `json:"recovered_at"`
}

// handleIncidents は、ダウンと復旧の一覧を新しい順に返す。
func (a *API) handleIncidents(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), readTimeout)
	defer cancel()
	tx, done, err := a.beginRead(ctx)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	defer done()

	history, err := importedRange(ctx, tx, "uptimerobot")
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	incidents, err := queryAll(ctx, tx, func(v *incident) []any {
		return []any{&v.DownAt, &v.RecoveredAt}
	}, `
		SELECT d.occurred_at, r.occurred_at
		FROM outage_events AS d
		LEFT JOIN outage_events AS r ON r.down_event_id = d.outage_event_id
		WHERE d.event = 'down'
		ORDER BY d.occurred_at DESC, d.outage_event_id DESC
		LIMIT $1`, incidentsLimit)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	for i := range incidents {
		v := &incidents[i]
		v.DownAt = toJST(v.DownAt)
		if v.RecoveredAt != nil {
			*v.RecoveredAt = toJST(*v.RecoveredAt)
		}
	}
	a.writeCached(w, r, dailyMaxAge, map[string]any{
		"generated_at":       toJST(a.now()),
		"last_imported_date": history.lastImported,
		"incidents":          incidents,
	})
}
