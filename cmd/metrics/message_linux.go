package main

import (
	"fmt"
	"time"
)

const diskHighMessage = `<!channel> ⚠️ *[portfolio-web] ディスクの使用率が 80%% 以上になりました*

prod の VM で、ディスクの使用率が %.2[2]f%% になりました（空き容量 %.1[3]f GiB）。
いっぱいになると、PostgreSQL が書き込めなくなり、サイトの API にも影響が出ます。

余裕のあるうちに、下のメモを AI に渡して、原因の調査と空き容量の確保を進めてください（使用率がさらに上がっても、この通知は繰り返し届きません）。

` + "```" + `
日時: %[1]s
対象: portfolio-web（prod の VM / Tailscale 経由の SSH）
ユニット: portfolio-metrics.service
結果: ディスクの使用率 %.2[2]f%% / 空き容量 %.1[3]f GiB
空き容量の確認: df -h /
使用量の内訳: sudo du -xh --max-depth=2 / | sort -h | tail -20
手順書: infra/server/metrics/README.md
` + "```" + `
`

const diskRecoveredMessage = `[portfolio-web] ディスクの使用率が 75%% 未満に下がりました（%.2[2]f%% / 空き容量 %.1[3]f GiB）
%[1]s 時点の値です。対応は不要です。
`

// high は、しきい値以上になったときに true、下回ったときに false。
func diskMessage(high bool, at time.Time, percent, freeGiB float64) string {
	format := diskRecoveredMessage
	if high {
		format = diskHighMessage
	}
	return fmt.Sprintf(format, at.In(time.FixedZone("JST", 9*3600)).Format("2006-01-02 15:04 MST"), percent, freeGiB)
}
