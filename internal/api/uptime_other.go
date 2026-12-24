//go:build !linux

package api

import "errors"

func serverUptime() (int64, error) {
	return 0, errors.ErrUnsupported
}
