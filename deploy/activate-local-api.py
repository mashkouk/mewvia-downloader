"""One fixed cloud-to-local migration, invoked by the installer-owned path unit."""

import json
import fcntl
import os
import pwd
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

DATA = Path("/var/lib/mewvia-downloader")
STATE = Path("/var/lib/mewvia-api-activation")
CONFIG = Path("/etc/mewvia-downloader")
ENV = Path("/opt/mewvia-downloader/.env")
DROPIN = Path("/etc/systemd/system/mewvia-downloader.service.d/50-local-api.conf")
BOT = "mewvia-downloader.service"
API = "telegram-bot-api.service"
LOCAL = "http://127.0.0.2:8081"
LOCK = "/run/lock/mewvia-downloader-install.lock"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def call(endpoint, token, method):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    req = Request(f"{endpoint}/bot{token}/{method}", data=b"", method="POST")
    with opener.open(req, timeout=7) as response:
        data = json.loads(response.read(16384))
    if data.get("ok") is not True:
        raise RuntimeError("Telegram rejected the request")
    return data["result"]


def ctl(*args):
    subprocess.run(["/usr/bin/systemctl", *args], check=True, timeout=20,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def atomic(path, text, mode=0o600, group=0):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchown(stream.fileno(), 0, group)
            os.fchmod(stream.fileno(), mode)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def status(value):
    atomic(STATE / "status", value + "\n", 0o644)


def read_pending():
    # The bot controls this directory: read one small regular file and never follow links.
    fd = os.open(DATA / "bot-api-pending.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != pwd.getpwnam("mewvia-downloader").pw_uid
                or meta.st_nlink != 1 or stat.S_IMODE(meta.st_mode) != 0o600 or meta.st_size > 256):
            raise ValueError("Unsafe credentials file")
        obj = json.loads(stream.read(257))
    if not isinstance(obj, dict) or set(obj) != {"api_id", "api_hash"}:
        raise ValueError("Invalid credentials")
    ident, secret = obj["api_id"], obj["api_hash"]
    return validate_credentials(ident, secret)


def validate_credentials(ident, secret):
    if type(ident) is not int or not 0 < ident <= 2147483647 or not isinstance(secret, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", secret):
        raise ValueError("Invalid credentials")
    return ident, secret


def read_ssh_credentials(stream):
    ident, secret = (stream.readline(64).rstrip("\n") for _ in range(2))
    if not re.fullmatch(r"[1-9][0-9]{0,9}", ident) or stream.read(1):
        raise ValueError("Invalid credentials")
    return validate_credentials(int(ident), secret)


def listener_ready():
    for _ in range(25):
        try:
            with socket.create_connection(("127.0.0.2", 8081), timeout=0.3):
                return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("Bot API listener not ready")


def migrate(credentials=None):
    meta = ENV.lstat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
        raise ValueError("Unsafe environment file")
    env = ENV.read_text()
    bases = re.findall(r"(?m)^TELEGRAM_API_URL=(.*)$", env)
    token = re.findall(r"(?m)^BOT_TOKEN=([0-9]+:[A-Za-z0-9_-]{20,})$", env)
    if len(token) != 1 or bases not in ([""], [LOCAL]):
        raise ValueError("Unsupported installation")
    marker = STATE / "cloud-logged-out"
    was_cut_over = marker.is_file() or bases == [LOCAL]
    if credentials is not None or not was_cut_over or (DATA / "bot-api-pending.json").exists():
        ident, secret = credentials if credentials is not None else read_pending()
        atomic(CONFIG / "local-api.env", f"TELEGRAM_API_ID={ident}\nTELEGRAM_API_HASH={secret}\n")
    status("working")
    stopped = False
    crossing = was_cut_over
    try:
        ctl("stop", BOT)
        stopped = True
        ctl("start", API)
        listener_ready()
        if not crossing:
            if call("https://api.telegram.org", token[0], "logOut") is not True:
                raise RuntimeError("Cloud logout did not succeed")
            crossing = True
            atomic(marker, "1\n")
        atomic(DROPIN, "[Unit]\nRequires=telegram-bot-api.service\nAfter=telegram-bot-api.service\n\n"
                       "[Service]\nSupplementaryGroups=mewvia-tgapi\nReadWritePaths=/var/lib/mewvia-tgapi\n", 0o644)
        local_env = re.sub(r"(?m)^TELEGRAM_API_URL=$", f"TELEGRAM_API_URL={LOCAL}", env)
        atomic(ENV, local_env, 0o640, meta.st_gid)
        ctl("daemon-reload")
        expected_id = int(token[0].split(":", 1)[0])
        if call(LOCAL, token[0], "getMe").get("id") != expected_id:
            raise RuntimeError("Local Bot API did not return the expected bot")
        ctl("start", BOT)
        stopped = False
        status("active")
        (DATA / "bot-api-pending.json").unlink(missing_ok=True)
    except Exception:
        if stopped and not crossing:
            try:
                ctl("stop", API)
            finally:
                ctl("start", BOT)
        elif stopped and (bases == [LOCAL] or f"TELEGRAM_API_URL={LOCAL}" in ENV.read_text()):
            ctl("start", BOT)  # Never fall back to cloud after a confirmed logout.
        raise


def main(retry=False, credentials=None):
    request = DATA / "bot-api-activate"
    try:
        request.unlink()
    except FileNotFoundError:
        if not retry:
            return
    try:
        if (STATE / "status").read_text().strip() != "active":
            migrate(credentials)
    except Exception as error:
        status("failed")
        print(f"Bot API activation failed ({type(error).__name__}); no secrets logged.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    if sys.argv[1:] == ["--ssh"]:
        # install.sh already holds this exact lock via inherited fd 9.
        try:
            if os.geteuid() != 0 or not os.path.samestat(os.fstat(9), os.stat(LOCK)):
                raise ValueError("Expected installer lock")
            fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
            credentials = read_ssh_credentials(sys.stdin)
        except (OSError, ValueError):
            raise SystemExit("Open option 10 from the SSH installer and enter a valid API ID and Hash.") from None
        main(retry=True, credentials=credentials)
    elif sys.argv[1:] in ([], ["--retry"]):
        with open(LOCK, "a", encoding="ascii") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            main(retry=sys.argv[1:] == ["--retry"])
    else:
        raise SystemExit(2)
