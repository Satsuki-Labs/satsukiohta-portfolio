package main

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
)

const (
	sampleInterval = 5 * time.Minute
	outageLead     = 10 * time.Minute
)

func (u *uptimeRobot) saveSamples(ctx context.Context, db *pgx.Conn, now time.Time) error {
	if err := u.checkMonitor(ctx); err != nil {
		return err
	}
	points, err := u.points(ctx, now.Add(-day), now)
	if err != nil {
		return err
	}
	var times []time.Time
	var values []int32
	cutoff := now.Add(-day + sampleInterval)
	for _, p := range points {
		// 同じ計測が後の取得では 5 分刻みの時刻で返る。
		at := p.at.Truncate(sampleInterval)
		if at.Before(u.start) || !at.After(cutoff) || at.Add(sampleInterval).After(now) {
			continue
		}
		times = append(times, at)
		values = append(values, p.ms)
	}
	_, err = db.Exec(ctx, `INSERT INTO response_time_samples(sampled_at,response_time_ms)
 SELECT at_time,round(avg(ms))::integer FROM unnest($1::timestamptz[], $2::integer[]) AS s(at_time,ms)
 GROUP BY at_time ON CONFLICT (sampled_at) DO NOTHING`, times, values)
	return dbError(err)
}

// finishSamples は保持期間を過ぎた応答時間を削除し、当日の値を 1 件も保存できていなければ通知の対象に加える。
func (b *batch) finishSamples(ctx context.Context, u *uptimeRobot) error {
	// 30 日前の日は、日付を指定して取り込めるため残す。
	_, err := b.db.Exec(ctx, `DELETE FROM response_time_samples WHERE sampled_at < $1
 AND (sampled_at AT TIME ZONE 'Asia/Tokyo')::date IN (SELECT target_date FROM daily_availability)`, b.today.Add(-30*day))
	if err != nil {
		return fmt.Errorf("応答時間の削除: %w", err)
	}
	if u.sampleErr == nil || b.now.Hour() < 10 {
		return nil
	}
	// 対象日の失敗があれば、同じ理由で通知される。
	for _, f := range b.failures {
		if f.name == uptimeRobotTask {
			return nil
		}
	}
	var saved bool
	err = b.db.QueryRow(ctx, "SELECT EXISTS(SELECT FROM response_time_samples WHERE sampled_at >= $1)", b.today).Scan(&saved)
	if err != nil {
		return fmt.Errorf("当日の応答時間の確認: %w", err)
	}
	if !saved {
		b.failures = append(b.failures, failure{targetDay{uptimeRobotTask, b.today}, reason(u.sampleErr)})
	}
	return nil
}

func (u *uptimeRobot) collect(ctx context.Context, tx pgx.Tx, id int64, date time.Time) error {
	if u.sampleErr != nil {
		return u.sampleErr
	}
	// インシデントの一覧は、最初の未処理日を処理するときに 1 回だけ取得する。取得に失敗した場合は、そのエラーを残りの対象日にも使う。
	if u.incidents == nil && u.incidentErr == nil {
		u.incidents, u.incidentErr = u.loadIncidents(ctx)
	}
	if u.incidentErr != nil {
		return u.incidentErr
	}
	end := date.Add(day)
	samplesEnd := end
	for _, e := range u.incidents {
		if !e.start.Before(end) {
			// 翌日のダウンはまだ保存しないが、対象日の末尾の計測に影響する。
			if from := e.start.Add(-outageLead); from.Before(samplesEnd) {
				samplesEnd = from
			}
			continue
		}
		if !e.end.IsZero() && e.end.Before(u.start) {
			continue
		}
		if err := e.save(ctx, tx, id, end); err != nil {
			return err
		}
	}
	if err := u.checkOpenOutages(ctx, tx, end); err != nil {
		return err
	}

	var seconds, count int
	err := tx.QueryRow(ctx, `WITH outages AS (
 SELECT range_agg(tstzrange(greatest(d.occurred_at,$1),least(r.occurred_at,$2),'[)')) AS periods
 FROM outage_events d LEFT JOIN outage_events r ON r.down_event_id=d.outage_event_id
 WHERE d.event='down' AND d.occurred_at < $2 AND (r.occurred_at IS NULL OR r.occurred_at > $1)
 )
 SELECT coalesce(round(sum(extract(epoch FROM upper(p)-lower(p)))),0)::int,
 (SELECT count(*) FROM response_time_samples WHERE sampled_at >= $1 AND sampled_at < $2)
 FROM outages, unnest(periods) AS p`, date, end).Scan(&seconds, &count)
	if err != nil {
		return dbError(err)
	}
	if seconds == 0 && count == 0 {
		points, err := u.points(ctx, date, end)
		if err != nil {
			return err
		}
		measured := false
		for _, p := range points {
			if !p.at.Before(date) && p.at.Before(end) {
				measured = true
				break
			}
		}
		if !measured {
			return &codedError{"not_measured", errors.New("対象日に計測値がありません")}
		}
	}
	// 停止中は Cloudflare がすぐにエラーを返すことがあり、数えると応答時間が実際より速く見える。
	// 最初の失敗がダウンの開始より早く、計測時刻も切り捨てるため、10 分前から除く。
	_, err = tx.Exec(ctx, `INSERT INTO daily_availability
 (target_date,downtime_seconds,response_time_ms_avg,response_time_ms_p95,sample_count,expected_sample_count,daily_job_run_id)
 SELECT $1,$2,avg(response_time_ms),percentile_cont(0.95) WITHIN GROUP (ORDER BY response_time_ms),count(*),288,$3
 FROM response_time_samples s WHERE sampled_at >= $4 AND sampled_at < $5 AND NOT EXISTS (
 SELECT FROM outage_events d LEFT JOIN outage_events r ON r.down_event_id=d.outage_event_id
 WHERE d.event='down' AND d.occurred_at < $6 AND s.sampled_at >= d.occurred_at - $7::interval
 AND (r.occurred_at IS NULL OR s.sampled_at < r.occurred_at))`, date, seconds, id, date, samplesEnd, end.Add(outageLead), outageLead)
	return dbError(err)
}

// checkOpenOutages は、復旧の行がないダウンが、取得した一覧にもあることを確かめる。
// 一覧から消えたダウンを停止中とみなすと、以後のすべての日を誤って停止 86,400 秒で確定するため。
func (u *uptimeRobot) checkOpenOutages(ctx context.Context, tx pgx.Tx, end time.Time) error {
	ids := make([]string, 0, len(u.incidents))
	for _, e := range u.incidents {
		ids = append(ids, e.id)
	}
	var missing bool
	err := tx.QueryRow(ctx, `SELECT EXISTS(SELECT FROM outage_events d
 WHERE d.event='down' AND d.occurred_at < $1 AND d.incident_id <> ALL($2)
 AND NOT EXISTS (SELECT FROM outage_events r WHERE r.down_event_id=d.outage_event_id))`, end, ids).Scan(&missing)
	if err != nil {
		return dbError(err)
	}
	if missing {
		return invalid("復旧の行がないダウンがインシデントの一覧にありません")
	}
	return nil
}

func (e incident) save(ctx context.Context, tx pgx.Tx, id int64, end time.Time) error {
	_, err := tx.Exec(ctx, `INSERT INTO outage_events(event,occurred_at,incident_id,daily_job_run_id)
 VALUES ('down',$1,$2,$3) ON CONFLICT (incident_id) DO NOTHING`, e.start, e.id, id)
	if err != nil {
		return dbError(err)
	}
	if e.end.IsZero() || !e.end.Before(end) {
		return nil
	}
	// 後の日を先に取り込んだ場合も、同じインシデントのダウンだけを参照する。
	var downID int64
	err = tx.QueryRow(ctx, `SELECT outage_event_id FROM outage_events
 WHERE event='down' AND incident_id=$1 AND occurred_at=$2`, e.id, e.start).Scan(&downID)
	if errors.Is(err, pgx.ErrNoRows) {
		return invalid("保存済みのダウンと復旧が対応しません")
	}
	if err != nil {
		return dbError(err)
	}
	_, err = tx.Exec(ctx, `INSERT INTO outage_events(event,occurred_at,down_event_id,daily_job_run_id)
 VALUES ('recovered',$1,$2,$3) ON CONFLICT (down_event_id) DO NOTHING`, e.end, downID, id)
	return dbError(err)
}
