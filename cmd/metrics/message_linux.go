package main

import (
	"fmt"
	"time"
)

// high は、しきい値以上になったときに true、下回ったときに false。
func diskMessage(high bool, at time.Time, percent, freeGiB float64) string {
	return fmt.Sprintf("TODO: 文面が決まったら差し替える\n%t\n%s\n%.2f\n%.1f\n",
		high, at.In(time.FixedZone("JST", 9*3600)).Format("2006-01-02 15:04 MST"), percent, freeGiB)
}
