package main

import (
	"context"
	"errors"
	"fmt"
	"time"
)

type result struct {
	id                   int64
	event, sha, previous string
	at                   time.Time
}

func (j *job) sendNotifications(ctx context.Context) error {
	err := j.sendResults(ctx)
	if j.migrationAlert != nil {
		if e := j.sendMigrationAlert(ctx, j.migrationAlert); e != nil {
			err = errors.Join(err, e)
		}
	}
	if !j.unavailable || j.state == nil || j.state.Alerted {
		return err
	}
	// 終了の行がない間も、復旧できないことは 1 回だけ通知する。
	var r result
	if e := j.db.QueryRow(ctx, `SELECT new_version,COALESCE(previous_version,''),now()
 FROM deploys WHERE deploy_id=$1`, j.state.ID).Scan(&r.sha, &r.previous, &r.at); e != nil {
		return errors.Join(err, e)
	}
	r.event = "unavailable"
	if e := j.send(ctx, r); e != nil {
		return errors.Join(err, e)
	}
	j.state.Alerted = true
	return errors.Join(err, j.save(j.state))
}

func (j *job) sendResults(ctx context.Context) error {
	rows, err := j.db.Query(ctx, `SELECT e.deploy_id,e.event,s.new_version,COALESCE(s.previous_version,''),e.occurred_at
 FROM deploys e JOIN deploys s ON s.deploy_id=e.started_deploy_id
 WHERE e.deploy_id>$1 ORDER BY e.deploy_id`, j.notified)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var r result
		if err := rows.Scan(&r.id, &r.event, &r.sha, &r.previous, &r.at); err != nil {
			return err
		}
		if r.event != "failed" {
			if err := j.send(ctx, r); err != nil {
				return err
			}
		}
		if err := j.markNotified(r.id); err != nil {
			return err
		}
	}
	return rows.Err()
}

func (j *job) send(ctx context.Context, r result) error {
	versions, err := j.versions()
	if err != nil {
		return err
	}
	target := r.sha[:7]
	for _, v := range versions {
		if v.sha == r.sha {
			target = fmt.Sprintf("#%d %s", v.number, target)
			break
		}
	}
	previous := "なし、または手動配置"
	if r.previous != "" {
		previous = r.previous[:7]
	}
	url := "https://github.com/Satsuki-Labs/satsukiohta-portfolio/commit/" + r.sha
	message := fmt.Sprintf("[portfolio-web] デプロイ成功 %s（前のバージョン: %s）\n%s", target, previous, url)
	if r.event != "succeeded" {
		title := "⚠️ *[portfolio-web] デプロイが完了しませんでした。前のバージョンの稼働を確認しました*"
		if r.event == "unavailable" {
			title = "🚨 *[portfolio-web] ロールバックに失敗しました。サイトか API が止まっているおそれがあります*"
			if j.state.Previous == nil {
				title = "🚨 *[portfolio-web] 起動確認に失敗し、戻り先がありません。サイトか API が止まっているおそれがあります*"
			}
		}
		message = fmt.Sprintf("<!channel> %s\n\n```\n日時: %s\n対象: portfolio-web（prod の VM / Tailscale 経由の SSH）\nバージョン: %s\n前のバージョン: %s\nユニット: portfolio-deploy.service\nログ確認: sudo journalctl -u portfolio-deploy.service -n 50 --no-pager\n```\n%s", title, r.at.In(time.FixedZone("JST", 9*3600)).Format("2006-01-02 15:04:05 MST"), target, previous, url)
	}
	return j.command(ctx, message+"\n", j.notify)
}
