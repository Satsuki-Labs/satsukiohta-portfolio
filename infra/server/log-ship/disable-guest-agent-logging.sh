#!/usr/bin/env bash
# 本番 VM（portfolio-web）の Google ゲストエージェントによる Cloud Logging への送信を無効にする。
# サービスアカウントを割り当てる前に sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi

CONFIG_FILE="/etc/default/instance_configs.cfg"

if [[ -L "${CONFIG_FILE}" ]]; then
  echo "[NG] ${CONFIG_FILE} がシンボリックリンクのため中止します。" >&2
  exit 1
fi

rc=0
/usr/bin/python3 -I - "${CONFIG_FILE}" <<'PY' || rc=$?
import os
import re
import stat
import sys

path = sys.argv[1]
section_re = re.compile(r"^\s*\[([^\]]+)\]\s*$")
key_re = re.compile(r"^\s*cloud_logging_enabled\s*=\s*([^#;]*?)(?:\s*[#;].*)?\s*$")

existed = os.path.exists(path)
if existed:
    st = os.stat(path)
    mode = stat.S_IMODE(st.st_mode)
    uid, gid = st.st_uid, st.st_gid
    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()
else:
    mode = 0o644
    uid, gid = 0, 0
    lines = []

current_section = None
core_header_index = None
core_end_index = None
found_values = []

for idx, line in enumerate(lines):
    m = section_re.match(line)
    if m:
        if current_section == "Core" and core_end_index is None:
            core_end_index = idx
        current_section = m.group(1).strip()
        if current_section == "Core" and core_header_index is None:
            core_header_index = idx
        continue
    if current_section == "Core":
        stripped = line.lstrip()
        if stripped.startswith("#") or stripped.startswith(";"):
            continue
        km = key_re.match(line)
        if km:
            found_values.append(km.group(1).strip().lower())

if current_section == "Core" and core_end_index is None:
    core_end_index = len(lines)

if found_values:
    if all(v == "false" for v in found_values):
        sys.exit(2)
    print(f"[NG] {path} の [Core] に cloud_logging_enabled の別の値が設定されています。変更せず終了します。", file=sys.stderr)
    sys.exit(1)

new_lines = list(lines)
if core_header_index is not None:
    insert_at = core_end_index
    if insert_at > 0 and not new_lines[insert_at - 1].endswith("\n"):
        new_lines[insert_at - 1] += "\n"
    new_lines.insert(insert_at, "cloud_logging_enabled = false\n")
else:
    if new_lines and not new_lines[-1].endswith("\n"):
        new_lines[-1] += "\n"
    if new_lines and new_lines[-1].strip() != "":
        new_lines.append("\n")
    new_lines.append("[Core]\n")
    new_lines.append("cloud_logging_enabled = false\n")

tmp_path = f"{path}.portfolio-tmp"
try:
    os.unlink(tmp_path)
except FileNotFoundError:
    pass

fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
try:
    os.fchown(fd, uid, gid)
    os.fchmod(fd, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.writelines(new_lines)
        f.flush()
        os.fsync(f.fileno())
except BaseException:
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    raise

os.replace(tmp_path, path)
PY

if [[ "${rc}" -eq 2 ]]; then
  echo "[OK] ${CONFIG_FILE} はすでに cloud_logging_enabled = false です。変更しません。"
elif [[ "${rc}" -ne 0 ]]; then
  exit 1
else
  echo "[OK] ${CONFIG_FILE} に cloud_logging_enabled = false を書き込みました。"
fi

# 前の実行が書き込みの後で失敗していても設定が反映されるよう、毎回再起動する。
systemctl restart google-guest-agent.service
systemctl is-active --quiet google-guest-agent.service
echo "[OK] google-guest-agent.service を再起動し、稼働を確認しました。"

if systemctl is-enabled --quiet google-guest-agent-manager.service 2>/dev/null || systemctl is-active --quiet google-guest-agent-manager.service; then
  systemctl restart google-guest-agent-manager.service
  systemctl is-active --quiet google-guest-agent-manager.service
  echo "[OK] google-guest-agent-manager.service を再起動し、稼働を確認しました。"
fi
