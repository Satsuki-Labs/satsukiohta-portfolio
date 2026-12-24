package api_test

import "testing"

// ruleset は、テスト用の分類ルールのバージョンを追加する。
// 実際のバージョンと重ならない 1000001〜1000003 を使う。
func (f *readFixture) ruleset(version int, date, description string) {
	f.Helper()
	f.exec(`INSERT INTO honeypot_ruleset_versions (ruleset_version,changed_date,changed_categories,description)
		VALUES ($1,$2,'{attack_types,commands}',$3)`, version, date, description)
}

func (f *readFixture) honeypotDay(date string, acceptingSeconds, loginFailures, version int) int64 {
	f.Helper()
	run := f.runJob("honeypot", date, true)
	f.exec(`INSERT INTO honeypot_daily_summaries (target_date,accepting_seconds,login_failure_count,ruleset_version,daily_job_run_id)
		VALUES ($1,$2,$3,$4,$5)`, date, acceptingSeconds, loginFailures, version, run)
	return run
}

func (f *readFixture) sessions(run int64, date, country, network, bot, client string, loggedIn bool, attackTypes, count int) {
	f.Helper()
	f.exec(`INSERT INTO honeypot_session_counts
		(target_date,country,network_type,bot_family,ssh_client,login_succeeded,attack_type_count,session_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)`, date, country, network, bot, client, loggedIn, attackTypes, count, run)
}

func (f *readFixture) hourSessions(run int64, date string, hour, count int) {
	f.Helper()
	f.exec(`INSERT INTO honeypot_hourly_session_counts (target_date,hour,session_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4)`, date, hour, count, run)
}

func (f *readFixture) attackType(run int64, date, attackType string, count int) {
	f.Helper()
	f.exec(`INSERT INTO honeypot_attack_type_counts (target_date,attack_type,session_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4)`, date, attackType, count, run)
}

func (f *readFixture) attackTypePair(run int64, date, a, b string, count int) {
	f.Helper()
	f.exec(`INSERT INTO honeypot_attack_type_pair_counts (target_date,attack_type_a,attack_type_b,session_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4,$5)`, date, a, b, count, run)
}

func (f *readFixture) command(run int64, date, name string, count int) {
	f.Helper()
	f.exec(`INSERT INTO honeypot_command_counts (target_date,command_name,command_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4)`, date, name, count, run)
}

func (f *readFixture) sourceRanges() {
	f.Helper()
	f.exec(`INSERT INTO honeypot_days_seen_ranges (days_seen_range,display_name) VALUES ('test-01','1 日'), ('test-02','2 日以上');
		INSERT INTO honeypot_session_count_ranges (session_count_range,display_name) VALUES ('test-1','1 回'), ('test-2','2 回以上')`)
}

func (f *readFixture) sources(run int64, date, daysSeen, sessionCount string, count int) {
	f.Helper()
	f.exec(`INSERT INTO honeypot_source_counts (target_date,days_seen_range,session_count_range,source_count,daily_job_run_id)
		VALUES ($1,$2,$3,$4,$5)`, date, daysSeen, sessionCount, count, run)
}

func setHoneypotDay(day object, sessions, loginSucceeded, loginFailures, sources, version int) {
	day["session_count"], day["login_succeeded_session_count"] = sessions, loginSucceeded
	day["login_failure_count"], day["source_count"], day["ruleset_version"] = loginFailures, sources, version
}

func hourList(counts map[int]int) []object {
	hours := make([]object, 24)
	for i := range hours {
		hours[i] = object{"hour": i, "session_count": counts[i]}
	}
	return hours
}

func TestHoneypot(t *testing.T) {
	t.Run("日ごとにセッション数、ログインの成否、送信元数、分類ルールのバージョンを返し、値がない日は status だけを返す", func(t *testing.T) {
		f := setupRead(t)
		f.ruleset(1000001, "2001-01-01", "最初のルール")
		f.ruleset(1000002, "2001-01-17", "コマンドを追加した")
		f.sourceRanges()
		run := f.honeypotDay("2001-01-16", 86400, 12, 1000001)
		f.sessions(run, "2001-01-16", "US", "other", "unknown", "other", true, 1, 3)
		f.sessions(run, "2001-01-16", "JP", "other", "unknown", "other", false, 1, 5)
		f.sources(run, "2001-01-16", "test-01", "test-1", 2)
		f.sources(run, "2001-01-16", "test-01", "test-2", 1)
		// セッションが 0 件の日。
		f.honeypotDay("2001-01-17", 86400, 0, 1000002)
		f.runJob("honeypot", "2001-01-18", false)

		days := weekDays("not_started", "not_started", "not_started", "ok", "ok", "pending", "pending")
		setHoneypotDay(days[3], 8, 3, 12, 3, 1000001)
		setHoneypotDay(days[4], 0, 0, 0, 0, 1000002)
		checkJSON(t, f.get("/api/honeypot/7d")["days"], days)
	})
	t.Run("Cowrie が合計 1 時間以上停止した日は partial にし、値を期間の合計に含める", func(t *testing.T) {
		f := setupRead(t)
		f.ruleset(1000001, "2001-01-01", "最初のルール")
		// 停止は 3,599 秒と 3,600 秒。
		run := f.honeypotDay("2001-01-18", 82801, 4, 1000001)
		f.sessions(run, "2001-01-18", "US", "other", "unknown", "other", true, 1, 1)
		run = f.honeypotDay("2001-01-19", 82800, 6, 1000001)
		f.sessions(run, "2001-01-19", "US", "other", "unknown", "other", true, 1, 2)

		days := weekDays("not_started", "not_started", "not_started", "not_started", "not_started", "ok", "partial")
		setHoneypotDay(days[5], 1, 1, 4, 0, 1000001)
		setHoneypotDay(days[6], 2, 2, 6, 0, 1000001)
		body := f.get("/api/honeypot/7d")
		checkJSON(t, body["days"], days)
		checkJSON(t, body["countries"], []object{{"country": "US", "display_name": "アメリカ合衆国", "session_count": 3}})
	})
	t.Run("期間の合計を、国、ネットワークの種類、ボットの系統、SSH のソフト、攻撃の種類、コマンドごとに、多い順に返す", func(t *testing.T) {
		f := setupRead(t)
		f.ruleset(1000001, "2001-01-01", "最初のルール")
		f.exec(`INSERT INTO honeypot_bot_families (bot_family,display_name) VALUES ('test-bot','テストのボット');
			INSERT INTO honeypot_attack_types (attack_type,display_name) VALUES ('test-attack','テストの攻撃');
			INSERT INTO honeypot_command_names (command_name,display_name) VALUES ('test-command','テストのコマンド')`)
		// 7 日間に入らない日。
		run := f.honeypotDay("2001-01-12", 86400, 0, 1000001)
		f.sessions(run, "2001-01-12", "US", "other", "unknown", "other", false, 3, 100)
		f.attackType(run, "2001-01-12", "login_only", 100)
		f.command(run, "2001-01-12", "other", 100)
		run = f.honeypotDay("2001-01-13", 86400, 0, 1000001)
		f.sessions(run, "2001-01-13", "US", "other", "unknown", "other", true, 2, 5)
		f.attackType(run, "2001-01-13", "login_only", 5)
		f.command(run, "2001-01-13", "other", 2)
		run = f.honeypotDay("2001-01-19", 86400, 0, 1000001)
		f.sessions(run, "2001-01-19", "JP", "unknown", "test-bot", "unknown", false, 1, 4)
		f.sessions(run, "2001-01-19", "JP", "unknown", "unknown", "other", false, 10, 1)
		f.attackType(run, "2001-01-19", "login_only", 1)
		f.attackType(run, "2001-01-19", "test-attack", 4)
		f.attackType(run, "2001-01-19", "other", 4)
		f.command(run, "2001-01-19", "other", 1)
		f.command(run, "2001-01-19", "test-command", 7)

		body := f.get("/api/honeypot/7d")
		for key, want := range map[string][]object{
			"countries": {
				{"country": "JP", "display_name": "日本", "session_count": 5},
				{"country": "US", "display_name": "アメリカ合衆国", "session_count": 5},
			},
			"network_types": {
				{"network_type": "other", "display_name": "その他", "session_count": 5},
				{"network_type": "unknown", "display_name": "不明", "session_count": 5},
			},
			"bot_families": {
				{"bot_family": "unknown", "display_name": "不明", "session_count": 6},
				{"bot_family": "test-bot", "display_name": "テストのボット", "session_count": 4},
			},
			"ssh_clients": {
				{"ssh_client": "other", "display_name": "その他", "session_count": 6},
				{"ssh_client": "unknown", "display_name": "不明", "session_count": 4},
			},
			"attack_types": {
				{"attack_type": "login_only", "display_name": "ログインを試しただけ", "session_count": 6},
				{"attack_type": "other", "display_name": "その他", "session_count": 4},
				{"attack_type": "test-attack", "display_name": "テストの攻撃", "session_count": 4},
			},
			// 攻撃の種類の数だけは、件数ではなく、種類の数の昇順に並べる。
			"attack_type_counts": {
				{"attack_type_count": 1, "session_count": 4},
				{"attack_type_count": 2, "session_count": 5},
				{"attack_type_count": 10, "session_count": 1},
			},
			"commands": {
				{"command_name": "test-command", "display_name": "テストのコマンド", "command_count": 7},
				{"command_name": "other", "display_name": "その他", "command_count": 3},
			},
		} {
			checkJSON(t, body[key], want)
		}
	})
	t.Run("時間帯は 24 個を返し、セッションがない時間帯は 0 にする", func(t *testing.T) {
		f := setupRead(t)
		f.ruleset(1000001, "2001-01-01", "最初のルール")
		run := f.honeypotDay("2001-01-12", 86400, 0, 1000001)
		f.hourSessions(run, "2001-01-12", 5, 100)
		run = f.honeypotDay("2001-01-18", 86400, 0, 1000001)
		f.hourSessions(run, "2001-01-18", 0, 3)
		f.hourSessions(run, "2001-01-18", 23, 1)
		run = f.honeypotDay("2001-01-19", 86400, 0, 1000001)
		f.hourSessions(run, "2001-01-19", 0, 2)
		checkJSON(t, f.get("/api/honeypot/7d")["hours"], hourList(map[int]int{0: 5, 23: 1}))
	})
	t.Run("送信元数は、日ごとの数と、範囲の組み合わせごとの延べ数を返す", func(t *testing.T) {
		f := setupRead(t)
		f.ruleset(1000001, "2001-01-01", "最初のルール")
		f.sourceRanges()
		run := f.honeypotDay("2001-01-18", 86400, 0, 1000001)
		f.sources(run, "2001-01-18", "test-01", "test-1", 3)
		f.sources(run, "2001-01-18", "test-02", "test-1", 1)
		run = f.honeypotDay("2001-01-19", 86400, 0, 1000001)
		f.sources(run, "2001-01-19", "test-01", "test-1", 2)
		f.sources(run, "2001-01-19", "test-01", "test-2", 6)

		days := weekDays("not_started", "not_started", "not_started", "not_started", "not_started", "ok", "ok")
		setHoneypotDay(days[5], 0, 0, 0, 4, 1000001)
		setHoneypotDay(days[6], 0, 0, 0, 8, 1000001)
		body := f.get("/api/honeypot/7d")
		checkJSON(t, body["days"], days)
		checkJSON(t, body["sources"], []object{
			{"days_seen_range": "test-01", "days_seen_display_name": "1 日", "session_count_range": "test-1", "session_count_display_name": "1 回", "source_day_count": 5},
			{"days_seen_range": "test-01", "days_seen_display_name": "1 日", "session_count_range": "test-2", "session_count_display_name": "2 回以上", "source_day_count": 6},
			{"days_seen_range": "test-02", "days_seen_display_name": "2 日以上", "session_count_range": "test-1", "session_count_display_name": "1 回", "source_day_count": 1},
		})
	})
	t.Run("期間の中で使った分類ルールのバージョンだけを返す", func(t *testing.T) {
		f := setupRead(t)
		f.ruleset(1000001, "2001-01-01", "最初のルール")
		f.ruleset(1000002, "2001-01-13", "コマンドを追加した")
		f.ruleset(1000003, "2001-01-19", "攻撃の種類を追加した")
		f.honeypotDay("2001-01-12", 86400, 0, 1000001)
		f.honeypotDay("2001-01-17", 86400, 0, 1000002)
		f.honeypotDay("2001-01-18", 86400, 0, 1000002)
		f.honeypotDay("2001-01-19", 86400, 0, 1000003)
		categories := []string{"attack_types", "commands"}
		checkJSON(t, f.get("/api/honeypot/7d")["ruleset_versions"], []object{
			{"ruleset_version": 1000002, "changed_date": "2001-01-13", "changed_categories": categories, "description": "コマンドを追加した"},
			{"ruleset_version": 1000003, "changed_date": "2001-01-19", "changed_categories": categories, "description": "攻撃の種類を追加した"},
		})
	})
	t.Run("集約先のある攻撃の種類は集約先に足し、組み合わせは順番をそろえて同じ組を合計する", func(t *testing.T) {
		f := setupRead(t)
		f.ruleset(1000001, "2001-01-01", "最初のルール")
		f.exec(`INSERT INTO honeypot_attack_types (attack_type,display_name,display_as) VALUES
			('test-5','種類 5',NULL), ('test-7','種類 7',NULL), ('test-9','種類 9',NULL), ('test-1','種類 1','test-9')`)
		run := f.honeypotDay("2001-01-19", 86400, 0, 1000001)
		f.sessions(run, "2001-01-19", "US", "other", "unknown", "other", true, 2, 20)
		f.attackType(run, "2001-01-19", "test-1", 6)
		f.attackType(run, "2001-01-19", "test-5", 11)
		f.attackType(run, "2001-01-19", "test-9", 7)
		// test-1 を test-9 に集約すると、1 行目は順番が入れ替わって 2 行目と同じ組になり、3 行目は同じ種類どうしになる。
		f.attackTypePair(run, "2001-01-19", "test-1", "test-5", 2)
		f.attackTypePair(run, "2001-01-19", "test-5", "test-9", 3)
		f.attackTypePair(run, "2001-01-19", "test-1", "test-9", 4)
		f.attackTypePair(run, "2001-01-19", "test-5", "test-7", 6)
		f.attackTypePair(run, "2001-01-19", "test-7", "test-9", 5)

		body := f.get("/api/honeypot/7d")
		checkJSON(t, body["attack_types"], []object{
			{"attack_type": "test-9", "display_name": "種類 9", "session_count": 13},
			{"attack_type": "test-5", "display_name": "種類 5", "session_count": 11},
		})
		checkJSON(t, body["attack_type_pairs"], []object{
			{"attack_type_a": "test-5", "display_name_a": "種類 5", "attack_type_b": "test-7", "display_name_b": "種類 7", "session_count": 6},
			{"attack_type_a": "test-5", "display_name_a": "種類 5", "attack_type_b": "test-9", "display_name_b": "種類 9", "session_count": 5},
			{"attack_type_a": "test-7", "display_name_a": "種類 7", "attack_type_b": "test-9", "display_name_b": "種類 9", "session_count": 5},
		})
		checkJSON(t, body["attack_type_counts"], []object{{"attack_type_count": 2, "session_count": 20}})
	})
	t.Run("取り込みを始める前は、すべての日を not_started にし、時間帯は 24 個の 0、ほかの一覧は空にする", func(t *testing.T) {
		f := setupRead(t)
		want := object{
			"generated_at": generatedAt, "range": "7d", "from_date": "2001-01-13", "to_date": "2001-01-19",
			"days":  weekDays("not_started", "not_started", "not_started", "not_started", "not_started", "not_started", "not_started"),
			"hours": hourList(nil),
		}
		for _, key := range []string{"countries", "network_types", "bot_families", "ssh_clients", "attack_types",
			"attack_type_counts", "attack_type_pairs", "commands", "sources", "ruleset_versions"} {
			want[key] = []object{}
		}
		checkJSON(t, f.get("/api/honeypot/7d"), want)
	})
}
