import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_ssh_menu_accepts_ten_with_ascii_plain_output():
    result = subprocess.run(
        ["bash", "-euc", "source deploy/configure.sh; management_menu; test \"$ACTION\" = 10"],
        input="11\n10\n", cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert result.stdout.isascii() and "\x1b" not in result.stdout
    assert "[10]  Install and activate local Bot API" in result.stdout
    assert "Invalid value" in result.stderr


@pytest.mark.parametrize("proceed", [False, True])
def test_ssh_setup_cancel_or_forward_credentials_only_via_stdin(tmp_path, proceed):
    (tmp_path / ".env").write_text("TELEGRAM_API_URL=\n")
    fake_hash = "a" * 32
    result = subprocess.run(
        ["bash", "-euc", r'''
            source deploy/configure.sh
            source deploy/prepare-local-api.sh
            stat() { printf '0\n'; }
            prepare_local_api() { : > "$HOME_TEST/prepared"; }
            activate_local_api_ssh() {
                [[ $# == 0 ]]
                cat > "$HOME_TEST/received"
            }
            install_and_activate_local_api "$HOME_TEST"
        '''], input=f"yes\n2147483648\n2040\n{fake_hash}\n" if proceed else "no\n",
        cwd=ROOT, env=os.environ | {"HOME_TEST": str(tmp_path)}, capture_output=True, text=True, check=True,
    )
    assert fake_hash not in result.stdout + result.stderr
    assert (tmp_path / "prepared").exists() is proceed
    if proceed:
        assert (tmp_path / "received").read_text() == f"2040\n{fake_hash}\n"
    else:
        assert "Cancelled" in result.stdout
        assert not (tmp_path / "received").exists()


def test_default_setup_asks_only_for_token_and_owner():
    env = os.environ | {"FILE_LINK_BASE_URL": "http://203.0.113.9:2526"}
    result = subprocess.run(
        ["bash", "-euc", r'''
            source deploy/configure.sh
            choose_setup_mode
            configure_default
            printf '%s|%s|%s|%s|%s|%s|%s|%s\n' "$SETUP_MODE" "$ADMIN_IDS" \
                "$API_MODE" "$TELEGRAM_API_ID" "$MIRROR_ENABLED" \
                "$MIRROR_BIND" "$FILE_LINK_BASE_URL" "$ALLOWED_USER_IDS"
        '''], input="1\n123456:abcdefghijklmnopqrstuvwxyzABCDE\n53197311\n",
        cwd=ROOT, env=env, capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == (
        "default|53197311|install|2040|yes|0.0.0.0|http://203.0.113.9:2526|"
    )
    assert "Default mode" in result.stdout


def test_default_setup_reuses_an_existing_local_api():
    env = os.environ | {
        "FILE_LINK_BASE_URL": "http://203.0.113.9:2526",
        "EXISTING_LOCAL_API_URL": "http://127.0.0.9:8081",
    }
    result = subprocess.run(
        ["bash", "-euc", r'''
            source deploy/configure.sh
            choose_setup_mode
            configure_default
            printf '%s|%s\n' "$API_MODE" "$TELEGRAM_API_URL"
        '''], input="1\n123456:abcdefghijklmnopqrstuvwxyzABCDE\n\n",
        cwd=ROOT, env=env, capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "existing|http://127.0.0.9:8081"


def test_advanced_mode_selection_is_kept():
    result = subprocess.run(
        ["bash", "-euc", "source deploy/configure.sh; choose_setup_mode; printf '%s\\n' \"$SETUP_MODE\""],
        input="2\n", cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "advanced"
