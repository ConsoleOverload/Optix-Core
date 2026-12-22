#!/usr/bin/env bash
# Paper Desk on a fresh Ubuntu server, with HTTPS, automatic restarts and a nightly backup.
#   sudo bash setup.sh your-name.duckdns.org
# Safe to run again: it updates the code and restarts. The database in /var/lib/paperdesk is never touched.
set -euo pipefail
DOMAIN="${1:?Usage: sudo bash setup.sh your-domain}"
REPO="${REPO:-https://github.com/ConsoleOverload/Optix-Core.git}"
APP=/opt/paperdesk DATA=/var/lib/paperdesk
[[ $EUID -eq 0 ]] || { echo "Run this with sudo."; exit 1; }
[[ $DOMAIN =~ ^[A-Za-z0-9.-]+$ ]] || { echo "That is not a domain name."; exit 1; }

apt-get update -q
DEBIAN_FRONTEND=noninteractive apt-get install -yq python3-venv git caddy sqlite3 iptables-persistent
id paperdesk &>/dev/null || useradd --system --home "$DATA" --shell /usr/sbin/nologin paperdesk
install -d -o paperdesk -g paperdesk -m 700 "$DATA" "$DATA/backups"
if [[ -d $APP/.git ]]; then git -C "$APP" pull --ff-only; else git clone --depth 1 "$REPO" "$APP"; fi
[[ -d $APP/.venv ]] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

cat > /etc/systemd/system/paperdesk.service <<UNIT
[Unit]
Description=Paper Desk
After=network-online.target
Wants=network-online.target
[Service]
User=paperdesk
WorkingDirectory=$APP
Environment=PAPERDESK_DB=$DATA/paperdesk.db TAPE_DB=$DATA/tape.db COOKIE_SECURE=1 PYTHONDONTWRITEBYTECODE=1
# one worker: stops, limit orders and settlement run inside it. Only Caddy on this machine is trusted to name the visitor's address
ExecStart=$APP/.venv/bin/uvicorn server:app --host 127.0.0.1 --port 8000 --log-level warning --timeout-keep-alive 75 --proxy-headers --forwarded-allow-ips 127.0.0.1
Restart=always
RestartSec=2
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=$DATA
[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/paperdesk-backup.service <<UNIT
[Unit]
Description=Back up the Paper Desk database
[Service]
Type=oneshot
User=paperdesk
ExecStart=/bin/bash -c 'sqlite3 $DATA/paperdesk.db ".backup $DATA/backups/\$\$(date +%%F).db" && ls -1t $DATA/backups/*.db | tail -n +15 | xargs -r rm --'
UNIT
cat > /etc/systemd/system/paperdesk-backup.timer <<'UNIT'
[Unit]
Description=Nightly Paper Desk backup
[Timer]
OnCalendar=*-*-* 21:30:00 UTC
Persistent=true
[Install]
WantedBy=timers.target
UNIT

cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
	reverse_proxy 127.0.0.1:8000
}
CADDY

# Oracle's Ubuntu images refuse everything but SSH until told otherwise
for port in 80 443; do iptables -C INPUT -p tcp --dport $port -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport $port -j ACCEPT; done
netfilter-persistent save >/dev/null
systemctl daemon-reload
systemctl enable -q paperdesk paperdesk-backup.timer caddy
systemctl restart paperdesk caddy
systemctl start paperdesk-backup.timer
sleep 4
systemctl is-active paperdesk caddy
"$APP/.venv/bin/python" "$APP/deploy/check_feeds.py" || true
echo "Open https://$DOMAIN"
