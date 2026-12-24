package main

import (
	"strings"
	"time"
)

type targetDay struct {
	name string
	date time.Time
}
type failure struct {
	targetDay
	code string
}

const failedMessage = `<!channel> ⚠️ *[portfolio-web] 日次ジョブでデータの取り込みに失敗しました*

prod の VM の日次ジョブで、取り込めていないデータがあります。サイトの動作には影響しません。
対象日の 7 日後まで、毎朝 7:00 から自動で再試行します。

下のメモを AI に渡して、原因の確認を進めてください。
`

const expiredMessage = `<!channel> ⚠️ *[portfolio-web] 手動での取り込みが必要な日があります*

prod の VM の日次ジョブで、自動の再試行の期間（対象日の 7 日後まで）を過ぎたデータがあります。サイトの動作には影響しません。
手動で取り込まないと、その日のデータは欠けたままになります。

下のメモを AI に渡して、原因を確認してから、手動で取り込んでください。対象日の 30 日後（Nginx のログは 27 日後）を過ぎると、取り込めなくなります（同じ日については、もう通知しません）。
`

const failedAndExpiredMessage = `<!channel> ⚠️ *[portfolio-web] データの取り込みに失敗しました。手動での取り込みが必要な日もあります*

prod の VM の日次ジョブで、取り込めていないデータがあります。サイトの動作には影響しません。
「取り込みに失敗」の日は、対象日の 7 日後まで、毎朝 7:00 から自動で再試行します。
「手動での取り込みが必要」の日は、この期間を過ぎています。手動で取り込まないと、データは欠けたままになります。

下のメモを AI に渡して、原因を確認してから、手動で取り込んでください。対象日の 30 日後（Nginx のログは 27 日後）を過ぎると、取り込めなくなります（手動での取り込みが必要な日については、もう通知しません）。
`

var taskLabels = map[string]string{
	uptimeRobotTask:    "UptimeRobot",
	resourceUsageTask:  "使用率の集計",
	kernelTask:         "iptables のログ",
	nginxTask:          "Nginx のログ",
	httpRequestsTask:   "Cloudflare のステータスコード別の件数",
	firewallEventsTask: "Cloudflare のブロック数",
}

var reasonLabels = map[string]string{
	"timeout":          "タイムアウト",
	"network_error":    "通信エラー",
	"rate_limited":     "API のリクエスト数の上限超過",
	"http_error":       "HTTP エラー",
	"unauthorized":     "認証エラー",
	"invalid_response": "API の応答が想定外",
	"not_measured":     "計測データなし",
	"wrong_monitor":    "モニターの設定間違い",
	"wrong_zone":       "ゾーンの設定間違い",
	"unknown_value":    "参照テーブルにない値",
	"api_error":        "API のエラー応答",
	"credential_error": "API キーの読み込みエラー",
	"log_missing":      "ログが残っていない",
	"invalid_log":      "ログの形式が想定外",
	"log_error":        "ログの読み取りエラー",
	"db_error":         "DB のエラー",
	"internal_error":   "その他のエラー",
}

// message の各一覧は、処理ごとに日付の昇順で渡す。どちらかは空でもよい。
func message(now time.Time, failures []failure, expired []targetDay) string {
	var s strings.Builder
	switch {
	case len(expired) == 0:
		s.WriteString(failedMessage)
	case len(failures) == 0:
		s.WriteString(expiredMessage)
	default:
		s.WriteString(failedAndExpiredMessage)
	}
	s.WriteString("\n```\n日時: " + now.In(jst).Format("2006-01-02 15:04 MST") + `
対象: portfolio-web（prod の VM / Tailscale 経由の SSH）
ユニット: portfolio-daily@auto.service
`)
	if len(failures) > 0 {
		s.WriteString("取り込みに失敗:\n" + lines(failures))
	}
	if len(expired) > 0 {
		oldest := expired[0].date
		days := make([]failure, 0, len(expired))
		for _, d := range expired {
			days = append(days, failure{targetDay: d})
			if d.date.Before(oldest) {
				oldest = d.date
			}
		}
		s.WriteString("手動での取り込みが必要:\n" + lines(days) +
			"手動の取り込み（1 日ずつ実行）: sudo systemctl start portfolio-daily@" + oldest.Format(time.DateOnly) + ".service\n")
	}
	s.WriteString("ログ確認: sudo journalctl -u portfolio-daily@auto.service -n 200 --no-pager\n手順書: infra/server/daily/README.md\n```\n")
	return s.String()
}

// lines は、処理と理由が同じで連続する日付を期間にまとめる。
func lines(rows []failure) string {
	var s strings.Builder
	for i := 0; i < len(rows); {
		first, last := rows[i], rows[i].date
		for i++; i < len(rows) && rows[i].name == first.name && rows[i].code == first.code && rows[i].date.Equal(last.Add(day)); i++ {
			last = rows[i].date
		}
		s.WriteString("- " + label(taskLabels, first.name) + ": " + first.date.Format(time.DateOnly))
		if !first.date.Equal(last) {
			s.WriteString("〜" + last.Format(time.DateOnly))
		}
		if first.code != "" {
			s.WriteString(" / " + label(reasonLabels, first.code) + "（" + first.code + "）")
		}
		s.WriteString("\n")
	}
	return s.String()
}

func label(labels map[string]string, key string) string {
	if l, ok := labels[key]; ok {
		return l
	}
	return key
}
