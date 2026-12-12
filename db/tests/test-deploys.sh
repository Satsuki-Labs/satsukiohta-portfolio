#!/usr/bin/env bash
# deploys 表の制約と権限（16 項目）を、1 つのトランザクション内で検証して ROLLBACK するテスト。
# 注意: 手元の検証用 VM や CI で実行する。本番 VM では動かさないこと。sudo で実行する。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi

for cmd in runuser psql; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

psql_rc=0
result_rows="$(runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -At -F $'\t' -d portfolio <<'SQL'
BEGIN;

DO $$
DECLARE
  v_sha1 text := '0123456789abcdef0123456789abcdef01234567';
  v_sha2 text := 'fedcba9876543210fedcba9876543210fedcba98';
  v_started_id_1 bigint;
  v_started_id_2 bigint;
  v_started_id_3 bigint;
  v_started_id_4 bigint;
  v_id bigint;
  v_occ timestamptz;
  v_occ_2 timestamptz;
  v_cnt bigint;
  v_state text;
  v_state_a text;
  v_state_b text;
  v_state_c text;
  v_state_d text;
  v_state_e text;
  v_state_f text;
  v_status text[] := ARRAY[]::text[];
  v_name text[] := ARRAY[]::text[];
  v_detail text[] := ARRAY[]::text[];
  i integer;
BEGIN
  -- 1. デプロイの処理は、始まりの行を足せ、番号と時刻は DB が入れる
  v_state := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, new_version) VALUES (''started'', $1) RETURNING deploy_id, occurred_at'
      INTO v_started_id_1, v_occ USING v_sha1;
    EXECUTE 'INSERT INTO deploys (event, previous_version, new_version) VALUES (''started'', $1, $2) RETURNING deploy_id, occurred_at'
      INTO v_started_id_2, v_occ_2 USING v_sha1, v_sha2;
  EXCEPTION WHEN OTHERS THEN
    v_state := SQLSTATE;
  END;
  RESET ROLE;
  IF v_state = 'OK'
     AND v_started_id_1 IS NOT NULL AND v_occ IS NOT NULL
     AND v_started_id_2 IS NOT NULL AND v_occ_2 IS NOT NULL
     AND v_started_id_2 > v_started_id_1 THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'deploy_id と occurred_at が DB 側で採番・設定された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, 'state=' || v_state);
  END IF;
  v_name := array_append(v_name, 'デプロイの処理は、始まりの行を足せ、番号と時刻は DB が入れる');

  -- 2. デプロイの処理は、終わりの行を、始まりの行を指して足せる
  IF v_started_id_1 IS NULL OR v_started_id_2 IS NULL THEN
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '前提の始まりの行の作成に失敗');
  ELSE
    v_state := 'OK';
    SET LOCAL ROLE portfolio_deploy;
    BEGIN
      EXECUTE 'INSERT INTO deploys (event, started_deploy_id) VALUES (''succeeded'', $1) RETURNING deploy_id, occurred_at'
        INTO v_id, v_occ USING v_started_id_1;
      EXECUTE 'INSERT INTO deploys (event, started_deploy_id) VALUES (''failed'', $1) RETURNING deploy_id, occurred_at'
        INTO v_id, v_occ USING v_started_id_2;
      EXECUTE 'INSERT INTO deploys (event, previous_version, new_version) VALUES (''started'', $1, $2) RETURNING deploy_id'
        INTO v_started_id_3 USING v_sha1, v_sha2;
      EXECUTE 'INSERT INTO deploys (event, started_deploy_id) VALUES (''rolled_back'', $1) RETURNING deploy_id, occurred_at'
        INTO v_id, v_occ USING v_started_id_3;
      -- 後続の制約テスト用に、終わりの行を持たない始まりの行を 1 件用意する
      EXECUTE 'INSERT INTO deploys (event, new_version) VALUES (''started'', $1) RETURNING deploy_id'
        INTO v_started_id_4 USING v_sha1;
    EXCEPTION WHEN OTHERS THEN
      v_state := SQLSTATE;
    END;
    RESET ROLE;
    IF v_state = 'OK' AND v_id IS NOT NULL AND v_occ IS NOT NULL THEN
      v_status := array_append(v_status, 'OK');
      v_detail := array_append(v_detail, 'succeeded・failed・rolled_back の各終わりの行を足せた');
    ELSE
      v_status := array_append(v_status, 'NG');
      v_detail := array_append(v_detail, 'state=' || v_state);
    END IF;
  END IF;
  v_name := array_append(v_name, 'デプロイの処理は、終わりの行を、始まりの行を指して足せる');

  -- 3. デプロイの処理は、時刻を自分で決められない（42501）
  v_state := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, occurred_at, new_version) VALUES (''started'', ''2026-01-01T00:00:00Z''::timestamptz, $1)'
      USING v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state := SQLSTATE;
  END;
  RESET ROLE;
  IF v_state = '42501' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'SQLSTATE=42501 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=42501 実際=' || v_state);
  END IF;
  v_name := array_append(v_name, 'デプロイの処理は、時刻を自分で決められない');

  -- 4. デプロイの処理は、番号を自分で決められない（OVERRIDING SYSTEM VALUE なし=428C9、あり=42501）
  v_state_a := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (deploy_id, event, new_version) VALUES (999999, ''started'', $1)'
      USING v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state_a := SQLSTATE;
  END;
  RESET ROLE;

  v_state_b := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (deploy_id, event, new_version) OVERRIDING SYSTEM VALUE VALUES (999999, ''started'', $1)'
      USING v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state_b := SQLSTATE;
  END;
  RESET ROLE;

  IF v_state_a = '428C9' AND v_state_b = '42501' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'OVERRIDING なし=428C9、あり=42501 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=428C9/42501 実際=' || v_state_a || '/' || v_state_b);
  END IF;
  v_name := array_append(v_name, 'デプロイの処理は、番号を自分で決められない');

  -- 5. デプロイの処理は、行を書き換えられない（42501）
  v_state := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'UPDATE deploys SET event = ''failed'' WHERE deploy_id = $1'
      USING v_started_id_1;
  EXCEPTION WHEN OTHERS THEN
    v_state := SQLSTATE;
  END;
  RESET ROLE;
  IF v_state = '42501' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'UPDATE が SQLSTATE=42501 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=42501 実際=' || v_state);
  END IF;
  v_name := array_append(v_name, 'デプロイの処理は、行を書き換えられない');

  -- 6. デプロイの処理は、行を消せない（DELETE・TRUNCATE ともに 42501）
  v_state_a := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'DELETE FROM deploys WHERE deploy_id = $1'
      USING v_started_id_1;
  EXCEPTION WHEN OTHERS THEN
    v_state_a := SQLSTATE;
  END;
  RESET ROLE;

  v_state_b := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'TRUNCATE TABLE deploys';
  EXCEPTION WHEN OTHERS THEN
    v_state_b := SQLSTATE;
  END;
  RESET ROLE;

  IF v_state_a = '42501' AND v_state_b = '42501' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'DELETE=42501、TRUNCATE=42501 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=42501/42501 実際=' || v_state_a || '/' || v_state_b);
  END IF;
  v_name := array_append(v_name, 'デプロイの処理は、行を消せない');

  -- 7. 1 つの始まりの行に、終わりの行は 1 つしか足せない（23505）
  v_state := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, started_deploy_id) VALUES (''failed'', $1)'
      USING v_started_id_1;
  EXCEPTION WHEN OTHERS THEN
    v_state := SQLSTATE;
  END;
  RESET ROLE;
  IF v_state = '23505' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'SQLSTATE=23505 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=23505 実際=' || v_state);
  END IF;
  v_name := array_append(v_name, '1 つの始まりの行に、終わりの行は 1 つしか足せない');

  -- 8. 版のない始まりの行は足せない（23514）
  v_state := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, new_version) VALUES (''started'', NULL)';
  EXCEPTION WHEN OTHERS THEN
    v_state := SQLSTATE;
  END;
  RESET ROLE;
  IF v_state = '23514' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'SQLSTATE=23514 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=23514 実際=' || v_state);
  END IF;
  v_name := array_append(v_name, '版のない始まりの行は足せない');

  -- 9. 始まりの行は、ほかの行を指せない（23514）
  v_state := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, started_deploy_id, new_version) VALUES (''started'', $1, $2)'
      USING v_started_id_1, v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state := SQLSTATE;
  END;
  RESET ROLE;
  IF v_state = '23514' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'SQLSTATE=23514 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=23514 実際=' || v_state);
  END IF;
  v_name := array_append(v_name, '始まりの行は、ほかの行を指せない');

  -- 10. 終わりの行は、版を持てない（new_version・previous_version ともに 23514）
  v_state_a := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, started_deploy_id, new_version) VALUES (''succeeded'', $1, $2)'
      USING v_started_id_4, v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state_a := SQLSTATE;
  END;
  RESET ROLE;

  v_state_b := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, started_deploy_id, previous_version) VALUES (''succeeded'', $1, $2)'
      USING v_started_id_4, v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state_b := SQLSTATE;
  END;
  RESET ROLE;

  IF v_state_a = '23514' AND v_state_b = '23514' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'new_version=23514、previous_version=23514 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=23514/23514 実際=' || v_state_a || '/' || v_state_b);
  END IF;
  v_name := array_append(v_name, '終わりの行は、版を持てない');

  -- 11. 40 桁の 16 進でない版は足せない（new_version・previous_version それぞれ桁不足・大文字・非 16 進で 23514）
  v_state_a := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, new_version) VALUES (''started'', ''0123456789abcdef'')';
  EXCEPTION WHEN OTHERS THEN
    v_state_a := SQLSTATE;
  END;
  RESET ROLE;

  v_state_b := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, new_version) VALUES (''started'', ''0123456789ABCDEF0123456789abcdef01234567'')';
  EXCEPTION WHEN OTHERS THEN
    v_state_b := SQLSTATE;
  END;
  RESET ROLE;

  v_state_c := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, new_version) VALUES (''started'', ''gggggggggggggggggggggggggggggggggggggggg'')';
  EXCEPTION WHEN OTHERS THEN
    v_state_c := SQLSTATE;
  END;
  RESET ROLE;

  v_state_d := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, previous_version, new_version) VALUES (''started'', ''0123456789abcdef'', $1)'
      USING v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state_d := SQLSTATE;
  END;
  RESET ROLE;

  v_state_e := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, previous_version, new_version) VALUES (''started'', ''0123456789ABCDEF0123456789abcdef01234567'', $1)'
      USING v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state_e := SQLSTATE;
  END;
  RESET ROLE;

  v_state_f := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, previous_version, new_version) VALUES (''started'', ''gggggggggggggggggggggggggggggggggggggggg'', $1)'
      USING v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state_f := SQLSTATE;
  END;
  RESET ROLE;

  IF v_state_a = '23514' AND v_state_b = '23514' AND v_state_c = '23514'
     AND v_state_d = '23514' AND v_state_e = '23514' AND v_state_f = '23514' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'new_version・previous_version とも不正形式で SQLSTATE=23514 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '実際=' || v_state_a || '/' || v_state_b || '/' || v_state_c || '/' || v_state_d || '/' || v_state_e || '/' || v_state_f);
  END IF;
  v_name := array_append(v_name, '40 桁の 16 進でない版は足せない');

  -- 12. 決めていない出来事の名前は足せない（23514）
  v_state := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, started_deploy_id) VALUES (''unknown_event'', $1)'
      USING v_started_id_4;
  EXCEPTION WHEN OTHERS THEN
    v_state := SQLSTATE;
  END;
  RESET ROLE;
  IF v_state = '23514' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'SQLSTATE=23514 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=23514 実際=' || v_state);
  END IF;
  v_name := array_append(v_name, '決めていない出来事の名前は足せない');

  -- 13. ない行を指す終わりの行は足せない（23503）
  v_state := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, started_deploy_id) VALUES (''succeeded'', -1)';
  EXCEPTION WHEN OTHERS THEN
    v_state := SQLSTATE;
  END;
  RESET ROLE;
  IF v_state = '23503' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'SQLSTATE=23503 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=23503 実際=' || v_state);
  END IF;
  v_name := array_append(v_name, 'ない行を指す終わりの行は足せない');

  -- 14. API は読めるが、足せない（SELECT 成功、INSERT=42501）
  v_state_a := 'OK';
  v_cnt := -1;
  SET LOCAL ROLE portfolio_api;
  BEGIN
    EXECUTE 'SELECT count(*) FROM deploys WHERE deploy_id = $1'
      INTO v_cnt USING v_started_id_1;
  EXCEPTION WHEN OTHERS THEN
    v_state_a := SQLSTATE;
  END;
  RESET ROLE;

  v_state_b := 'OK';
  SET LOCAL ROLE portfolio_api;
  BEGIN
    EXECUTE 'INSERT INTO deploys (event, new_version) VALUES (''started'', $1)'
      USING v_sha1;
  EXCEPTION WHEN OTHERS THEN
    v_state_b := SQLSTATE;
  END;
  RESET ROLE;

  IF v_state_a = 'OK' AND v_cnt = 1 AND v_state_b = '42501' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'SELECT 成功、INSERT=42501 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, 'SELECT=' || v_state_a || '(cnt=' || v_cnt || '), INSERT=' || v_state_b);
  END IF;
  v_name := array_append(v_name, 'API は読めるが、足せない');

  -- 15. デプロイの処理と API は、表も一時の表も作れない（4 件とも 42501）
  v_state_a := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'CREATE TABLE _test_deploy_no_create (id integer)';
  EXCEPTION WHEN OTHERS THEN
    v_state_a := SQLSTATE;
  END;
  RESET ROLE;

  v_state_b := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'CREATE TEMP TABLE _test_deploy_no_temp (id integer)';
  EXCEPTION WHEN OTHERS THEN
    v_state_b := SQLSTATE;
  END;
  RESET ROLE;

  v_state_c := 'OK';
  SET LOCAL ROLE portfolio_api;
  BEGIN
    EXECUTE 'CREATE TABLE _test_api_no_create (id integer)';
  EXCEPTION WHEN OTHERS THEN
    v_state_c := SQLSTATE;
  END;
  RESET ROLE;

  v_state_d := 'OK';
  SET LOCAL ROLE portfolio_api;
  BEGIN
    EXECUTE 'CREATE TEMP TABLE _test_api_no_temp (id integer)';
  EXCEPTION WHEN OTHERS THEN
    v_state_d := SQLSTATE;
  END;
  RESET ROLE;

  IF v_state_a = '42501' AND v_state_b = '42501' AND v_state_c = '42501' AND v_state_d = '42501' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'deploy・api とも通常表・一時表の作成が 42501 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '実際=' || v_state_a || '/' || v_state_b || '/' || v_state_c || '/' || v_state_d);
  END IF;
  v_name := array_append(v_name, 'デプロイの処理と API は、表も一時の表も作れない');

  -- 16. デプロイの処理と API は、schema_migrations を読めない（両方 42501）
  v_state_a := 'OK';
  SET LOCAL ROLE portfolio_deploy;
  BEGIN
    EXECUTE 'SELECT count(*) FROM schema_migrations' INTO v_cnt;
  EXCEPTION WHEN OTHERS THEN
    v_state_a := SQLSTATE;
  END;
  RESET ROLE;

  v_state_b := 'OK';
  SET LOCAL ROLE portfolio_api;
  BEGIN
    EXECUTE 'SELECT count(*) FROM schema_migrations' INTO v_cnt;
  EXCEPTION WHEN OTHERS THEN
    v_state_b := SQLSTATE;
  END;
  RESET ROLE;

  IF v_state_a = '42501' AND v_state_b = '42501' THEN
    v_status := array_append(v_status, 'OK');
    v_detail := array_append(v_detail, 'deploy=42501、api=42501 で拒否された');
  ELSE
    v_status := array_append(v_status, 'NG');
    v_detail := array_append(v_detail, '期待=42501/42501 実際=' || v_state_a || '/' || v_state_b);
  END IF;
  v_name := array_append(v_name, 'デプロイの処理と API は、schema_migrations を読めない');

  -- すべての検証（特に一時表作成拒否の検証）が終わってから結果出力用の一時表を作る
  RESET ROLE;
  CREATE TEMP TABLE _test_results (
    seq integer PRIMARY KEY,
    status text NOT NULL,
    name text NOT NULL,
    detail text NOT NULL
  ) ON COMMIT DROP;

  FOR i IN 1 .. array_length(v_status, 1) LOOP
    INSERT INTO _test_results (seq, status, name, detail)
    VALUES (i, v_status[i], v_name[i], v_detail[i]);
  END LOOP;
END
$$;

SELECT status, name, detail FROM _test_results ORDER BY seq;

ROLLBACK;
SQL
)" || psql_rc=$?

if [[ "${psql_rc}" -ne 0 ]]; then
  echo "Error: テスト SQL の実行に失敗しました (exit=${psql_rc})。" >&2
  exit 1
fi

ok_count=0
ng_count=0

echo "=== deploys 制約・権限テスト ==="
while IFS=$'\t' read -r st test_name detail; do
  [[ -n "${st}" ]] || continue
  if [[ "${st}" == "OK" ]]; then
    ok_count=$((ok_count + 1))
    printf '[OK] %s: %s\n' "${test_name}" "${detail}"
  else
    ng_count=$((ng_count + 1))
    printf '[NG] %s: %s\n' "${test_name}" "${detail}"
  fi
done <<< "${result_rows}"

echo
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 || ok_count != 16 )); then
  exit 1
fi
