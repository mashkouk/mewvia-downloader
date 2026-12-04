#!/usr/bin/env bash

BOT_API_REVISION=5df614c91dab8662cfbb24a501ec89949fdcfebb
BOT_API_RELEASE_TAG=bot-api-5df614c
BOT_API_ASSET=telegram-bot-api-linux-x86_64.tar.gz
BOT_API_DEFAULT_URL="https://github.com/mashkouk/mewvia-downloader/releases/download/${BOT_API_RELEASE_TAG}/${BOT_API_ASSET}"

ensure_bot_api_user() {
    getent group mewvia-tgapi >/dev/null || groupadd --system mewvia-tgapi
    id mewvia-tgapi >/dev/null 2>&1 || useradd --system -g mewvia-tgapi --no-create-home --shell /usr/sbin/nologin mewvia-tgapi
}

install_prebuilt_local_api() (
    set -Eeuo pipefail
    [[ $(uname -m) == x86_64 ]] || return 1
    local url=${MEWVIA_BOT_API_URL:-$BOT_API_DEFAULT_URL} tmp
    tmp=$(mktemp -d /var/tmp/mewvia-bot-api-prebuilt.XXXXXXXX)
    trap 'rm -rf -- "$tmp"' EXIT
    echo "Downloading prebuilt Telegram Bot API: $url"
    curl -fsSL --retry 3 --connect-timeout 15 "$url" -o "$tmp/$BOT_API_ASSET" || return 1
    curl -fsSL --retry 3 --connect-timeout 15 "$url.sha256" -o "$tmp/$BOT_API_ASSET.sha256" || return 1
    (cd "$tmp" && sha256sum --check "$BOT_API_ASSET.sha256")
    install -d -m 0755 /opt/mewvia-telegram-bot-api
    tar -xzf "$tmp/$BOT_API_ASSET" -C /opt/mewvia-telegram-bot-api --no-same-owner --no-same-permissions
    chmod -R a+rX /opt/mewvia-telegram-bot-api
    chmod 0755 /opt/mewvia-telegram-bot-api/bin/telegram-bot-api
    [[ -x /opt/mewvia-telegram-bot-api/bin/telegram-bot-api ]]
    ensure_bot_api_user
    echo 'Installed prebuilt Telegram Bot API.'
)

compile_local_api() (
    set -Eeuo pipefail
    apt-get install -y --no-install-recommends git build-essential cmake gperf libssl-dev zlib1g-dev
    local build
    build=$(mktemp -d /var/tmp/mewvia-bot-api.XXXXXXXX)
    chmod 0755 "$build"
    git init -q "$build"
    git -C "$build" fetch --depth 1 https://github.com/tdlib/telegram-bot-api.git "$BOT_API_REVISION"
    git -C "$build" checkout --detach FETCH_HEAD
    git -C "$build" submodule update --init --recursive --depth 1
    git -C "$build" apply "$PWD/deploy/local-bot-api-long-upload.patch"
    cmake -S "$build" -B "$build/build" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/opt/mewvia-telegram-bot-api
    (umask 022; cmake --build "$build/build" --target install -j 1)
    ensure_bot_api_user
    echo "Bot API build files remain in $build; remove them after verifying installation if space is needed."
)

build_local_api() {
    if [[ ${MEWVIA_BOT_API_COMPILE:-0} != 1 ]]; then
        install_prebuilt_local_api && return 0
        echo 'Prebuilt download failed; falling back to a local build.' >&2
    fi
    compile_local_api
}
