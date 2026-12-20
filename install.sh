#!/usr/bin/env bash
# IVKO Schoolbel installer
# Target: any Debian/Ubuntu-like Linux with systemd (the part of Linux that
# starts services): Raspberry Pi OS, Debian, Ubuntu (also on an old laptop).
# Tested on Raspberry Pi OS (Debian). Nothing below is specific to the
# Raspberry Pi.

set -euo pipefail

# Which account runs the services (and owns the project folder)?
#     1. Setting SCHOOLBELL_USER=<name> before the command always wins.
#     2. Otherwise: the user who typed sudo ./install.sh (SUDO_USER).
# On purpose there is no fallback to 'pi' any more: on a machine that is not a
# Raspberry Pi that user doesn't exist, and a clear error here is better than a
# half-installed system further on.
APP_USER="${SCHOOLBELL_USER:-${SUDO_USER:-}}"
if [[ -z "${APP_USER}" || "${APP_USER}" == "root" ]]; then
  echo "ERROR: kan niet bepalen onder welke gebruiker de app moet draaien."
  echo "Draai dit script als gewone gebruiker via sudo:  sudo ./install.sh"
  echo "Of geef het account expliciet op:  sudo SCHOOLBELL_USER=<naam> ./install.sh"
  echo "(De services draaien bewust niet als root.)"
  exit 1
fi
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  echo "ERROR: gebruiker '${APP_USER}' bestaat niet op dit systeem."
  exit 1
fi
APP_HOME="$(eval echo "~${APP_USER}")"
APP_UID="$(id -u "${APP_USER}")"
APP_DIR="${APP_HOME}/schoolbell"

CONFIG_DIR="/etc/schoolbell"
LOG_DIR="/var/log/schoolbell"

GUNICORN_BIND="127.0.0.1:5000"
GUNICORN_WORKERS="2"
GUNICORN_THREADS="4"
GUNICORN_TIMEOUT="30"
GUNICORN_MAX_REQUESTS="1000"
GUNICORN_MAX_REQUESTS_JITTER="100"

echo "== IVKO Schoolbel installer =="
echo "User: ${APP_USER}"
echo "App dir: ${APP_DIR}"

if [[ ! -d "${APP_DIR}" ]]; then
  echo "ERROR: expected repo at ${APP_DIR}."
  echo "Clone the repo there, or adjust APP_DIR in this script."
  exit 1
fi

if [[ ! -f "${APP_DIR}/requirements.txt" ]]; then
  echo "ERROR: requirements.txt missing in ${APP_DIR}."
  exit 1
fi

echo "== 1) System packages =="
apt-get update
# libasound2t64 (called libasound2 on older systems) is the package pygame
# needs to play sound. This used to be libasound2-dev (header files), which you
# only need to build (compile) other software against it, not to run it.
apt-get install -y \
  nginx \
  python3 python3-venv python3-pip \
  logrotate \
  ffmpeg \
  alsa-utils \
  libasound2t64

echo "== 1b) OS timezone =="
# The schoolbell uses the local time of the computer. The app no longer has its
# own time zone setting (it wasn't used, and two places for the same setting
# was confusing): the time zone of the operating system counts. We set it here
# on purpose, so a freshly installed system (often set to UTC, world time)
# doesn't ring at the wrong moment. Running this twice does no harm.
TARGET_TZ="${SCHOOLBELL_TZ:-Europe/Amsterdam}"
if command -v timedatectl >/dev/null 2>&1; then
  CURRENT_TZ="$(timedatectl show --property=Timezone --value 2>/dev/null || echo '')"
  if [[ "${CURRENT_TZ}" != "${TARGET_TZ}" ]]; then
    timedatectl set-timezone "${TARGET_TZ}"
    echo "OS timezone set to ${TARGET_TZ} (was: ${CURRENT_TZ:-unknown})"
  else
    echo "OS timezone already ${TARGET_TZ}"
  fi
else
  echo "WARN: timedatectl not available, skipping OS timezone step."
fi

echo "== 2) Python venv + deps (requirements.txt) =="
cd "${APP_DIR}"
if [[ ! -d venv ]]; then
  sudo -u "${APP_USER}" python3 -m venv venv
fi

sudo -u "${APP_USER}" bash -lc "
  ${APP_DIR}/venv/bin/pip install --upgrade pip &&
  ${APP_DIR}/venv/bin/pip install -r ${APP_DIR}/requirements.txt
"

# Compile the translations. The .po files in translations/ are the readable
# source; Flask-Babel needs the binary .mo version when it runs. The .mo files
# are no longer stored in git (see .gitignore), so this step is REQUIRED:
# without it the app shows every text in Dutch, the original language. Skipped
# quietly if the translations folder doesn't exist, so older copies without
# translations keep working.
if [[ -d "${APP_DIR}/translations" ]]; then
  echo "== 2b) Compile translation catalogs =="
  sudo -u "${APP_USER}" bash -lc "
    ${APP_DIR}/venv/bin/python -m babel.messages.frontend compile -d ${APP_DIR}/translations
  " || echo "[WARN] pybabel compile failed; UI will fall back to source language."
fi

echo "== 3) Directories + permissions =="
mkdir -p "${CONFIG_DIR}" "${LOG_DIR}"
mkdir -p "${APP_DIR}/data" "${APP_DIR}/static/geluiden"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}/data" "${APP_DIR}/static/geluiden" "${LOG_DIR}"

# The settings folder (CONFIG_DIR) must be writable for the group of APP_USER.
# Reason: settings_store.save() first writes a temporary file in this folder,
# and then renames it over config.json, so the file is never half-written. If
# the folder belongs to root:root with mode 755 (the Linux default), the web
# app (running as APP_USER) can't create that temporary file and gets a
# PermissionError. setgid (2775 = rwxrwsr-x) also makes new files in this
# folder automatically belong to the group of APP_USER, so both the web app and
# the daemon keep access without extra settings.
chown root:"${APP_USER}" "${CONFIG_DIR}"
chmod 2775 "${CONFIG_DIR}"

# The services must be able to use the sound card even when nobody is
# logged in. On Raspberry Pi OS the default user is already in the
# 'audio' group. On Ubuntu desktop (e.g. an old laptop) it is not:
# there the sound card only opens up for whoever logs in on the
# screen. Without this step, bells fail after every reboot until
# someone logs in. Running usermod again is harmless.
if getent group audio >/dev/null; then
  usermod -aG audio "${APP_USER}"
  echo "${APP_USER} is in group 'audio'"
fi

# On Ubuntu desktop (and Raspberry Pi OS with a desktop) sound goes
# through PipeWire, a sound server that normally only starts when
# someone logs in. 'Linger' tells systemd to start this account's own
# background services, PipeWire included, at boot. Together with the
# 'audio' group above and XDG_RUNTIME_DIR in the units below, the bell
# then also rings when nobody is logged in. On a system without
# PipeWire this does no harm. Tested on an Ubuntu laptop (Dec 2026).
if command -v loginctl >/dev/null 2>&1; then
  loginctl enable-linger "${APP_USER}"
  echo "Linger enabled for ${APP_USER} (sound works without login)"
fi

echo "== 4) Create default config if missing =="
if [[ ! -f "${CONFIG_DIR}/config.json" ]]; then
  cat > "${CONFIG_DIR}/config.json" <<'JSON'
{
  "volume_percent": 70,
  "max_file_size_mb": 15,
  "poll_interval_sec": 2,
  "allowed_extensions": [".mp3", ".wav", ".ogg"]
}
JSON
  chmod 640 "${CONFIG_DIR}/config.json"
  chown root:"${APP_USER}" "${CONFIG_DIR}/config.json"
  echo "Created ${CONFIG_DIR}/config.json"
else
  echo "Exists: ${CONFIG_DIR}/config.json"
fi

echo "== 4b) Generate env files (credentials + session secret) if missing =="
WEB_ENV="${CONFIG_DIR}/web.env"
DAEMON_ENV="${CONFIG_DIR}/daemon.env"

if [[ ! -f "${WEB_ENV}" && ! -f "${DAEMON_ENV}" ]]; then
  ADMIN_USER="admin"
  # Make the password with Python instead of tr | head, to avoid a SIGPIPE
  # error (a pipe that is closed early) under set -o pipefail. Python's secrets
  # module also makes it properly random and safe.
  ADMIN_PASS="$("${APP_DIR}/venv/bin/python" -c \
    'import secrets, string; print("".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16)))')"
  ADMIN_HASH="$(printf '%s' "${ADMIN_PASS}" \
    | "${APP_DIR}/venv/bin/python" -c \
      'import sys; from werkzeug.security import generate_password_hash; print(generate_password_hash(sys.stdin.read()))')"
  SECRET="$("${APP_DIR}/venv/bin/python" -c 'import secrets; print(secrets.token_hex(32))')"

  umask 077
  cat > "${WEB_ENV}" <<EOF
# Made by install.sh; do not put this file in git.
SCHOOLBELL_WEB_USER=${ADMIN_USER}
SCHOOLBELL_WEB_PWHASH=${ADMIN_HASH}
SCHOOLBELL_SECRET=${SECRET}

# Nginx serves the pages over HTTPS, the encrypted version of HTTP (see steps
# 4c and 6). With the Secure setting, the browser only sends the login cookie
# over an encrypted connection, which is safer. Only set it to 0 if you switch
# back to plain HTTP on purpose (not recommended); otherwise logging in breaks,
# because the cookie isn't sent.
SCHOOLBELL_SECURE_COOKIES=1
EOF
  cat > "${DAEMON_ENV}" <<EOF
# Made by install.sh; do not put this file in git.
SCHOOLBELL_WEB_USER=${ADMIN_USER}
SCHOOLBELL_WEB_PASS=${ADMIN_PASS}
EOF
  umask 022

  chown root:"${APP_USER}" "${WEB_ENV}" "${DAEMON_ENV}"
  chmod 640 "${WEB_ENV}" "${DAEMON_ENV}"

  echo ""
  echo "=============================================================="
  echo "  Admin login generated. NOTE NOW (will not be repeated):"
  echo ""
  echo "    User:        ${ADMIN_USER}"
  echo "    Password:    ${ADMIN_PASS}"
  echo ""
  echo "  Change it later on the Gebruikers page (see docs/admin-guide.md)."
  echo "=============================================================="
  echo ""
elif [[ -f "${WEB_ENV}" && -f "${DAEMON_ENV}" ]]; then
  echo "Env files already exist, skipped: ${WEB_ENV}, ${DAEMON_ENV}"
else
  echo "ERROR: only one of ${WEB_ENV} / ${DAEMON_ENV} exists."
  echo "Remove both and re-run, or edit manually."
  exit 1
fi

echo "== 4c) TLS certificate (self-signed) =="
# Self-signed certificate (one we make ourselves) for HTTPS inside the school
# network. For a device that can only be reached inside the school this is
# enough: the browser warns once per device, and after that
# https://schoolbell.local or https://<ip>/ simply works.
#
# If you make the bell reachable from the internet with a real domain name (DNS
# name): switch to Let's Encrypt (see docs/admin-guide.md, section HTTPS).
CERT_DIR="${CONFIG_DIR}/certs"
CERT_FILE="${CERT_DIR}/cert.pem"
KEY_FILE="${CERT_DIR}/key.pem"

mkdir -p "${CERT_DIR}"
chown root:root "${CERT_DIR}"
chmod 755 "${CERT_DIR}"

if [[ -f "${CERT_FILE}" && -f "${KEY_FILE}" ]]; then
  echo "Cert + key already present: ${CERT_FILE}"
else
  echo "Generating self-signed certificate (10 years validity) ..."
  # Modern browsers require a SAN (Subject Alternative Name: the names the
  # certificate is valid for); a Common Name alone is no longer accepted. We
  # put in:
  # - DNS:schoolbell.local: the main name; .local works on most local networks
  #   via mDNS/Avahi (computers announcing their own name on the network).
  # - DNS:localhost: handy when testing through an SSH tunnel (a secure
  #   connection from another computer).
  # - IP:127.0.0.1: the same.
  # Visiting via the bare network address (for example 192.168.1.42) gives an
  # extra warning, because that address is not in the SAN. That can't be
  # avoided without a fixed address from the network (a DHCP reservation). Use
  # schoolbell.local where you can.
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout "${KEY_FILE}" \
    -out "${CERT_FILE}" \
    -days 3650 \
    -subj "/C=NL/O=Schoolbell/CN=schoolbell.local" \
    -addext "subjectAltName=DNS:schoolbell.local,DNS:localhost,IP:127.0.0.1"

  chown root:root "${CERT_FILE}" "${KEY_FILE}"
  chmod 644 "${CERT_FILE}"
  chmod 600 "${KEY_FILE}"
  echo "Generated: ${CERT_FILE} (expires in 10 years)"
fi

echo "== 5) systemd units =="
cat > /etc/systemd/system/schoolbell-web.service <<EOF
[Unit]
Description=Schoolbell Web (Gunicorn behind Nginx)
After=network.target

[Service]
User=${APP_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${WEB_ENV}
Environment="SCHOOLBELL_CONFIG=${CONFIG_DIR}/config.json"
# Where this account's PipeWire (the sound server) listens; needed for the test
# button.
Environment="XDG_RUNTIME_DIR=/run/user/${APP_UID}"
ExecStart=${APP_DIR}/venv/bin/gunicorn \
  --workers ${GUNICORN_WORKERS} \
  --threads ${GUNICORN_THREADS} \
  --timeout ${GUNICORN_TIMEOUT} \
  --max-requests ${GUNICORN_MAX_REQUESTS} \
  --max-requests-jitter ${GUNICORN_MAX_REQUESTS_JITTER} \
  --bind ${GUNICORN_BIND} \
  webinterface:app
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/schoolbell-daemon.service <<EOF
[Unit]
Description=Schoolbell Daemon
After=network.target schoolbell-web.service

[Service]
User=${APP_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${DAEMON_ENV}
Environment="SCHOOLBELL_CONFIG=${CONFIG_DIR}/config.json"
Environment="API_BASE=http://127.0.0.1:5000"
# Where this account's PipeWire listens. A system service doesn't get
# this variable by itself, so without it the daemon can't find the
# sound server. See the 'Linger' step above.
Environment="XDG_RUNTIME_DIR=/run/user/${APP_UID}"
# -u = unbuffered: print() output goes to journalctl right away.
# Without it Python collects output in a buffer and the journal
# stays empty for a long time, which makes debugging very hard.
ExecStart=${APP_DIR}/venv/bin/python -u ${APP_DIR}/schoolbelldaemon.py
ExecReload=/bin/kill -HUP \$MAINPID
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload

echo "== 6) Nginx config =="
cat > /etc/nginx/sites-available/schoolbell <<'NGINX'
# HTTP -> HTTPS: visitors who type "http://" by accident are sent on to https
# for good (301, moved permanently). No proxy_pass here: nothing may reach the
# Flask app without encryption.
server {
    listen 80 default_server;
    server_name _;
    return 301 https://$host$request_uri;
}

server {
    # http2 is on the listen line and not a separate setting: that is the form
    # that works on nginx 1.22 (Debian bookworm / Raspberry Pi OS). The
    # separate "http2 on;" setting only exists from nginx 1.25.1 (June 2023)
    # and gives an "unknown directive" error on older installs.
    listen 443 ssl http2 default_server;
    listen [::]:443 ssl http2 default_server;
    server_name _;

    ssl_certificate     /etc/schoolbell/certs/cert.pem;
    ssl_certificate_key /etc/schoolbell/certs/key.pem;

    # Only TLS 1.2 and 1.3. Versions 1.0 and 1.1 are outdated and refused by
    # all modern browsers.
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;

    # Upload size limit. By default nginx allows only 1 MB, which would block
    # any normal MP3 bell with a bare '413 Request Entity Too Large' page
    # before Flask even sees the request. Then the limit from the settings
    # (Settings.max_file_size_mb) and the friendly message would never get a
    # chance. So we use the same limit as MAX_CONTENT_LENGTH in webinterface.py
    # (100 MiB): nginx is the outer hard limit, and Flask handles everything
    # below it with a clear message.
    client_max_body_size 100M;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
NGINX

ln -sf /etc/nginx/sites-available/schoolbell /etc/nginx/sites-enabled/schoolbell
rm -f /etc/nginx/sites-enabled/default || true

nginx -t
systemctl restart nginx

echo "== 7) logrotate for events.jsonl =="
cat > /etc/logrotate.d/schoolbell-events <<EOF
${APP_DIR}/data/events.jsonl {
  daily
  rotate 14
  compress
  delaycompress
  missingok
  notifempty
  copytruncate
}
EOF

echo "== 8) Enable + (re)start services =="
# `enable` makes the services start at boot. Separate `restart` instead
# of `--now` so that on a re-run new code, env files and unit-file
# changes are actually picked up. Restart on a non-running service just
# works (systemd treats it as a start).
systemctl enable schoolbell-web.service schoolbell-daemon.service
systemctl restart schoolbell-web.service schoolbell-daemon.service

echo "== 9) Laptop-check =="
# On an (old) laptop the installation is the same as on a Raspberry Pi, but two
# settings of the operating system can silence the bell. We only detect them
# and warn; we don't change the power settings of someone else's machine
# without asking.
CHASSIS="$(hostnamectl chassis 2>/dev/null || echo '')"
if [[ "${CHASSIS}" == "laptop" || "${CHASSIS}" == "convertible" ]]; then
  echo "Dit lijkt een laptop. Twee aandachtspunten voor een bel die 24/7 doorgaat:"
  echo "  1. De laptop mag nooit in slaapstand: niet bij een dichte klep, en"
  echo "     ook niet vanuit het inlogscherm (dat slaapt standaard na ~20 min"
  echo "     als niemand inlogt, los van je eigen energie-instellingen)."
  echo "     Eén commando regelt beide:"
  echo "     sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target"
  echo "  2. Check met 'alsamixer' of de geluidskaart niet gedempt opstart."
  echo "  Optioneel: BIOS-optie 'power on after AC restore' aanzetten."
else
  echo "Geen laptop gedetecteerd (chassis: ${CHASSIS:-onbekend}); niets te doen."
fi

echo "== DONE =="
echo "Open: https://schoolbell.local/  (of https://<ip-van-dit-apparaat>/)"
echo "Eerste bezoek per apparaat: 'self-signed' waarschuwing accepteren."
echo
echo "Status:"
systemctl --no-pager --full status schoolbell-web.service || true
systemctl --no-pager --full status schoolbell-daemon.service || true
echo "Re-run safe: yes"
echo "To uninstall: stop + disable services, remove files + dirs created by this script."
echo "The webinterface runs on Flask 3.x via Gunicorn; running the Flask dev server manually is not supported."
echo
echo "Tip: verify audio output independently of the daemon with:"
echo "     ${APP_DIR}/venv/bin/python ${APP_DIR}/tools/belltest.py <path-to-audio-file>"
