package visits

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// []byte は JSON では base64 になる。ハッシュが 0 件の当日と、項目のない過去日を区別する。
type stateFile struct {
	counts
	Key    []byte  `json:"key,omitempty"`
	Hashes *[]byte `json:"hashes,omitempty"`
}

// readState は、鍵とハッシュを除いた後のファイルなら、key が nil の day を返す。
func readState(path, date string) (day, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return day{}, err
	}
	var f stateFile
	if err := json.Unmarshal(data, &f); err != nil {
		// デコードエラーには入力の一部が含まれることがある。
		return day{}, errors.New("JSON を読み込めない")
	}
	if f.Visitors < 0 || f.Views < f.Visitors {
		return day{}, errors.New("表示数または訪問者数が不正")
	}
	if f.Date != date || f.Started.IsZero() || f.Started.In(jst).Format(time.DateOnly) != date {
		return day{}, errors.New("日付または開始時刻がファイル名と一致しない")
	}
	d := day{counts: f.counts}
	if f.Key == nil && f.Hashes == nil {
		return d, nil
	}
	if len(f.Key) != keySize {
		return day{}, errors.New("鍵の長さが不正")
	}
	const size = len(visitorID{})
	if f.Hashes == nil || len(*f.Hashes)%size != 0 || len(*f.Hashes)/size != f.Visitors {
		return day{}, errors.New("ハッシュの数と訪問者数が一致しない")
	}
	d.key = f.Key
	d.ids = make(map[visitorID]struct{}, f.Visitors)
	for data := *f.Hashes; len(data) > 0; data = data[size:] {
		d.ids[visitorID(data[:size])] = struct{}{}
	}
	if len(d.ids) != f.Visitors {
		return day{}, errors.New("ハッシュが重複している")
	}
	return d, nil
}

// restore は Record の受け付け前に実行する。ReadDir のファイル名順は日付順になる。
func (s *storage) restore(c *Counter) {
	now := c.cfg.Now().In(jst)
	today := now.Format(time.DateOnly)
	entries, err := os.ReadDir(c.cfg.Dir)
	if err != nil {
		s.reportSave(err)
	}
	for _, entry := range entries {
		if !entry.IsDir() && strings.HasSuffix(entry.Name(), ".json.tmp") {
			s.remove(filepath.Join(c.cfg.Dir, entry.Name()))
		}
	}
	var latest day
	for _, entry := range entries {
		date, ok := strings.CutSuffix(entry.Name(), ".json")
		if !ok || entry.IsDir() {
			continue
		}
		if _, err := time.Parse(time.DateOnly, date); err != nil {
			continue
		}
		path := filepath.Join(c.cfg.Dir, entry.Name())
		d, err := readState(path, date)
		if err != nil {
			c.cfg.Logger.Error("訪問者数のファイルを読み込めないため削除する", "date", date, "error", err)
			s.remove(path)
			continue
		}
		// 鍵を除いた後のファイルは書き直さない。失敗したときに、残っている集計値を消さないため。
		s.pending = append(s.pending, pendingDay{counts: d.counts, replace: d.key != nil})
		latest = d
	}
	// 時計が戻っていても、最新の日より前には戻らない（rotate と同じ扱い）。
	switch {
	case latest.Date < today:
		c.today = newDay(now)
	case latest.key != nil:
		s.pending = s.pending[:len(s.pending)-1]
		c.today = latest
	default:
		// 集計が確定した日は数え直さず、その次の日の 0:00 から始める。
		last := latest.Started.In(jst)
		c.today = newDay(time.Date(last.Year(), last.Month(), last.Day()+1, 0, 0, 0, 0, jst))
	}
	c.dirty = true
}

func (s *storage) path(date string) string {
	return filepath.Join(s.cfg.Dir, date+".json")
}

func (s *storage) remove(path string) bool {
	if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
		s.reportSave(err)
		return false
	}
	return true
}

func (s *storage) write(state stateFile) error {
	path := s.path(state.Date)
	tmp := path + ".tmp"
	file, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		if errors.Is(err, os.ErrExist) {
			s.remove(tmp)
		}
		return err
	}
	err = json.NewEncoder(file).Encode(state)
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err == nil {
		err = os.Rename(tmp, path)
	}
	if err != nil {
		s.remove(tmp)
	}
	return err
}

func (s *storage) reportSave(err error) {
	if err != nil && !s.failing {
		s.cfg.Logger.Error("訪問者数を保存できないためメモリで集計を続ける", "error", err)
	} else if err == nil && s.failing {
		s.cfg.Logger.Info("訪問者数のファイル保存が復旧した")
	}
	s.failing = err != nil
}
