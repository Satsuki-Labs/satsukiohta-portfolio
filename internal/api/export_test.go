package api

import "time"

func (a *API) SetNow(now func() time.Time) {
	a.now = now
}
