package api

import "syscall"

func serverUptime() (int64, error) {
	var info syscall.Sysinfo_t
	err := syscall.Sysinfo(&info)
	return int64(info.Uptime), err
}
