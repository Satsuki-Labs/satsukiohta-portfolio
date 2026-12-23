package main

import (
	"encoding/json"
	"errors"
	"log"
	"os"
)

type state struct {
	CPU         *cpuTimes `json:"cpu"`
	DiskAlerted bool      `json:"disk_alerted"`
}

func (c config) loadState() (state, error) {
	b, err := os.ReadFile(c.state)
	if errors.Is(err, os.ErrNotExist) {
		return state{}, nil
	}
	if err != nil {
		return state{}, err
	}
	var s state
	if err := json.Unmarshal(b, &s); err != nil {
		log.Printf("状態ファイルを読めないため、前回の値がないものとして続けます: %v", err)
		return state{}, nil
	}
	return s, nil
}

// 再起動で消える /run に置くので、fsync は行わない。
func (c config) save(s state) error {
	b, err := json.Marshal(s)
	if err != nil {
		return err
	}
	tmp := c.state + ".tmp"
	if err := os.WriteFile(tmp, b, 0600); err != nil {
		return err
	}
	return os.Rename(tmp, c.state)
}
