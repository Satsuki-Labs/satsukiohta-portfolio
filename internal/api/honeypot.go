package api

import (
	"context"
	"database/sql"
	"net/http"
	"time"
)

// partialStopSeconds は、日ごとの status を partial にする、Cowrie の停止時間の合計。
// cmd/daily が停止を通知する基準と同じ値にする。
const partialStopSeconds = 3600

type honeypotCounts struct {
	Sessions       int64 `json:"session_count"`
	LoginSucceeded int64 `json:"login_succeeded_session_count"`
	LoginFailures  int64 `json:"login_failure_count"`
	Sources        int64 `json:"source_count"`
	RulesetVersion int   `json:"ruleset_version"`
}

type honeypotDay struct {
	dayStatus
	*honeypotCounts
}

type hourSessions struct {
	Hour  int   `json:"hour"`
	Count int64 `json:"session_count"`
}

type attackTypeSessions struct {
	AttackType string `json:"attack_type"`
	Name       string `json:"display_name"`
	Count      int64  `json:"session_count"`
}

type attackTypeCountSessions struct {
	AttackTypeCount int   `json:"attack_type_count"`
	Count           int64 `json:"session_count"`
}

type attackTypePairSessions struct {
	AttackTypeA string `json:"attack_type_a"`
	NameA       string `json:"display_name_a"`
	AttackTypeB string `json:"attack_type_b"`
	NameB       string `json:"display_name_b"`
	Count       int64  `json:"session_count"`
}

type commandCounts struct {
	Command string `json:"command_name"`
	Name    string `json:"display_name"`
	Count   int64  `json:"command_count"`
}

type sourceDays struct {
	DaysSeen         string `json:"days_seen_range"`
	DaysSeenName     string `json:"days_seen_display_name"`
	SessionCount     string `json:"session_count_range"`
	SessionCountName string `json:"session_count_display_name"`
	Count            int64  `json:"source_day_count"`
}

type rulesetVersion struct {
	Version           int      `json:"ruleset_version"`
	ChangedDate       string   `json:"changed_date"`
	ChangedCategories []string `json:"changed_categories"`
	Description       string   `json:"description"`
}

// sessionGroup は、honeypot_session_counts を 1 つのカラムで分けた合計。
// column は分けたカラムの名前で、value と name は参照テーブルの値と表示名。
// target_date では value が日付になり、attack_type_count では attackTypeCount だけを使う。
type sessionGroup struct {
	column, value, name      string
	attackTypeCount          int
	sessions, loginSucceeded int64
}

// handleHoneypot は、ハニーポットで記録した攻撃の統計を返す。
func (a *API) handleHoneypot(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), readTimeout)
	defer cancel()
	now := a.now()
	period := r.PathValue("range")
	from, to, ok := dateRange(now, period, "7d", "30d", "1y")
	if !ok {
		writeNotFound(w)
		return
	}
	tx, done, err := a.beginRead(ctx)
	if err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	defer done()

	body := periodBody(now, period, from, to)
	if err := addHoneypotSessions(ctx, tx, from, to, body); err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	if err := addHoneypotTotals(ctx, tx, from, to, body); err != nil {
		a.writeUnavailable(w, r, err)
		return
	}
	a.writeCached(w, r, dailyMaxAge, body)
}

// addHoneypotSessions は、日ごとの値と、honeypot_session_counts から計算する期間の合計を body に入れる。
func addHoneypotSessions(ctx context.Context, tx *sql.Tx, from, to time.Time, body map[string]any) error {
	groups, err := sessionGroups(ctx, tx, from, to)
	if err != nil {
		return err
	}
	sessions := make(map[string]sessionGroup)
	attackTypeCounts := []attackTypeCountSessions{}
	lists := map[string][]map[string]any{"country": {}, "network_type": {}, "bot_family": {}, "ssh_client": {}}
	for _, v := range groups {
		switch v.column {
		case "target_date":
			sessions[v.value] = v
		case "attack_type_count":
			attackTypeCounts = append(attackTypeCounts, attackTypeCountSessions{v.attackTypeCount, v.sessions})
		default:
			lists[v.column] = append(lists[v.column], map[string]any{
				v.column: v.value, "display_name": v.name, "session_count": v.sessions,
			})
		}
	}
	days, err := honeypotDays(ctx, tx, from, to, sessions)
	if err != nil {
		return err
	}
	body["days"] = days
	body["countries"] = lists["country"]
	body["network_types"] = lists["network_type"]
	body["bot_families"] = lists["bot_family"]
	body["ssh_clients"] = lists["ssh_client"]
	body["attack_type_counts"] = attackTypeCounts
	return nil
}

// sessionGroups は、honeypot_session_counts を 1 回だけ読み、カラムごとの合計を応答の順に返す。
// 1 年分は数十万行になるため、参照テーブルとは集計した後に結合する。
func sessionGroups(ctx context.Context, tx *sql.Tx, from, to time.Time) ([]sessionGroup, error) {
	return queryAll(ctx, tx, func(v *sessionGroup) []any {
		return []any{&v.column, &v.value, &v.name, &v.attackTypeCount, &v.sessions, &v.loginSucceeded}
	}, `
		WITH g AS (
			SELECT target_date, country, network_type, bot_family, ssh_client, attack_type_count,
			       sum(session_count) AS sessions,
			       coalesce(sum(session_count) FILTER (WHERE login_succeeded), 0) AS login_succeeded
			FROM honeypot_session_counts WHERE target_date BETWEEN $1 AND $2
			GROUP BY GROUPING SETS (
				(target_date), (country), (network_type), (bot_family), (ssh_client), (attack_type_count))
		)
		SELECT * FROM (
			SELECT 'target_date' AS grouped_by, to_char(target_date, 'YYYY-MM-DD') AS value, '' AS display_name,
			       0 AS attack_type_count, sessions, login_succeeded
			FROM g WHERE target_date IS NOT NULL
			UNION ALL
			SELECT 'attack_type_count', '', '', attack_type_count, sessions, 0
			FROM g WHERE attack_type_count IS NOT NULL
			UNION ALL
			SELECT 'country', n.country, n.display_name, 0, sum(g.sessions)::bigint, 0
			FROM g JOIN countries AS o ON o.country = g.country
			JOIN countries AS n ON n.country = COALESCE(o.display_as, o.country)
			GROUP BY n.country
			UNION ALL
			SELECT 'network_type', n.network_type, n.display_name, 0, sum(g.sessions)::bigint, 0
			FROM g JOIN honeypot_network_types AS o ON o.network_type = g.network_type
			JOIN honeypot_network_types AS n ON n.network_type = COALESCE(o.display_as, o.network_type)
			GROUP BY n.network_type
			UNION ALL
			SELECT 'bot_family', n.bot_family, n.display_name, 0, sum(g.sessions)::bigint, 0
			FROM g JOIN honeypot_bot_families AS o ON o.bot_family = g.bot_family
			JOIN honeypot_bot_families AS n ON n.bot_family = COALESCE(o.display_as, o.bot_family)
			GROUP BY n.bot_family
			UNION ALL
			SELECT 'ssh_client', n.ssh_client, n.display_name, 0, sum(g.sessions)::bigint, 0
			FROM g JOIN honeypot_ssh_clients AS o ON o.ssh_client = g.ssh_client
			JOIN honeypot_ssh_clients AS n ON n.ssh_client = COALESCE(o.display_as, o.ssh_client)
			GROUP BY n.ssh_client
		) AS t
		ORDER BY attack_type_count, sessions DESC, value COLLATE "C"`,
		from.Format(time.DateOnly), to.Format(time.DateOnly))
}

// honeypotDays は、日ごとの値を返す。sessions は、日付ごとのセッション数。
func honeypotDays(ctx context.Context, tx *sql.Tx, from, to time.Time, sessions map[string]sessionGroup) ([]honeypotDay, error) {
	history, err := dailyStatuses(ctx, tx, "honeypot", from, to)
	if err != nil {
		return nil, err
	}
	type row struct {
		date             time.Time
		acceptingSeconds int
		honeypotCounts
	}
	rows, err := queryAll(ctx, tx, func(v *row) []any {
		return []any{&v.date, &v.acceptingSeconds, &v.LoginFailures, &v.RulesetVersion, &v.Sources}
	}, `
		SELECT s.target_date, s.accepting_seconds, s.login_failure_count, s.ruleset_version,
		       coalesce(sum(c.source_count), 0)
		FROM honeypot_daily_summaries AS s
		LEFT JOIN honeypot_source_counts AS c ON c.target_date = s.target_date
		WHERE s.target_date BETWEEN $1 AND $2
		GROUP BY s.target_date`, from.Format(time.DateOnly), to.Format(time.DateOnly))
	if err != nil {
		return nil, err
	}
	days := make([]honeypotDay, len(history.days))
	for i, day := range history.days {
		days[i].dayStatus = day
	}
	index := okDays(history.days)
	for _, v := range rows {
		date := v.date.Format(time.DateOnly)
		i, ok := index[date]
		if !ok {
			continue
		}
		v.Sessions, v.LoginSucceeded = sessions[date].sessions, sessions[date].loginSucceeded
		days[i].honeypotCounts = &v.honeypotCounts
		if 86400-v.acceptingSeconds >= partialStopSeconds {
			days[i].Status = "partial"
		}
	}
	return days, nil
}

// addHoneypotTotals は、honeypot_session_counts のほかのテーブルから計算する期間の合計と、
// 期間の中で使った分類ルールのバージョンを body に入れる。
func addHoneypotTotals(ctx context.Context, tx *sql.Tx, from, to time.Time, body map[string]any) error {
	fromDate, toDate := from.Format(time.DateOnly), to.Format(time.DateOnly)
	hours, err := queryAll(ctx, tx, func(v *hourSessions) []any {
		return []any{&v.Hour, &v.Count}
	}, `
		SELECT h.hour, coalesce(sum(c.session_count), 0)
		FROM generate_series(0, 23) AS h(hour)
		LEFT JOIN honeypot_hourly_session_counts AS c
		  ON c.hour = h.hour AND c.target_date BETWEEN $1 AND $2
		GROUP BY h.hour ORDER BY h.hour`, fromDate, toDate)
	if err != nil {
		return err
	}
	attackTypes, err := queryAll(ctx, tx, func(v *attackTypeSessions) []any {
		return []any{&v.AttackType, &v.Name, &v.Count}
	}, `
		SELECT n.attack_type, n.display_name, sum(c.session_count)
		FROM honeypot_attack_type_counts AS c
		JOIN honeypot_attack_types AS o ON o.attack_type = c.attack_type
		JOIN honeypot_attack_types AS n ON n.attack_type = COALESCE(o.display_as, o.attack_type)
		WHERE c.target_date BETWEEN $1 AND $2
		GROUP BY n.attack_type
		ORDER BY 3 DESC, n.attack_type COLLATE "C"`, fromDate, toDate)
	if err != nil {
		return err
	}
	// 集約すると A と B の順番が入れ替わることがあるので、バイト順に並べ直してから合計する。
	pairs, err := queryAll(ctx, tx, func(v *attackTypePairSessions) []any {
		return []any{&v.AttackTypeA, &v.NameA, &v.AttackTypeB, &v.NameB, &v.Count}
	}, `
		SELECT a.attack_type, a.display_name, b.attack_type, b.display_name, sum(p.session_count)
		FROM (
			SELECT COALESCE(oa.display_as, oa.attack_type) COLLATE "C" AS x,
			       COALESCE(ob.display_as, ob.attack_type) COLLATE "C" AS y, c.session_count
			FROM honeypot_attack_type_pair_counts AS c
			JOIN honeypot_attack_types AS oa ON oa.attack_type = c.attack_type_a
			JOIN honeypot_attack_types AS ob ON ob.attack_type = c.attack_type_b
			WHERE c.target_date BETWEEN $1 AND $2
		) AS p
		JOIN honeypot_attack_types AS a ON a.attack_type = LEAST(p.x, p.y)
		JOIN honeypot_attack_types AS b ON b.attack_type = GREATEST(p.x, p.y)
		WHERE p.x <> p.y
		GROUP BY a.attack_type, b.attack_type
		ORDER BY 5 DESC, a.attack_type COLLATE "C", b.attack_type COLLATE "C"`, fromDate, toDate)
	if err != nil {
		return err
	}
	commands, err := queryAll(ctx, tx, func(v *commandCounts) []any {
		return []any{&v.Command, &v.Name, &v.Count}
	}, `
		SELECT n.command_name, n.display_name, sum(c.command_count)
		FROM honeypot_command_counts AS c
		JOIN honeypot_command_names AS o ON o.command_name = c.command_name
		JOIN honeypot_command_names AS n ON n.command_name = COALESCE(o.display_as, o.command_name)
		WHERE c.target_date BETWEEN $1 AND $2
		GROUP BY n.command_name
		ORDER BY 3 DESC, n.command_name COLLATE "C"`, fromDate, toDate)
	if err != nil {
		return err
	}
	sources, err := queryAll(ctx, tx, func(v *sourceDays) []any {
		return []any{&v.DaysSeen, &v.DaysSeenName, &v.SessionCount, &v.SessionCountName, &v.Count}
	}, `
		SELECT d.days_seen_range, d.display_name, s.session_count_range, s.display_name, sum(c.source_count)
		FROM honeypot_source_counts AS c
		JOIN honeypot_days_seen_ranges AS od ON od.days_seen_range = c.days_seen_range
		JOIN honeypot_days_seen_ranges AS d ON d.days_seen_range = COALESCE(od.display_as, od.days_seen_range)
		JOIN honeypot_session_count_ranges AS os ON os.session_count_range = c.session_count_range
		JOIN honeypot_session_count_ranges AS s
		  ON s.session_count_range = COALESCE(os.display_as, os.session_count_range)
		WHERE c.target_date BETWEEN $1 AND $2
		GROUP BY d.days_seen_range, s.session_count_range
		ORDER BY d.days_seen_range COLLATE "C", s.session_count_range COLLATE "C"`, fromDate, toDate)
	if err != nil {
		return err
	}
	versions, err := queryAll(ctx, tx, func(v *rulesetVersion) []any {
		return []any{&v.Version, &v.ChangedDate, &v.ChangedCategories, &v.Description}
	}, `
		SELECT ruleset_version, to_char(changed_date, 'YYYY-MM-DD'), changed_categories, description
		FROM honeypot_ruleset_versions
		WHERE ruleset_version IN (
			SELECT ruleset_version FROM honeypot_daily_summaries WHERE target_date BETWEEN $1 AND $2)
		ORDER BY ruleset_version`, fromDate, toDate)
	if err != nil {
		return err
	}
	body["hours"] = hours
	body["attack_types"] = attackTypes
	body["attack_type_pairs"] = pairs
	body["commands"] = commands
	body["sources"] = sources
	body["ruleset_versions"] = versions
	return nil
}
