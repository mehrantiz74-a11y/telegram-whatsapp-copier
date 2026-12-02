#!/usr/bin/env bash
# =============================================================================
# Telegram -> WhatsApp channel copier  (install.sh)
# نصب و مدیریت «کپی‌کار کانال تلگرام به واتساپ» با منوی فارسی
#
# One-line install (as root, on Ubuntu 22.04/24.04 or Debian 12):
#   bash <(curl -Ls https://raw.githubusercontent.com/mehrantiz74-a11y/telegram-whatsapp-copier/main/install.sh)
#
# After the install the same menu is available any time with:   copier
#
# Non-interactive examples:
#   PANEL_PASSWORD='a-long-password' bash install.sh install --yes --port 8787
#   copier update | status | restart | logs | backup | info | uninstall
#
# No passwords, api keys, sessions or server addresses are bundled here.
# =============================================================================
set -uo pipefail

INSTALLER_VERSION="1.0.0"
export LANG="${LANG:-C.UTF-8}"
export LC_ALL="${LC_ALL:-C.UTF-8}"

REPO_URL="${COPIER_REPO:-https://github.com/mehrantiz74-a11y/telegram-whatsapp-copier.git}"
BRANCH="${COPIER_BRANCH:-main}"
APP_DIR="${COPIER_APP_DIR:-/opt/channel-copier}"
SRC_DIR="${COPIER_SRC_DIR:-/opt/channel-copier-src}"
DATA_DIR="${COPIER_DATA_DIR:-/var/lib/channel-copier}"
ENV_FILE="${COPIER_ENV_FILE:-/etc/channel-copier.env}"
SERVICE="${COPIER_SERVICE:-channel-copier}"
RUN_USER="${COPIER_USER:-channelcopier}"
BIN="${COPIER_BIN:-/usr/local/bin/copier}"
BACKUP_DIR="${COPIER_BACKUP_DIR:-/root/channel-copier-backups}"
UNIT="/etc/systemd/system/${SERVICE}.service"
DEFAULT_PORT=8787
MIN_RAM_MB=1000      # below this the install is refused (unless --force)
WARN_RAM_MB=1800     # below this a warning + swap is advised
MIN_DISK_MB=3000

YES=0
FORCE=0
NO_SWAP=0
PURGE=""             # "", keep, purge
ANS=""
REV=""

# ---------------------------------------------------------------- output ----
if [[ -t 1 ]]; then
  C_R=$'\e[31m'; C_G=$'\e[32m'; C_Y=$'\e[33m'; C_B=$'\e[36m'; C_0=$'\e[0m'
else
  C_R=""; C_G=""; C_Y=""; C_B=""; C_0=""
fi
say()  { printf '%s\n' "$*"; }
info() { printf '%s%s%s\n' "$C_B" "$*" "$C_0"; }
ok()   { printf '%s✔ %s%s\n' "$C_G" "$*" "$C_0"; }
warn() { printf '%s⚠ %s%s\n' "$C_Y" "$*" "$C_0" >&2; }
err()  { printf '%s✘ %s%s\n' "$C_R" "$*" "$C_0" >&2; }
die()  { err "$*"; exit 1; }
step() { printf '\n%s== %s ==%s\n' "$C_B" "$*" "$C_0"; }

# Read answers from the terminal even when the script itself comes from a pipe.
TTY_IN=/dev/stdin
if [[ ! -t 0 ]] && [[ -r /dev/tty ]] && (: </dev/tty) 2>/dev/null; then
  TTY_IN=/dev/tty
fi

latin_digits() {
  sed -e 's/۰/0/g;s/۱/1/g;s/۲/2/g;s/۳/3/g;s/۴/4/g;s/۵/5/g;s/۶/6/g;s/۷/7/g;s/۸/8/g;s/۹/9/g' \
      -e 's/٠/0/g;s/١/1/g;s/٢/2/g;s/٣/3/g;s/٤/4/g;s/٥/5/g;s/٦/6/g;s/٧/7/g;s/٨/8/g;s/٩/9/g'
}

# ask "prompt" [default]  -> ANS
ask() {
  local prompt="$1" def="${2:-}"
  if (( YES )); then ANS="$def"; return 0; fi
  if [[ -n "$def" ]]; then printf '%s [%s]: ' "$prompt" "$def" >&2; else printf '%s: ' "$prompt" >&2; fi
  IFS= read -r ANS <"$TTY_IN" || ANS=""
  ANS="$(printf '%s' "$ANS" | latin_digits)"
  [[ -z "$ANS" ]] && ANS="$def"
  return 0
}

# ask_secret "prompt" -> ANS (no echo)
ask_secret() {
  printf '%s: ' "$1" >&2
  IFS= read -r -s ANS <"$TTY_IN" || ANS=""
  printf '\n' >&2
  return 0
}

# confirm "prompt" y|n   (default answer)
confirm() {
  local prompt="$1" def="${2:-n}" hint="[y/N]"
  [[ "$def" == y ]] && hint="[Y/n]"
  if (( YES )); then return 0; fi
  printf '%s %s: ' "$prompt" "$hint" >&2
  IFS= read -r ANS <"$TTY_IN" || ANS=""
  ANS="${ANS,,}"
  [[ -z "$ANS" ]] && ANS="$def"
  [[ "$ANS" == y || "$ANS" == yes || "$ANS" == بله ]]
}

pause() {
  (( YES )) && return 0
  printf '\nبرای ادامه Enter بزنید… ' >&2
  IFS= read -r _ <"$TTY_IN" || true
}

# --------------------------------------------------------------- helpers ----
need_root() { [[ $EUID -eq 0 ]] || die "این اسکریپت باید با کاربر root اجرا شود (sudo -i)."; }

mem_total_mb()  { awk '/MemTotal:/ {printf "%d", $2/1024}' /proc/meminfo; }
swap_total_mb() { awk '/SwapTotal:/ {printf "%d", $2/1024}' /proc/meminfo; }
disk_free_mb()  { df -Pm "${1:-/}" 2>/dev/null | awk 'NR==2 {print $4}'; }

is_installed() { [[ -d "$APP_DIR/app" && -f "$UNIT" ]]; }

svc_active() { systemctl is-active --quiet "$SERVICE"; }

get_env() {
  [[ -f "$ENV_FILE" ]] || return 0
  grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2-
}

set_env() {
  local k="$1" v="$2"
  if grep -qE "^${k}=" "$ENV_FILE" 2>/dev/null; then
    sed -i "s|^${k}=.*|${k}=${v}|" "$ENV_FILE"
  else
    printf '%s=%s\n' "$k" "$v" >>"$ENV_FILE"
  fi
}

cur_port() { local p; p="$(get_env PANEL_PORT)"; printf '%s' "${p:-$DEFAULT_PORT}"; }
cur_host() { local h; h="$(get_env PANEL_HOST)"; printf '%s' "${h:-0.0.0.0}"; }

valid_port() { [[ "$1" =~ ^[0-9]+$ ]] && (( $1 >= 1024 && $1 <= 65535 )); }

port_in_use() {
  # true if something is listening on TCP port $1
  ss -ltnH "sport = :$1" 2>/dev/null | grep -q .
}

safe_dir() {
  # refuse to rm -rf anything that is not a deep, absolute path
  local d="$1"
  [[ "$d" == /* ]] || return 1
  local depth
  depth="$(awk -F/ '{n=0; for(i=1;i<=NF;i++) if($i!="") n++; print n}' <<<"$d")"
  (( depth >= 2 )) || return 1
  case "$d" in /|/etc|/usr|/var|/opt|/root|/home|/bin|/boot|/lib|/sbin) return 1 ;; esac
  return 0
}

public_ip() {
  local ip="" u
  for u in https://api.ipify.org https://ifconfig.me/ip https://ipv4.icanhazip.com; do
    ip="$(curl -4fsS --max-time 4 "$u" 2>/dev/null | tr -d '[:space:]')" || ip=""
    [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] && { printf '%s' "$ip"; return 0; }
  done
  ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  printf '%s' "${ip:-IP_سرور}"
}

panel_url() {
  local host ip
  host="$(cur_host)"
  if [[ "$host" == "127.0.0.1" ]]; then
    printf 'http://127.0.0.1:%s/  (فقط با تونل SSH)' "$(cur_port)"
  else
    ip="$(public_ip)"
    printf 'http://%s:%s/' "$ip" "$(cur_port)"
  fi
}

healthz_raw() { curl -fsS --max-time 4 "http://127.0.0.1:$(cur_port)/healthz" 2>/dev/null; }

state_label() {
  case "$1" in
    connected) printf 'متصل' ;;
    qr) printf 'منتظر اسکن QR' ;;
    starting) printf 'در حال بالا آمدن' ;;
    disconnected) printf 'قطع' ;;
    stopped) printf 'خاموش' ;;
    needs_login) printf 'نیاز به ورود' ;;
    unconfigured) printf 'api_id/api_hash هنوز ثبت نشده' ;;
    code_required) printf 'منتظر کد ورود' ;;
    password_required) printf 'منتظر رمز دومرحله‌ای' ;;
    error) printf 'خطا' ;;
    *) printf '%s' "$1" ;;
  esac
}

print_health() {
  local raw tg wa
  raw="$(healthz_raw)" || { warn "پنل پاسخ نمی‌دهد (healthz)."; return 1; }
  tg="$(sed -n 's/.*"telegram":"\([^"]*\)".*/\1/p' <<<"$raw")"
  wa="$(sed -n 's/.*"whatsapp":"\([^"]*\)".*/\1/p' <<<"$raw")"
  say "تلگرام: $(state_label "${tg:-?}")   |   واتساپ: $(state_label "${wa:-?}")"
  return 0
}

wait_healthy() {
  local secs="${1:-90}" i
  for ((i = 0; i < secs; i += 2)); do
    if healthz_raw >/dev/null; then return 0; fi
    sleep 2
  done
  return 1
}

as_user() {
  # run a command as the service user inside the app directory
  ( cd "$APP_DIR" && runuser -u "$RUN_USER" -- env HOME="$DATA_DIR" COPIER_ENV="$ENV_FILE" "$@" )
}

gen_password() {
  python3 -c 'import secrets,string;a=string.ascii_letters+string.digits;print("".join(secrets.choice(a) for _ in range(16)))'
}

# ----------------------------------------------------------- requirements ----
check_requirements() {
  local bad=0 id="" like="" ver="" ram disk arch
  step "بررسی پیش‌نیازها"
  if [[ $EUID -ne 0 ]]; then err "باید با کاربر root اجرا کنید (sudo -i)."; bad=1; else ok "دسترسی root"; fi

  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    id="$(. /etc/os-release; printf '%s' "${ID:-}")"
    like="$(. /etc/os-release; printf '%s' "${ID_LIKE:-}")"
    ver="$(. /etc/os-release; printf '%s' "${PRETTY_NAME:-$id}")"
  fi
  if [[ "$id" == ubuntu || "$id" == debian || " $like " == *" debian "* ]]; then
    ok "سیستم‌عامل: $ver"
    if [[ "$id" == ubuntu ]] && ! [[ "$ver" == *"22.04"* || "$ver" == *"24.04"* ]]; then
      warn "فقط اوبونتو ۲۲.۰۴ و ۲۴.۰۴ (و دبیان ۱۲) بررسی شده‌اند؛ ادامه می‌دهم ولی ممکن است مشکل پیش بیاید."
    fi
  else
    err "فقط اوبونتو/دبیان پشتیبانی می‌شود (سیستم شما: ${ver:-نامشخص})."; bad=1
  fi
  command -v apt-get >/dev/null 2>&1 || { err "apt-get پیدا نشد."; bad=1; }
  if [[ -d /run/systemd/system ]]; then ok "systemd فعال است"; else err "systemd لازم است (داخل کانتینر ساده کار نمی‌کند)."; bad=1; fi

  arch="$(uname -m)"
  case "$arch" in
    x86_64|aarch64) ok "معماری: $arch" ;;
    *) err "معماری $arch پشتیبانی نمی‌شود (x86_64 یا aarch64)."; bad=1 ;;
  esac

  ram="$(mem_total_mb)"
  if (( ram < MIN_RAM_MB )); then
    if (( FORCE )); then warn "رم ${ram}MB کمتر از حداقل ${MIN_RAM_MB}MB است (--force)."; else err "رم ${ram}MB کافی نیست (حداقل ${MIN_RAM_MB}MB؛ پیشنهادی ۲ گیگ). برای نادیده گرفتن: --force"; bad=1; fi
  elif (( ram < WARN_RAM_MB )); then
    warn "رم ${ram}MB کمتر از ۲ گیگ است؛ فایل سواپ ساخته می‌شود ولی ممکن است سرویس گاهی ری‌استارت شود."
  else
    ok "رم: ${ram}MB"
  fi

  disk="$(disk_free_mb /)"
  disk="${disk:-0}"
  if (( disk < MIN_DISK_MB )); then
    if (( FORCE )); then warn "فضای آزاد ${disk}MB است (--force)."; else err "فضای آزاد دیسک ${disk}MB کافی نیست (حداقل ${MIN_DISK_MB}MB)."; bad=1; fi
  else
    ok "فضای آزاد دیسک: ${disk}MB"
  fi

  if [[ "$REPO_URL" == http* ]]; then
    if curl -fsS --max-time 10 -o /dev/null https://github.com 2>/dev/null; then ok "دسترسی به GitHub"; else err "به github.com دسترسی نیست."; bad=1; fi
  fi
  if curl -fsS --max-time 10 -o /dev/null https://pypi.org/simple/ 2>/dev/null; then ok "دسترسی به PyPI"; else err "به pypi.org دسترسی نیست."; bad=1; fi

  (( bad == 0 )) || return 1
  return 0
}

install_packages() {
  step "نصب بسته‌های سیستمی"
  export DEBIAN_FRONTEND=noninteractive
  local log; log="$(mktemp)"
  if ! apt-get update -qq >"$log" 2>&1; then tail -n 15 "$log" >&2; rm -f "$log"; die "apt-get update شکست خورد."; fi
  if ! apt-get install -y -qq python3 python3-venv python3-pip ca-certificates curl git rsync sqlite3 unzip \
      iproute2 util-linux libatomic1 >"$log" 2>&1; then
    tail -n 25 "$log" >&2; rm -f "$log"; die "نصب بسته‌های سیستمی شکست خورد."
  fi
  rm -f "$log"
  python3 - <<'PY' || die "پایتون ۳.۱۰ یا بالاتر لازم است."
import sys
sys.exit(0 if sys.version_info >= (3, 10) else 1)
PY
  ok "بسته‌ها آماده است ($(python3 --version 2>&1))"
}

ensure_swap() {
  local ram cur free
  (( NO_SWAP )) && return 0
  ram="$(mem_total_mb)"; cur="$(swap_total_mb)"
  if (( cur >= 1024 || ram >= 3500 )); then
    ok "سواپ: ${cur}MB (کافی)"
    return 0
  fi
  free="$(disk_free_mb /)"
  if (( ${free:-0} < 6000 )); then
    warn "فضای دیسک برای فایل سواپ ۲ گیگ کافی نیست؛ بدون سواپ ادامه می‌دهم."
    return 0
  fi
  step "ساخت فایل سواپ ۲ گیگابایتی"
  if [[ ! -f /swapfile ]]; then
    fallocate -l 2048M /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
  fi
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null 2>&1
  swapon /swapfile 2>/dev/null || warn "swapon شکست خورد."
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
  printf 'vm.swappiness=15\n' >/etc/sysctl.d/99-channel-copier.conf
  sysctl -q -p /etc/sysctl.d/99-channel-copier.conf >/dev/null 2>&1 || true
  ok "سواپ فعال شد: $(swap_total_mb)MB"
}

# ------------------------------------------------------------ source/code ----
fetch_source() {
  # Clone or fast-forward the public repository into $SRC_DIR.
  step "دریافت کد از گیت‌هاب"
  mkdir -p "$(dirname "$SRC_DIR")"
  local done=0
  if [[ -d "$SRC_DIR/.git" ]]; then
    git -C "$SRC_DIR" remote set-url origin "$REPO_URL" 2>/dev/null || true
    if git -C "$SRC_DIR" fetch -q --depth 1 origin "$BRANCH" && git -C "$SRC_DIR" reset -q --hard FETCH_HEAD; then
      done=1
    else
      warn "git fetch شکست خورد؛ دانلود دوباره را امتحان می‌کنم."
    fi
  fi
  if (( ! done )); then
    safe_dir "$SRC_DIR" || die "مسیر SRC_DIR نامعتبر است: $SRC_DIR"
    rm -rf "$SRC_DIR"
    if git clone -q --depth 1 --branch "$BRANCH" "$REPO_URL" "$SRC_DIR"; then
      done=1
    elif [[ "$REPO_URL" =~ ^https://github\.com/([^/]+)/([^/.]+)(\.git)?$ ]]; then
      warn "git clone شکست خورد؛ دانلود مستقیم آرشیو شاخه از GitHub."
      mkdir -p "$SRC_DIR"
      if curl -fsSL --retry 3 "https://codeload.github.com/${BASH_REMATCH[1]}/${BASH_REMATCH[2]}/tar.gz/refs/heads/${BRANCH}" \
          | tar -xz --strip-components=1 -C "$SRC_DIR"; then
        done=1
      fi
    fi
  fi
  (( done )) || die "دریافت کد از $REPO_URL ممکن نشد."
  [[ -f "$SRC_DIR/requirements.txt" && -d "$SRC_DIR/app" ]] || die "ساختار مخزن نادرست است."
  REV="$(git -C "$SRC_DIR" rev-parse --short HEAD 2>/dev/null || echo archive)"
  ok "کد دریافت شد (نسخه $REV)"
}

installed_rev() { cat "$APP_DIR/.revision" 2>/dev/null || echo "-"; }

ensure_user_and_dirs() {
  id -u "$RUN_USER" >/dev/null 2>&1 || useradd --system --create-home --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$RUN_USER" \
    || die "ساخت کاربر سرویس شکست خورد."
  install -d -o "$RUN_USER" -g "$RUN_USER" -m 700 "$DATA_DIR"
  install -d -o "$RUN_USER" -g "$RUN_USER" "$APP_DIR"
}

deploy_app() {
  step "کپی برنامه به $APP_DIR"
  ensure_user_and_dirs
  rsync -a --delete \
    --exclude .venv --exclude ms-playwright --exclude .git --exclude __pycache__ \
    --exclude '*.pyc' --exclude .env --exclude data --exclude .pytest_cache --exclude .revision \
    "$SRC_DIR/" "$APP_DIR/" || die "rsync شکست خورد."
  printf '%s\n' "$REV" >"$APP_DIR/.revision"
  chmod +x "$APP_DIR/install.sh"
  chown -R "$RUN_USER:$RUN_USER" "$APP_DIR"
  ok "برنامه کپی شد"
}

setup_python() {
  step "ساخت venv و نصب وابستگی‌های پایتون"
  if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
    as_user python3 -m venv "$APP_DIR/.venv" || die "ساخت venv شکست خورد."
  fi
  as_user "$APP_DIR/.venv/bin/pip" install -q -U pip || die "به‌روزرسانی pip شکست خورد."
  as_user "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" || die "نصب requirements شکست خورد."
  ok "وابستگی‌های پایتون نصب شد"

  step "نصب Chromium برای واتساپ وب (چند دقیقه طول می‌کشد)"
  local pw="$APP_DIR/ms-playwright"
  as_user env PLAYWRIGHT_BROWSERS_PATH="$pw" "$APP_DIR/.venv/bin/playwright" install chromium \
    || die "دانلود Chromium شکست خورد (اینترنت سرور را بررسی کنید و دوباره تلاش کنید)."
  info "نصب کتابخانه‌های سیستمی Chromium…"
  local deps_log
  deps_log="$(mktemp)"
  if ! PLAYWRIGHT_BROWSERS_PATH="$pw" DEBIAN_FRONTEND=noninteractive "$APP_DIR/.venv/bin/playwright" install-deps chromium >"$deps_log" 2>&1; then
    tail -n 15 "$deps_log" >&2
    warn "نصب کتابخانه‌های سیستمی Chromium کامل نشد؛ اگر واتساپ بالا نیامد: $APP_DIR/.venv/bin/playwright install-deps chromium"
  fi
  rm -f "$deps_log"
  ok "Chromium آماده است"
}

write_env() {
  # write_env HOST PORT   (creates the env file; never stores the panel password)
  local host="$1" port="$2"
  (
    umask 077
    cat >"$ENV_FILE.tmp" <<EOF
DATA_DIR=$DATA_DIR
PANEL_HOST=$host
PANEL_PORT=$port
LOG_LEVEL=INFO
PANEL_SECURE_COOKIE=0
WA_HEADLESS=1
WA_NO_SANDBOX=0
PLAYWRIGHT_BROWSERS_PATH=$APP_DIR/ms-playwright
EOF
  ) || die "نوشتن $ENV_FILE ممکن نشد."
  chgrp "$RUN_USER" "$ENV_FILE.tmp"
  chmod 640 "$ENV_FILE.tmp"
  mv -f "$ENV_FILE.tmp" "$ENV_FILE"
}

render_unit() {
  local ram high max swap tmpl
  ram="$(mem_total_mb)"
  if (( ram >= WARN_RAM_MB )); then
    high=1280M; max=1536M; swap=1536M
  else
    high="$((ram * 55 / 100))M"; max="$((ram * 70 / 100))M"; swap=1024M
  fi
  tmpl="$SRC_DIR/systemd/channel-copier.service.in"
  [[ -f "$tmpl" ]] || tmpl="$APP_DIR/systemd/channel-copier.service.in"
  [[ -f "$tmpl" ]] || die "قالب systemd پیدا نشد."
  sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@DATA_DIR@|$DATA_DIR|g" -e "s|@ENV_FILE@|$ENV_FILE|g" \
      -e "s|@RUN_USER@|$RUN_USER|g" -e "s|@MEM_HIGH@|$high|g" -e "s|@MEM_MAX@|$max|g" \
      -e "s|@SWAP_MAX@|$swap|g" "$tmpl" >"$UNIT.tmp" || die "ساخت unit شکست خورد."
  mv -f "$UNIT.tmp" "$UNIT"
  chmod 644 "$UNIT"
  systemctl daemon-reload
}

install_command() {
  # /usr/local/bin/copier -> opens this menu (keeps non-default locations)
  mkdir -p "$(dirname "$BIN")"
  cat >"$BIN.tmp" <<EOF
#!/usr/bin/env bash
# Generated by the channel-copier installer. Opens the management menu.
export COPIER_APP_DIR='$APP_DIR' COPIER_SRC_DIR='$SRC_DIR' COPIER_DATA_DIR='$DATA_DIR'
export COPIER_ENV_FILE='$ENV_FILE' COPIER_SERVICE='$SERVICE' COPIER_USER='$RUN_USER'
export COPIER_BIN='$BIN' COPIER_BACKUP_DIR='$BACKUP_DIR' COPIER_REPO='$REPO_URL' COPIER_BRANCH='$BRANCH'
exec bash '$APP_DIR/install.sh' "\$@"
EOF
  chmod 755 "$BIN.tmp"
  mv -f "$BIN.tmp" "$BIN"
}

open_firewall() {
  local port="$1"
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
    ufw allow "${port}/tcp" >/dev/null 2>&1 && ok "پورت ${port}/tcp در ufw باز شد"
  fi
}

set_panel_password() {
  # set_panel_password PASSWORD
  local pw="$1"
  [[ ${#pw} -ge 10 ]] || { err "رمز باید حداقل ۱۰ نویسه باشد."; return 1; }
  ( cd "$APP_DIR" && COPIER_ENV="$ENV_FILE" PANEL_PASSWORD="$pw" \
      runuser -u "$RUN_USER" -- "$APP_DIR/.venv/bin/python" -m app.set_password ) >/dev/null || { err "ذخیرهٔ رمز شکست خورد."; return 1; }
  # sign out every panel session that used the old password
  sqlite3 "$DATA_DIR/copier.db" 'DELETE FROM sessions;' 2>/dev/null || true
  return 0
}

set_telegram_api() {
  # set_telegram_api ID HASH
  ( cd "$APP_DIR" && COPIER_ENV="$ENV_FILE" TELEGRAM_API_ID="$1" TELEGRAM_API_HASH="$2" \
      runuser -u "$RUN_USER" -- "$APP_DIR/.venv/bin/python" -m app.set_telegram_api ) >/dev/null
}

# ---------------------------------------------------------------- inputs ----
PORT_ARG="${PANEL_PORT:-}"
HOST_ARG="${PANEL_HOST:-}"
FULL=0
POS1=""

prompt_port() {
  # sets CHOSEN_PORT
  local def="${1:-$DEFAULT_PORT}" tries=0
  if [[ -n "$PORT_ARG" ]]; then
    valid_port "$PORT_ARG" || die "پورت نامعتبر است: $PORT_ARG (بین ۱۰۲۴ و ۶۵۵۳۵)"
    CHOSEN_PORT="$PORT_ARG"; return 0
  fi
  while (( tries < 5 )); do
    ask "پورت پنل (۱۰۲۴ تا ۶۵۵۳۵)" "$def"
    if valid_port "$ANS"; then
      if port_in_use "$ANS" && ! { svc_active && [[ "$ANS" == "$(cur_port)" ]]; }; then
        warn "پورت $ANS اشغال است؛ پورت دیگری بدهید."
      else
        CHOSEN_PORT="$ANS"; return 0
      fi
    else
      warn "پورت نامعتبر است."
    fi
    (( YES )) && break
    tries=$((tries + 1))
  done
  die "پورت معتبری انتخاب نشد."
}

prompt_host() {
  # sets CHOSEN_HOST
  local def="${1:-0.0.0.0}"
  if [[ -n "$HOST_ARG" ]]; then CHOSEN_HOST="$HOST_ARG"; return 0; fi
  if (( YES )); then CHOSEN_HOST="$def"; return 0; fi
  say "پنل روی کدام آدرس گوش بدهد؟"
  say "  1) 0.0.0.0  — از اینترنت با آی‌پی سرور قابل دسترس است (ساده‌تر)"
  say "  2) 127.0.0.1 — فقط با تونل SSH (امن‌تر)"
  local d=1; [[ "$def" == 127.0.0.1 ]] && d=2
  ask "انتخاب" "$d"
  if [[ "$ANS" == 2 ]]; then CHOSEN_HOST="127.0.0.1"; else CHOSEN_HOST="0.0.0.0"; fi
}

prompt_password() {
  # sets CHOSEN_PW and GENERATED_PW (1 if random)
  local p1 p2 tries=0
  CHOSEN_PW=""; GENERATED_PW=0
  if [[ -n "${PANEL_PASSWORD:-}" ]]; then
    [[ ${#PANEL_PASSWORD} -ge 10 ]] || die "PANEL_PASSWORD باید حداقل ۱۰ نویسه باشد."
    CHOSEN_PW="$PANEL_PASSWORD"; return 0
  fi
  if (( YES )); then CHOSEN_PW="$(gen_password)"; GENERATED_PW=1; return 0; fi
  while (( tries < 5 )); do
    ask_secret "رمز پنل (حداقل ۱۰ نویسه — خالی بگذارید تا رمز تصادفی ساخته شود)"
    p1="$ANS"
    if [[ -z "$p1" ]]; then CHOSEN_PW="$(gen_password)"; GENERATED_PW=1; return 0; fi
    if [[ ${#p1} -lt 10 ]]; then warn "رمز کوتاه است (حداقل ۱۰ نویسه)."; tries=$((tries + 1)); continue; fi
    if [[ "$p1" =~ ^[[:space:]] || "$p1" =~ [[:space:]]$ ]]; then
      warn "رمز نباید در ابتدا یا انتها فاصله داشته باشد."; tries=$((tries + 1)); continue
    fi
    ask_secret "تکرار رمز"
    p2="$ANS"
    if [[ "$p1" == "$p2" ]]; then CHOSEN_PW="$p1"; return 0; fi
    warn "دو رمز یکسان نیست."
    tries=$((tries + 1))
  done
  return 1
}

prompt_telegram_api() {
  # sets API_ID / API_HASH (empty = skip)
  API_ID="${TELEGRAM_API_ID:-}"; API_HASH="${TELEGRAM_API_HASH:-}"
  if [[ -n "$API_ID" && -n "$API_HASH" ]]; then return 0; fi
  API_ID=""; API_HASH=""
  (( YES )) && return 0
  say "api_id و api_hash را از https://my.telegram.org (API development tools) می‌گیرید."
  confirm "الان وارد می‌کنید؟ (می‌توانید بعداً از پنل یا گزینهٔ ۹ هم وارد کنید)" n || return 0
  local id hash
  ask "api_id (فقط عدد)" ""; id="$ANS"
  ask_secret "api_hash (۳۲ نویسهٔ هگزادسیمال؛ هنگام تایپ نمایش داده نمی‌شود)"; hash="$ANS"
  if [[ "$id" =~ ^[0-9]{3,12}$ && "$hash" =~ ^[0-9a-fA-F]{32}$ ]]; then
    API_ID="$id"; API_HASH="$hash"
  else
    warn "api_id یا api_hash معتبر نیست؛ رد شد. بعداً از پنل وارد کنید."
  fi
}

# -------------------------------------------------------------- install ----
do_install() {
  local reinstall=0 newpw=1 host port
  need_root
  check_requirements || return 1

  if is_installed; then
    warn "این برنامه قبلاً نصب شده است."
    confirm "نصب مجدد/تعمیر انجام شود؟ (دیتابیس، نشست تلگرام و پروفایل واتساپ دست نمی‌خورد)" n || return 0
    reinstall=1
  fi

  step "تنظیمات نصب"
  prompt_port "$(cur_port)"; port="$CHOSEN_PORT"
  prompt_host "$(cur_host)"; host="$CHOSEN_HOST"
  if (( reinstall )) && [[ -f "$DATA_DIR/copier.db" ]] && [[ -z "${PANEL_PASSWORD:-}" ]]; then
    confirm "رمز پنل دوباره تعیین شود؟" n || newpw=0
  fi
  if (( newpw )); then
    prompt_password || die "رمز معتبر دریافت نشد."
  fi
  prompt_telegram_api

  install_packages
  ensure_swap
  fetch_source
  deploy_app
  setup_python
  write_env "$host" "$port"
  render_unit

  if (( newpw )); then
    set_panel_password "$CHOSEN_PW" || die "تنظیم رمز پنل شکست خورد."
  fi
  if [[ -n "$API_ID" && -n "$API_HASH" ]]; then
    if set_telegram_api "$API_ID" "$API_HASH"; then ok "api_id و api_hash ذخیره شد"; else warn "ذخیرهٔ api_id/api_hash شکست خورد؛ از پنل وارد کنید."; fi
  fi
  API_HASH=""

  step "راه‌اندازی سرویس"
  systemctl enable "$SERVICE" >/dev/null 2>&1
  systemctl restart "$SERVICE" || die "راه‌اندازی سرویس شکست خورد (journalctl -u $SERVICE)."
  install_command
  open_firewall "$port"
  if wait_healthy 120; then ok "پنل بالا آمد"; else warn "پنل هنوز پاسخ نمی‌دهد؛ لاگ: journalctl -u $SERVICE -n 50"; fi

  say ""
  info "================ نصب کامل شد ================"
  say "آدرس پنل : $(panel_url)"
  if (( newpw )); then
    if (( GENERATED_PW )); then
      say "رمز پنل  : $CHOSEN_PW"
      warn "این رمز فقط همین یک بار نمایش داده می‌شود؛ همین حالا یادداشتش کنید (بعداً: copier → گزینهٔ ۵)."
    else
      say "رمز پنل  : همان که وارد کردید"
    fi
  else
    say "رمز پنل  : بدون تغییر ماند"
  fi
  say ""
  say "مراحل بعدی:"
  say "  ۱) پنل را در مرورگر باز کنید و با رمز وارد شوید."
  say "  ۲) «تنظیمات و اتصال» ← api_id و api_hash تلگرام (اگر هنوز نداده‌اید) ← ورود به تلگرام."
  say "  ۳) همان‌جا «شروع واتساپ» را بزنید و QR را با گوشی اسکن کنید."
  say "  ۴) «کانال‌ها» و «مسیرها» را بسازید."
  say "منوی مدیریت از این به بعد:  copier"
  CHOSEN_PW=""
}

# --------------------------------------------------------------- update ----
do_update() {
  need_root
  is_installed || { err "برنامه نصب نیست؛ اول گزینهٔ نصب."; return 1; }
  local old new
  old="$(installed_rev)"
  if ! command -v git >/dev/null 2>&1 || ! command -v rsync >/dev/null 2>&1; then install_packages; fi
  fetch_source
  new="$REV"
  if [[ "$old" == "$new" ]]; then info "نسخهٔ نصب‌شده همین است ($new)؛ فایل‌ها دوباره همگام می‌شوند."; else info "نسخه: $old ← $new"; fi
  step "پشتیبان ایمنی قبل از آپدیت"
  do_backup quiet || warn "پشتیبان ساخته نشد؛ ادامه می‌دهم (داده‌ها دست نمی‌خورند)."
  deploy_app
  setup_python
  render_unit
  install_command
  step "ری‌استارت سرویس"
  systemctl restart "$SERVICE" || die "ری‌استارت شکست خورد (journalctl -u $SERVICE)."
  if wait_healthy 120; then ok "آپدیت انجام شد"; else warn "پنل هنوز پاسخ نمی‌دهد؛ لاگ را ببینید."; fi
  print_health || true
  say "داده‌ها (دیتابیس، نشست تلگرام، پروفایل واتساپ) در $DATA_DIR دست‌نخورده ماندند؛ نیازی به اسکن دوباره QR نیست."
}

# ------------------------------------------------------------ uninstall ----
do_uninstall() {
  need_root
  local mode="$PURGE"
  if ! is_installed && [[ ! -d "$DATA_DIR" ]]; then info "چیزی برای حذف نیست."; return 0; fi
  warn "این کار سرویس و برنامه را حذف می‌کند."
  if (( ! YES )); then
    ask "برای تأیید عبارت YES را تایپ کنید" ""
    [[ "$ANS" == "YES" ]] || { info "لغو شد."; return 0; }
  fi
  if [[ -z "$mode" ]]; then
    if (( YES )); then
      mode=keep
    else
      say "با داده‌ها (دیتابیس، نشست تلگرام، پروفایل واتساپ در $DATA_DIR) چه کنم؟"
      say "  1) نگه‌دار (پیش‌فرض؛ با نصب دوباره همه‌چیز برمی‌گردد)"
      say "  2) حذف کامل (غیرقابل بازگشت — باید دوباره وارد تلگرام و واتساپ شوید)"
      ask "انتخاب" "1"
      if [[ "$ANS" == 2 ]]; then mode=purge; else mode=keep; fi
    fi
  fi
  if [[ "$mode" == purge ]] && (( ! YES )); then
    warn "حذف کامل داده‌ها انتخاب شد."
    if confirm "قبل از حذف یک پشتیبان کامل بسازم؟" y; then FULL=1; do_backup || warn "پشتیبان ساخته نشد."; fi
    ask "برای تأیید نهایی عبارت DELETE را تایپ کنید" ""
    [[ "$ANS" == "DELETE" ]] || { info "لغو شد."; return 0; }
  fi

  step "حذف سرویس"
  systemctl disable --now "$SERVICE" >/dev/null 2>&1 || true
  rm -f "$UNIT"
  systemctl daemon-reload
  if safe_dir "$APP_DIR"; then rm -rf "$APP_DIR"; fi
  if safe_dir "$SRC_DIR"; then rm -rf "$SRC_DIR"; fi
  rm -f "$ENV_FILE" "$BIN"
  if [[ "$mode" == purge ]]; then
    if safe_dir "$DATA_DIR"; then rm -rf "$DATA_DIR"; fi
    id -u "$RUN_USER" >/dev/null 2>&1 && userdel "$RUN_USER" >/dev/null 2>&1
    ok "برنامه و همهٔ داده‌ها حذف شد"
  else
    ok "برنامه حذف شد؛ داده‌ها در $DATA_DIR نگه داشته شد"
  fi
  say "پشتیبان‌ها (اگر ساخته‌اید) در $BACKUP_DIR مانده‌اند. فایل سواپ و بسته‌های سیستمی دست نخورده‌اند."
}

# ----------------------------------------------------------- server info ----
do_info() {
  local os kernel cpu cores ram_t ram_u swap_t disk up svc mem
  os="$(. /etc/os-release 2>/dev/null; printf '%s' "${PRETTY_NAME:-?}")"
  kernel="$(uname -r)"
  cpu="$(lscpu 2>/dev/null | awk -F: '/Model name/ {sub(/^ +/,"",$2); print $2; exit}')"
  cores="$(nproc 2>/dev/null || echo ?)"
  ram_t="$(mem_total_mb)"
  ram_u="$(free -m | awk '/^Mem:/ {print $3}')"
  swap_t="$(swap_total_mb)"
  disk="$(df -Ph / | awk 'NR==2 {printf "%s استفاده‌شده از %s (آزاد: %s)", $3, $2, $4}')"
  up="$(uptime -p 2>/dev/null || true)"
  step "مشخصات سرور"
  say "سیستم‌عامل : $os"
  say "هسته      : $kernel ($(uname -m))"
  say "پردازنده  : ${cpu:-?} — ${cores} هسته"
  say "رم        : ${ram_u:-?}MB از ${ram_t}MB   |   سواپ: ${swap_t}MB"
  say "دیسک      : $disk"
  say "روشن‌بودن : ${up:-?}"
  say "آی‌پی عمومی: $(public_ip)"
  step "سرویس"
  if is_installed; then
    svc="$(systemctl is-active "$SERVICE" 2>/dev/null)"
    mem="$(systemctl show "$SERVICE" -p MemoryCurrent --value 2>/dev/null)"
    say "نصب شده  : بله (نسخهٔ کد: $(installed_rev))"
    say "وضعیت    : ${svc:-?}"
    if [[ "$mem" =~ ^[0-9]+$ ]]; then say "حافظهٔ سرویس: $((mem / 1024 / 1024))MB"; fi
    say "آدرس پنل : $(panel_url)"
    say "مسیر برنامه: $APP_DIR   |   داده: $DATA_DIR ($(du -sh "$DATA_DIR" 2>/dev/null | awk '{print $1}'))"
    say "رمز پنل  : ذخیره نمی‌شود (فقط هش)؛ برای تغییر: گزینهٔ ۵"
    print_health || true
  else
    say "نصب شده  : خیر"
  fi
}

# -------------------------------------------------------- password/port ----
do_password() {
  need_root
  is_installed || { err "برنامه نصب نیست."; return 1; }
  CHOSEN_PW=""; GENERATED_PW=0
  prompt_password || { err "رمز معتبر دریافت نشد."; return 1; }
  set_panel_password "$CHOSEN_PW" || return 1
  ok "رمز پنل تغییر کرد و همهٔ نشست‌های قبلی پنل بسته شد."
  if (( GENERATED_PW )); then
    say "رمز جدید: $CHOSEN_PW"
    warn "فقط همین یک بار نمایش داده می‌شود؛ یادداشتش کنید."
  fi
  CHOSEN_PW=""
}

do_port() {
  need_root
  is_installed || { err "برنامه نصب نیست."; return 1; }
  local old new host
  old="$(cur_port)"
  if [[ -n "$POS1" ]]; then PORT_ARG="$POS1"; fi
  say "پورت فعلی: $old   |   آدرس شنود: $(cur_host)"
  prompt_port "$old"; new="$CHOSEN_PORT"
  prompt_host "$(cur_host)"; host="$CHOSEN_HOST"
  set_env PANEL_PORT "$new"
  set_env PANEL_HOST "$host"
  open_firewall "$new"
  systemctl restart "$SERVICE" || { err "ری‌استارت شکست خورد."; return 1; }
  if wait_healthy 90; then ok "پنل روی پورت $new بالا آمد"; else warn "پنل جواب نمی‌دهد؛ لاگ را ببینید."; fi
  say "آدرس جدید: $(panel_url)"
  [[ "$old" != "$new" ]] && say "اگر فایروال جداگانه دارید، پورت $old را ببندید و $new را باز کنید."
}

do_api() {
  need_root
  is_installed || { err "برنامه نصب نیست."; return 1; }
  API_ID=""; API_HASH=""
  if [[ -z "${TELEGRAM_API_ID:-}" || -z "${TELEGRAM_API_HASH:-}" ]]; then
    local id hash
    say "api_id و api_hash را از https://my.telegram.org بگیرید."
    ask "api_id (فقط عدد)" ""; id="$ANS"
    ask_secret "api_hash (هنگام تایپ نمایش داده نمی‌شود)"; hash="$ANS"
    [[ "$id" =~ ^[0-9]{3,12}$ && "$hash" =~ ^[0-9a-fA-F]{32}$ ]] || { err "api_id یا api_hash معتبر نیست."; return 1; }
    API_ID="$id"; API_HASH="$hash"
  else
    API_ID="$TELEGRAM_API_ID"; API_HASH="$TELEGRAM_API_HASH"
  fi
  set_telegram_api "$API_ID" "$API_HASH" || { err "ذخیره شکست خورد."; API_HASH=""; return 1; }
  API_HASH=""
  systemctl restart "$SERVICE" && wait_healthy 90
  ok "api_id و api_hash ذخیره شد. حالا از «تنظیمات و اتصال» در پنل وارد تلگرام شوید."
}

# -------------------------------------------------------------- service ----
do_status() {
  is_installed || { err "برنامه نصب نیست."; return 1; }
  systemctl --no-pager --lines=0 status "$SERVICE" 2>/dev/null | sed -n '1,6p'
  print_health || true
  say "آدرس پنل: $(panel_url)"
}

do_restart() {
  need_root
  is_installed || { err "برنامه نصب نیست."; return 1; }
  systemctl restart "$SERVICE" || { err "ری‌استارت شکست خورد."; return 1; }
  if wait_healthy 90; then ok "سرویس ری‌استارت شد (نشست تلگرام و واتساپ حفظ می‌شود)"; else warn "پنل هنوز جواب نمی‌دهد."; fi
  sleep 8
  print_health || true
}

do_logs() {
  # do_logs [follow]
  if [[ "${1:-}" == follow ]]; then
    info "لاگ زنده — برای خروج Ctrl+C"
    journalctl -u "$SERVICE" -f -n 30 --no-pager || true
  else
    journalctl -u "$SERVICE" -n 100 --no-pager || true
  fi
}

service_menu() {
  while true; do
    say ""
    info "------ وضعیت، ری‌استارت و لاگ سرویس ------"
    say " 1) وضعیت"
    say " 2) ری‌استارت"
    say " 3) توقف"
    say " 4) شروع"
    say " 5) ۱۰۰ خط آخر لاگ"
    say " 6) لاگ زنده (خروج با Ctrl+C)"
    say " 0) بازگشت"
    ask "گزینه" ""
    case "$ANS" in
      1) do_status ;;
      2) do_restart ;;
      3) systemctl stop "$SERVICE" && ok "سرویس متوقف شد" ;;
      4) systemctl start "$SERVICE" && wait_healthy 90 && ok "سرویس شروع شد" ;;
      5) do_logs ;;
      6) do_logs follow ;;
      0|"") return 0 ;;
      *) warn "گزینهٔ نامعتبر" ;;
    esac
  done
}

# --------------------------------------------------------------- backup ----
do_backup() {
  # do_backup [quiet]   (FULL=1 also archives the WhatsApp profile; stops the service briefly)
  need_root
  is_installed || { err "برنامه نصب نیست."; return 1; }
  local stamp out tmp wa
  stamp="$(date +%Y%m%d-%H%M%S)"
  (umask 077; mkdir -p "$BACKUP_DIR") && chmod 700 "$BACKUP_DIR"
  out="$BACKUP_DIR/channel-copier-$stamp.zip"
  tmp="$DATA_DIR/backups/.tmp-$stamp.zip"
  as_user "$APP_DIR/.venv/bin/python" -m app.backup_cli "$tmp" >/dev/null || { err "ساخت پشتیبان شکست خورد."; return 1; }
  mv -f "$tmp" "$out" && chown root:root "$out" && chmod 600 "$out"
  [[ "${1:-}" == quiet ]] || ok "پشتیبان دیتابیس و نشست تلگرام: $out ($(du -h "$out" | awk '{print $1}'))"
  if (( FULL )) && [[ -d "$DATA_DIR/wa-profile" ]]; then
    wa="$BACKUP_DIR/wa-profile-$stamp.tar.gz"
    info "برای کپی سالم پروفایل واتساپ، سرویس چند ثانیه متوقف می‌شود…"
    systemctl stop "$SERVICE"
    (umask 077; tar -C "$DATA_DIR" -czf "$wa" wa-profile) || { err "آرشیو پروفایل واتساپ شکست خورد."; systemctl start "$SERVICE"; return 1; }
    systemctl start "$SERVICE"
    wait_healthy 90 || true
    ok "پشتیبان پروفایل واتساپ: $wa ($(du -h "$wa" | awk '{print $1}'))"
  fi
  if [[ "${1:-}" != quiet ]]; then
    warn "این فایل‌ها شامل نشست تلگرام شما هستند؛ جای امن نگه دارید و در گیت یا جای عمومی نگذارید."
  fi
  return 0
}

do_restore() {
  # do_restore [FILE]
  need_root
  is_installed || { err "برنامه نصب نیست."; return 1; }
  local file="${1:-$POS1}" i=0 pick tmp stamp
  local -a list=()
  if [[ -z "$file" ]]; then
    mapfile -t list < <(ls -1t "$BACKUP_DIR"/channel-copier-*.zip "$BACKUP_DIR"/wa-profile-*.tar.gz 2>/dev/null)
    if (( ${#list[@]} == 0 )); then err "پشتیبانی در $BACKUP_DIR پیدا نشد. مسیر فایل را بدهید: copier restore /path/file.zip"; return 1; fi
    say "پشتیبان‌های موجود:"
    for pick in "${list[@]}"; do i=$((i + 1)); say " $i) $(basename "$pick")  ($(du -h "$pick" | awk '{print $1}'))"; done
    ask "شمارهٔ پشتیبان یا مسیر کامل فایل" "1"
    if [[ "$ANS" =~ ^[0-9]+$ ]] && (( ANS >= 1 && ANS <= ${#list[@]} )); then file="${list[$((ANS - 1))]}"; else file="$ANS"; fi
  fi
  [[ -f "$file" ]] || { err "فایل پیدا نشد: $file"; return 1; }
  warn "اطلاعات فعلی با محتوای پشتیبان جایگزین می‌شود."
  confirm "ادامه می‌دهید؟" n || { info "لغو شد."; return 0; }
  stamp="$(date +%Y%m%d-%H%M%S)"
  info "پشتیبان ایمنی از وضعیت فعلی…"
  FULL=0 do_backup quiet || warn "پشتیبان ایمنی ساخته نشد."

  case "$file" in
    *.zip)
      tmp="$(mktemp -d)"
      ( cd "$APP_DIR" && "$APP_DIR/.venv/bin/python" - "$file" "$tmp" <<'PY'
import sys
from pathlib import Path
from app.backup import extract_backup, validate_database
written = extract_backup(Path(sys.argv[1]), Path(sys.argv[2]))
validate_database(written["copier.db"])
PY
      ) || { err "فایل پشتیبان معتبر نیست."; rm -rf "$tmp"; return 1; }
      systemctl stop "$SERVICE"
      rm -f "$DATA_DIR/copier.db-wal" "$DATA_DIR/copier.db-shm"
      install -o "$RUN_USER" -g "$RUN_USER" -m 600 "$tmp/copier.db" "$DATA_DIR/copier.db"
      [[ -f "$tmp/telegram.session" ]] && install -o "$RUN_USER" -g "$RUN_USER" -m 600 "$tmp/telegram.session" "$DATA_DIR/telegram.session"
      rm -rf "$tmp"
      ;;
    *wa-profile*.tar.gz)
      if tar -tzf "$file" | grep -qvE '^wa-profile(/|$)' || tar -tzf "$file" | grep -q '\.\./'; then
        err "آرشیو پروفایل واتساپ ساختار ناامن/نامعتبر دارد."; return 1
      fi
      systemctl stop "$SERVICE"
      [[ -d "$DATA_DIR/wa-profile" ]] && mv "$DATA_DIR/wa-profile" "$DATA_DIR/wa-profile.old-$stamp"
      tar -C "$DATA_DIR" -xzf "$file" || { err "بازگردانی پروفایل شکست خورد."; return 1; }
      chown -R "$RUN_USER:$RUN_USER" "$DATA_DIR/wa-profile"
      say "پروفایل قبلی در $DATA_DIR/wa-profile.old-$stamp مانده؛ بعد از اطمینان می‌توانید حذفش کنید."
      ;;
    *) err "نوع فایل پشتیبان ناشناخته است (zip یا wa-profile-*.tar.gz)."; return 1 ;;
  esac
  systemctl start "$SERVICE"
  if wait_healthy 120; then ok "بازگردانی انجام شد"; else warn "پنل هنوز جواب نمی‌دهد؛ لاگ را ببینید."; fi
  print_health || true
}

backup_menu() {
  say ""
  info "------ پشتیبان‌گیری ------"
  say " 1) سریع: دیتابیس + نشست تلگرام (بدون توقف سرویس)"
  say " 2) کامل: به‌علاوهٔ پروفایل واتساپ (سرویس چند ثانیه متوقف می‌شود)"
  say " 0) بازگشت"
  ask "گزینه" "1"
  case "$ANS" in
    1) FULL=0 do_backup ;;
    2) FULL=1 do_backup ;;
    *) return 0 ;;
  esac
}

# ----------------------------------------------------------------- menu ----
usage() {
  cat <<'EOF'
استفاده:
  bash install.sh                منوی فارسی
  copier                         همان منو (بعد از نصب)

دستورها (بدون منو):
  install        نصب          (--port N --host H --no-swap --force --yes)
  update         آپدیت (کد جدید از گیت‌هاب؛ داده‌ها دست نمی‌خورند)
  uninstall      لغو نصب      (--keep-data | --purge) (--yes)
  info           مشخصات سرور و سرویس
  passwd         تعیین/تغییر رمز پنل
  port [N]       تغییر پورت پنل
  status         وضعیت سرویس و اتصال‌ها
  restart        ری‌استارت سرویس
  logs [follow]  لاگ سرویس
  backup [--full]  پشتیبان‌گیری
  restore [FILE]   بازگردانی پشتیبان
  api            ثبت api_id و api_hash تلگرام

متغیرها (اختیاری): PANEL_PASSWORD, PANEL_PORT, PANEL_HOST, TELEGRAM_API_ID, TELEGRAM_API_HASH
EOF
}

show_menu() {
  local st="نصب نشده"
  if is_installed; then
    if svc_active; then st="در حال اجرا"; else st="متوقف"; fi
  fi
  say ""
  info "========== کپی تلگرام ← واتساپ  (نسخه $INSTALLER_VERSION) =========="
  say " وضعیت: $st"
  say ""
  say "  1) نصب"
  say "  2) آپدیت"
  say "  3) لغو نصب"
  say "  4) مشخصات سرور"
  say "  5) تعیین / تغییر رمز پنل"
  say "  6) تغییر پورت"
  say "  7) وضعیت، ری‌استارت و لاگ سرویس"
  say "  8) پشتیبان‌گیری"
  say "  9) ثبت api_id و api_hash تلگرام"
  say " 10) بازگردانی پشتیبان"
  say "  0) خروج"
  info "==========================================================="
}

main_menu() {
  trap 'printf "\n"; exit 0' INT
  while true; do
    show_menu
    ask "گزینه را وارد کنید" ""
    case "$ANS" in
      1) do_install ;;
      2) do_update ;;
      3) do_uninstall ;;
      4) do_info ;;
      5) do_password ;;
      6) do_port ;;
      7) service_menu ;;
      8) backup_menu ;;
      9) do_api ;;
      10) do_restore "" ;;
      0|q|Q|"") exit 0 ;;
      *) warn "گزینهٔ نامعتبر" ;;
    esac
    pause
  done
}

main() {
  local cmd="" arg
  while (($#)); do
    arg="$1"; shift
    case "$arg" in
      -y|--yes) YES=1 ;;
      --force) FORCE=1 ;;
      --no-swap) NO_SWAP=1 ;;
      --purge) PURGE=purge ;;
      --keep-data) PURGE=keep ;;
      --full) FULL=1 ;;
      --port) PORT_ARG="${1:-}"; shift || true ;;
      --host) HOST_ARG="${1:-}"; shift || true ;;
      -h|--help|help) usage; exit 0 ;;
      -*)
        if [[ -z "$cmd" ]]; then cmd="${arg#--}"; else die "گزینهٔ ناشناخته: $arg"; fi ;;
      *)
        if [[ -z "$cmd" ]]; then cmd="$arg"; else POS1="$arg"; fi ;;
    esac
  done
  need_root
  case "$cmd" in
    ""|menu) main_menu ;;
    install) do_install ;;
    update|upgrade) do_update ;;
    uninstall|remove) do_uninstall ;;
    info|server) do_info ;;
    passwd|password) do_password ;;
    port) do_port ;;
    status) do_status ;;
    restart) do_restart ;;
    logs) do_logs "$POS1" ;;
    backup) do_backup ;;
    restore) do_restore "$POS1" ;;
    api) do_api ;;
    *) err "دستور ناشناخته: $cmd"; usage; exit 2 ;;
  esac
}

main "$@"
exit $?
