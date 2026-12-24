package api

import "time"

func (a *API) SetNow(now func() time.Time) {
	a.now = now
}

func (a *API) SetLaunchDate(date time.Time) {
	a.launch = date
}
