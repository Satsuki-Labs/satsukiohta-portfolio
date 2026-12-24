package api_test

import "testing"

func (f *readFixture) availableFrom(layer, date string) {
	f.Helper()
	f.exec(`INSERT INTO defense_layer_availability (defense_layer,effective_date,is_available,acquisition_method)
		VALUES ($1,$2,true,'test')`, layer, date)
}

func (f *readFixture) unavailableFrom(layer, date, reason string) {
	f.Helper()
	f.exec(`INSERT INTO defense_layer_availability (defense_layer,effective_date,is_available,unavailable_reason)
		VALUES ($1,$2,false,$3)`, layer, date, reason)
}

func (f *readFixture) serverBlock(run int64, date, layer, port string, count int) {
	f.Helper()
	f.exec(`INSERT INTO server_block_counts (target_date,defense_layer,destination_port_group,block_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4,$5)`, date, layer, port, count, run)
}

func (f *readFixture) cloudflareBlock(run int64, date, action, source, country string, count int) {
	f.Helper()
	f.exec(`INSERT INTO cloudflare_block_counts (target_date,cloudflare_action,cloudflare_source,country,event_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4,$5,$6)`, date, action, source, country, count, run)
}

func blockLayer(layer, name string, reason any, days, ports []object) object {
	return object{"defense_layer": layer, "display_name": name, "unavailable_reason": reason, "days": days, "ports": ports}
}

func TestDefense(t *testing.T) {
	notStarted := func() []object {
		return weekDays("not_started", "not_started", "not_started", "not_started", "not_started", "not_started", "not_started")
	}
	t.Run("取得できない防御レイヤーの日は 0 件ではなく unavailable にし、取得可否が変わった日から切り替える", func(t *testing.T) {
		f := setupRead(t)
		// ログは毎日取り込めているが、防御レイヤーの取得可否が途中で変わる。
		for _, date := range []string{"2001-01-13", "2001-01-14", "2001-01-15", "2001-01-16", "2001-01-17", "2001-01-18"} {
			f.runJob("kernel_log", date, true)
		}
		f.unavailableFrom("host_firewall", "2001-01-14", "ログがない")
		f.availableFrom("host_firewall", "2001-01-17")
		f.unavailableFrom("cloud_firewall", "2001-01-01", "費用がかかる")

		host := weekDays("not_started", "unavailable", "unavailable", "unavailable", "ok", "ok", "pending")
		host[4]["block_count"], host[5]["block_count"] = 0, 0
		cloud := weekDays("unavailable", "unavailable", "unavailable", "unavailable", "unavailable", "unavailable", "unavailable")
		checkJSON(t, f.get("/api/defense/7d")["server"], object{"layers": []object{
			blockLayer("cloud_firewall", "クラウドのファイアウォール", "費用がかかる", cloud, []object{}),
			blockLayer("host_firewall", "サーバーのファイアウォール", nil, host, []object{}),
			blockLayer("mtls", "mTLS", nil, notStarted(), []object{}),
			blockLayer("rate_limit", "レート制限", nil, notStarted(), []object{}),
		}})
	})
	t.Run("ブロックした日は件数、ブロックがなかった日は 0 件を返し、期間の合計を宛先ポート区分ごとに返す", func(t *testing.T) {
		f := setupRead(t)
		f.availableFrom("host_firewall", "2001-01-01")
		f.availableFrom("mtls", "2001-01-01")
		f.runJob("kernel_log", "2001-01-17", true)
		run := f.runJob("kernel_log", "2001-01-18", true)
		f.serverBlock(run, "2001-01-18", "host_firewall", "other", 2)
		f.serverBlock(run, "2001-01-18", "host_firewall", "23", 2)
		f.serverBlock(run, "2001-01-18", "host_firewall", "22", 5)
		run = f.runJob("kernel_log", "2001-01-19", true)
		f.serverBlock(run, "2001-01-19", "host_firewall", "22", 1)
		run = f.runJob("nginx_access_log", "2001-01-19", true)
		f.serverBlock(run, "2001-01-19", "mtls", "not_applicable", 3)

		host := weekDays("not_started", "not_started", "not_started", "not_started", "ok", "ok", "ok")
		host[4]["block_count"], host[5]["block_count"], host[6]["block_count"] = 0, 9, 1
		mtls := weekDays("not_started", "not_started", "not_started", "not_started", "not_started", "not_started", "ok")
		mtls[6]["block_count"] = 3
		body := f.get("/api/defense/7d")
		layers := body["server"].(object)["layers"].([]any)
		checkJSON(t, layers[1:3], []object{
			blockLayer("host_firewall", "サーバーのファイアウォール", nil, host, []object{
				{"destination_port_group": "22", "display_name": "22（SSH）", "block_count": 6},
				{"destination_port_group": "23", "display_name": "23（Telnet）", "block_count": 2},
				{"destination_port_group": "other", "display_name": "その他", "block_count": 2},
			}),
			blockLayer("mtls", "mTLS", nil, mtls, []object{
				{"destination_port_group": "not_applicable", "display_name": "該当しない", "block_count": 3},
			}),
		})
	})
	t.Run("Cloudflare のブロック数は、ブロックするアクションだけを数え、検知元と国ごとに合計する", func(t *testing.T) {
		f := setupRead(t)
		run := f.runJob("cloudflare_firewall_events", "2001-01-17", true)
		f.cloudflareBlock(run, "2001-01-17", "managedchallenge", "firewallcustom", "US", 100)
		run = f.runJob("cloudflare_firewall_events", "2001-01-18", true)
		f.cloudflareBlock(run, "2001-01-18", "block", "firewallcustom", "US", 10)
		f.cloudflareBlock(run, "2001-01-18", "connectionclose", "firewallcustom", "JP", 4)
		f.cloudflareBlock(run, "2001-01-18", "log", "ratelimit", "JP", 50)
		run = f.runJob("cloudflare_firewall_events", "2001-01-19", true)
		f.cloudflareBlock(run, "2001-01-19", "block", "ratelimit", "JP", 3)

		days := weekDays("not_started", "not_started", "not_started", "not_started", "ok", "ok", "ok")
		days[4]["block_count"], days[5]["block_count"], days[6]["block_count"] = 0, 14, 3
		checkJSON(t, f.get("/api/defense/7d")["cloudflare"], object{
			"days": days,
			"sources": []object{
				{"cloudflare_source": "firewallcustom", "display_name": "カスタムルール", "block_count": 14},
				{"cloudflare_source": "ratelimit", "display_name": "レート制限ルール", "block_count": 3},
			},
			"countries": []object{
				{"country": "US", "display_name": "アメリカ合衆国", "block_count": 10},
				{"country": "JP", "display_name": "日本", "block_count": 7},
			},
		})
	})
	t.Run("集約先のある値は、集約先に足して返す", func(t *testing.T) {
		f := setupRead(t)
		f.exec(`INSERT INTO destination_port_groups (destination_port_group,display_name,display_as) VALUES ('test','テスト','other')`)
		f.availableFrom("host_firewall", "2001-01-01")
		run := f.runJob("kernel_log", "2001-01-19", true)
		f.serverBlock(run, "2001-01-19", "host_firewall", "other", 2)
		f.serverBlock(run, "2001-01-19", "host_firewall", "test", 3)
		body := f.get("/api/defense/7d")
		host := body["server"].(object)["layers"].([]any)[1].(object)
		checkJSON(t, host["ports"], []object{{"destination_port_group": "other", "display_name": "その他", "block_count": 5}})
	})
}
