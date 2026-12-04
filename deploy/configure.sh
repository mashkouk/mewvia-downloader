#!/usr/bin/env bash
# Interactive configuration for the native installer.

management_menu() {
    local heading='' accent='' reset=''
    if [[ -t 1 && ${TERM:-dumb} != dumb && -z ${NO_COLOR+x} ]]; then
        heading=$'\e[1;36m' accent=$'\e[1;33m' reset=$'\e[0m'
    fi
    printf '\n%s%s%s\n' "$heading" '+------------------------------------------+' \
        "$reset" "$heading" '|        MEWVIA DOWNLOADER MANAGER         |' "$reset" \
        "$heading" '+------------------------------------------+' "$reset"
    printf '\n%s  SERVICE%s\n' "$heading" "$reset"
    printf '  [%2s]  %s\n' 1 'Install' 2 'Update' 3 'Stop' 4 'Restart' 5 'Uninstall (keep data)'
    printf '\n%s  CONFIGURATION%s\n' "$heading" "$reset"
    printf '  [%2s]  %s\n' 6 'Change bot token' 7 'Change local API ID and hash' \
        8 'Set mirror domain and port' 9 'Set file size limits'
    printf '%s  [10]  Install and activate local Bot API%s\n\n  [ 0]  Exit\n\n' "$accent" "$reset"
    ask ACTION 'Select an option [0]' 0 '^([0-9]|10)$'
}

ask_api_credentials() {
    local id_var=$1 hash_var=$2 entered_id
    while true; do
        ask entered_id 'API ID from my.telegram.org [2040]' 2040 '^[1-9][0-9]{0,9}$'
        if (( entered_id <= 2147483647 )); then break; fi
        echo 'API ID must be at most 2147483647.' >&2
    done
    printf -v "$id_var" '%s' "$entered_id"
    secret "$hash_var" 'API hash (hidden) [default]' '^[0-9A-Fa-f]{32}$' 'b18441a1ff607e10a989891a5462e627'
}

confirm_uninstall() {
    local answer
    ask answer 'Remove the installation but keep its data and credentials? yes/no [no]' no '^(yes|no)$'
    [[ $answer == yes ]]
}

# Never source .env files or pass secret values in an external command's arguments.
replace_env_setting() (
    local path=$1 key=$2 value=$3 temp line
    [[ -f $path && ! -L $path ]] || { echo 'Expected an existing regular configuration file.' >&2; exit 1; }
    temp=$(mktemp "${path}.XXXXXX")
    trap 'rm -f -- "$temp"' EXIT
    while IFS= read -r line || [[ -n $line ]]; do
        if [[ ! $line =~ ^[[:space:]]*(export[[:space:]]+)?$key[[:space:]]*= ]]; then printf '%s\n' "$line"; fi
    done < "$path" > "$temp"
    printf '%s=%s\n' "$key" "$value" >> "$temp"
    if [[ $EUID == 0 ]]; then chown --reference="$path" -- "$temp"; fi
    chmod --reference="$path" -- "$temp"
    mv -T -- "$temp" "$path"
)

ask() {
    local variable=$1 label=$2 default=$3 pattern=$4 value
    while true; do
        read -r -p "$label: " value || exit 1
        value=${value:-$default}
        if [[ $value =~ $pattern ]]; then
            printf -v "$variable" '%s' "$value"
            return
        fi
        echo 'Invalid value; try again.' >&2
    done
}

secret() {
    local variable=$1 label=$2 pattern=$3 default=${4:-} value
    while true; do
        read -rs -p "$label: " value || exit 1
        echo >&2
        value=${value:-$default}
        if [[ $value =~ $pattern ]]; then
            printf -v "$variable" '%s' "$value"
            return
        fi
        echo 'Invalid value; try again.' >&2
    done
}

choose_setup_mode() {
    printf '\n%s\n' 'Installation mode'
    printf '  [1]  Default (fast): local Bot API, 2 GB, file mirror on\n'
    printf '  [2]  Advanced: answer every setting yourself\n\n'
    ask SETUP_MODE 'Select a mode [1]' 1 '^[12]$'
    if [[ $SETUP_MODE == 1 ]]; then SETUP_MODE=default; else SETUP_MODE=advanced; fi
}

configure_default() {
    secret BOT_TOKEN 'BotFather bot token (hidden)' '^[0-9]+:[A-Za-z0-9_-]{20,}$'
    ask BOT_API_OWNER_ID 'Owner Telegram numeric ID (blank disables owner panel)' '' '^([1-9][0-9]{0,15})?$'
    ADMIN_IDS=$BOT_API_OWNER_ID
    ALLOWED_USER_IDS=
    ALLOW_GROUPS=false
    DAILY_QUOTA=0
    LEECH_BLOCKED_IPS=
    TELEGRAM_API_URL=
    if [[ -n ${EXISTING_LOCAL_API_URL:-} ]]; then
        API_MODE=existing
        TELEGRAM_API_URL=$EXISTING_LOCAL_API_URL
    else
        API_MODE=install
        TELEGRAM_API_URL=http://127.0.0.2:8081
        TELEGRAM_API_ID=2040
        TELEGRAM_API_HASH=b18441a1ff607e10a989891a5462e627
        echo 'If the token is still polled elsewhere, stop that bot and log out from the cloud Bot API first.'
    fi
    MIRROR_ENABLED=yes
    MIRROR_BIND=0.0.0.0
    MIRROR_PORT=2526
    if [[ -z ${FILE_LINK_BASE_URL:-} ]]; then
        local ip
        ip=$(curl -4 -fsS --max-time 8 https://api.ipify.org || true)
        if [[ $ip =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
            FILE_LINK_BASE_URL="http://$ip:$MIRROR_PORT"
        else
            MIRROR_ENABLED=no
            echo 'Could not detect the public IPv4 address; the file mirror stays disabled.' >&2
        fi
    fi
    echo 'Default mode: local Bot API, 2 GB private files, mirror on, all users allowed.'
}

configure() {
    local mode=$1
    secret BOT_TOKEN 'BotFather bot token (hidden)' '^[0-9]+:[A-Za-z0-9_-]{20,}$'
    ask BOT_API_OWNER_ID 'Owner Telegram numeric ID (blank disables owner panel)' '' '^([1-9][0-9]{0,15})?$'
    ask ADMIN_IDS 'Admin IDs, comma-separated (blank = owner if set)' "$BOT_API_OWNER_ID" '^([1-9][0-9]*(,[1-9][0-9]*)*)?$'
    ask ALLOWED_USER_IDS 'Allowed user IDs, comma-separated (blank = everyone)' '' '^([1-9][0-9]*(,[1-9][0-9]*)*)?$'
    ask ALLOW_GROUPS 'Enable groups? true/false [false]' false '^(true|false)$'
    ask DAILY_QUOTA 'Daily quota per user [0 = unlimited]' 0 '^[0-9]{1,6}$'
    ask LEECH_BLOCKED_IPS 'Host public IPs to block in direct downloads, comma-separated (optional)' '' '^[0-9A-Fa-f:.,]*$'
    local choices='cloud|existing' default_mode=cloud
    if [[ $mode == native ]]; then
        choices='cloud|existing|install' default_mode=install
        if [[ -n ${LOCAL_API_CREDENTIALS:-} ]]; then default_mode=install; fi
        if [[ -n ${EXISTING_LOCAL_API_URL:-} ]]; then default_mode=existing; fi
    fi
    ask API_MODE "Bot API mode ($choices) [$default_mode]" "$default_mode" "^($choices)$"
    TELEGRAM_API_URL=
    if [[ $API_MODE == existing ]]; then
        ask TELEGRAM_API_URL "Private Bot API base URL (no token, path or query) [${EXISTING_LOCAL_API_URL:-}]" "${EXISTING_LOCAL_API_URL:-}" '^https?://(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(:[0-9]{1,5})?/?$'
    elif [[ $API_MODE == install ]]; then
        TELEGRAM_API_URL=http://127.0.0.2:8081
        local credential_mode credential_path default_credentials=manual
        if [[ -n ${LOCAL_API_CREDENTIALS:-} ]]; then default_credentials=file; fi
        ask credential_mode "API credentials (file|manual) [$default_credentials]" "$default_credentials" '^(file|manual)$'
        if [[ $credential_mode == file ]]; then
            ask credential_path "Root-only credentials file [${LOCAL_API_CREDENTIALS:-}]" "${LOCAL_API_CREDENTIALS:-}" '^/.+$'
            load_local_api_credentials "$credential_path"
        else
            ask_api_credentials TELEGRAM_API_ID TELEGRAM_API_HASH
        fi
    fi
    if [[ $API_MODE != cloud ]]; then
        echo 'If migrating an existing token, stop its old poller and log out from the cloud Bot API first.'
        local confirmed
        ask confirmed 'Ready to use this token with the local API? yes/no [no]' no '^(yes|no)$'
        [[ $confirmed == yes ]] || exit 1
    fi
}

load_local_api_credentials() {
    local path=$1 key content
    [[ -f $path && ! -L $path && $(stat -c '%u:%a' -- "$path") =~ ^0:(400|600)$ ]] || {
        echo 'API credentials must be a root-owned file with mode 0400 or 0600.' >&2
        return 1
    }
    TELEGRAM_API_ID= TELEGRAM_API_HASH=
    while IFS='=' read -r key content || [[ -n $key ]]; do
        case $key in
            TELEGRAM_API_ID) TELEGRAM_API_ID=$content ;;
            TELEGRAM_API_HASH) TELEGRAM_API_HASH=$content ;;
        esac
    done < "$path"
    [[ $TELEGRAM_API_ID =~ ^[1-9][0-9]{0,9}$ && $TELEGRAM_API_HASH =~ ^[0-9A-Fa-f]{32}$ ]] || {
        echo 'The existing API credentials file has an invalid format.' >&2
        return 1
    }
}

configure_mirror() {
    ask MIRROR_ENABLED 'Enable private-chat file mirror? yes/no [no]' no '^(yes|no)$'
    if [[ $MIRROR_ENABLED == yes ]]; then
        configure_mirror_address
        ask MIRROR_BIND 'Mirror listener: 127.0.0.1 (local proxy) or 0.0.0.0 (public HTTP) [127.0.0.1]' 127.0.0.1 '^(127\.0\.0\.1|0\.0\.0\.0)$'
        if [[ $MIRROR_BIND == 0.0.0.0 ]]; then
            echo "Port $MIRROR_PORT will listen on all IPv4 interfaces. Direct HTTP links are not encrypted." >&2
            local confirmed
            ask confirmed 'Proceed with a public listener? yes/no [no]' no '^(yes|no)$'
            [[ $confirmed == yes ]] || exit 1
        fi
    fi
}

configure_mirror_address() {
    local public_port
    while true; do
        ask FILE_LINK_BASE_URL 'Public download base URL (e.g. https://files.example.com, no path)' '' '^https?://(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(:[0-9]{1,5})?/?$'
        if [[ ! $FILE_LINK_BASE_URL =~ :([0-9]{1,5})/?$ ]]; then break; fi
        public_port=${BASH_REMATCH[1]}
        if (( 10#$public_port >= 1 && 10#$public_port <= 65535 )); then break; fi
        echo 'Public URL port must be between 1 and 65535.' >&2
    done
    while true; do
        ask MIRROR_PORT 'Local mirror listener port [2526]' 2526 '^[1-9][0-9]{3,4}$'
        if (( MIRROR_PORT >= 1024 && MIRROR_PORT <= 65535 )); then break; fi
        echo 'Listener port must be between 1024 and 65535.' >&2
    done
}

ask_size_limit() {
    local dest=$1 label=$2 ceiling=$3 entered
    while true; do
        ask entered "$label (MB; 0 = default, max $ceiling)" 0 '^(0|[1-9][0-9]{0,3})$'
        if (( entered <= ceiling )); then printf -v "$dest" '%s' "$entered"; return; fi
        echo "Enter a number from 0 to $ceiling." >&2
    done
}

write_bot_env() {
    printf '%s\n' "BOT_TOKEN=$BOT_TOKEN" "ADMIN_IDS=$ADMIN_IDS" "ALLOWED_USER_IDS=$ALLOWED_USER_IDS" \
        "ALLOW_GROUPS=$ALLOW_GROUPS" "DAILY_QUOTA=$DAILY_QUOTA" "LEECH_BLOCKED_IPS=$LEECH_BLOCKED_IPS" \
        "TELEGRAM_API_URL=$TELEGRAM_API_URL"
    if [[ -n $BOT_API_OWNER_ID ]]; then printf 'BOT_API_OWNER_ID=%s\n' "$BOT_API_OWNER_ID"; fi
    if [[ ${MIRROR_ENABLED:-no} == yes ]]; then printf 'FILE_LINK_BASE_URL=%s\n' "$FILE_LINK_BASE_URL"; fi
}
