#!/usr/bin/env bash
set +x
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
[[ $EUID == 0 && -d /run/systemd/system ]] || { echo 'Run sudo bash install.sh on a systemd host.' >&2; exit 1; }
exec 9>/run/lock/mewvia-downloader-install.lock
flock -n 9 || { echo 'Another installer session is in progress.' >&2; exit 1; }
source deploy/configure.sh
source deploy/manage-native.sh
management_menu
[[ $ACTION != 0 ]] || exit 0
if [[ $ACTION != 1 ]]; then
    manage_native "$ACTION"
    exit 0
fi
[[ ! -e /opt/mewvia-downloader && ! -e /etc/mewvia-downloader && ! -e /etc/systemd/system/mewvia-downloader.service ]] || {
    echo 'Existing installation detected; refusing to overwrite it.' >&2; exit 1;
}
command -v apt-get >/dev/null || { echo 'An apt-based Linux host is required.' >&2; exit 1; }
LOCAL_API_CREDENTIALS=
EXISTING_LOCAL_API_URL=
if [[ -f /etc/telegram-bot-api/credentials && ! -L /etc/telegram-bot-api/credentials \
    && $(stat -c '%u:%a' /etc/telegram-bot-api/credentials) =~ ^0:(400|600)$ ]]; then
    LOCAL_API_CREDENTIALS=/etc/telegram-bot-api/credentials
fi
if systemctl cat telegram-bot-api.service >/dev/null 2>&1; then
    echo 'Existing Bot API service detected; choose existing to reuse it rather than installing a second copy.'
    LOCAL_API_CREDENTIALS=
    EXISTING_LOCAL_API_URL=http://127.0.0.2:8081
fi
choose_setup_mode
if [[ $SETUP_MODE == default ]]; then
    configure_default
else
    configure native
    configure_mirror
fi
if [[ $MIRROR_ENABLED == yes ]] && { systemctl cat mewvia-file-links.service >/dev/null 2>&1 ||
    [[ -e /etc/systemd/system/mewvia-file-links.service.d ]]; }; then
    echo 'An existing mirror service was detected; refusing to overwrite it.' >&2
    exit 1
fi
if [[ $API_MODE == install ]] && { [[ -e /opt/mewvia-telegram-bot-api ]] || systemctl cat telegram-bot-api.service >/dev/null 2>&1; }; then
    echo 'An existing Bot API was detected; rerun and choose existing.' >&2
    exit 1
fi
apt-get update
apt-get install -y --no-install-recommends ca-certificates ffmpeg python3.12 python3.12-venv curl unzip
if ! command -v deno >/dev/null \
    && ! (command -v node >/dev/null && [[ $(node -p 'Number(process.versions.node.split(".")[0]) >= 24') == true ]]); then
    case $(uname -m) in
        x86_64) target=x86_64-unknown-linux-gnu ;;
        aarch64) target=aarch64-unknown-linux-gnu ;;
        *) echo 'Install Deno or Node.js 24+ first on this architecture.' >&2; exit 1 ;;
    esac
    tmp=$(mktemp -d)
    trap 'rm -f -- "${tmp:?}/deno.zip" "${tmp:?}/deno"; rmdir -- "$tmp" 2>/dev/null || true' EXIT
    curl -fsSL --retry 2 "https://github.com/denoland/deno/releases/download/v2.9.8/deno-$target.zip" -o "$tmp/deno.zip"
    unzip -q "$tmp/deno.zip" deno -d "$tmp"
    install -m 0755 "$tmp/deno" /usr/local/bin/deno
fi
if [[ $API_MODE == install ]]; then
    source deploy/build-local-api.sh
    build_local_api
fi

getent group mewvia-downloader >/dev/null || groupadd --system mewvia-downloader
id mewvia-downloader >/dev/null 2>&1 || useradd --system -g mewvia-downloader --no-create-home --shell /usr/sbin/nologin mewvia-downloader
install -d -m 0755 /opt/mewvia-downloader
cp -R app requirements.txt /opt/mewvia-downloader/
chmod -R a+rX /opt/mewvia-downloader/app
chmod 0644 /opt/mewvia-downloader/requirements.txt
(umask 022; python3.12 -m venv /opt/mewvia-downloader/.venv; /opt/mewvia-downloader/.venv/bin/pip install -r requirements.txt)
write_bot_env > /opt/mewvia-downloader/.env
chown root:mewvia-downloader /opt/mewvia-downloader/.env
chmod 0640 /opt/mewvia-downloader/.env
install -m 0644 deploy/mewvia-downloader.service /etc/systemd/system/

if [[ $API_MODE == install ]]; then
    install -d -m 0700 /etc/mewvia-downloader
    printf 'TELEGRAM_API_ID=%s\nTELEGRAM_API_HASH=%s\n' "$TELEGRAM_API_ID" "$TELEGRAM_API_HASH" > /etc/mewvia-downloader/local-api.env
    install -m 0644 deploy/telegram-bot-api.service /etc/systemd/system/
    install -d -m 0755 /etc/systemd/system/mewvia-downloader.service.d
    cat > /etc/systemd/system/mewvia-downloader.service.d/50-local-api.conf <<'EOF'
[Unit]
Requires=telegram-bot-api.service
After=telegram-bot-api.service

[Service]
SupplementaryGroups=mewvia-tgapi
ReadWritePaths=/var/lib/mewvia-tgapi
EOF
fi
if [[ $MIRROR_ENABLED == yes ]]; then
    getent group mewvia-links >/dev/null || groupadd --system mewvia-links
    id mewvia-links >/dev/null 2>&1 || useradd --system -g mewvia-links --no-create-home --shell /usr/sbin/nologin mewvia-links
    spool=/var/spool/mewvia-file-links
    [[ ! -L $spool ]] || { echo 'Unexpected mirror spool symlink.' >&2; exit 1; }
    install -d -o root -g mewvia-links -m 2770 "$spool"
    install -m 0644 deploy/mewvia-file-links.service /etc/systemd/system/
    install -d -m 0755 /etc/systemd/system/mewvia-downloader.service.d /etc/systemd/system/mewvia-file-links.service.d
    cat > /etc/systemd/system/mewvia-downloader.service.d/60-mirror.conf <<'EOF'
[Unit]
Requires=mewvia-file-links.service
After=mewvia-file-links.service

[Service]
SupplementaryGroups=mewvia-links
ReadWritePaths=/var/spool/mewvia-file-links
EOF
    printf '[Service]\nEnvironment=FILE_LINK_BIND=%s\n' "$MIRROR_BIND" > /etc/systemd/system/mewvia-file-links.service.d/60-bind.conf
    write_mirror_port /etc/systemd/system/mewvia-file-links.service.d "$MIRROR_PORT"
    chmod 0644 /etc/systemd/system/mewvia-downloader.service.d/60-mirror.conf /etc/systemd/system/mewvia-file-links.service.d/60-bind.conf
fi
unset BOT_TOKEN TELEGRAM_API_HASH
(cd /opt/mewvia-downloader; .venv/bin/python -c 'from app.config import Settings; Settings()')
systemctl daemon-reload
systemctl enable --now mewvia-downloader.service
systemctl is-active mewvia-downloader.service
echo 'Check startup with: sudo journalctl -u mewvia-downloader -n 30'
