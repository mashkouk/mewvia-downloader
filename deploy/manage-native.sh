#!/usr/bin/env bash

manage_native() {
    local action=$1 home=/opt/mewvia-downloader units=/etc/systemd/system
    local unit=mewvia-downloader.service mirror=mewvia-file-links.service api=telegram-bot-api.service
    local credentials=/etc/mewvia-downloader/local-api.env
    local -a managed=()
    if [[ ! -d $home || -L $home || ! -f $home/.env || -L $home/.env ]] ||
        ! grep -Fxq "ExecStart=$home/.venv/bin/python -m app" "$units/$unit"; then
        echo 'No native installation compatible with this installer was found.' >&2
        return 1
    fi
    if [[ -f $units/$unit.d/60-mirror.conf && -f $units/$mirror.d/60-bind.conf ]] &&
        grep -Fxq "ExecStart=$home/.venv/bin/python -m app.file_links" "$units/$mirror"; then
        managed+=("$mirror")
    fi
    if [[ -f $units/$unit.d/50-local-api.conf && -f $credentials && ! -L $credentials ]] &&
        grep -Fxq "EnvironmentFile=$credentials" "$units/$api"; then
        managed+=("$api")
    fi

    case $action in
        10)
            source deploy/prepare-local-api.sh
            install_and_activate_local_api "$home"
            ;;
        2)
            local mirror_to_update=
            if [[ " ${managed[*]} " == *" $mirror "* ]]; then mirror_to_update=$mirror; fi
            update_native "$home" "$unit" "$mirror_to_update"
            ;;
        3) systemctl stop "$unit" "${managed[@]}" ;;
        4) systemctl restart "$unit" "${managed[@]}" ;;
        5)
            confirm_uninstall || return 0
            local saved service path
            saved=$(mktemp -d /opt/mewvia-uninstall.XXXXXXXX)
            systemctl stop "$unit" "${managed[@]}"
            systemctl disable "$unit" "${managed[@]}"
            for service in "$unit" "${managed[@]}"; do
                for path in "$units/$service" "$units/$service.d"; do
                    if [[ -e $path ]]; then mv -- "$path" "$saved/"; fi
                done
            done
            mv -- "$home" "$saved/"
            if [[ " ${managed[*]} " == *" $api "* ]]; then
                mv -- "$credentials" "$saved/"
                if [[ -d /opt/mewvia-telegram-bot-api ]]; then mv -- /opt/mewvia-telegram-bot-api "$saved/"; fi
                rmdir --ignore-fail-on-non-empty /etc/mewvia-downloader
            fi
            systemctl daemon-reload
            printf 'Installation archived in %s. State and mirror files were kept.\n' "$saved"
            ;;
        6)
            local new_token
            secret new_token 'New BotFather bot token (hidden)' '^[0-9]+:[A-Za-z0-9_-]{20,}$'
            replace_env_setting "$home/.env" BOT_TOKEN "$new_token"
            unset new_token
            systemctl try-restart "$unit"
            ;;
        7)
            if [[ " ${managed[*]} " != *" $api "* ]]; then
                echo 'This installation does not manage a local Bot API. Edit credentials on the API host instead.' >&2
                return 1
            fi
            local api_id api_hash temp was_running=no
            ask_api_credentials api_id api_hash
            temp=$(mktemp "${credentials}.XXXXXX")
            printf 'TELEGRAM_API_ID=%s\nTELEGRAM_API_HASH=%s\n' "$api_id" "$api_hash" > "$temp"
            mv -T -- "$temp" "$credentials"
            unset api_hash
            if systemctl is-active --quiet "$unit"; then was_running=yes; fi
            systemctl try-restart "$api"
            if [[ $was_running == yes ]]; then systemctl start "$unit"; fi
            ;;
        8)
            if [[ " ${managed[*]} " != *" $mirror "* ]]; then
                echo 'This installation does not manage a mirror. Enable it during installation.' >&2
                return 1
            fi
            if ! grep -Fq '"FILE_LINK_PORT"' "$home/app/file_links.py"; then
                echo 'Update the installation with option 2 before changing the mirror port.' >&2
                return 1
            fi
            configure_mirror_address
            run_runtime_settings "$home" mirror-url "$FILE_LINK_BASE_URL"
            write_mirror_port "$units/$mirror.d" "$MIRROR_PORT"
            systemctl daemon-reload
            systemctl try-restart "$mirror" "$unit"
            ;;
        9)
            local private_mb group_mb mirror_mb
            ask_size_limit private_mb 'Private upload limit' 2000
            ask_size_limit group_mb 'Group upload limit' 2000
            ask_size_limit mirror_mb 'Mirror limit' 2000
            run_runtime_settings "$home" limits "$private_mb" "$group_mb" "$mirror_mb"
            systemctl try-restart "$unit"
            ;;
    esac
}

run_runtime_settings() (
    local home=$1
    shift
    if [[ ! -f $home/app/runtime_settings.py ]]; then
        echo 'Update the installation with option 2 before changing runtime settings.' >&2
        return 1
    fi
    cd "$home"
    runuser -u mewvia-downloader -- env DATA_DIR=/var/lib/mewvia-downloader \
        PYTHONDONTWRITEBYTECODE=1 "$home/.venv/bin/python" -m app.runtime_settings "$@"
)

write_mirror_port() {
    local conf=$1 port=$2 temp
    temp=$(mktemp "$conf/.port.XXXXXXXX")
    printf '[Service]\nEnvironment=FILE_LINK_PORT=%s\n' "$port" > "$temp"
    chmod 0644 "$temp"
    mv -T -- "$temp" "$conf/70-port.conf"
}

update_native() {
    local home=$1 unit=$2 mirror=$3 release running=no mirror_running=no item
    release=$(mktemp -d "$home/.update.XXXXXXXX")
    # Keep the venv at its build path so installed command shebangs stay valid.
    (umask 022
        cp -R app "$release/app"
        chmod -R a+rX "$release/app"
        install -m 0644 requirements.txt "$release/requirements.txt"
        python3.12 -m venv "$release/.venv"
        "$release/.venv/bin/python" -m pip install -r "$release/requirements.txt"
        cd "$release"
        .venv/bin/python -m app.doctor --imports-only
    )
    mkdir -m 0700 "$release/previous"
    ln -s -- "$release/.venv" "$release/new-venv"
    chmod 0755 "$release"
    if systemctl is-active --quiet "$unit"; then
        running=yes
        systemctl stop "$unit"
    fi
    if [[ -n $mirror ]] && systemctl is-active --quiet "$mirror"; then
        mirror_running=yes
        systemctl stop "$mirror"
    fi
    if ! {
        mv -- "$home/app" "$home/.venv" "$home/requirements.txt" "$release/previous/" &&
        mv -- "$release/app" "$release/requirements.txt" "$home/" &&
        mv -T -- "$release/new-venv" "$home/.venv" &&
        start_updated_services "$unit" "$mirror" "$running" "$mirror_running"
    }; then
        echo "Update failed; restoring the previous release from $release/previous." >&2
        if [[ $running == yes ]]; then systemctl stop "$unit"; fi
        if [[ $mirror_running == yes ]]; then systemctl stop "$mirror"; fi
        mkdir -m 0700 "$release/failed"
        for item in app .venv requirements.txt; do
            if [[ -e $release/previous/$item || -L $release/previous/$item ]]; then
                if [[ -e $home/$item || -L $home/$item ]]; then mv -- "$home/$item" "$release/failed/"; fi
                mv -- "$release/previous/$item" "$home/"
            fi
        done
        start_updated_services "$unit" "$mirror" "$running" "$mirror_running"
        return 1
    fi
    printf 'Updated from this checkout. Previous files kept in %s/previous.\n' "$release"
}

start_updated_services() {
    local unit=$1 mirror=$2 running=$3 mirror_running=$4 service
    local -a to_start=()
    if [[ $mirror_running == yes ]]; then to_start+=("$mirror"); fi
    if [[ $running == yes ]]; then to_start+=("$unit"); fi
    if (( ${#to_start[@]} == 0 )); then return 0; fi
    systemctl start "${to_start[@]}" || return 1
    # Type=simple reports success before Python initializes. Catch immediate exits.
    sleep 3
    for service in "${to_start[@]}"; do systemctl is-active --quiet "$service" || return 1; done
}
