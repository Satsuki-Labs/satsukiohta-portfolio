#!/usr/bin/env bash
# sshd を鍵認証のみ・指定ユーザーのみに絞る設定を適用する。
# 自動ロールバック（10分）を仕込んでから ssh.service を再起動する。sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

allow_user="${SUDO_USER:-}"
if [[ -z "${allow_user}" || "${allow_user}" == "root" ]]; then
  echo "Error: SUDO_USER must be set to a non-root user." >&2
  exit 1
fi

if [[ ! "${allow_user}" =~ ^[a-z_][a-z0-9_-]*$ ]] || ! id -u "${allow_user}" >/dev/null 2>&1; then
  echo "Error: SUDO_USER is not a valid local user." >&2
  exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$(cd -- "${SCRIPT_DIR}/../lib" && pwd)"
CONFIRM_SCRIPT="${LIB_DIR}/confirm-change.sh"
# shellcheck source=/dev/null
source "${LIB_DIR}/rollback.sh"

ROLLBACK_NAME="sshd"
ROLLBACK_SECONDS=600
TARGET_CONF="/etc/ssh/sshd_config.d/10-portfolio.conf"

assert_rollback_not_active "${ROLLBACK_NAME}"

state_dir="$(rollback_state_dir "${ROLLBACK_NAME}")"
backup_file="${state_dir}/10-portfolio.conf.bak"
rollback_script="${state_dir}/rollback.sh"

install -d -m 0700 "${state_dir}"

had_prev_conf=0
if [[ -f "${TARGET_CONF}" ]]; then
  had_prev_conf=1
  cp -p -- "${TARGET_CONF}" "${backup_file}"
  cat <<'EOF' > "${rollback_script}"
#!/usr/bin/env bash
set -euo pipefail
cp -p -- /var/lib/portfolio/rollback/sshd/10-portfolio.conf.bak /etc/ssh/sshd_config.d/10-portfolio.conf
systemctl restart ssh.service
EOF
else
  rm -f -- "${backup_file}"
  cat <<'EOF' > "${rollback_script}"
#!/usr/bin/env bash
set -euo pipefail
rm -f -- /etc/ssh/sshd_config.d/10-portfolio.conf
systemctl restart ssh.service
EOF
fi
chmod 0700 "${rollback_script}"

restore_previous() {
  if [[ "${had_prev_conf}" -eq 1 ]]; then
    cp -p -- "${backup_file}" "${TARGET_CONF}"
  else
    rm -f -- "${TARGET_CONF}"
  fi
}

install -d -m 0755 /etc/ssh/sshd_config.d

tmp_conf=""
cleanup_tmp() {
  if [[ -n "${tmp_conf}" && -e "${tmp_conf}" ]]; then
    rm -f -- "${tmp_conf}"
  fi
}
trap cleanup_tmp EXIT

# sshd が途中で読み込まないよう、末尾が .conf にならない一時ファイルに書いてから配置する。
tmp_conf="$(mktemp /etc/ssh/sshd_config.d/.10-portfolio.tmp.XXXXXX)"
cat <<EOF > "${tmp_conf}"
# 10- の先頭番号にするのは、sshd が最初に読んだ値を優先し、
# 50-cloud-init.conf などの後続ファイルより先に効かせるため。
# ListenAddress は書かず、Tailscale の中だけでの待ち受けはファイアウォールで守る。
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
AuthenticationMethods publickey
AllowUsers ${allow_user}
X11Forwarding no
AllowAgentForwarding no
MaxAuthTries 3
LoginGraceTime 30
EOF
chmod 0644 "${tmp_conf}"
mv -f -- "${tmp_conf}" "${TARGET_CONF}"
tmp_conf=""

if ! sshd -t; then
  echo "Error: sshd -t failed. Restoring previous configuration without restarting ssh." >&2
  restore_previous
  exit 1
fi

if ! arm_rollback "${ROLLBACK_NAME}" "${ROLLBACK_SECONDS}" "${rollback_script}"; then
  echo "Error: Failed to arm rollback timer. Restoring previous configuration without restarting ssh." >&2
  restore_previous
  exit 1
fi

systemctl restart ssh.service

echo
echo "今のセッションを閉じずに、別の端末から Tailscale で入れることを確かめ、"
echo "sudo ${CONFIRM_SCRIPT} sshd を打ってください。打たなければ 10 分後に戻ります。"
echo

echo "=== 反映後の sshd -T ==="
sshd_t_out="$(sshd -T)"
for key in \
  passwordauthentication \
  kbdinteractiveauthentication \
  permitrootlogin \
  pubkeyauthentication \
  authenticationmethods \
  allowusers \
  x11forwarding \
  allowagentforwarding \
  maxauthtries \
  logingracetime; do
  val="$(printf '%s\n' "${sshd_t_out}" | awk -v k="${key}" 'tolower($1) == k { $1 = ""; sub(/^ /, ""); print; exit }')"
  printf '  %s: %s\n' "${key}" "${val:-（未設定）}"
done
