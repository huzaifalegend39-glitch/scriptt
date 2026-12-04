#!/usr/bin/env bash
# make-installer.sh
# Packs bot.py into ONE self-extracting installer script (install.sh) with a menu:
#   1) LXC bot      2) Proxmox bot      3) Convoy bot
#
#   bash make-installer.sh [folder_with_bot.py] [output_file]
#   Result: ./install.sh   -> upload it anywhere that serves raw text, then on the target server:
#       bash <(curl -sSf https://YOUR-URL/install.sh)
set -euo pipefail

SRC=${1:-.}
OUT=${2:-./install.sh}

[ -f "$SRC/bot.py" ] || { echo "missing $SRC/bot.py"; exit 1; }
python3 -c 'import ast,sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$SRC/bot.py" \
  || { echo "bot.py has a syntax error, fix it first"; exit 1; }

TPL=$(mktemp); PAY=$(mktemp)
trap 'rm -f "$TPL" "$PAY"' EXIT

cat > "$TPL" <<'TPLEOF'
#!/usr/bin/env bash
# Gavio Cloud installer: Discord VPS bot with LXC, Proxmox or Convoy backends.
set -u
RED=$'\033[1;31m'; GRN=$'\033[1;32m'; CYN=$'\033[1;36m'; YEL=$'\033[1;33m'; RST=$'\033[0m'
say()  { printf '%s\n' "${CYN}▸${RST} $*"; }
ok()   { printf '%s\n' "${GRN}✔${RST} $*"; }
warn() { printf '%s\n' "${YEL}!${RST} $*"; }
die()  { printf '%s\n' "${RED}✖ $*${RST}" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "Run this as root."
APP_DIR=${APP_DIR:-/opt/gavio-cloud}

ask()        { local a; read -r -p "$1${2:+ [$2]}: " a </dev/tty; echo "${a:-$2}"; }
ask_secret() { local a; read -r -s -p "$1: " a </dev/tty; echo >&2; echo "$a"; }
latest()     { pveam available --section system 2>/dev/null | awk -v p="$1" '$2 ~ "^"p {print $2}' | sort -V | tail -n1; }

extract_payload() {
base64 -d <<'__GAVIO_PAYLOAD__' | tar xz -C "$1"
@@PAYLOAD@@
__GAVIO_PAYLOAD__
}

env_set() {   # env_set KEY VALUE  (keeps .env private, replaces an existing key)
  touch .env; chmod 600 .env
  { grep -v "^$1=" .env 2>/dev/null || true; } > .env.tmp
  printf '%s=%s\n' "$1" "$2" >> .env.tmp
  mv .env.tmp .env; chmod 600 .env
}

# ---------------------------------------------------------------- common
install_base() {
  say "Installing system packages"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y -qq python3 python3-venv python3-pip openssh-client curl ca-certificates >/dev/null \
    || die "apt failed"
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "Python 3.11+ is required (found $(python3 --version 2>&1)). Use Ubuntu 24.04 or Debian 12+."
  mkdir -p "$APP_DIR"
  [ -f "$APP_DIR/bot.py" ] && cp "$APP_DIR/bot.py" "$APP_DIR/bot.py.old"
  say "Unpacking the bot into $APP_DIR"
  extract_payload "$APP_DIR"
  cd "$APP_DIR" || die "cd failed"
  [ -d venv ] || python3 -m venv venv || die "venv failed"
  venv/bin/pip install -q -U pip
  venv/bin/pip install -q "discord.py>=2.6" aiosqlite python-dotenv || die "pip install failed"
  ok "Python packages installed"
}

common_env() {
  if grep -q '^DISCORD_TOKEN=' .env 2>/dev/null; then
    ok ".env already has Discord settings, keeping them"
  else
    local token admins guild logch statch
    token=$(ask_secret "Discord bot token (hidden)")
    [[ $token =~ ^[A-Za-z0-9._-]+$ ]] || die "That doesn't look like a bot token"
    admins=$(ask "Admin Discord user IDs (comma separated)" "")
    [[ $admins =~ ^[0-9]{15,20}(,[0-9]{15,20})*$ ]] || die "Use 15-20 digit IDs separated by commas"
    guild=$(ask "Your server (guild) ID for instant slash commands (blank = global)" "")
    [[ -z $guild || $guild =~ ^[0-9]{15,20}$ ]] || die "Guild ID must be 15-20 digits"
    logch=$(ask "Log channel ID (blank = none)" "")
    [[ -z $logch || $logch =~ ^[0-9]{15,20}$ ]] || die "Channel ID must be 15-20 digits"
    statch=$(ask "Status board channel ID (blank = none)" "")
    [[ -z $statch || $statch =~ ^[0-9]{15,20}$ ]] || die "Channel ID must be 15-20 digits"
    env_set DISCORD_TOKEN "$token"
    env_set ADMIN_IDS "$admins"
    env_set GUILD_ID "${guild:-0}"
    env_set LOG_CHANNEL_ID "${logch:-0}"
    env_set STATUS_CHANNEL_ID "${statch:-0}"
    ok ".env written (permissions 600)"
  fi
  GV_BRAND=$(ask "Brand name shown in the bot" "Gavio Cloud")
  [[ $GV_BRAND =~ ^[A-Za-z0-9\ ._-]+$ ]] || die "Brand: letters, digits, space . _ - only"
  export GV_BRAND
}

write_config() {   # write_config <lxc|proxmox|convoy>; reads exported GV_* variables
  [ -f config.json ] && cp config.json "config.json.bak.$(date +%s)"
  GV_BACKEND="$1" venv/bin/python - <<'PYEOF'
import json, os
e = os.environ
kind = e["GV_BACKEND"]
cfg = {"backend": kind, "brand": {"name": e.get("GV_BRAND") or "Gavio Cloud"}}
if kind == "lxc":
    cfg["lxc"] = {"storage_pool": e["GV_LXC_POOL"], "network": e["GV_LXC_NET"],
                  "enforce_disk_limit": e.get("GV_LXC_ENFORCE", "1") == "1"}
elif kind == "proxmox":
    oc = {}
    if e.get("GV_PVE_UBU"):
        oc["ubuntu24"] = {"label": "Ubuntu 24.04", "template": f"{e['GV_PVE_TSTORE']}:vztmpl/{e['GV_PVE_UBU']}", "family": "debian", "emoji": "🟠"}
    if e.get("GV_PVE_DEB"):
        oc["debian12"] = {"label": "Debian 12", "template": f"{e['GV_PVE_TSTORE']}:vztmpl/{e['GV_PVE_DEB']}", "family": "debian", "emoji": "🔴"}
    cfg["proxmox"] = {
        "host": "127.0.0.1", "port": 8006, "user": "discordbot@pve", "token_name": "discordbot", "verify_ssl": False,
        "node": e["GV_PVE_NODE"], "storage": e["GV_PVE_STORAGE"], "template_storage": e["GV_PVE_TSTORE"],
        "bridge": "vmbr1", "subnet": e["GV_PVE_SUBNET"], "gateway": e["GV_PVE_GW"],
        "pool_start": e["GV_PVE_START"], "pool_end": e["GV_PVE_END"], "dns": "1.1.1.1",
        "node_ssh": {"enabled": True, "host": "127.0.0.1", "user": "root", "port": 22, "key_file": e["GV_PVE_KEY"]},
        "os_choices": oc,
    }
elif kind == "convoy":
    oc = {}
    for i, line in enumerate(e.get("GV_CV_TEMPLATES", "").splitlines()):
        label, _, uuid = line.partition("=")
        if label and uuid:
            oc[f"os{i + 1}"] = {"label": label.strip(), "template_uuid": uuid.strip(), "family": "debian", "emoji": "💿"}
    cfg["convoy"] = {"url": e["GV_CV_URL"], "node_id": int(e["GV_CV_NODE"]), "user_id": int(e["GV_CV_USER"]), "os_choices": oc}
with open("config.json", "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
PYEOF
  chmod 600 config.json
  ok "config.json written"
}

install_service() {
  cat > /etc/systemd/system/gavio-bot.service <<EOF
[Unit]
Description=Gavio Cloud VPS Discord bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP_DIR
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable gavio-bot >/dev/null 2>&1
  systemctl restart gavio-bot
  sleep 6
  if systemctl is-active --quiet gavio-bot; then
    ok "Bot is running (logs: journalctl -u gavio-bot -f). In Discord run: .health"
  else
    die "Bot did not start. See: journalctl -u gavio-bot -n 30 --no-pager"
  fi
}

# ---------------------------------------------------------------- LXC
setup_lxc() {
  export PATH="$PATH:/snap/bin"
  if ! command -v lxc >/dev/null 2>&1; then
    say "Installing LXD (snap)"
    apt-get install -y -qq snapd >/dev/null || die "could not install snapd"
    snap install lxd >/dev/null 2>&1 || die "snap install lxd failed"
    export PATH="$PATH:/snap/bin"
  fi
  if [ -z "$(lxc storage list --format csv 2>/dev/null)" ]; then
    local be size
    be=$(ask "Storage backend (zfs / btrfs / dir). Use zfs or btrfs for real disk limits" "zfs")
    case "$be" in
      zfs)   apt-get install -y -qq zfsutils-linux >/dev/null || warn "zfsutils-linux install failed" ;;
      btrfs) apt-get install -y -qq btrfs-progs >/dev/null || warn "btrfs-progs install failed" ;;
      dir)   ;;
      *)     die "Choose zfs, btrfs or dir" ;;
    esac
    if [ "$be" = dir ]; then
      lxd init --auto --storage-backend dir || die "lxd init failed"
    else
      size=$(ask "Size of the loop-file storage pool in GB" "50")
      [[ $size =~ ^[0-9]{1,5}$ ]] || die "Invalid size"
      lxd init --auto --storage-backend "$be" --storage-create-loop "$size" --storage-pool default || die "lxd init failed"
    fi
    ok "LXD initialised"
  else
    ok "LXD already initialised, keeping it"
  fi
  export GV_LXC_POOL GV_LXC_NET GV_LXC_ENFORCE
  GV_LXC_POOL=$(lxc storage list --format csv | cut -d, -f1 | head -n1)
  GV_LXC_NET=$(lxc network list --format csv | awk -F, '$2=="bridge" && $3=="YES" {print $1; exit}')
  GV_LXC_NET=${GV_LXC_NET:-lxdbr0}
  GV_LXC_ENFORCE=1
  [ "$(lxc storage show "$GV_LXC_POOL" | awk '/^driver:/ {print $2}')" = dir ] \
    && { GV_LXC_ENFORCE=0; warn "Storage driver 'dir' cannot enforce disk limits; disk limits will be skipped."; }
  write_config lxc
}

# ---------------------------------------------------------------- Proxmox
setup_network() {
  command -v ifreload >/dev/null 2>&1 || die "This needs Proxmox VE (ifreload not found)."
  if grep -qE '^(auto|iface) vmbr1' /etc/network/interfaces; then
    ok "vmbr1 already exists, skipping"
    return
  fi
  local up net gw
  up=$(ip route show default | awk '{print $5; exit}')
  [ -n "$up" ] || die "No default route found."
  net=$(ask "Private subnet for containers" "10.20.0.0/24")
  [[ $net =~ ^([0-9]+\.[0-9]+\.[0-9]+)\.0/24$ ]] || die "Use the form 10.20.0.0/24"
  gw="${BASH_REMATCH[1]}.1"
  cp /etc/network/interfaces "/etc/network/interfaces.bak.$(date +%s)"
  cat >> /etc/network/interfaces <<EOF

auto vmbr1
iface vmbr1 inet static
    address $gw/24
    bridge-ports none
    bridge-stp off
    bridge-fd 0
    post-up   echo 1 > /proc/sys/net/ipv4/ip_forward
    post-up   iptables -t nat -A POSTROUTING -s $net -o $up -j MASQUERADE
    post-down iptables -t nat -D POSTROUTING -s $net -o $up -j MASQUERADE
EOF
  echo 'net.ipv4.ip_forward=1' > /etc/sysctl.d/99-gavio.conf
  ifreload -a || die "ifreload failed. Your old file is saved as /etc/network/interfaces.bak.*"
  ip -4 -br addr show vmbr1 | grep -q "$gw" || die "vmbr1 did not come up"
  ok "vmbr1 ready: $gw/24 (NAT out through $up)"
}

download_templates() {
  command -v pveam >/dev/null 2>&1 || return 0
  pveam update >/dev/null 2>&1
  GV_PVE_UBU=$(latest ubuntu-24.04-standard)
  GV_PVE_DEB=$(latest debian-12-standard)
  local f
  for f in "$GV_PVE_UBU" "$GV_PVE_DEB"; do
    [ -n "$f" ] || continue
    pveam list "$GV_PVE_TSTORE" 2>/dev/null | grep -q "$f" && continue
    say "Downloading $f"
    pveam download "$GV_PVE_TSTORE" "$f" >/dev/null 2>&1 || warn "could not download $f (check: pveam available --section system)"
  done
}

setup_proxmox() {
  command -v pveum >/dev/null 2>&1 || die "Proxmox VE not found here. Run this on the Proxmox node (for a remote node see the README)."
  local ans gw secret storage node
  ans=$(ask "Create the private NAT network vmbr1 for containers? (y/n)" "y")
  [ "$ans" = y ] && setup_network
  gw=$(ip -4 -o addr show vmbr1 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1)
  [ -n "$gw" ] || die "vmbr1 not found. Re-run and answer y, or configure bridge/subnet by hand in config.json."
  export GV_PVE_GW="$gw" GV_PVE_SUBNET="${gw%.*}.0/24" GV_PVE_START="${gw%.*}.10" GV_PVE_END="${gw%.*}.250"

  node=$(ask "Proxmox node name" "$(hostname -s)")
  [[ $node =~ ^[A-Za-z0-9_-]+$ ]] || die "Invalid node name"
  storage=$(pvesm status --content rootdir 2>/dev/null | awk 'NR>1 && $3=="active" {print $1; exit}')
  storage=$(ask "Container storage" "${storage:-local-lvm}")
  [[ $storage =~ ^[A-Za-z0-9_.-]+$ ]] || die "Invalid storage name"
  export GV_PVE_NODE="$node" GV_PVE_STORAGE="$storage" GV_PVE_TSTORE=local

  say "Creating the Proxmox API user and token"
  pveum user add discordbot@pve >/dev/null 2>&1
  pveum aclmod / -user discordbot@pve -role PVEAdmin
  pveum user token remove discordbot@pve discordbot >/dev/null 2>&1
  secret=$(pveum user token add discordbot@pve discordbot --privsep 0 --output-format json \
           | python3 -c 'import sys,json; print(json.load(sys.stdin)["value"])')
  [ -n "$secret" ] || die "Could not create the API token"
  env_set PROXMOX_TOKEN_SECRET "$secret"

  download_templates
  export GV_PVE_UBU GV_PVE_DEB GV_PVE_KEY="$APP_DIR/node_key"

  say "Creating the node SSH key (used for 'pct exec': tools, SSH button, password reset)"
  [ -f "$GV_PVE_KEY" ] || ssh-keygen -q -t ed25519 -N '' -f "$GV_PVE_KEY"
  mkdir -p /root/.ssh; chmod 700 /root/.ssh
  grep -qF "$(cut -d' ' -f2 "$GV_PVE_KEY.pub")" /root/.ssh/authorized_keys 2>/dev/null \
    || printf 'from="127.0.0.1,::1" %s\n' "$(cat "$GV_PVE_KEY.pub")" >> /root/.ssh/authorized_keys
  chmod 600 /root/.ssh/authorized_keys "$GV_PVE_KEY"
  ssh -i "$GV_PVE_KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=6 root@127.0.0.1 true 2>/dev/null \
    && ok "Node SSH works" \
    || warn "Node SSH test failed (is root SSH login allowed on this node?). Containers will deploy but without extra tools / SSH button."
  write_config proxmox
}

# ---------------------------------------------------------------- Convoy
setup_convoy() {
  local url tok node user line tpl="" code
  url=$(ask "Convoy panel URL (https://panel.example.com)" "")
  [[ $url =~ ^https?://[A-Za-z0-9.:-]+$ ]] || die "Use the form https://panel.example.com (no trailing path)"
  tok=$(ask_secret "Convoy Application API token (hidden)")
  [[ $tok =~ ^[A-Za-z0-9._|-]+$ ]] || die "That doesn't look like an API token"
  node=$(ask "Convoy node ID to deploy on" "1")
  [[ $node =~ ^[0-9]+$ ]] || die "Node ID must be a number"
  user=$(ask "Convoy user ID that will own the servers" "1")
  [[ $user =~ ^[0-9]+$ ]] || die "User ID must be a number"
  say "Add OS templates (Convoy panel → Nodes → your node → Templates). Format:  Ubuntu 24.04=<template-uuid>"
  while true; do
    line=$(ask "Template (blank to finish)" "")
    [ -z "$line" ] && break
    [[ $line =~ ^[A-Za-z0-9\ ._-]+=[0-9a-fA-F-]{36}$ ]] || { warn "Format: Label=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"; continue; }
    tpl+="$line"$'\n'
  done
  [ -n "$tpl" ] || die "At least one template is required."
  code=$(printf 'header = "Authorization: Bearer %s"\nheader = "Accept: application/json"\n' "$tok" \
         | curl -s -o /dev/null -w '%{http_code}' -m 10 -K - "$url/api/application/nodes" 2>/dev/null)
  [ "$code" = 200 ] && ok "Convoy API reachable, token accepted" \
    || warn "Convoy API answered HTTP ${code:-none}. Continuing; check the URL/token, then run .health in Discord."
  env_set CONVOY_API_TOKEN "$tok"
  export GV_CV_URL="$url" GV_CV_NODE="$node" GV_CV_USER="$user" GV_CV_TEMPLATES="$tpl"
  write_config convoy
}

# ---------------------------------------------------------------- menu
main() {
  printf '%s\n' "" "${CYN}  Gavio Cloud · VPS bot installer${RST}" "" \
    "  1) LXC bot      (LXD containers on this machine)" \
    "  2) Proxmox bot  (containers on this Proxmox node)" \
    "  3) Convoy bot   (KVM virtual machines through your Convoy panel)" \
    "  4) Update bot.py only (keeps your config)" \
    "  5) Quit" ""
  case "$(ask "Choose" "1")" in
    1) install_base; common_env; setup_lxc;     install_service ;;
    2) install_base; common_env; setup_proxmox; install_service ;;
    3) install_base; common_env; setup_convoy;  install_service ;;
    4) mkdir -p "$APP_DIR"; [ -f "$APP_DIR/bot.py" ] && cp "$APP_DIR/bot.py" "$APP_DIR/bot.py.old"
       extract_payload "$APP_DIR"; systemctl restart gavio-bot 2>/dev/null; ok "bot.py updated" ;;
    *) exit 0 ;;
  esac
  ok "Done."
}
main
TPLEOF

tar czf - -C "$SRC" bot.py | base64 -w 76 > "$PAY"
sed -e "/^@@PAYLOAD@@\$/{r $PAY" -e 'd}' "$TPL" > "$OUT"
chmod 755 "$OUT"
bash -n "$OUT" || { echo "generated installer has a syntax error"; exit 1; }
echo "syntax OK"
echo "Built $OUT ($(du -h "$OUT" | cut -f1))"
echo "sha256: $(sha256sum "$OUT" | cut -d' ' -f1)"
