#!/usr/bin/env bash
# Enable the private-chat file mirror on an existing native installation.
#
# Sending a document or video to the bot in a private chat then stores it on
# the server and answers with a temporary download link.
set -Eeuo pipefail

[[ $EUID == 0 ]] || { echo 'Run as root (sudo bash deploy/enable-mirror.sh).' >&2; exit 1; }
home=/opt/mewvia-downloader
[[ -d $home && -f $home/.env ]] || {
    echo 'No native installation found; run sudo bash install.sh first.' >&2
    exit 1
}

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
units=/etc/systemd/system
spool=/var/spool/mewvia-file-links
port=${MIRROR_PORT:-2526}
bind=${MIRROR_BIND:-0.0.0.0}

if [[ -z ${FILE_LINK_BASE_URL:-} ]]; then
    ip=$(curl -4 -fsS --max-time 10 https://api.ipify.org || true)
    [[ -n $ip ]] || {
        echo 'Could not detect the public IPv4 address.' >&2
        echo 'Pass it explicitly: FILE_LINK_BASE_URL=http://203.0.113.10:2526 ...' >&2
        exit 1
    }
    FILE_LINK_BASE_URL="http://$ip:$port"
fi
FILE_LINK_BASE_URL=${FILE_LINK_BASE_URL%/}

set_env() {
    local key=$1 value=$2 file=$home/.env temp
    temp=$(mktemp "$home/.env.XXXXXXXX")
    grep -v "^$key=" "$file" > "$temp" || true
    printf '%s=%s\n' "$key" "$value" >> "$temp"
    chown --reference="$file" "$temp"
    chmod --reference="$file" "$temp"
    mv -T -- "$temp" "$file"
}

getent group mewvia-links >/dev/null || groupadd --system mewvia-links
id mewvia-links >/dev/null 2>&1 || useradd --system -g mewvia-links --no-create-home --shell /usr/sbin/nologin mewvia-links

[[ ! -L $spool ]] || { echo 'Unexpected mirror spool symlink.' >&2; exit 1; }
install -d -o root -g mewvia-links -m 2770 "$spool"
install -m 0644 "$script_dir/mewvia-file-links.service" "$units/mewvia-file-links.service"
install -d -m 0755 "$units/mewvia-downloader.service.d" "$units/mewvia-file-links.service.d"

cat > "$units/mewvia-downloader.service.d/60-mirror.conf" <<'EOF'
[Unit]
Requires=mewvia-file-links.service
After=mewvia-file-links.service

[Service]
SupplementaryGroups=mewvia-links
ReadWritePaths=/var/spool/mewvia-file-links
EOF
printf '[Service]\nEnvironment=FILE_LINK_BIND=%s\n' "$bind" > "$units/mewvia-file-links.service.d/60-bind.conf"
printf '[Service]\nEnvironment=FILE_LINK_PORT=%s\n' "$port" > "$units/mewvia-file-links.service.d/70-port.conf"
chmod 0644 "$units/mewvia-downloader.service.d/60-mirror.conf" \
    "$units/mewvia-file-links.service.d/60-bind.conf" "$units/mewvia-file-links.service.d/70-port.conf"

set_env FILE_LINK_BASE_URL "$FILE_LINK_BASE_URL"
set_env MAX_MIRROR_MB "${MAX_MIRROR_MB:-2000}"

systemctl daemon-reload
systemctl enable --now mewvia-file-links.service >/dev/null 2>&1 || true
systemctl restart mewvia-downloader.service
sleep 2
systemctl is-active mewvia-file-links.service mewvia-downloader.service

cat <<EOF

Mirror enabled.
  Base URL : $FILE_LINK_BASE_URL
  Listener : $bind:$port
  Spool    : $spool

Send a document or video to the bot in a private chat to get a link that
stays valid for 30 minutes.
EOF
