"""節點控制台 · Web 控制平面

讀取 config/nodes.json，即時探測各節點 JMeter RMI 埠判斷在線狀態，
並透過 SSH 觸發 deploy/setup-node.sh 完成一鍵部署。
支援金鑰認證與密碼認證（密碼以 WEB_TOKEN 派生金鑰加密存放）。

啟動：
    python -m uvicorn web.app:app --host 0.0.0.0 --port 8080
或：
    python web/app.py
"""
from __future__ import annotations

import asyncio
import base64
import csv

import paramiko
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:  # 以 python -m uvicorn web.app:app 啟動時
    from web import report as report_mod
except ImportError:  # 以 python web/app.py 啟動時
    import report as report_mod

try:
    from core import proxy as proxy_mod
except ImportError:
    proxy_mod = None

# ---------------------------------------------------------------- 路徑與設定

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
CONFIG_FILE = PROJECT_DIR / "config" / "nodes.json"
TARGETS_FILE = PROJECT_DIR / "config" / "targets.json"
PLANS_DIR = PROJECT_DIR / "plans"
CRED_FILE = PROJECT_DIR / "config" / "credentials.json"
USERS_FILE = PROJECT_DIR / "config" / "users.json"
GEO_CACHE_FILE = PROJECT_DIR / "config" / "geo_cache.json"
PROXIES_FILE = PROJECT_DIR / "config" / "proxies.txt"
DEPLOY_DIR = PROJECT_DIR / "deploy"
STATIC_DIR = BASE_DIR / "static"
LOG_DIR = PROJECT_DIR / "results" / "deploys"
AUDIT_FILE = PROJECT_DIR / "audit.log"

SSH_USER = os.getenv("SSH_USER", "root")
SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "ConnectTimeout=8",
]
PROBE_INTERVAL = 5.0        # 秒，RMI 埠探測間隔
SSH_PROBE_INTERVAL = 20.0   # 秒，SSH 埠探測間隔
HISTORY_LEN = 40            # 延遲走勢保留點數


def _load_dotenv() -> None:
    """輕量讀取 .env，避免額外依賴。"""
    env_file = PROJECT_DIR / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv()

# 給「開服機器人」呼叫用的共用權杖；與 WEB_TOKEN 分開，外流時可單獨更換。
# 必須在 _load_dotenv() 之後讀取，否則從 .env 拿不到值。
HOOK_TOKEN = os.getenv("HOOK_TOKEN", "").strip()


def load_token() -> str:
    token = os.getenv("WEB_TOKEN", "").strip()
    if token:
        return token
    token_file = PROJECT_DIR / ".web_token"
    if token_file.exists():
        saved = token_file.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    token = uuid.uuid4().hex[:24]
    try:
        token_file.write_text(token, encoding="utf-8")
        token_file.chmod(0o600)
    except Exception:
        pass
    print(f"[web] 未設定 WEB_TOKEN，已生成臨時權杖：{token}")
    print(f"[web] 建議寫入 .env：WEB_TOKEN={token}")
    return token


WEB_TOKEN = load_token()

PBKDF2_ITERATIONS = 310_000
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,31}$")
VALID_ROLES = ("admin", "operator", "viewer")
ALL_PERMISSIONS = ("status", "nodes", "targets", "reports", "bot", "deploy")
DEFAULT_PERMISSIONS = {
    "admin": list(ALL_PERMISSIONS),
    "operator": list(ALL_PERMISSIONS),
    "viewer": ["status", "nodes"],
}
SESSION_TTL_DEFAULT = 60 * 60 * 12
SESSION_TTL_REMEMBER = 60 * 60 * 24 * 7
_LOGIN_FAILS: dict[str, deque[float]] = {}


def normalize_permissions(role: str, raw: Optional[list[str]]) -> list[str]:
    if role == "admin":
        return list(ALL_PERMISSIONS)
    if raw is None:
        return list(DEFAULT_PERMISSIONS.get(role, ["status"]))
    allowed = set(str(p).strip() for p in raw)
    return [p for p in ALL_PERMISSIONS if p in allowed]


def effective_permissions(rec: dict) -> list[str]:
    return normalize_permissions(rec.get("role", "operator"), rec.get("permissions"))


def has_perm(user: dict, perm: str, write: bool = False) -> bool:
    role = user.get("role", "operator")
    if role == "admin":
        return True
    if write and role == "viewer":
        return False
    return perm in effective_permissions(user)


def require_perm(perm: str, write: bool = False):
    def _dep(request: Request) -> dict:
        user = require_auth(request)
        if not has_perm(user, perm, write=write):
            detail = (
                "權限不足，查看者無法執行操作"
                if write and user.get("role") == "viewer"
                else "權限不足，無法存取此功能"
            )
            raise HTTPException(status_code=403, detail=detail)
        return user
    return _dep


def _bot_public_for_user(bot_data: dict, user: dict) -> dict:
    if user.get("role") == "viewer":
        return {
            "service": bot_data.get("service", "inactive"),
            "configured": bool(bot_data.get("configured", False)),
            "commands": bot_data.get("commands", []),
            "log": bot_data.get("log", ""),
            "readonly": True,
        }
    return {**bot_data, "readonly": False}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iters_s, salt_hex, dk_hex = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except Exception:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return hmac.compare_digest(actual, expected)


def validate_username(raw: str) -> str:
    username = (raw or "").strip().lower()
    if not ACCOUNT_RE.match(username):
        raise HTTPException(
            status_code=400,
            detail="帳號需為 2~32 字元英數字、點、底線或連字號，且須以英數字開頭",
        )
    return username


def validate_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < 8:
        raise HTTPException(status_code=400, detail="密碼長度至少需要 8 個字元")
    if len(password) > 128:
        raise HTTPException(status_code=400, detail="密碼不可超過 128 個字元")
    return password


def load_users() -> dict:
    if not USERS_FILE.exists():
        return {"version": 1, "users": {}}
    try:
        data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
            return {"version": 1, "users": {}}
        data.setdefault("version", 1)
        return data
    except Exception:
        return {"version": 1, "users": {}}


def save_users(data: dict) -> None:
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = USERS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(USERS_FILE)
    try:
        USERS_FILE.chmod(0o600)
    except Exception:
        pass


def _user_public(username: str, rec: dict) -> dict:
    role = rec.get("role", "operator")
    return {
        "username": username,
        "display_name": rec.get("display_name") or username,
        "role": role,
        "enabled": bool(rec.get("enabled", True)),
        "permissions": effective_permissions(rec),
        "can_operate": role in ("admin", "operator"),
        "created_at": rec.get("created_at", ""),
        "updated_at": rec.get("updated_at", ""),
        "last_login_at": rec.get("last_login_at", ""),
        "last_login_ip": rec.get("last_login_ip", ""),
    }


def _count_enabled_admins(users: dict) -> int:
    return sum(
        1 for rec in users.values()
        if rec.get("role") == "admin" and rec.get("enabled", True)
    )


def _seed_admin_from_env() -> None:
    store = load_users()
    if store["users"]:
        return
    env_user = os.getenv("WEB_ADMIN_USER", "").strip()
    env_pass = os.getenv("WEB_ADMIN_PASS", "").strip()
    if not env_user or not env_pass:
        return
    try:
        username = validate_username(env_user)
        validate_password(env_pass)
    except HTTPException as exc:
        print(f"[web] WEB_ADMIN_USER / WEB_ADMIN_PASS 格式無效，略過自動建立：{exc.detail}")
        return
    now = datetime.now().isoformat(timespec="seconds")
    store["users"][username] = {
        "display_name": "系統管理員",
        "role": "admin",
        "enabled": True,
        "permissions": list(ALL_PERMISSIONS),
        "password_hash": hash_password(env_pass),
        "token_version": 1,
        "created_at": now,
        "updated_at": now,
        "last_login_at": "",
        "last_login_ip": "",
    }
    save_users(store)
    print(f"[web] 已依環境變數建立初始管理員帳號：{username}")


_seed_admin_from_env()


def _sign_session(payload_b64: str) -> str:
    return hmac.new(
        WEB_TOKEN.encode("utf-8"),
        b"lw-sess:" + payload_b64.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def make_session_cookie(username: str, token_version: int, ttl: int) -> str:
    payload = {"u": username, "v": int(token_version), "exp": int(time.time()) + ttl}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{payload_b64}.{_sign_session(payload_b64)}"


def _set_session_cookie(response: JSONResponse, username: str, token_version: int, remember: bool = False) -> None:
    ttl = SESSION_TTL_REMEMBER if remember else SESSION_TTL_DEFAULT
    response.set_cookie(
        "lw_session",
        make_session_cookie(username, token_version, ttl),
        httponly=True,
        samesite="lax",
        max_age=ttl,
        path="/",
    )


def current_user(request: Request) -> Optional[dict]:
    cookie = request.cookies.get("lw_session", "")
    if not cookie or "." not in cookie:
        return None
    payload_b64, sig = cookie.split(".", 1)
    if not payload_b64 or not sig or not hmac.compare_digest(sig, _sign_session(payload_b64)):
        return None
    try:
        pad = "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + pad).decode("utf-8"))
        username = str(payload.get("u", "")).strip().lower()
        ver = int(payload.get("v", 0))
        exp = int(payload.get("exp", 0))
    except Exception:
        return None
    if not username or exp < int(time.time()):
        return None
    rec = load_users().get("users", {}).get(username)
    if not rec or not rec.get("enabled", True):
        return None
    if int(rec.get("token_version", 1)) != ver:
        return None
    return {**rec, "username": username}


def is_authed(request: Request) -> bool:
    return current_user(request) is not None


def require_auth(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登入")
    return user


def require_admin(request: Request) -> dict:
    user = require_auth(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="僅管理員可執行此操作")
    return user


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "-"


def _check_rate_limit(ip: str) -> None:
    now = time.time()
    q = _LOGIN_FAILS.get(ip)
    if not q:
        return
    while q and now - q[0] > 300:
        q.popleft()
    if len(q) >= 8:
        raise HTTPException(status_code=429, detail="嘗試次數過多，請 5 分鐘後再試")


def _record_login_fail(ip: str) -> None:
    now = time.time()
    q = _LOGIN_FAILS.setdefault(ip, deque())
    while q and now - q[0] > 300:
        q.popleft()
    q.append(now)


def _clear_login_fail(ip: str) -> None:
    _LOGIN_FAILS.pop(ip, None)


def audit(action: str, who: str, detail: str) -> None:
    line = f"{datetime.now().isoformat(timespec='seconds')} WEB {action:<8} {who} {detail}\n"
    try:
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


# ---------------------------------------------------------------- 設定讀寫

def load_config() -> dict:
    if not CONFIG_FILE.exists():
        return {"nodes": {}}
    with open(CONFIG_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_config(data: dict) -> None:
    tmp = CONFIG_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(CONFIG_FILE)


def load_targets() -> dict:
    if not TARGETS_FILE.exists():
        return {"limits": {"global_max_threads": 5000, "global_max_duration": 100000},
                "targets": {}}
    with open(TARGETS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("targets", {})
    data.setdefault("limits", {"global_max_threads": 5000, "global_max_duration": 100000})
    return data


def save_targets(data: dict) -> None:
    tmp = TARGETS_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(TARGETS_FILE)


# ---------------------------------------------------------------- 節點憑證
# 密碼以 WEB_TOKEN 派生金鑰加密存放：拿到檔案但沒有權杖無法解開。
# 換掉 WEB_TOKEN 會使既有密碼失效，需重新輸入一次。

def _fernet():
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(WEB_TOKEN.encode()).digest())
    return Fernet(key)


def load_creds() -> dict:
    if not CRED_FILE.exists():
        return {}
    try:
        return json.loads(CRED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_creds(data: dict) -> None:
    CRED_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CRED_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CRED_FILE)
    try:
        CRED_FILE.chmod(0o600)
    except Exception:
        pass


def store_cred(key: str, user: str, password: str = "", private_key: str = "") -> None:
    """存放節點憑證。password 或 private_key 至少給一個。"""
    data = load_creds()
    entry = {"user": user}
    if password:
        entry["password"] = _fernet().encrypt(password.encode()).decode()
    if private_key:
        entry["private_key"] = _fernet().encrypt(private_key.encode()).decode()
    data[key] = entry
    save_creds(data)


def update_cred_user(key: str, user: str) -> None:
    data = load_creds()
    if key in data:
        data[key]["user"] = user
        save_creds(data)


def drop_cred(key: str) -> None:
    data = load_creds()
    if data.pop(key, None) is not None:
        save_creds(data)


def get_cred(key: str) -> Optional[dict]:
    item = load_creds().get(key)
    if not item:
        return None
    try:
        cred = {"user": item.get("user", "root"), "password": "", "private_key": ""}
        if item.get("password"):
            cred["password"] = _fernet().decrypt(item["password"].encode()).decode()
        if item.get("private_key"):
            cred["private_key"] = _fernet().decrypt(item["private_key"].encode()).decode()
        return cred
    except Exception:
        return None


# ---------------------------------------------------------------- Discord 設定

ENV_FILE = PROJECT_DIR / ".env"
ADMINS_FILE = PROJECT_DIR / "config" / "admins.json"
BOT_UNIT = "loadtest-bot"
BOT_LOG = PROJECT_DIR / "logs" / "bot.log"


def read_admins() -> list[str]:
    try:
        data = json.loads(ADMINS_FILE.read_text(encoding="utf-8"))
        return [str(x).strip() for x in data.get("admins", []) if str(x).strip().isdigit()]
    except Exception:
        return []


def write_admins(ids: list[str]) -> None:
    ADMINS_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"_comment": "Discord 使用者 ID，可用 /start 與其他指令；OWNER 不需列在這裡",
               "admins": ids}
    tmp = ADMINS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ADMINS_FILE)
    try:
        ADMINS_FILE.chmod(0o640)
    except Exception:
        pass

SLASH_COMMANDS = [
    ("/start key threads", "對已定義目標發起壓測：目標 併發（OWNER 與授權管理員）"),
    ("/stepped key 50,100,200", "對已定義目標做階梯壓測，找出容量拐點"),
    ("/start … nodes: proxy:", "只指定部分節點，或走代理池模擬多來源 IP"),
    ("/target add", "提交壓測目標，產生所有權驗證 token"),
    ("/target verify", "驗證目標的域名所有權"),
    ("/target approve", "OWNER 核准目標並設定併發上限"),
    ("/target suspend", "OWNER 立即暫停目標"),
    ("/target list", "列出所有目標與授權狀態"),
    ("/loadtest", "對已核准目標發起分散式壓測"),
    ("/nodes", "檢查各節點連線狀態"),
    ("/abort", "中止正在執行的壓測"),
]


def read_env() -> dict:
    data: dict[str, str] = {}
    if not ENV_FILE.exists():
        return data
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        data[key.strip()] = value.strip()
    return data


def write_env(updates: dict) -> None:
    """只更新指定鍵，保留註解與原有順序。"""
    lines = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    seen = set()
    output = []
    for line in lines:
        text = line.strip()
        if text and not text.startswith("#") and "=" in text:
            key = text.partition("=")[0].strip()
            if key in updates:
                output.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        output.append(line)
    for key, value in updates.items():
        if key not in seen:
            output.append(f"{key}={value}")
    ENV_FILE.write_text("\n".join(output).rstrip("\n") + "\n", encoding="utf-8")
    try:
        ENV_FILE.chmod(0o600)
    except Exception:
        pass


def mask_secret(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) <= 12:
        return "已設定"
    return f"{value[:6]}…{value[-4:]}"


def systemctl_bot(action: str) -> tuple[int, str]:
    if action in ("start", "stop", "restart"):
        cmd = ["sudo", "-n", "systemctl", action, BOT_UNIT]
    else:
        cmd = ["systemctl", action, BOT_UNIT]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=30)
    except FileNotFoundError:
        return 127, "systemctl 不存在"
    except Exception as exc:
        return 1, str(exc)
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()
    return proc.returncode, text


def tail_log(path: Path, lines: int = 25) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            data = handle.read().decode("utf-8", "replace")
        return "\n".join(data.splitlines()[-lines:])
    except Exception:
        return ""


def bot_status() -> dict:
    env = read_env()
    token = env.get("DISCORD_TOKEN", "").strip()
    _rc, state = systemctl_bot("is-active")
    service = (state.splitlines()[0].strip() if state else "") or "unknown"
    if service not in ("active", "inactive", "failed", "activating", "deactivating", "unknown"):
        service = "unknown"
    return {
        "service": service,
        "configured": bool(token),
        "token_hint": mask_secret(token),
        "owner_id": env.get("OWNER_ID", ""),
        "staff_ids": env.get("STAFF_IDS", ""),
        "guild_id": env.get("GUILD_ID", ""),
        "admins": read_admins(),
        "log": tail_log(BOT_LOG, 25),
        "commands": [{"cmd": c, "desc": d} for c, d in SLASH_COMMANDS],
    }


def _discord_me(token: str) -> dict:
    """直接向 Discord 驗證 Token，回傳 Bot 身分或明確錯誤。"""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        "https://discord.com/api/v10/users/@me",
        headers={
            "Authorization": f"Bot {token}",
            "User-Agent": "DiscordBot (loadtest-console, 1.0)",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
            return {
                "ok": True,
                "username": data.get("username", ""),
                "id": data.get("id", ""),
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return {"ok": False, "error": "Token 無效或已被重置（401）"}
        if exc.code == 429:
            return {"ok": False, "error": "請求過於頻繁，請稍後再試（429）"}
        return {"ok": False, "error": f"Discord 回應 {exc.code}"}
    except Exception as exc:
        return {"ok": False, "error": f"無法連線 Discord：{exc}"}


def append_bot_log_marker(action: str) -> None:
    """在日誌插入分隔線，避免舊的錯誤輸出被誤認為本次執行。"""
    try:
        BOT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(BOT_LOG, "a", encoding="utf-8") as handle:
            handle.write(
                f"\n===== {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {action} =====\n"
            )
    except Exception:
        pass


# ---------------------------------------------------------------- 壓測狀態
# bot.py 執行壓測時會把狀態寫進 results/loadtest-status.json

LOADTEST_STATUS = PROJECT_DIR / "results" / "loadtest-status.json"


def loadtest_status() -> dict:
    if not LOADTEST_STATUS.exists():
        return {"state": "idle"}
    try:
        data = json.loads(LOADTEST_STATUS.read_text(encoding="utf-8"))
    except Exception:
        return {"state": "idle"}

    now = time.time()
    started = float(data.get("started_ts") or 0)
    duration = int(data.get("duration") or 0)
    elapsed = int(now - started) if started else int(data.get("elapsed") or 0)
    state = data.get("state") or "idle"

    # 機器人掛掉時檔案會停在 running，超過時長太多就視為狀態不明
    if state == "running" and duration and elapsed > duration + 120:
        state = "stale"

    data["state"] = state
    data["elapsed"] = max(0, elapsed)
    data["duration"] = duration
    data["remaining"] = max(0, duration - elapsed) if duration else 0
    data["progress"] = min(100, round(elapsed / duration * 100)) if duration else 0
    data["age"] = int(now - started) if started else None
    return data


def _run_text(cmd: list[str], timeout: float = 10) -> str:
    """執行指令並以容錯方式解碼（Windows 中文主機常回 GBK）。"""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except Exception:
        return ""
    raw = (proc.stdout or b"") + (proc.stderr or b"")
    for encoding in ("utf-8", "cp950", "cp936", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def detect_master_ip() -> str:
    env_ip = os.getenv("MASTER_IP", "").strip()
    if env_ip:
        return env_ip
    if os.name != "nt":
        parts = _run_text(["hostname", "-I"], timeout=5).split()
        if parts:
            return parts[0]
    try:
        return socket.gethostbyname(socket.gethostname())
    except Exception:
        return "127.0.0.1"


MASTER_IP = detect_master_ip()
_JMETER_CACHE: dict[str, str] = {}


def jmeter_version() -> str:
    if "v" in _JMETER_CACHE:
        return _JMETER_CACHE["v"]
    binary = os.getenv("JMETER_BIN", "jmeter")
    ver = "未安裝"
    text = _run_text([binary, "-v"], timeout=25)
    match = re.search(r"(\d+\.\d+\.\d+)", text)
    if match:
        ver = match.group(1)
    _JMETER_CACHE["v"] = ver
    return ver


# ---------------------------------------------------------------- 節點狀態

class NodeState:
    __slots__ = ("online", "latency", "ssh_ok", "checked", "history", "error")

    def __init__(self) -> None:
        self.online = False
        self.latency: Optional[float] = None
        self.ssh_ok = False
        self.checked = 0.0
        self.history: deque = deque(maxlen=HISTORY_LEN)
        self.error: str = ""


STATE: dict[str, NodeState] = {}


def state_of(key: str) -> NodeState:
    if key not in STATE:
        STATE[key] = NodeState()
    return STATE[key]


async def tcp_probe(host: str, port: int, timeout: float = 3.0) -> tuple[bool, float]:
    started = time.perf_counter()
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout
        )
        elapsed = (time.perf_counter() - started) * 1000
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True, round(elapsed, 1)
    except Exception:
        return False, 0.0


async def probe_node(key: str, cfg: dict) -> None:
    st = state_of(key)
    ok, latency = await tcp_probe(cfg["host"], int(cfg.get("port", 1099)))
    st.online = ok
    st.latency = latency if ok else None
    st.checked = time.time()
    st.history.append(latency if ok else None)
    if not ok:
        st.error = "RMI 埠無回應"


async def probe_ssh(key: str, cfg: dict) -> None:
    ok, _ = await tcp_probe(cfg["host"], int(cfg.get("ssh_port", 22)), timeout=4.0)
    state_of(key).ssh_ok = ok


async def monitor_loop() -> None:
    tick = 0
    while True:
        try:
            nodes = load_config().get("nodes", {})
            for key in list(STATE):
                if key not in nodes:
                    STATE.pop(key, None)
            tasks = [
                asyncio.create_task(probe_node(key, cfg))
                for key, cfg in nodes.items()
            ]
            if tick % max(1, int(SSH_PROBE_INTERVAL / PROBE_INTERVAL)) == 0:
                tasks += [
                    asyncio.create_task(probe_ssh(key, cfg))
                    for key, cfg in nodes.items()
                ]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            tick += 1
        except Exception as exc:  # 監控迴圈不能因單次錯誤退出
            print(f"[monitor] {exc}")
        await asyncio.sleep(PROBE_INTERVAL)


# ---------------------------------------------------------------- 部署任務

class Job:
    def __init__(self, kind: str, title: str, keys: list[str]) -> None:
        self.id = uuid.uuid4().hex[:8]
        self.kind = kind
        self.title = title
        self.keys = keys
        self.status = "running"          # running | success | failed | cancelled
        self.started = time.time()
        self.ended: Optional[float] = None
        self.lines: deque = deque(maxlen=4000)
        self.subs: set[asyncio.Queue] = set()
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.cancel_flag = False
        self.nodes = {k: "等待中" for k in keys}

    def log(self, text: str, level: str = "info") -> None:
        entry = {
            "t": time.strftime("%H:%M:%S"),
            "level": level,
            "text": text,
        }
        self.lines.append(entry)
        for queue in list(self.subs):
            try:
                queue.put_nowait(entry)
            except asyncio.QueueFull:
                pass

    def set_node(self, key: str, status: str) -> None:
        self.nodes[key] = status

    def finish(self, status: str) -> None:
        self.status = status
        self.ended = time.time()
        for queue in list(self.subs):
            try:
                queue.put_nowait({"end": True})
            except asyncio.QueueFull:
                pass

    def summary(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "started": self.started,
            "ended": self.ended,
            "nodes": self.nodes,
        }


JOBS: dict[str, Job] = {}
CURRENT: dict[str, Optional[Job]] = {"job": None, "last": None}


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _clean(text: str) -> str:
    """移除 shell 腳本輸出的 ANSI 色碼。"""
    return ANSI_RE.sub("", text)


def _classify(line: str) -> str:
    low = line.lower()
    if "[fail]" in low or "error" in low or "denied" in low:
        return "err"
    if "[warn]" in low:
        return "warn"
    if "[ ok ]" in low or "完成" in line:
        return "ok"
    return "info"


async def stream_cmd(job: Job, cmd: list[str], timeout: float = 1800) -> int:
    job.log("$ " + " ".join(cmd), "cmd")
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        job.log(f"找不到指令：{cmd[0]}，請確認已安裝", "err")
        return 127
    except Exception as exc:
        job.log(f"啟動失敗：{exc}", "err")
        return 1

    job.proc = proc
    deadline = time.time() + timeout
    try:
        assert proc.stdout is not None
        while True:
            if job.cancel_flag:
                job.log("使用者中止，終止子程序", "warn")
                proc.kill()
                break
            if time.time() > deadline:
                job.log("指令逾時，已強制終止", "err")
                proc.kill()
                break
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), 1.0)
            except asyncio.TimeoutError:
                continue
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                job.log(_clean(line), _classify(line))
        return await proc.wait()
    finally:
        job.proc = None


def _kill_remote(host: str, port: int, user: str, password: str) -> None:
    """中止部署時清掉遠端殘留腳本與下載，否則它會在背景繼續跑。"""
    try:
        import paramiko

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(host, port=port, username=user, password=password,
                       timeout=10, allow_agent=False, look_for_keys=False)
        client.exec_command(
            "pkill -f setup-node.sh 2>/dev/null; "
            "pkill -f 'apache-jmeter-5.6.3.tgz' 2>/dev/null; true",
            timeout=10,
        )
        time.sleep(1)
        client.close()
    except Exception:
        pass


def _deploy_blocking(job: Job, emit, host: str, ssh_port: int, user: str,
                     password: str, master_ip: str, name: str,
                     private_key: str = "") -> bool:
    """以金鑰或密碼認證部署單一節點（阻塞，需在執行緒中呼叫）。"""
    import io

    import paramiko

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        auth_kw = {}
        if private_key:
            emit(f"$ ssh {user}@{host}:{ssh_port}（金鑰認證）", "cmd")
            auth_kw["pkey"] = paramiko.Ed25519Key.from_private_key(io.StringIO(private_key))
        else:
            emit(f"$ ssh {user}@{host}:{ssh_port}（密碼認證）", "cmd")
            auth_kw["password"] = password
        client.connect(
            host, port=ssh_port, username=user,
            timeout=20, banner_timeout=20, auth_timeout=20,
            allow_agent=False, look_for_keys=False,
            **auth_kw,
        )
        emit("SSH 認證成功", "ok")

        sftp = client.open_sftp()
        sftp.put(str(DEPLOY_DIR / "setup-node.sh"), "/tmp/setup-node.sh")
        sftp.close()
        emit("已上傳 setup-node.sh", "ok")

        prefix = "bash" if user == "root" else "sudo -S -p '' bash"
        remote = (
            f"chmod +x /tmp/setup-node.sh && "
            f"{prefix} /tmp/setup-node.sh {master_ip} {host} {name} 2>&1"
        )
        emit(f"$ {remote}", "cmd")
        stdin, stdout, stderr = client.exec_command(remote, timeout=1800, get_pty=False)
        if user != "root":
            stdin.write(password + "\n")
            stdin.flush()

        channel = stdout.channel
        channel.settimeout(5.0)
        buffer = b""
        idle = 0
        while True:
            if job.cancel_flag:
                emit("使用者中止，終止遠端程序", "warn")
                _kill_remote(host, ssh_port, user, password)
                return False
            try:
                chunk = channel.recv(4096)
            except socket.timeout:
                idle += 5
                if idle % 30 == 0:
                    emit(f"… 仍在執行（已 {idle} 秒無新輸出，下載或編譯可能較久）", "info")
                continue
            except Exception:
                break
            if not chunk:
                break
            idle = 0
            buffer += chunk
            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                line = raw.decode("utf-8", "replace").rstrip("\r")
                if line.strip():
                    emit(_clean(line), _classify(line))

        if buffer.strip():
            emit(_clean(buffer.decode("utf-8", "replace")), "info")

        rc = channel.recv_exit_status()
        if rc != 0:
            err = stderr.read().decode("utf-8", "replace").strip()
            if err:
                emit(err, "err")
            emit(f"遠端腳本結束碼 {rc}", "err")
            return False
        return True
    except paramiko.AuthenticationException:
        emit("SSH 認證失敗：帳號或密碼錯誤", "err")
        return False
    except Exception as exc:
        emit(f"部署失敗：{exc}", "err")
        return False
    finally:
        try:
            client.close()
        except Exception:
            pass


async def deploy_one(job: Job, key: str, cfg: dict, master_ip: str) -> bool:
    host = cfg["host"]
    target = f"{SSH_USER}@{host}"
    job.log(f"── 節點 {key} ({host}) ──", "info")
    job.set_node(key, "連線檢查中")

    cred = get_cred(key)
    if cred:
        job.set_node(key, "部署中（密碼）")
        loop = asyncio.get_running_loop()

        def emit(text: str, level: str = "info") -> None:
            loop.call_soon_threadsafe(job.log, text, level)

        ok = await asyncio.to_thread(
            _deploy_blocking, job, emit, host, int(cfg.get("ssh_port", 22)),
            cred["user"], cred.get("password", ""), master_ip, key,
            cred.get("private_key", ""),
        )
        if job.cancel_flag:
            job.set_node(key, "已中止")
            return False
        job.set_node(key, "完成" if ok else "失敗")
        if ok:
            job.log(f"節點 {key} 部署完成", "ok")
        return ok

    if not shutil.which("ssh"):
        job.log("本機找不到 ssh 指令，無法遠端部署", "err")
        job.set_node(key, "失敗：無 ssh")
        return False

    rc = await stream_cmd(job, ["ssh", *SSH_OPTS, target, "true"], timeout=30)
    if rc != 0:
        job.log("SSH 連線失敗：請確認金鑰免密登入、節點 sshd 與防火牆", "err")
        job.set_node(key, "失敗：SSH 不通")
        return False

    job.set_node(key, "傳送腳本")
    rc = await stream_cmd(
        job,
        ["scp", *SSH_OPTS, "-q",
         str(DEPLOY_DIR / "setup-node.sh"), f"{target}:/tmp/setup-node.sh"],
        timeout=120,
    )
    if rc != 0:
        job.log("腳本傳送失敗", "err")
        job.set_node(key, "失敗：scp")
        return False

    job.set_node(key, "安裝中")
    remote = (
        f"chmod +x /tmp/setup-node.sh && "
        f"sudo -n bash /tmp/setup-node.sh {master_ip} {host} {key}"
    )
    rc = await stream_cmd(job, ["ssh", *SSH_OPTS, target, remote], timeout=1200)
    if job.cancel_flag:
        job.set_node(key, "已中止")
        return False
    if rc != 0:
        job.log(
            "部署失敗。若訊息含 'sudo: a password is required'，"
            "請在節點設定 NOPASSWD 或改用 root 帳號",
            "err",
        )
        job.set_node(key, "失敗")
        return False

    job.log(f"節點 {key} 部署完成", "ok")
    job.set_node(key, "完成")
    return True


# 執行緒上限的兩個係數，都可以用環境變數覆寫：
#   THREADS_PER_CORE  CPU 每核能帶幾條執行緒
#   THREADS_PER_GB    每 GB 記憶體能帶幾條（JMeter 的堆疊與取樣結果都吃記憶體）
# 實測參考：16 核 62G 跑 2400 條正常；4 核 8G 跑 600 條時引擎中途失去回應。
THREADS_PER_CORE = int(os.getenv("THREADS_PER_CORE", "150") or 150)
THREADS_PER_GB = int(os.getenv("THREADS_PER_GB", "80") or 80)


def _detect_specs_sync(host: str, port: int, user: str, password: str,
                       private_key: str) -> dict:
    """SSH 進節點讀 CPU 核數與記憶體。"""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs = {
        "hostname": host, "port": port, "username": user or "root",
        "timeout": 15, "banner_timeout": 15, "auth_timeout": 15,
        "allow_agent": False, "look_for_keys": False,
    }
    if private_key:
        import io as _io
        kwargs["pkey"] = paramiko.Ed25519Key.from_private_key(_io.StringIO(private_key))
    else:
        kwargs["password"] = password
    try:
        client.connect(**kwargs)
        _, out, _ = client.exec_command(
            "nproc; awk '/MemTotal/{printf \"%d\", $2/1024/1024}' /proc/meminfo", timeout=20
        )
        body = out.read().decode("utf-8", "replace").strip().splitlines()
        cores = int((body[0] or "0").strip() or 0) if body else 0
        mem = int(float(body[1])) if len(body) > 1 and body[1].strip() else 0
        return {"cores": cores, "memory_gb": mem}
    finally:
        client.close()


async def detect_node_specs(key: str, cfg: dict) -> None:
    """部署成功後依實際硬體設定執行緒上限。

    開服機器人送過來的 max_threads 是它自己 .env 裡的值（預設 600），
    跟機器實際有幾核無關。部署時機器就在手邊，直接問它最快也最準。
    """
    if cfg.get("threads_locked"):
        return
    cred = await asyncio.to_thread(get_cred, key) or {}
    try:
        spec = await asyncio.to_thread(
            _detect_specs_sync, cfg["host"], int(cfg.get("ssh_port", 22)),
            cred.get("user", "root"), cred.get("password", ""),
            cred.get("private_key", ""),
        )
    except Exception as exc:
        audit("NODE-SPEC-FAIL", key, f"{type(exc).__name__}: {exc}"[:120])
        return

    cores = int(spec.get("cores") or 0)
    if cores <= 0:
        return
    config = load_config()
    node = config.get("nodes", {}).get(key)
    if not node:
        return
    old = int(node.get("max_threads") or 0)
    mem = int(spec.get("memory_gb") or 0)
    node["cores"] = cores
    node["memory_gb"] = mem

    # 只按 CPU 算會出事：16 核 7G 這種不均衡的機器，2400 條執行緒會先把記憶體吃光。
    # 兩邊各算一次取小的，才是這台真正撐得住的量。
    by_cpu = cores * THREADS_PER_CORE
    by_mem = mem * THREADS_PER_GB if mem else by_cpu
    node["max_threads"] = max(200, min(by_cpu, by_mem))
    save_config(config)
    if old != node["max_threads"]:
        limit_by = "記憶體" if by_mem < by_cpu else "CPU"
        audit("NODE-SPEC", key,
              f"{cores} 核 / {mem}G，執行緒上限 {old} → {node['max_threads']}"
              f"（CPU {by_cpu} / 記憶體 {by_mem}，受限於{limit_by}）")


async def run_deploy(job: Job, keys: list[str], master_ip: str) -> None:
    ok = fail = 0
    try:
        for key in keys:
            if job.cancel_flag:
                break
            cfg = load_config().get("nodes", {}).get(key)
            if not cfg:
                job.log(f"節點 {key} 已不在設定檔中，略過", "warn")
                job.set_node(key, "略過")
                continue
            if await deploy_one(job, key, cfg, master_ip):
                ok += 1
                try:
                    await detect_node_specs(key, cfg)
                    node_now = load_config().get("nodes", {}).get(key) or {}
                    if node_now.get("cores"):
                        job.log(
                            f"偵測到 {node_now['cores']} 核 / {node_now.get('memory_gb', '?')}G，"
                            f"執行緒上限設為 {node_now.get('max_threads')}",
                            "ok",
                        )
                except Exception as exc:
                    job.log(f"規格偵測失敗（不影響部署）：{exc}", "warn")
            else:
                fail += 1

        job.log("", "info")
        if job.cancel_flag:
            job.log(f"任務已中止（成功 {ok} · 失敗 {fail}）", "warn")
            job.finish("cancelled")
        elif fail == 0:
            job.log(f"全部完成：成功 {ok} 台", "ok")
            job.finish("success")
        else:
            job.log(f"完成：成功 {ok} 台 · 失敗 {fail} 台", "err")
            job.finish("failed")
    except Exception as exc:
        job.log(f"任務異常：{exc}", "err")
        job.finish("failed")
    finally:
        CURRENT["job"] = None
        CURRENT["last"] = job
        # 部署完立刻重探一次，讓畫面狀態即時反映
        nodes = load_config().get("nodes", {})
        await asyncio.gather(
            *(probe_node(k, c) for k, c in nodes.items()), return_exceptions=True
        )


# ---------------------------------------------------------------- 生命週期

OFFLINE_SINCE: dict[str, float] = {}
AUTO_OFFLINE_GRACE = 20 * 60    # 雲端節點離線超過 20 分鐘視為已被銷毀
AUTO_EXPIRY_GRACE = 10 * 60     # 到期後再寬限 10 分鐘


def _parse_ts(text: str) -> Optional[float]:
    if not text:
        return None
    try:
        raw = text.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


async def cleanup_loop() -> None:
    """移除已銷毀或到期的雲端節點，避免清單殘留離線機器。"""
    while True:
        await asyncio.sleep(60)
        try:
            config = load_config()
            nodes = config.get("nodes", {})
            now = time.time()
            removed: list[tuple[str, str]] = []

            for key, cfg in list(nodes.items()):
                if cfg.get("source") not in ("ecs", "join"):
                    continue
                st = STATE.get(key)
                online = bool(st and st.online)

                if online:
                    OFFLINE_SINCE.pop(key, None)
                else:
                    OFFLINE_SINCE.setdefault(key, now)

                expired = False
                ts = _parse_ts(cfg.get("expires_at") or "")
                if ts is not None and now > ts + AUTO_EXPIRY_GRACE:
                    expired = True
                gone = (now - OFFLINE_SINCE.get(key, now)) > AUTO_OFFLINE_GRACE

                if expired or gone:
                    reason = "已到期" if expired else "長時間離線"
                    nodes.pop(key, None)
                    STATE.pop(key, None)
                    OFFLINE_SINCE.pop(key, None)
                    drop_cred(key)
                    removed.append((key, reason))

            if removed:
                save_config(config)
                for key, reason in removed:
                    audit("AUTO-DEL", "-", f"{key} {reason}")
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    task = asyncio.create_task(monitor_loop())
    cleaner = asyncio.create_task(cleanup_loop())
    print(f"[web] 主服務器 IP {MASTER_IP} · 監控 {PROBE_INTERVAL}s 間隔")
    try:
        yield
    finally:
        task.cancel()
        cleaner.cancel()
        for t in (task, cleaner):
            try:
                await t
            except asyncio.CancelledError:
                pass


app = FastAPI(title="節點控制台", lifespan=lifespan)


# ---------------------------------------------------------------- API

class LoginBody(BaseModel):
    username: str = ""
    password: str = ""
    remember: bool = False


class SetupBody(BaseModel):
    setup_token: str
    username: str
    display_name: str = ""
    password: str


class ResetWithTokenBody(BaseModel):
    setup_token: str
    username: str
    new_password: str


class ChangePasswordBody(BaseModel):
    current_password: str
    new_password: str


class UpdateProfileBody(BaseModel):
    display_name: str = ""


class UserCreateBody(BaseModel):
    username: str
    display_name: str = ""
    password: str
    role: str = "operator"
    enabled: bool = True
    permissions: Optional[list[str]] = None


class UserUpdateBody(BaseModel):
    display_name: Optional[str] = None
    role: Optional[str] = None
    enabled: Optional[bool] = None
    new_password: Optional[str] = None
    permissions: Optional[list[str]] = None


class DeployBody(BaseModel):
    scope: str = "all"           # all | node
    key: Optional[str] = None
    include_disabled: bool = False


class ToggleBody(BaseModel):
    enabled: bool


class NodeBody(BaseModel):
    key: str
    host: str
    port: int = 1099
    ssh_port: int = 22
    region: str = "—"
    max_threads: int = 600
    enabled: bool = True
    note: str = ""
    ssh_user: str = "root"
    ssh_password: Optional[str] = None


class SshTestBody(BaseModel):
    host: str
    ssh_port: int = 22
    ssh_user: str = "root"
    ssh_password: str = ""
    key: Optional[str] = None


class ProbeBody(BaseModel):
    host: str
    port: int = 1099
    ssh_port: int = 22


class TargetBody(BaseModel):
    key: Optional[str] = None
    url: str
    client: str = ""
    plan: str = "oneshot.jmx"
    max_threads: int = 600
    max_duration: int = 100000
    authorized_days: int = 30
    authorized_until: Optional[str] = None
    enabled: bool = True


# ---------------------------------------------------------------- 對接：雲端開服
# 另一個機器人（華為雲開服）在建立 ECS 後呼叫 /api/hooks/ecs，
# 這裡負責把新機器登記成節點、用 SSH 自動部署，並在到期或長時間離線後自動移除。

class EcsServerIn(BaseModel):
    name: str = ""
    host: str
    ssh_user: str = "root"
    ssh_password: str = ""
    ssh_private_key: str = ""
    ssh_port: int = 22
    region: str = ""
    expires_at: Optional[str] = None
    max_threads: int = 600


class EcsHookBody(BaseModel):
    batch_id: str = ""
    servers: list[EcsServerIn]
    source: str = "ecs"


class JoinBody(BaseModel):
    host: str = ""
    name: str = ""
    max_threads: int = 600
    expires_at: Optional[str] = None


KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,253}[A-Za-z0-9])?$")
USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,31}$")


def validate_node(body: NodeBody) -> dict:
    key = body.key.strip()
    if not KEY_RE.match(key):
        raise HTTPException(
            status_code=400,
            detail="名稱只能使用英數字、底線、連字號、點，需以英數字開頭，最長 32 字元",
        )
    host = body.host.strip()
    if not HOST_RE.match(host):
        raise HTTPException(
            status_code=400,
            detail="主機格式不正確，只填 IP 或域名，不要含 http:// 或路徑",
        )
    if not 1 <= body.port <= 65535:
        raise HTTPException(status_code=400, detail="RMI 端口需在 1 ~ 65535 之間")
    if not 1 <= body.ssh_port <= 65535:
        raise HTTPException(status_code=400, detail="SSH 端口需在 1 ~ 65535 之間")
    if not 1 <= body.max_threads <= 10000:
        raise HTTPException(status_code=400, detail="執行緒上限需在 1 ~ 10000 之間")
    ssh_user = body.ssh_user.strip() or "root"
    if not USER_RE.match(ssh_user):
        raise HTTPException(status_code=400, detail="使用者名稱格式不正確")
    password = (body.ssh_password or "").strip()
    if password and len(password) > 256:
        raise HTTPException(status_code=400, detail="密碼過長")
    return {
        "key": key,
        "host": host,
        "port": body.port,
        "ssh_port": body.ssh_port,
        "region": (body.region.strip() or "—")[:16],
        "max_threads": body.max_threads,
        "enabled": body.enabled,
        "note": body.note.strip()[:200],
        "ssh_user": ssh_user,
        "ssh_password": password or None,
    }


@app.post("/api/setup")
async def setup_admin(body: SetupBody, request: Request):
    ip = _client_ip(request)
    _check_rate_limit(ip)
    store = load_users()
    if store["users"]:
        raise HTTPException(status_code=409, detail="系統已完成初始化設定")
    if not hmac.compare_digest(body.setup_token.strip(), WEB_TOKEN):
        _record_login_fail(ip)
        audit("SETUP-FAIL", ip, "invalid setup token")
        raise HTTPException(status_code=401, detail="初始化金鑰不正確")

    username = validate_username(body.username)
    password = validate_password(body.password)
    display_name = (body.display_name or "").strip()[:40] or "系統管理員"
    now = datetime.now().isoformat(timespec="seconds")
    rec = {
        "display_name": display_name,
        "role": "admin",
        "enabled": True,
        "permissions": list(ALL_PERMISSIONS),
        "password_hash": hash_password(password),
        "token_version": 1,
        "created_at": now,
        "updated_at": now,
        "last_login_at": now,
        "last_login_ip": ip,
    }
    store["users"][username] = rec
    save_users(store)
    _clear_login_fail(ip)
    response = JSONResponse({"ok": True, "user": _user_public(username, rec)})
    _set_session_cookie(response, username, 1, remember=False)
    audit("SETUP", ip, f"admin={username}")
    return response


@app.post("/api/login")
async def login(body: LoginBody, request: Request):
    ip = _client_ip(request)
    _check_rate_limit(ip)
    store = load_users()
    users = store.get("users", {})
    if not users:
        raise HTTPException(status_code=400, detail="請先完成初次管理員帳號設定")

    username = (body.username or "").strip().lower()
    password = body.password or ""
    rec = users.get(username)
    if not rec or not verify_password(password, rec.get("password_hash", "")):
        _record_login_fail(ip)
        audit("LOGIN-FAIL", ip, f"user={username or '-'}")
        raise HTTPException(status_code=401, detail="帳號或密碼不正確")
    if not rec.get("enabled", True):
        audit("LOGIN-DENY", ip, f"disabled user={username}")
        raise HTTPException(status_code=403, detail="此帳號已被停用，請聯繫管理員")

    _clear_login_fail(ip)
    now = datetime.now().isoformat(timespec="seconds")
    rec["last_login_at"] = now
    rec["last_login_ip"] = ip
    save_users(store)

    ver = int(rec.get("token_version", 1))
    response = JSONResponse({"ok": True, "user": _user_public(username, rec)})
    _set_session_cookie(response, username, ver, remember=body.remember)
    audit("LOGIN", ip, f"user={username}")
    return response


@app.post("/api/auth/reset")
async def reset_password_with_token(body: ResetWithTokenBody, request: Request):
    ip = _client_ip(request)
    _check_rate_limit(ip)
    if not hmac.compare_digest(body.setup_token.strip(), WEB_TOKEN):
        _record_login_fail(ip)
        audit("RESET-FAIL", ip, "invalid recovery token")
        raise HTTPException(status_code=401, detail="救援金鑰不正確")

    username = (body.username or "").strip().lower()
    store = load_users()
    rec = store.get("users", {}).get(username)
    if not rec:
        raise HTTPException(status_code=404, detail="找不到此帳號")

    new_password = validate_password(body.new_password)
    rec["password_hash"] = hash_password(new_password)
    rec["token_version"] = int(rec.get("token_version", 1)) + 1
    rec["enabled"] = True
    rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_users(store)
    _clear_login_fail(ip)
    audit("PWD-RESET", ip, f"user={username}")
    return {"ok": True}


@app.post("/api/logout")
async def logout(request: Request):
    user = current_user(request)
    if user:
        audit("LOGOUT", _client_ip(request), f"user={user['username']}")
    response = JSONResponse({"ok": True})
    response.delete_cookie("lw_session", path="/")
    return response


@app.post("/api/account/password")
async def change_own_password(
    body: ChangePasswordBody,
    request: Request,
    user: dict = Depends(require_auth),
):
    store = load_users()
    username = user["username"]
    rec = store.get("users", {}).get(username)
    if not rec:
        raise HTTPException(status_code=404, detail="帳號不存在")
    if not verify_password(body.current_password or "", rec.get("password_hash", "")):
        raise HTTPException(status_code=400, detail="目前密碼不正確")

    new_password = validate_password(body.new_password)
    rec["password_hash"] = hash_password(new_password)
    new_ver = int(rec.get("token_version", 1)) + 1
    rec["token_version"] = new_ver
    rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_users(store)
    audit("PWD-CHANGE", _client_ip(request), f"user={username}")

    response = JSONResponse({"ok": True})
    _set_session_cookie(response, username, new_ver, remember=False)
    return response


@app.put("/api/account/profile")
async def update_own_profile(
    body: UpdateProfileBody,
    request: Request,
    user: dict = Depends(require_auth),
):
    store = load_users()
    username = user["username"]
    rec = store.get("users", {}).get(username)
    if not rec:
        raise HTTPException(status_code=404, detail="帳號不存在")
    rec["display_name"] = (body.display_name or "").strip()[:40] or username
    rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_users(store)
    audit("PROFILE", _client_ip(request), f"user={username}")
    return {"ok": True, "user": _user_public(username, rec)}


@app.get("/api/users")
async def list_users(_: dict = Depends(require_admin)):
    users = load_users().get("users", {})
    return {"items": [_user_public(k, v) for k, v in users.items()]}


@app.post("/api/users")
async def create_user(
    body: UserCreateBody,
    request: Request,
    admin: dict = Depends(require_admin),
):
    username = validate_username(body.username)
    password = validate_password(body.password)
    role = (body.role or "operator").strip().lower()
    if role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail="角色僅支援 admin、operator 或 viewer")

    store = load_users()
    users = store.setdefault("users", {})
    if username in users:
        raise HTTPException(status_code=409, detail=f"帳號 {username} 已存在")

    perms = normalize_permissions(role, body.permissions)
    now = datetime.now().isoformat(timespec="seconds")
    rec = {
        "display_name": (body.display_name or "").strip()[:40] or username,
        "role": role,
        "enabled": bool(body.enabled),
        "permissions": perms,
        "password_hash": hash_password(password),
        "token_version": 1,
        "created_at": now,
        "updated_at": now,
        "last_login_at": "",
        "last_login_ip": "",
    }
    users[username] = rec
    save_users(store)
    audit("USER-ADD", _client_ip(request),
          f"by={admin['username']} target={username} role={role} perms={','.join(perms)}")
    return {"ok": True, "user": _user_public(username, rec)}


@app.put("/api/users/{username}")
async def update_user(
    username: str,
    body: UserUpdateBody,
    request: Request,
    admin: dict = Depends(require_admin),
):
    target_name = (username or "").strip().lower()
    store = load_users()
    users = store.get("users", {})
    rec = users.get(target_name)
    if not rec:
        raise HTTPException(status_code=404, detail="找不到此帳號")

    old_role = rec.get("role", "operator")
    new_role = old_role
    if body.role is not None:
        candidate = body.role.strip().lower()
        if candidate not in VALID_ROLES:
            raise HTTPException(status_code=400, detail="角色僅支援 admin、operator 或 viewer")
        new_role = candidate

    new_enabled = bool(rec.get("enabled", True)) if body.enabled is None else bool(body.enabled)

    if target_name == admin["username"] and not new_enabled:
        raise HTTPException(status_code=400, detail="不可停用目前登入中的自己的帳號")

    was_enabled_admin = old_role == "admin" and rec.get("enabled", True)
    will_be_enabled_admin = new_role == "admin" and new_enabled
    if was_enabled_admin and not will_be_enabled_admin and _count_enabled_admins(users) <= 1:
        raise HTTPException(status_code=400, detail="必須至少保留一位啟用中的系統管理員")

    if body.display_name is not None:
        rec["display_name"] = body.display_name.strip()[:40] or target_name
    rec["role"] = new_role
    rec["enabled"] = new_enabled

    if new_role == "admin":
        rec["permissions"] = list(ALL_PERMISSIONS)
    elif body.permissions is not None:
        rec["permissions"] = normalize_permissions(new_role, body.permissions)
    elif new_role != old_role:
        rec["permissions"] = list(DEFAULT_PERMISSIONS.get(new_role, ["status"]))
    else:
        rec["permissions"] = effective_permissions(rec)

    bump_ver = False
    if not new_enabled:
        bump_ver = True
    if body.new_password is not None and body.new_password != "":
        rec["password_hash"] = hash_password(validate_password(body.new_password))
        bump_ver = True
    if bump_ver:
        rec["token_version"] = int(rec.get("token_version", 1)) + 1

    rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_users(store)
    audit("USER-EDIT", _client_ip(request),
          f"by={admin['username']} target={target_name} role={new_role} enabled={new_enabled} "
          f"perms={','.join(rec['permissions'])}")

    response = JSONResponse({"ok": True, "user": _user_public(target_name, rec)})
    if target_name == admin["username"] and bump_ver and new_enabled:
        _set_session_cookie(response, target_name, int(rec["token_version"]), remember=False)
    return response


@app.post("/api/users/{username}/revoke")
async def revoke_user_sessions(
    username: str,
    request: Request,
    admin: dict = Depends(require_admin),
):
    target_name = (username or "").strip().lower()
    store = load_users()
    rec = store.get("users", {}).get(target_name)
    if not rec:
        raise HTTPException(status_code=404, detail="找不到此帳號")
    new_ver = int(rec.get("token_version", 1)) + 1
    rec["token_version"] = new_ver
    rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_users(store)
    audit("USER-REVOKE", _client_ip(request), f"by={admin['username']} target={target_name}")

    is_self = target_name == admin["username"]
    response = JSONResponse({"ok": True, "self": is_self})
    if is_self:
        _set_session_cookie(response, target_name, new_ver, remember=False)
    return response


@app.delete("/api/users/{username}")
async def delete_user(
    username: str,
    request: Request,
    admin: dict = Depends(require_admin),
):
    target_name = (username or "").strip().lower()
    if target_name == admin["username"]:
        raise HTTPException(status_code=400, detail="不可刪除目前登入中的自己的帳號")
    store = load_users()
    users = store.get("users", {})
    rec = users.get(target_name)
    if not rec:
        raise HTTPException(status_code=404, detail="找不到此帳號")
    if rec.get("role") == "admin" and rec.get("enabled", True) and _count_enabled_admins(users) <= 1:
        raise HTTPException(status_code=400, detail="不可刪除最後一位啟用中的系統管理員")
    users.pop(target_name)
    save_users(store)
    audit("USER-DEL", _client_ip(request), f"by={admin['username']} target={target_name}")
    return {"ok": True}


@app.get("/api/state")
async def get_state(user: dict = Depends(require_auth)):
    can_status = has_perm(user, "status")
    can_nodes = has_perm(user, "nodes")
    can_targets = has_perm(user, "targets")
    can_bot = has_perm(user, "bot")
    can_deploy = has_perm(user, "deploy")
    is_viewer = user.get("role") == "viewer"

    config = load_config()
    nodes_cfg = config.get("nodes", {})
    creds = load_creds()
    now = time.time()
    items = []
    online = 0
    enabled_capacity = []

    if can_nodes or can_status:
        for key, cfg in nodes_cfg.items():
            st = state_of(key)
            if st.online:
                online += 1
            if cfg.get("enabled", True):
                enabled_capacity.append(int(cfg.get("max_threads", 0)))
            if can_nodes:
                items.append({
                    "key": key,
                    "host": cfg.get("host", ""),
                    "port": int(cfg.get("port", 1099)),
                    "ssh_port": int(cfg.get("ssh_port", 22)),
                    "ssh_user": "" if is_viewer else cfg.get("ssh_user", SSH_USER),
                    "has_password": False if is_viewer else (key in creds),
                    "region": cfg.get("region", "—"),
                    "max_threads": int(cfg.get("max_threads", 0)),
                    "cores": int(cfg.get("cores") or 0),
                    "memory_gb": int(cfg.get("memory_gb") or 0),
                    "enabled": bool(cfg.get("enabled", True)),
                    "note": cfg.get("note", ""),
                    "source": cfg.get("source", ""),
                    "expires_at": cfg.get("expires_at"),
                    "batch_id": cfg.get("batch_id", ""),
                    "online": st.online,
                    "latency_ms": st.latency,
                    "ssh_ok": None if is_viewer else st.ssh_ok,
                    "checked_ago": round(now - st.checked, 1) if st.checked else None,
                    "history": [h for h in st.history],
                })

    # 有效容量 = min(啟用節點上限) × 啟用節點數（JMeter 每節點跑相同執行緒數）
    capacity = min(enabled_capacity) * len(enabled_capacity) if enabled_capacity else 0
    job = (CURRENT["job"] or CURRENT["last"]) if can_deploy else None
    version = await asyncio.to_thread(jmeter_version)
    bot_data = _bot_public_for_user(await asyncio.to_thread(bot_status), user) if can_bot else None

    return {
        "server": {
            "hostname": socket.gethostname(),
            "master_ip": MASTER_IP,
            "jmeter": version,
            "ssh": False if is_viewer else bool(shutil.which("ssh")),
            "time": datetime.now().isoformat(timespec="seconds"),
        },
        "summary": {
            "total": len(nodes_cfg) if (can_nodes or can_status) else 0,
            "enabled": len(enabled_capacity),
            "online": online,
            "offline": [k for k, _v in nodes_cfg.items() if not state_of(k).online] if (can_nodes or can_status) else [],
            "capacity": capacity,
        },
        "nodes": items,
        "targets": [
            _target_view(k, v)
            for k, v in load_targets().get("targets", {}).items()
        ] if can_targets else [],
        "job": job.summary() if job else None,
        "bot": bot_data,
        "loadtest": await asyncio.to_thread(loadtest_status) if can_status else None,
        "me": _user_public(user["username"], user),
        "users_count": len(load_users().get("users", {})) if user.get("role") == "admin" else None,
    }


@app.post("/api/nodes/{key}/enabled")
async def toggle_node(
    key: str,
    body: ToggleBody,
    request: Request,
    _=Depends(require_perm("nodes", write=True)),
):
    config = load_config()
    nodes = config.get("nodes", {})
    if key not in nodes:
        raise HTTPException(status_code=404, detail="節點不存在")
    nodes[key]["enabled"] = body.enabled
    save_config(config)
    audit("TOGGLE", request.client.host if request.client else "-", f"{key}={body.enabled}")
    return {"ok": True, "key": key, "enabled": body.enabled}


def _node_entry(data: dict) -> dict:
    return {
        "host": data["host"],
        "port": data["port"],
        "ssh_port": data["ssh_port"],
        "region": data["region"],
        "max_threads": data["max_threads"],
        "enabled": data["enabled"],
        "note": data["note"],
        "ssh_user": data["ssh_user"],
    }


@app.post("/api/nodes")
async def create_node(
    body: NodeBody,
    request: Request,
    _=Depends(require_perm("nodes", write=True)),
):
    data = validate_node(body)
    config = load_config()
    nodes = config.setdefault("nodes", {})
    if data["key"] in nodes:
        raise HTTPException(status_code=409, detail=f"節點名稱 {data['key']} 已存在")
    nodes[data["key"]] = _node_entry(data)
    save_config(config)
    if data["ssh_password"]:
        store_cred(data["key"], data["ssh_user"], data["ssh_password"])
    audit("NODE-ADD", request.client.host if request.client else "-",
          f"{data['key']} {data['host']}:{data['port']} user={data['ssh_user']} "
          f"auth={'password' if data['ssh_password'] else 'key'}")
    asyncio.create_task(probe_node(data["key"], nodes[data["key"]]))
    return {"ok": True, "key": data["key"], "nodes": len(nodes)}


@app.put("/api/nodes/{key}")
async def update_node(
    key: str,
    body: NodeBody,
    request: Request,
    _=Depends(require_perm("nodes", write=True)),
):
    data = validate_node(body)
    config = load_config()
    nodes = config.get("nodes", {})
    if key not in nodes:
        raise HTTPException(status_code=404, detail="節點不存在")
    new_key = data["key"]
    if new_key != key and new_key in nodes:
        raise HTTPException(status_code=409, detail=f"節點名稱 {new_key} 已存在")

    if new_key == key:
        nodes[key] = _node_entry(data)
    else:
        rebuilt = {}
        for k, v in nodes.items():
            rebuilt[new_key if k == key else k] = _node_entry(data) if k == key else v
        config["nodes"] = rebuilt
        STATE.pop(key, None)
        if key in load_creds():
            creds = load_creds()
            creds[new_key] = creds.pop(key)
            save_creds(creds)
    save_config(config)

    if data["ssh_password"]:
        store_cred(new_key, data["ssh_user"], data["ssh_password"])
    else:
        update_cred_user(new_key, data["ssh_user"])

    audit("NODE-EDIT", request.client.host if request.client else "-",
          f"{key}->{new_key} {data['host']}:{data['port']} user={data['ssh_user']} "
          f"threads={data['max_threads']}")
    asyncio.create_task(probe_node(new_key, config["nodes"][new_key]))
    return {"ok": True, "key": new_key, "renamed": new_key != key}


@app.delete("/api/nodes/{key}")
async def delete_node(
    key: str,
    request: Request,
    _=Depends(require_perm("nodes", write=True)),
):
    config = load_config()
    nodes = config.get("nodes", {})
    if key not in nodes:
        raise HTTPException(status_code=404, detail="節點不存在")
    removed = nodes.pop(key)
    save_config(config)
    STATE.pop(key, None)
    drop_cred(key)
    audit("NODE-DEL", request.client.host if request.client else "-",
          f"{key} {removed.get('host', '')}")
    return {"ok": True, "key": key, "nodes": len(nodes)}


# ---------------------------------------------------------------- 壓測目標
# 只有這裡定義的目標才能被 Discord 的 /start 與 /stepped 選用，
# 指令端不再接受任意網址。

def _target_key(host: str) -> str:
    return (re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")[:40]) or "target"


def validate_target(body: TargetBody) -> dict:
    raw = (body.url or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="請填寫要壓測的完整網址")
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="網址只支援 http 或 https")
    host = parsed.hostname or ""
    if not host or not HOST_RE.match(host):
        raise HTTPException(status_code=400, detail="網址中的域名格式不正確")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        raise HTTPException(status_code=400, detail="網址中的端口不正確")
    if not 1 <= port <= 65535:
        raise HTTPException(status_code=400, detail="端口需在 1 ~ 65535 之間")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    plan = (body.plan or "").strip() or "oneshot.jmx"
    if "/" in plan or "\\" in plan or not plan.endswith(".jmx"):
        raise HTTPException(status_code=400, detail="計畫檔名不合法")
    if not (PLANS_DIR / plan).exists():
        raise HTTPException(status_code=400, detail=f"找不到計畫檔 plans/{plan}")

    limits = load_targets().get("limits", {})
    cap_t = int(limits.get("global_max_threads", 5000))
    cap_d = int(limits.get("global_max_duration", 100000))
    if not 1 <= body.max_threads <= cap_t:
        raise HTTPException(status_code=400, detail=f"併發上限需在 1 ~ {cap_t} 之間")
    if not 5 <= body.max_duration <= cap_d:
        raise HTTPException(status_code=400, detail=f"時長上限需在 5 ~ {cap_d} 秒之間")
    if not 1 <= body.authorized_days <= 365:
        raise HTTPException(status_code=400, detail="授權天數需在 1 ~ 365 之間")

    until = (body.authorized_until or "").strip()
    if until:
        try:
            datetime.strptime(until, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="授權期限格式需為 YYYY-MM-DD")
    else:
        until = (datetime.now() + timedelta(days=body.authorized_days)).date().isoformat()

    key = (body.key or "").strip() or _target_key(host)
    if not KEY_RE.match(key):
        raise HTTPException(
            status_code=400,
            detail="名稱只能使用英數字、底線、連字號、點，需以英數字開頭，最長 32 字元",
        )

    return {
        "key": key,
        "domain": host,
        "client": (body.client or "").strip()[:60],
        "plan": plan,
        "url": f"{scheme}://{host}" + (f":{port}" if port not in (80, 443) else "") + path,
        "protocol": scheme,
        "port": port,
        "path": path,
        "method": "GET",
        "max_threads": body.max_threads,
        "max_duration": body.max_duration,
        "status": "approved" if body.enabled else "suspended",
        "authorized_until": until,
    }


def _target_estimate(key: str, threads: int, duration: int) -> dict:
    """目標列上的流量估算（帶快取，避免每次刷新都重讀 JTL）。"""
    if not threads or not duration:
        return {}
    try:
        now = time.time()
        cached = _EST_CACHE.get(key)
        if not cached or now - cached[0] > _EST_TTL:
            jtl = _target_jtl(key)
            if not jtl:
                return {}
            profile = _jtl_profile(jtl)
            if not profile:
                return {}
            _EST_CACHE[key] = (now, profile, jtl.name)
            cached = _EST_CACHE[key]
        profile = cached[1]
        avg_ms = max(1.0, profile["avg_ms"])
        requests = threads / (avg_ms / 1000.0) * duration
        gb = requests * profile["avg_bytes"] * 1.15 / 1e9
        return {"requests": int(requests), "gb": round(gb, 2), "avg_ms": profile["avg_ms"]}
    except Exception:
        return {}


def _target_view(key: str, cfg: dict) -> dict:
    return {
        "key": key,
        "domain": cfg.get("domain", ""),
        "client": cfg.get("client", ""),
        "plan": cfg.get("plan", ""),
        "plan_label": PLAN_META.get(cfg.get("plan", ""), {}).get("label") or cfg.get("plan", ""),
        "url": cfg.get("url") or cfg.get("last_url", ""),
        "protocol": cfg.get("protocol", "https"),
        "port": int(cfg.get("port") or cfg.get("last_port") or 443),
        "path": cfg.get("path", "/"),
        "max_threads": int(cfg.get("max_threads") or 0),
        "max_duration": int(cfg.get("max_duration") or 0),
        "status": cfg.get("status", "pending_verify"),
        "authorized_until": cfg.get("authorized_until", ""),
        "updated_at": cfg.get("updated_at", ""),
        "ready": bool(cfg.get("url") or cfg.get("last_url")),
        "estimate": _target_estimate(
            key, int(cfg.get("max_threads") or 0), int(cfg.get("max_duration") or 0)
        ),
    }


# 計畫說明：讓控制台的下拉選單能顯示用途，而不是只有檔名。
# 新增 .jmx 時在這裡補一筆即可；沒登記的會退回顯示檔名。
PLAN_META = {
    "oneshot.jmx": {
        "label": "通用 · 單一請求",
        "group": "通用（任何網址）",
        "desc": "只打目標網址的一個請求，沒有思考時間，吞吐最高。適合量測容量上限。",
        "note": "",
        "badge": "推薦",
    },
    "oneshot-proxy.jmx": {
        "label": "通用 · 單一請求 + 代理",
        "group": "通用（任何網址）",
        "desc": "同上，但請求經代理池發出，模擬大量不同來源 IP。",
        "note": "代理為單一輪換入口時，低速率多 IP 有效，高併發會被閘道重複用 IP 拖垮。",
        "badge": "多 IP",
    },
    "baseline.jmx": {
        "label": "基線 · Nextcloud 兩端點",
        "group": "固定端點基線",
        "desc": "固定打 /login 與 /status.php，含 HTTP 200 斷言與 500ms 思考時間。適合前後對比。",
        "note": "端點寫死在計畫裡，控制台填的網址只會用到域名。",
        "badge": "固定端點",
    },
    "moodle.jmx": {
        "label": "基線 · Moodle 兩端點",
        "group": "固定端點基線",
        "desc": "固定打 /login/index.php 與 /，含 HTTP 200 斷言與 500ms 思考時間。適合前後對比。",
        "note": "端點寫死在計畫裡，控制台填的網址只會用到域名。",
        "badge": "固定端點",
    },
}


def _plan_info(name: str) -> dict:
    meta = PLAN_META.get(name, {})
    return {
        "value": name,
        "label": meta.get("label") or name,
        "group": meta.get("group") or "其他",
        "desc": meta.get("desc") or "自訂計畫檔。",
        "note": meta.get("note") or "",
        "badge": meta.get("badge") or "",
    }


@app.get("/api/targets")
async def list_targets_api(_=Depends(require_perm("targets", write=False))):
    data = load_targets()
    items = [_target_view(k, v) for k, v in data.get("targets", {}).items()]
    items.sort(key=lambda x: x["key"])
    plans = [_plan_info(p.name) for p in sorted(PLANS_DIR.glob("*.jmx"))]
    return {"items": items, "plans": plans, "limits": data.get("limits", {})}


class LimitsBody(BaseModel):
    global_max_threads: Optional[int] = None
    global_max_duration: Optional[int] = None


@app.patch("/api/limits")
async def update_limits(
    body: LimitsBody,
    request: Request,
    user: dict = Depends(require_perm("targets", write=True)),
):
    """調整全域上限。目標的「併發上限 / 時長上限」都不能超過這裡的數字。"""
    store = load_targets()
    limits = store.setdefault("limits", {})
    changed = {}

    if body.global_max_threads is not None:
        if not 1 <= body.global_max_threads <= 200000:
            raise HTTPException(status_code=400, detail="全域併發上限需在 1 ~ 200000 之間")
        limits["global_max_threads"] = body.global_max_threads
        changed["global_max_threads"] = body.global_max_threads

    if body.global_max_duration is not None:
        if not 5 <= body.global_max_duration <= 864000:
            raise HTTPException(status_code=400, detail="全域時長上限需在 5 ~ 864000 秒之間")
        limits["global_max_duration"] = body.global_max_duration
        changed["global_max_duration"] = body.global_max_duration

    if not changed:
        raise HTTPException(status_code=400, detail="沒有要更新的欄位")

    save_targets(store)
    audit("LIMITS", user.get("username") or (request.client.host if request.client else "-"),
          " ".join(f"{k}={v}" for k, v in changed.items()))
    return {"ok": True, "limits": limits}


@app.post("/api/targets")
async def create_target(
    body: TargetBody,
    request: Request,
    _=Depends(require_perm("targets", write=True)),
):
    data = validate_target(body)
    store = load_targets()
    targets = store.setdefault("targets", {})
    if data["key"] in targets:
        raise HTTPException(status_code=409, detail=f"目標 {data['key']} 已存在")
    now = datetime.now().isoformat(timespec="seconds")
    targets[data["key"]] = {
        **data,
        "token": "",
        "submitted_by": "web",
        "submitted_at": now,
        "verification": "web_defined",
        "approved_by": "web",
        "approved_at": now,
        "created_by": "web",
        "created_at": now,
        "updated_at": now,
    }
    save_targets(store)
    audit("TARGET-ADD", request.client.host if request.client else "-",
          f"{data['key']} {data['url']} threads={data['max_threads']} plan={data['plan']}")
    return {"ok": True, "key": data["key"], "targets": len(targets)}


@app.put("/api/targets/{key}")
async def update_target(
    key: str,
    body: TargetBody,
    request: Request,
    _=Depends(require_perm("targets", write=True)),
):
    data = validate_target(body)
    store = load_targets()
    targets = store.get("targets", {})
    if key not in targets:
        raise HTTPException(status_code=404, detail="目標不存在")
    new_key = data["key"]
    if new_key != key and new_key in targets:
        raise HTTPException(status_code=409, detail=f"目標 {new_key} 已存在")

    old = targets[key]
    merged = {
        **old,
        **data,
        # 保留既有治理欄位
        "token": old.get("token", ""),
        "submitted_by": old.get("submitted_by", "web"),
        "submitted_at": old.get("submitted_at", ""),
        "verification": old.get("verification", "web_defined"),
        "approved_by": old.get("approved_by", "web"),
        "approved_at": old.get("approved_at", ""),
        "created_by": old.get("created_by", "web"),
        "created_at": old.get("created_at", ""),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    if new_key != key:
        rebuilt = {}
        for k, v in targets.items():
            rebuilt[new_key if k == key else k] = merged if k == key else v
        store["targets"] = rebuilt
    else:
        targets[key] = merged
    save_targets(store)
    audit("TARGET-EDIT", request.client.host if request.client else "-",
          f"{key}->{new_key} {data['url']} threads={data['max_threads']} status={data['status']}")
    return {"ok": True, "key": new_key, "renamed": new_key != key}


@app.delete("/api/targets/{key}")
async def delete_target(
    key: str,
    request: Request,
    _=Depends(require_perm("targets", write=True)),
):
    store = load_targets()
    targets = store.get("targets", {})
    if key not in targets:
        raise HTTPException(status_code=404, detail="目標不存在")
    removed = targets.pop(key)
    save_targets(store)
    audit("TARGET-DEL", request.client.host if request.client else "-",
          f"{key} {removed.get('domain', '')}")
    return {"ok": True, "key": key, "targets": len(targets)}


# ---------------------------------------------------------------- 對接端點

def _drop_nodes_by_host(nodes: dict, host: str) -> list[str]:
    """移除同一台機器的舊紀錄。

    雲端機器銷毀後 IP 會被回收，新批次開到同一個 IP 時若只新增紀錄，
    清單會出現兩張指向同一台機器的卡片；而且舊卡片因為新機器在同一個 IP
    上回應，會誤顯示為在線。所以登記前先清掉同 host 的舊紀錄。
    """
    removed: list[str] = []
    for old_key, old_cfg in list(nodes.items()):
        if old_cfg.get("host") == host:
            nodes.pop(old_key, None)
            STATE.pop(old_key, None)
            OFFLINE_SINCE.pop(old_key, None)
            drop_cred(old_key)
            removed.append(old_key)
    return removed


def _hook_node_key(host: str, name: str) -> str:
    """由機器名稱與 IP 產生合法且好認的節點 key。"""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name or "").strip("-").lower()[:18]
    tail = host.replace(".", "-")
    key = f"{slug}-{tail}" if slug else tail
    key = re.sub(r"^[^A-Za-z0-9]+", "", key)[:32]
    return key or "ecs-node"


@app.post("/api/hooks/ecs")
async def ecs_hook(body: EcsHookBody, request: Request):
    """接收開服機器人送來的新機器清單，自動登記並部署成壓測節點。"""
    token = request.headers.get("x-lt-token", "")
    if not HOOK_TOKEN or not hmac.compare_digest(token, HOOK_TOKEN):
        audit("HOOK-DENY", request.client.host if request.client else "-", "token 不正確")
        raise HTTPException(status_code=401, detail="token 不正確")
    if not body.servers:
        raise HTTPException(status_code=400, detail="servers 不可為空")

    config = load_config()
    nodes = config.setdefault("nodes", {})
    accepted, skipped = [], []

    for srv in body.servers:
        host = (srv.host or "").strip()
        if not HOST_RE.match(host):
            skipped.append({"host": host, "reason": "IP 格式不正確"})
            continue
        if not 1 <= srv.ssh_port <= 65535:
            skipped.append({"host": host, "reason": "SSH 埠不正確"})
            continue
        if not 1 <= srv.max_threads <= 10000:
            skipped.append({"host": host, "reason": "執行緒上限不正確"})
            continue

        replaced = _drop_nodes_by_host(nodes, host)
        if replaced:
            audit("HOOK-REPLACE", request.client.host if request.client else "-",
                  f"{host} 由 {'/'.join(replaced)} 改為新批次 {srv.name or '-'}")

        key = _hook_node_key(host, srv.name)
        suffix = 2
        while key in nodes and nodes[key].get("host") != host:
            key = f"{_hook_node_key(host, srv.name)[:29]}-{suffix}"
            suffix += 1

        nodes[key] = {
            "host": host,
            "port": 1099,
            "ssh_port": srv.ssh_port,
            "region": srv.region or "雲端",
            "max_threads": srv.max_threads,
            "enabled": True,
            "note": f"自動加入 · {srv.name or host}"[:200],
            "ssh_user": srv.ssh_user or "root",
            "source": body.source or "ecs",
            "batch_id": body.batch_id,
            "expires_at": srv.expires_at,
            "added_at": datetime.now().isoformat(timespec="seconds"),
        }
        if srv.ssh_password or srv.ssh_private_key:
            store_cred(key, srv.ssh_user or "root", srv.ssh_password, srv.ssh_private_key)
        accepted.append(key)

    save_config(config)
    audit("HOOK-ECS", request.client.host if request.client else "-",
          f"batch={body.batch_id} 接受={','.join(accepted) or '-'} 略過={len(skipped)}")

    if accepted:
        asyncio.create_task(_deploy_hook_nodes(accepted))

    return {
        "ok": True,
        "accepted": accepted,
        "skipped": skipped,
        "message": f"已登記 {len(accepted)} 台，正在背景部署" if accepted else "沒有可用的機器",
    }


async def _wait_port(host: str, port: int, timeout: float = 300) -> bool:
    """等遠端埠可連線。雲端剛開機時 sshd 還沒起來，太早部署會直接逾時。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=5
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            await asyncio.sleep(5)
    return False


def _ssh_auth_ready(host: str, port: int, user: str, password: str = "",
                    timeout: float = 300, private_key: str = "") -> bool:
    """等 SSH 真的能登入（不只埠開著）。

    雲端剛開機時 sshd 已經在跑，但 cloud-init 還沒把 root 密碼設好，
    這時連上去會認證失敗。必須等到「能認證成功」才部署。
    """
    import io

    import paramiko

    auth_kw = {}
    if private_key:
        auth_kw["pkey"] = paramiko.Ed25519Key.from_private_key(io.StringIO(private_key))
    else:
        auth_kw["password"] = password

    deadline = time.time() + timeout
    while time.time() < deadline:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(
                host, port=port, username=user,
                timeout=8, banner_timeout=10, auth_timeout=10,
                allow_agent=False, look_for_keys=False,
                **auth_kw,
            )
            return True
        except Exception:
            time.sleep(5)
        finally:
            try:
                client.close()
            except Exception:
                pass
    return False


async def _deploy_hook_nodes(keys: list[str]) -> None:
    """等目前部署任務結束後，把新機器部署成節點。"""
    # 先等各節點的 SSH 認證可用，避免在 cloud-init 還沒設好密碼時就部署
    nodes = load_config().get("nodes", {})
    waits = []
    for k in keys:
        cfg = nodes.get(k)
        if not cfg:
            continue
        cred = get_cred(k)
        if cred:
            waits.append(asyncio.to_thread(
                _ssh_auth_ready, cfg["host"], int(cfg.get("ssh_port", 22)),
                cred["user"], cred.get("password", ""), 300,
                cred.get("private_key", ""),
            ))
        else:
            waits.append(_wait_port(cfg["host"], int(cfg.get("ssh_port", 22))))
    if waits:
        await asyncio.gather(*waits, return_exceptions=True)

    waited = 0.0
    while CURRENT["job"] is not None and waited < 600:
        await asyncio.sleep(3)
        waited += 3
    if CURRENT["job"] is not None:
        return
    job = Job("hook", f"自動部署（{len(keys)} 台）", keys)
    JOBS[job.id] = job
    CURRENT["job"] = job
    await run_deploy(job, keys, MASTER_IP)


@app.get("/api/hooks/ecs/node.sh")
async def ecs_join_script(token: str = ""):
    """回傳自註冊腳本：讓新機器自己安裝節點並回報（不經開服機器人時使用）。"""
    if not HOOK_TOKEN or not hmac.compare_digest(token, HOOK_TOKEN):
        raise HTTPException(status_code=401, detail="token 不正確")
    script = (DEPLOY_DIR / "join-node.sh").read_text(encoding="utf-8")
    script = script.replace("__MASTER_IP__", MASTER_IP).replace("__HOOK_TOKEN__", HOOK_TOKEN)
    return Response(content=script, media_type="text/x-shellscript; charset=utf-8")


@app.post("/api/hooks/join")
async def join_hook(body: JoinBody, request: Request):
    """新機器自己安裝完節點後回報，直接登記為可用節點（不需再 SSH 部署）。"""
    token = request.headers.get("x-lt-token", "")
    if not HOOK_TOKEN or not hmac.compare_digest(token, HOOK_TOKEN):
        raise HTTPException(status_code=401, detail="token 不正確")

    host = (body.host or "").strip() or (request.client.host if request.client else "")
    if not HOST_RE.match(host):
        raise HTTPException(status_code=400, detail="IP 格式不正確")
    if not 1 <= body.max_threads <= 10000:
        raise HTTPException(status_code=400, detail="執行緒上限不正確")

    config = load_config()
    nodes = config.setdefault("nodes", {})
    replaced = _drop_nodes_by_host(nodes, host)
    if replaced:
        audit("HOOK-REPLACE", host, f"由 {'/'.join(replaced)} 改為自註冊 {body.name or '-'}")

    key = _hook_node_key(host, body.name)
    suffix = 2
    while key in nodes and nodes[key].get("host") != host:
        key = f"{_hook_node_key(host, body.name)[:29]}-{suffix}"
        suffix += 1

    nodes[key] = {
        "host": host,
        "port": 1099,
        "ssh_port": 22,
        "region": "雲端",
        "max_threads": body.max_threads,
        "enabled": True,
        "note": f"自註冊 · {body.name or host}"[:200],
        "ssh_user": "root",
        "source": "join",
        "batch_id": "",
        "expires_at": body.expires_at,
        "added_at": datetime.now().isoformat(timespec="seconds"),
    }
    save_config(config)
    audit("HOOK-JOIN", host, f"{key} threads={body.max_threads} expires={body.expires_at or '-'}")
    asyncio.create_task(probe_node(key, nodes[key]))
    return {"ok": True, "key": key}


@app.post("/api/probe")
async def probe_target(body: ProbeBody, _=Depends(require_perm("nodes", write=True))):
    host = body.host.strip()
    if not HOST_RE.match(host):
        raise HTTPException(status_code=400, detail="主機格式不正確")
    if not 1 <= body.port <= 65535 or not 1 <= body.ssh_port <= 65535:
        raise HTTPException(status_code=400, detail="端口需在 1 ~ 65535 之間")
    rmi_ok, rmi_ms = await tcp_probe(host, body.port, timeout=4.0)
    ssh_ok, _ms = await tcp_probe(host, body.ssh_port, timeout=4.0)
    return {"rmi": rmi_ok, "rmi_ms": rmi_ms if rmi_ok else None, "ssh": ssh_ok}


def _ssh_probe_blocking(host: str, port: int, user: str, password: str) -> dict:
    import paramiko

    info = {
        "ok": False, "user": user, "sudo": None, "service": "unknown",
        "os": "", "cpu": None, "mem_mb": None, "error": "",
    }
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host, port=port, username=user, password=password,
            timeout=12, banner_timeout=12, auth_timeout=12,
            allow_agent=False, look_for_keys=False,
        )
    except paramiko.AuthenticationException:
        info["error"] = "帳號或密碼錯誤"
        return info
    except paramiko.SSHException as exc:
        info["error"] = f"SSH 協商失敗：{exc}"
        return info
    except Exception as exc:
        info["error"] = f"無法連線：{exc}"
        return info

    info["ok"] = True
    try:
        script = (
            "echo @@USER; id -un; "
            "echo @@OS; (. /etc/os-release 2>/dev/null && echo $PRETTY_NAME) || echo unknown; "
            "echo @@CPU; nproc; "
            "echo @@MEM; free -m | awk '/^Mem:/{print $2}'; "
            "echo @@SVC; systemctl is-active jmeter-server 2>/dev/null || echo none"
        )
        _, out, _ = client.exec_command(script, timeout=15)
        section = ""
        for line in out.read().decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("@@"):
                section = line[2:]
                continue
            if section == "OS":
                info["os"] = line
            elif section == "CPU":
                info["cpu"] = int(line) if line.isdigit() else None
            elif section == "MEM":
                info["mem_mb"] = int(line) if line.isdigit() else None
            elif section == "SVC":
                info["service"] = line

        _, out2, _ = client.exec_command(
            "sudo -n true 2>/dev/null && echo yes || echo no", timeout=10
        )
        sudo_ok = out2.read().decode("utf-8", "replace").strip() == "yes"
        if not sudo_ok and user != "root":
            stdin, out3, _ = client.exec_command(
                "sudo -S -p '' true >/dev/null 2>&1; echo RC=$?", timeout=15
            )
            stdin.write(password + "\n")
            stdin.flush()
            sudo_ok = "RC=0" in out3.read().decode("utf-8", "replace")
        info["sudo"] = sudo_ok
    except Exception as exc:
        info["error"] = f"讀取系統資訊失敗：{exc}"
    finally:
        client.close()
    return info


@app.post("/api/ssh-test")
async def ssh_test(body: SshTestBody, _=Depends(require_perm("nodes", write=True))):
    host = body.host.strip()
    if not HOST_RE.match(host):
        raise HTTPException(status_code=400, detail="主機格式不正確")
    if not 1 <= body.ssh_port <= 65535:
        raise HTTPException(status_code=400, detail="SSH 端口需在 1 ~ 65535 之間")
    user = (body.ssh_user or "root").strip()
    if not USER_RE.match(user):
        raise HTTPException(status_code=400, detail="使用者名稱格式不正確")

    password = body.ssh_password or ""
    if not password and body.key:
        cred = get_cred(body.key)
        if cred:
            password = cred["password"]
            user = cred["user"]
    if not password:
        raise HTTPException(status_code=400, detail="請輸入伺服器密碼")

    return await asyncio.to_thread(_ssh_probe_blocking, host, body.ssh_port, user, password)


class BotConfigBody(BaseModel):
    token: Optional[str] = None
    owner_id: str = ""
    staff_ids: str = ""
    guild_id: str = ""
    admin_ids: Optional[str] = None


class BotActionBody(BaseModel):
    action: str


@app.get("/api/bot/status")
async def get_bot_status(user: dict = Depends(require_perm("bot", write=False))):
    return _bot_public_for_user(await asyncio.to_thread(bot_status), user)


@app.post("/api/bot/config")
async def save_bot_config(
    body: BotConfigBody,
    request: Request,
    _=Depends(require_perm("bot", write=True)),
):
    owner = body.owner_id.strip()
    guild = body.guild_id.strip()
    if owner and not owner.isdigit():
        raise HTTPException(status_code=400, detail="Owner ID 必須是數字")
    if guild and not guild.isdigit():
        raise HTTPException(status_code=400, detail="Guild ID 必須是數字")

    staff = body.staff_ids.replace(",", " ").split()
    for item in staff:
        if not item.isdigit():
            raise HTTPException(status_code=400, detail="Staff IDs 只能是數字，以逗號分隔")

    updates = {
        "OWNER_ID": owner,
        "STAFF_IDS": ",".join(staff),
        "GUILD_ID": guild,
    }
    token = (body.token or "").strip()
    if token:
        if len(token) < 50:
            raise HTTPException(status_code=400, detail="Token 長度不正確，請確認複製完整")
        updates["DISCORD_TOKEN"] = token

    admins = None
    if body.admin_ids is not None:
        admins = []
        for item in body.admin_ids.replace(",", " ").split():
            if not item.isdigit():
                raise HTTPException(status_code=400, detail="管理員 ID 只能是數字，以逗號分隔")
            admins.append(item)

    before = await asyncio.to_thread(read_env)
    changed = any(before.get(key) != value for key, value in updates.items())

    await asyncio.to_thread(write_env, updates)
    if admins is not None:
        await asyncio.to_thread(write_admins, admins)

    audit("BOT-CONFIG", request.client.host if request.client else "-",
          f"token={'updated' if token else 'kept'} owner={owner} staff={len(staff)} "
          f"admins={len(admins) if admins is not None else '-'}")

    status = await asyncio.to_thread(bot_status)
    restarted = False
    # 管理員名單由 bot 每次執行時讀取，改完不必重啟；只有 .env 真的變了才重啟
    if changed and status["service"] == "active":
        await asyncio.to_thread(systemctl_bot, "restart")
        await asyncio.sleep(2.5)
        status = await asyncio.to_thread(bot_status)
        restarted = True
    return {"ok": True, "restarted": restarted, "bot": status}


class BotTokenBody(BaseModel):
    token: Optional[str] = None


@app.post("/api/bot/test-token")
async def test_bot_token(body: BotTokenBody, _=Depends(require_perm("bot", write=True))):
    token = (body.token or "").strip()
    if not token:
        token = (await asyncio.to_thread(read_env)).get("DISCORD_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="尚未填寫 Token")
    return await asyncio.to_thread(_discord_me, token)


@app.post("/api/bot/clear-log")
async def clear_bot_log(_=Depends(require_perm("bot", write=True))):
    try:
        BOT_LOG.parent.mkdir(parents=True, exist_ok=True)
        BOT_LOG.write_text("", encoding="utf-8")
    except PermissionError:
        raise HTTPException(status_code=500, detail="沒有寫入日誌的權限")
    return {"ok": True}


@app.post("/api/bot/action")
async def bot_action(
    body: BotActionBody,
    request: Request,
    _=Depends(require_perm("bot", write=True)),
):
    action = body.action
    if action not in ("start", "stop", "restart"):
        raise HTTPException(status_code=400, detail="action 只能是 start / stop / restart")

    env = await asyncio.to_thread(read_env)
    if action in ("start", "restart"):
        if not env.get("DISCORD_TOKEN", "").strip():
            raise HTTPException(status_code=400, detail="尚未填寫 Bot Token")
        if not env.get("OWNER_ID", "").strip():
            raise HTTPException(status_code=400, detail="尚未填寫 Owner ID")
        await asyncio.to_thread(append_bot_log_marker, action)

    rc, out = await asyncio.to_thread(systemctl_bot, action)
    if rc != 0:
        audit("BOT-FAIL", request.client.host if request.client else "-", f"{action} {out[:120]}")
        hint = out or "未知錯誤"
        if "password is required" in out or "not allowed" in out:
            hint = "沒有啟停服務的權限（缺少 sudoers 規則），請重跑 setup-master.sh"
        raise HTTPException(status_code=500, detail=f"systemctl {action} 失敗：{hint}")

    await asyncio.sleep(2.5)
    status = await asyncio.to_thread(bot_status)
    audit("BOT-" + action.upper(), request.client.host if request.client else "-", status["service"])
    return {"ok": True, "action": action, "bot": status}


@app.get("/api/loadtest")
async def get_loadtest(_=Depends(require_perm("status", write=False))):
    return await asyncio.to_thread(loadtest_status)


# ---------------------------------------------------------------- 即時 3D 地圖與 GeoIP

REGION_COORDS = {
    "HK": (22.3193, 114.1694, "Hong Kong", "HK"),
    "SG": (1.3521, 103.8198, "Singapore", "SG"),
    "JP": (35.6762, 139.6503, "Tokyo", "JP"),
    "TW": (25.0330, 121.5654, "Taipei", "TW"),
    "US": (37.7749, -122.4194, "San Francisco", "US"),
    "DE": (50.1109, 8.6821, "Frankfurt", "DE"),
    "GB": (51.5074, -0.1278, "London", "GB"),
    "UK": (51.5074, -0.1278, "London", "GB"),
    "KR": (37.5665, 126.9780, "Seoul", "KR"),
    "CN": (31.2304, 121.4737, "Shanghai", "CN"),
    "FR": (48.8566, 2.3522, "Paris", "FR"),
    "NL": (52.3676, 4.9041, "Amsterdam", "NL"),
    "AU": (-33.8688, 151.2093, "Sydney", "AU"),
    "CA": (43.6532, -79.3832, "Toronto", "CA"),
    "IN": (19.0760, 72.8777, "Mumbai", "IN"),
    "BR": (-23.5505, -46.6333, "Sao Paulo", "BR"),
    "RU": (55.7558, 37.6173, "Moscow", "RU"),
    "VN": (10.8231, 106.6297, "Ho Chi Minh", "VN"),
    "TH": (13.7563, 100.5018, "Bangkok", "TH"),
    "MY": (3.1390, 101.6869, "Kuala Lumpur", "MY"),
    "ID": (-6.2088, 106.8456, "Jakarta", "ID"),
    "PH": (14.5995, 120.9842, "Manila", "PH"),
    "AE": (25.2048, 55.2708, "Dubai", "AE"),
    "ZA": (-26.2041, 28.0473, "Johannesburg", "ZA"),
    "雲端": (22.3193, 114.1694, "Cloud Edge", "HK"),
}

_DNS_CACHE: dict[str, tuple[str, float]] = {}
_GEO_MEM: dict[str, dict] = {}
_GEO_LOADED = False


def _load_geo_cache() -> None:
    global _GEO_LOADED
    if _GEO_LOADED:
        return
    _GEO_LOADED = True
    if GEO_CACHE_FILE.exists():
        try:
            data = json.loads(GEO_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _GEO_MEM.update(data)
        except Exception:
            pass


def _save_geo_cache() -> None:
    try:
        GEO_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = GEO_CACHE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_GEO_MEM, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(GEO_CACHE_FILE)
    except Exception:
        pass


def _resolve_host_ip(host: str) -> str:
    host = (host or "").strip()
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    now = time.time()
    cached = _DNS_CACHE.get(host)
    if cached and now - cached[1] < 300:
        return cached[0]
    try:
        ip = socket.gethostbyname(host)
        _DNS_CACHE[host] = (ip, now)
        return ip
    except Exception:
        return host


def _fallback_geo(key: str, region_hint: str = "") -> dict:
    hint = (region_hint or "").strip().upper()
    base = REGION_COORDS.get(hint) or REGION_COORDS.get((region_hint or "").strip())
    h = int(hashlib.md5((key or "node").encode("utf-8")).hexdigest()[:8], 16)
    if base:
        lat, lon, city, country = base
        jlat = ((h & 0xFF) / 255.0 - 0.5) * 1.4
        jlon = (((h >> 8) & 0xFF) / 255.0 - 0.5) * 1.4
        return {"lat": round(lat + jlat, 4), "lon": round(lon + jlon, 4), "city": city, "country": country}
    keys = list(REGION_COORDS.keys())
    pick = REGION_COORDS[keys[h % len(keys)]]
    jlat = ((h & 0xFF) / 255.0 - 0.5) * 2.0
    jlon = (((h >> 8) & 0xFF) / 255.0 - 0.5) * 2.0
    return {"lat": round(pick[0] + jlat, 4), "lon": round(pick[1] + jlon, 4), "city": pick[2], "country": pick[3]}


def _geo_of_ip(ip_or_host: str, region_hint: str = "") -> dict:
    _load_geo_cache()
    ip = _resolve_host_ip(ip_or_host)
    if not ip:
        return _fallback_geo("empty", region_hint)

    try:
        ip_obj = ipaddress.ip_address(ip)
        is_private = ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_reserved
    except ValueError:
        is_private = True

    if is_private:
        return _fallback_geo(ip, region_hint)

    if ip in _GEO_MEM:
        return _GEO_MEM[ip]

    import urllib.request
    try:
        req = urllib.request.Request(
            f"http://ip-api.com/json/{ip}?fields=status,country,countryCode,city,lat,lon",
            headers={"User-Agent": "loadtest-console/1.0"},
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("status") == "success" and data.get("lat") is not None:
            geo = {
                "lat": float(data["lat"]),
                "lon": float(data["lon"]),
                "city": data.get("city") or "",
                "country": data.get("countryCode") or data.get("country") or region_hint or "",
            }
            _GEO_MEM[ip] = geo
            _save_geo_cache()
            return geo
    except Exception:
        pass

    geo = _fallback_geo(ip, region_hint)
    _GEO_MEM[ip] = geo
    return geo


def _load_proxy_hosts() -> list[str]:
    if not PROXIES_FILE.exists() or proxy_mod is None:
        return []
    try:
        pool, _ = proxy_mod.load(PROXIES_FILE)
        http_pool, _ = proxy_mod.split_by_scheme(pool)
        return [p.host for p in http_pool]
    except Exception:
        return []


def _extract_jtl_event(
    row: dict,
    idx: int,
    status: dict,
    node_map: dict,
    proxy_hosts: list[str],
    dst_info: dict,
    forced_node_key: str = "",
) -> dict:
    plan = (status.get("plan") or "").strip()
    is_proxy = bool(status.get("proxy") or plan.endswith("proxy.jmx"))

    raw_host = (row.get("Hostname") or row.get("hostname") or "").strip()
    src_ip = ""
    src_label = ""
    src_region = "—"

    # JTL 的 threadName 形如 "124.243.169.128-Threads 1-1"，
    # 開頭就是發出這筆請求的節點 IP。代理模式下所有請求都從同一個代理出口，
    # 單看 src_ip 分不出是哪台機器，靠這個才能逐節點上色。
    thread_ip = ""
    m_thread = re.match(r"^(\d{1,3}(?:\.\d{1,3}){3})-", (row.get("threadName") or "").strip())
    if m_thread:
        thread_ip = m_thread.group(1)
    if not thread_ip and forced_node_key:
        # 波次是在節點本機跑的（沒有 -Ghost），threadName 不帶 IP，
        # 由串流端直接指定這份 JTL 屬於哪個節點。
        thread_ip = ((node_map or {}).get(forced_node_key) or {}).get("host", "")

    def _node_key_of(ip: str) -> str:
        if not ip:
            return ""
        for nk, ncfg in (node_map or {}).items():
            if ncfg.get("host") == ip:
                return nk
        for nk, nip in (status.get("node_ips") or {}).items():
            if nip == ip:
                return nk
        return ""

    if is_proxy:
        pool = status.get("proxy_pool") or proxy_hosts or (
            [status["proxy_host"]] if status.get("proxy_host") else []
        )
        if pool:
            chosen_p = pool[idx % len(pool)]
            src_ip = _resolve_host_ip(chosen_p)
            src_label = "proxy"
        elif raw_host:
            src_ip = _resolve_host_ip(raw_host)
            src_label = "proxy"
        else:
            src_ip = "proxy-gateway"
            src_label = "proxy"
        src_geo = _geo_of_ip(src_ip, "")
        src_region = src_geo.get("country") or "PROXY"
        proxy_node_key = _node_key_of(thread_ip)
    else:
        matched_key = ""
        matched_cfg = None
        if thread_ip:
            matched_key = _node_key_of(thread_ip)
            if matched_key:
                matched_cfg = node_map.get(matched_key)
        if not matched_cfg and raw_host:
            if raw_host in node_map:
                matched_key, matched_cfg = raw_host, node_map[raw_host]
            else:
                for nk, ncfg in node_map.items():
                    if ncfg.get("host") == raw_host or nk.lower() == raw_host.lower():
                        matched_key, matched_cfg = nk, ncfg
                        break
        if not matched_cfg:
            node_ips = status.get("node_ips") or {}
            node_keys = list(node_ips.keys()) or list(status.get("nodes") or []) or [
                k for k, v in node_map.items() if v.get("enabled", True)
            ]
            if node_keys:
                matched_key = node_keys[idx % len(node_keys)]
                matched_cfg = node_map.get(matched_key) or {
                    "host": node_ips.get(matched_key, raw_host or matched_key),
                    "region": (status.get("node_regions") or {}).get(matched_key, "—"),
                }
        if matched_cfg:
            src_ip = _resolve_host_ip(matched_cfg.get("host") or matched_key)
            src_label = matched_key
            src_region = matched_cfg.get("region") or "—"
        else:
            src_ip = _resolve_host_ip(raw_host or MASTER_IP)
            src_label = raw_host or "node"
        src_geo = _geo_of_ip(src_ip, src_region)
        if src_region == "—":
            src_region = src_geo.get("country") or "—"

    try:
        ms = int(row.get("elapsed") or 0)
    except ValueError:
        ms = 0
    try:
        ts_ms = int(row.get("timeStamp") or 0)
        ts_str = datetime.fromtimestamp(ts_ms / 1000.0).strftime("%H:%M:%S") if ts_ms else datetime.now().strftime("%H:%M:%S")
    except Exception:
        ts_str = datetime.now().strftime("%H:%M:%S")

    ok = (row.get("success") or "").strip().lower() == "true"
    code = (row.get("responseCode") or ("200" if ok else "ERR")).strip()

    return {
        "seq": idx + 1,
        "ts": ts_str,
        "src_ip": src_ip,
        "src_label": src_label,
        "src_region": src_region,
        "src_geo": src_geo,
        "dst_domain": dst_info["domain"],
        "dst_ip": dst_info["ip"],
        "dst_geo": dst_info["geo"],
        "code": code,
        "ok": ok,
        "ms": ms,
        "mode": "proxy" if is_proxy else "direct",
        "node": (proxy_node_key if is_proxy else src_label) or "",
        "plan": plan or ("oneshot-proxy.jmx" if is_proxy else "oneshot.jmx"),
    }


def _resolve_dst_info(domain: str) -> dict:
    domain = (domain or "").strip()
    if not domain:
        return {"domain": "", "ip": "", "geo": _fallback_geo("target", "US")}
    ip = _resolve_host_ip(domain)
    return {"domain": domain, "ip": ip, "geo": _geo_of_ip(ip, "US")}


# 串流每 0.2 秒跑一輪，若每輪都做 DNS 解析與讀設定檔，2400 併發下
# 會把 CPU 吃光（實測 web 行程吃到 56%）。這些資料變動很慢，快取起來。
_DST_CACHE: dict[str, tuple[float, dict]] = {}
_DST_TTL = 30.0
_NODE_CFG_CACHE: dict[str, tuple[float, dict]] = {}
_PROXY_CACHE: dict[str, tuple[float, list]] = {}
_SLOW_TTL = 5.0


def _resolve_dst_cached(domain: str) -> dict:
    key = (domain or "").strip()
    now = time.time()
    hit = _DST_CACHE.get(key)
    if hit and now - hit[0] < _DST_TTL:
        return hit[1]
    info = _resolve_dst_info(key)
    _DST_CACHE[key] = (now, info)
    return info


def _node_cfg_cached() -> dict:
    now = time.time()
    hit = _NODE_CFG_CACHE.get("nodes")
    if hit and now - hit[0] < _SLOW_TTL:
        return hit[1]
    nodes = load_config().get("nodes", {})
    _NODE_CFG_CACHE["nodes"] = (now, nodes)
    return nodes


def _proxy_hosts_cached() -> list:
    now = time.time()
    hit = _PROXY_CACHE.get("hosts")
    if hit and now - hit[0] < _SLOW_TTL:
        return hit[1]
    hosts = _load_proxy_hosts()
    _PROXY_CACHE["hosts"] = (now, hosts)
    return hosts


def _latest_jtl_file() -> Optional[Path]:
    if not RESULTS_DIR.exists():
        return None
    files = sorted(RESULTS_DIR.glob("*.jtl"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


@app.get("/api/loadtest/map-init")
async def loadtest_map_init(user: dict = Depends(require_perm("status", write=False))):
    is_viewer = user.get("role") == "viewer"
    nodes_cfg = load_config().get("nodes", {})
    nodes_out = []
    for key, cfg in nodes_cfg.items():
        st = state_of(key)
        host = cfg.get("host", "")
        region = cfg.get("region", "—")
        geo = await asyncio.to_thread(_geo_of_ip, host, region)
        nodes_out.append({
            "key": key,
            "host": host,
            "region": region,
            "online": st.online,
            "enabled": bool(cfg.get("enabled", True)),
            "geo": geo,
        })

    targets_out = []
    for k, v in load_targets().get("targets", {}).items():
        domain = v.get("domain", "")
        dst = await asyncio.to_thread(_resolve_dst_info, domain)
        targets_out.append({
            "key": k,
            "domain": domain,
            "ip": dst["ip"],
            "plan": v.get("plan", ""),
            "status": v.get("status", ""),
            "geo": dst["geo"],
        })

    proxies_out = []
    if not is_viewer or has_perm(user, "status"):
        for ph in await asyncio.to_thread(_load_proxy_hosts):
            ip = await asyncio.to_thread(_resolve_host_ip, ph)
            geo = await asyncio.to_thread(_geo_of_ip, ip, "")
            proxies_out.append({"ip": ip, "region": geo.get("country") or "—", "geo": geo})
            if len(proxies_out) >= 60:
                break

    latest_jtl = await asyncio.to_thread(_latest_jtl_file)
    lt = await asyncio.to_thread(loadtest_status)
    return {
        "master": {
            "ip": MASTER_IP,
            "geo": await asyncio.to_thread(_geo_of_ip, MASTER_IP, "HK"),
        },
        "nodes": nodes_out,
        "targets": targets_out,
        "proxies": proxies_out,
        "loadtest": lt,
        "latest_stem": latest_jtl.stem if latest_jtl else "",
    }


# ---------------------------------------------------------------- 追加波次
# 壓測執行中想加大壓力時，對新節點另開一波並行壓測。
# JMeter 的引擎清單啟動後就固定，所以只能在「另一個行程」裡跑，
# 主測試不受影響，代價是報告分成多份。
# 注意：RESULTS_DIR 在本檔後段才定義，這裡不能用它，否則匯入即失敗
WAVES_FILE = PROJECT_DIR / "results" / "waves.json"
BOOST_REQUEST = PROJECT_DIR / "results" / "control" / "boost.json"


def load_waves() -> dict:
    try:
        data = json.loads(WAVES_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("waves"), list):
            return data
    except Exception:
        pass
    return {"test": {}, "waves": []}


# ---------------------------------------------------------------- 流量估算
# 壓測跑的是代理，流量是要錢的。開測前先估「這個併發跑這麼久會吃多少 GB」，
# 用同一目標上一場的實測延遲與平均位元組數來算，比憑感覺猜準得多。
_EST_CACHE: dict[str, tuple[float, dict]] = {}
_EST_TTL = 60.0


def _jtl_profile(path: Path, tail_bytes: int = 2_000_000) -> dict:
    """從 JTL 算出平均延遲與每筆請求的位元組數。

    只讀檔尾約 2MB（幾千筆），估算用不著整份檔案；
    壓測進行中 JTL 會長到幾十萬行，整份讀會卡住事件迴圈。
    """
    total = 0
    ms_sum = 0.0
    byte_sum = 0.0
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        size = fh.seek(0, 2)
        if size > tail_bytes:
            fh.seek(size - tail_bytes)
            fh.readline()  # 丟掉可能被截斷的半行
        else:
            fh.seek(0)
        reader = csv.DictReader(fh)
        for row in reader:
            total += 1
            try:
                ms_sum += float(row.get("elapsed") or 0)
            except ValueError:
                pass
            for field in ("bytes", "sentBytes"):
                try:
                    byte_sum += float(row.get(field) or 0)
                except ValueError:
                    pass
    if not total:
        return {}
    return {
        "samples": total,
        "avg_ms": round(ms_sum / total, 1),
        "avg_bytes": round(byte_sum / total, 1),
    }


def _target_jtl(key: str) -> Optional[Path]:
    results = PROJECT_DIR / "results"
    if not results.exists():
        return None
    if key:
        files = sorted(results.glob(f"{key}-*.jtl"), key=lambda f: f.stat().st_mtime, reverse=True)
        if files:
            return files[0]
    files = sorted(results.glob("*.jtl"), key=lambda f: f.stat().st_mtime, reverse=True)
    return files[0] if files else None


@app.get("/api/loadtest/estimate")
async def loadtest_estimate(
    threads: int,
    duration: int,
    key: str = "",
    user: dict = Depends(require_perm("status", write=False)),
):
    """估算指定併發與時長會產生多少請求與多少流量。

    假設每個執行緒依上一場的平均延遲循環送請求：
        每秒請求數 ≈ threads ÷ (平均延遲 / 1000)
        總請求數   ≈ 每秒請求數 × 時長
        流量       ≈ 總請求數 × 每筆位元組（含送出）
    再乘 1.15 作為連線與標頭的額外開銷。
    """
    if threads < 1 or duration < 1:
        raise HTTPException(status_code=400, detail="併發與時長需大於 0")

    cache_key = key or "__latest__"
    now = time.time()
    cached = _EST_CACHE.get(cache_key)
    if cached and now - cached[0] < _EST_TTL:
        profile = cached[1]
        source = cached[2] if len(cached) > 2 else ""
    else:
        jtl = await asyncio.to_thread(_target_jtl, key)
        if not jtl:
            return {"ok": False, "reason": "沒有歷史壓測資料可以參考",
                    "threads": threads, "duration": duration}
        profile = await asyncio.to_thread(_jtl_profile, jtl)
        source = jtl.name
        if not profile:
            return {"ok": False, "reason": "歷史資料為空", "threads": threads, "duration": duration}
        _EST_CACHE[cache_key] = (now, profile, source)

    avg_ms = max(1.0, profile["avg_ms"])
    rps = threads / (avg_ms / 1000.0)
    requests = rps * duration
    gb = requests * profile["avg_bytes"] * 1.15 / 1e9

    return {
        "ok": True,
        "threads": threads,
        "duration": duration,
        "avg_ms": profile["avg_ms"],
        "avg_bytes": profile["avg_bytes"],
        "rps": round(rps, 1),
        "requests": int(requests),
        "gb": round(gb, 2),
        "source": source,
        "samples": profile["samples"],
    }


@app.get("/api/loadtest/waves")
async def loadtest_waves(user: dict = Depends(require_perm("status", write=False))):
    """目前主測試的狀態 + 已追加的波次，供網頁顯示與決定能否再加。"""
    lt = await asyncio.to_thread(loadtest_status)
    data = await asyncio.to_thread(load_waves)
    nodes_cfg = load_config().get("nodes", {})
    used = set(lt.get("nodes") or [])
    free = [
        k for k, v in nodes_cfg.items()
        if v.get("enabled", True) and k not in used
    ]

    pool_count = 0
    if lt.get("proxy"):
        try:
            pool_count = len(await asyncio.to_thread(_load_proxy_hosts) or [])
        except Exception:
            pool_count = 0

    waves = data.get("waves", [])
    return {
        "ok": True,
        "running": lt.get("state") == "running",
        "test": {
            "key": lt.get("key", ""),
            "domain": lt.get("domain", ""),
            "threads": lt.get("threads", 0),
            "nodes": list(used),
            "proxy": bool(lt.get("proxy")),
            "elapsed": lt.get("elapsed", 0),
            "duration": lt.get("duration", 0),
            "started_ts": lt.get("started_ts"),
        },
        "waves": waves,
        "free_nodes": free,
        # 代理模式時，追加的伺服器必須用不同入口；pool 至少要「已用 + 1」個
        "proxy_pool_size": pool_count,
        # 輪換閘道共用一個入口也會拿到不同出口 IP，所以有代理就能追加；
        # 靜態代理才需要「入口數 > 已用波次 + 1」。
        "proxy_rotating": (os.getenv("PROXY_ROTATING", "true").strip().lower()
                           in ("1", "true", "yes", "on")),
        "can_boost": bool(lt.get("state") == "running" and free
                          and (not lt.get("proxy") or pool_count >= 1)),
    }


class BoostIn(BaseModel):
    threads: int
    nodes: list[str] = []


@app.post("/api/loadtest/boost")
async def loadtest_boost(body: BoostIn, user: dict = Depends(require_perm("deploy", write=True))):
    """把追加請求寫進控制檔，由 Bot 的 watcher 接手執行。

    壓測的 JMeter 指令組裝、代理分配都只有 Bot 那邊有完整邏輯，
    網頁不重寫一份，避免兩邊行為分歧。
    """
    if body.threads < 1 or body.threads > 10000:
        raise HTTPException(status_code=400, detail="併發數須介於 1 ~ 10000")

    lt = await asyncio.to_thread(loadtest_status)
    if lt.get("state") != "running":
        raise HTTPException(status_code=409, detail="目前沒有執行中的壓測")

    if BOOST_REQUEST.exists():
        raise HTTPException(status_code=409, detail="上一個追加請求還在處理中")

    BOOST_REQUEST.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "key": lt.get("key", ""),
        "threads": body.threads,
        "nodes": body.nodes,
        "operator": user.get("username") or "web",
        "ts": time.time(),
    }
    tmp = BOOST_REQUEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(BOOST_REQUEST)
    audit("WEB-BOOST", user.get("username") or "-",
          f"{payload['key']} threads={body.threads} nodes={','.join(body.nodes) or 'auto'}")
    return {"ok": True, "message": "已送出追加請求，Bot 會在 2 秒內接手"}


@app.get("/api/loadtest/replay")
async def loadtest_replay(
    stem: str = "",
    limit: int = 120,
    _=Depends(require_perm("status", write=False)),
):
    limit = max(1, min(limit, 200))
    if stem:
        jtl_path = _result_path(stem)
    else:
        jtl_path = await asyncio.to_thread(_latest_jtl_file)
        if not jtl_path:
            return {"ok": True, "stem": "", "meta": {}, "items": []}

    meta_path = RESULTS_DIR / f"{jtl_path.stem}.meta.json"
    meta = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}

    status_ctx = {
        "domain": meta.get("domain", ""),
        "plan": meta.get("plan", "oneshot.jmx"),
        "nodes": meta.get("nodes", []),
        "node_ips": meta.get("node_ips", {}),
        "node_regions": meta.get("node_regions", {}),
        "proxy": meta.get("proxy", False),
        "proxy_host": meta.get("proxy_host", ""),
        "proxy_pool": meta.get("proxy_pool", []),
    }
    node_map = load_config().get("nodes", {})
    proxy_hosts = await asyncio.to_thread(_load_proxy_hosts)
    dst_info = await asyncio.to_thread(_resolve_dst_info, status_ctx["domain"])

    def _read_rows():
        out = []
        with open(jtl_path, encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.DictReader(f)
            for idx, row in enumerate(reader):
                if idx >= limit:
                    break
                out.append(_extract_jtl_event(row, idx, status_ctx, node_map, proxy_hosts, dst_info))
        return out

    items = await asyncio.to_thread(_read_rows)
    return {"ok": True, "stem": jtl_path.stem, "meta": meta, "items": items}


@app.get("/api/loadtest/stream")
async def loadtest_stream(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登入")
    if not has_perm(user, "status", write=False):
        raise HTTPException(status_code=403, detail="沒有即時壓測狀態檢視權限")

    async def event_gen():
        main_jtl: Optional[Path] = None
        # 每份 JTL 各自維護讀取位置；波次的檔案帶上它所屬的節點名稱
        tails: dict[str, dict] = {}
        total_cnt = 0
        err_cnt = 0
        ms_sum = 0
        last_tick = 0.0
        last_keepalive = 0.0
        rate_window: deque[tuple[float, int]] = deque()

        while True:
            if await request.is_disconnected():
                return

            lt = await asyncio.to_thread(loadtest_status)
            state = lt.get("state", "idle")
            jtl_name = (lt.get("jtl") or "").strip()
            if not jtl_name and state == "running":
                # 相容舊版 bot：狀態檔沒有 jtl 欄位時，退回最新的 jtl
                latest = await asyncio.to_thread(_latest_jtl_file)
                jtl_name = latest.name if latest else ""
            jtl_path = (RESULTS_DIR / jtl_name) if jtl_name else None

            # 換場（新的主測試）時重置統計
            if jtl_path and jtl_path != main_jtl:
                main_jtl = jtl_path
                tails.clear()
                total_cnt = 0
                err_cnt = 0
                ms_sum = 0
                rate_window.clear()

            # 要追的檔案：主測試 + 進行中波次的每台節點
            wanted: dict[str, str] = {}
            if main_jtl:
                wanted[str(main_jtl)] = ""
            # 分流模式：每一組寫自己的 JTL，全部都要追
            for shard in (lt.get("shards") or []):
                sname = shard.get("jtl") or ""
                if not sname:
                    continue
                spath = RESULTS_DIR / sname
                if spath.exists():
                    wanted[str(spath)] = ""
            wave_data = await asyncio.to_thread(load_waves)
            for w in wave_data.get("waves", []):
                if w.get("status") not in ("running", "done"):
                    continue
                stem = w.get("stem") or ""
                if not stem:
                    continue
                for node_key in (w.get("nodes") or []):
                    wpath = RESULTS_DIR / f"{stem}-{node_key}.jtl"
                    if wpath.exists():
                        wanted[str(wpath)] = node_key

            for gone in [k for k in tails if k not in wanted]:
                tails.pop(gone, None)
            for path_str, node_key in wanted.items():
                if path_str not in tails:
                    tails[path_str] = {
                        "path": Path(path_str), "pos": 0, "headers": [],
                        "node": node_key,
                    }

            new_rows: list[tuple[dict, str]] = []
            if tails:

                def _tail_all():
                    out: list[tuple[dict, str]] = []
                    for t in tails.values():
                        fp = t["path"]
                        if not fp.exists():
                            continue
                        with open(fp, "r", encoding="utf-8", errors="replace", newline="") as f:
                            f.seek(t["pos"])
                            chunk = f.read()
                            t["pos"] = f.tell()
                        if not chunk:
                            continue
                        lines = chunk.splitlines()
                        if not t["headers"] and lines:
                            t["headers"] = next(csv.reader([lines[0]]))
                            lines = lines[1:]
                        if not t["headers"]:
                            continue
                        for parsed in csv.reader(lines):
                            if len(parsed) < len(t["headers"]):
                                continue
                            out.append((dict(zip(t["headers"], parsed)), t["node"]))
                    return out

                new_rows = await asyncio.to_thread(_tail_all)

            now = time.time()
            if new_rows:
                node_map = await asyncio.to_thread(_node_cfg_cached)
                proxy_hosts = await asyncio.to_thread(_proxy_hosts_cached)
                dst_info = await asyncio.to_thread(_resolve_dst_cached, lt.get("domain", ""))

                batch_n = len(new_rows)
                for r, _node in new_rows:
                    total_cnt += 1
                    if (r.get("success") or "").strip().lower() != "true":
                        err_cnt += 1
                    try:
                        ms_sum += int(r.get("elapsed") or 0)
                    except ValueError:
                        pass

                rate_window.append((now, batch_n))
                while rate_window and now - rate_window[0][0] > 3.0:
                    rate_window.popleft()

                # 1 request = 1 arc when <= 20 per 0.2s tick; otherwise sample evenly with weight
                max_emit = 20
                step = max(1, batch_n // max_emit) if batch_n > max_emit else 1
                emitted = 0
                for offset, (r, node_key) in enumerate(new_rows):
                    if offset % step == 0 and emitted < max_emit:
                        evt = await asyncio.to_thread(
                            _extract_jtl_event, r, total_cnt - batch_n + offset, lt,
                            node_map, proxy_hosts, dst_info, node_key,
                        )
                        if step > 1:
                            evt["weight"] = step
                        yield f"event: req\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n"
                        emitted += 1

            if now - last_tick >= 0.5:
                last_tick = now
                while rate_window and now - rate_window[0][0] > 3.0:
                    rate_window.popleft()
                span = max(0.5, now - rate_window[0][0]) if rate_window else 1.0
                rps = round(sum(c for _, c in rate_window) / span, 1) if rate_window else 0.0
                dst_info = await asyncio.to_thread(_resolve_dst_cached, lt.get("domain", "")) if lt.get("domain") else None
                tick_payload = {
                    "loadtest": lt,
                    "total": total_cnt or lt.get("requests") or 0,
                    "errors": err_cnt,
                    "rps": rps,
                    "avg_ms": round(ms_sum / total_cnt) if total_cnt else 0,
                    "dst": dst_info,
                }
                yield f"event: tick\ndata: {json.dumps(tick_payload, ensure_ascii=False)}\n\n"
            elif now - last_keepalive >= 10.0:
                last_keepalive = now
                yield ": keepalive\n\n"

            await asyncio.sleep(0.3 if state == "running" else 1.0)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------- 報告下載

RESULTS_DIR = PROJECT_DIR / "results"


def _result_path(stem: str) -> Path:
    if not stem or "/" in stem or "\\" in stem or stem.startswith("."):
        raise HTTPException(status_code=400, detail="結果名稱不合法")
    path = RESULTS_DIR / f"{stem}.jtl"
    if not path.exists():
        raise HTTPException(status_code=404, detail="找不到該次結果")
    return path


@app.get("/api/results")
async def list_results_api(_=Depends(require_perm("reports", write=False))):
    items = await asyncio.to_thread(report_mod.list_results, RESULTS_DIR, 30)
    return {"items": items}


@app.get("/api/results/{stem}/report")
async def download_report(
    stem: str,
    format: str = "html",
    _=Depends(require_perm("reports", write=False)),
):
    path = _result_path(stem)
    if format == "md":
        body = await asyncio.to_thread(report_mod.render_markdown, path)
        return Response(
            content=body,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{stem}.md"'},
        )
    body = await asyncio.to_thread(report_mod.render_html, path)
    return Response(
        content=body,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{stem}.html"'},
    )


@app.get("/api/results/{stem}/raw")
async def download_raw(
    stem: str,
    kind: str = "jtl",
    _=Depends(require_perm("reports", write=False)),
):
    path = _result_path(stem)
    target = path if kind != "log" else RESULTS_DIR / f"{stem}-jmeter.log"
    if not target.exists():
        raise HTTPException(status_code=404, detail="找不到該檔案")
    return FileResponse(target, filename=target.name, media_type="application/octet-stream")


@app.get("/api/nodes/{key}/inspect")
async def inspect_node(key: str, _=Depends(require_perm("nodes", write=True))):
    cfg = load_config().get("nodes", {}).get(key)
    if not cfg:
        raise HTTPException(status_code=404, detail="節點不存在")
    if not shutil.which("ssh"):
        raise HTTPException(status_code=400, detail="本機沒有 ssh 指令")

    remote = (
        "echo '== 服務狀態 =='; systemctl is-active jmeter-server 2>&1; "
        "echo; echo '== 監聽埠 =='; ss -lnt 2>/dev/null | grep -E ':1099|:4000' || echo '未監聽'; "
        "echo; echo '== JMeter =='; /opt/jmeter/bin/jmeter -v 2>&1 | head -2; "
        "echo; echo '== 硬體 =='; nproc; free -m | head -2; "
        "echo; echo '== 負載 =='; uptime; "
        "echo; echo '== 磁碟 =='; df -h / | tail -1"
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", *SSH_OPTS, f"{SSH_USER}@{cfg['host']}", remote,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=25)
        text = out.decode("utf-8", "replace").strip()
        return {"ok": proc.returncode == 0, "output": text or "（無輸出）"}
    except asyncio.TimeoutError:
        return {"ok": False, "output": "連線逾時（25 秒）"}
    except Exception as exc:
        return {"ok": False, "output": f"執行失敗：{exc}"}


@app.post("/api/deploy")
async def start_deploy(
    body: DeployBody,
    request: Request,
    _=Depends(require_perm("deploy", write=True)),
):
    if CURRENT["job"] is not None:
        raise HTTPException(status_code=409, detail="已有部署任務在執行中")

    nodes = load_config().get("nodes", {})
    if body.scope == "all":
        keys = [
            k for k, v in nodes.items()
            if body.include_disabled or v.get("enabled", True)
        ]
        if not keys:
            raise HTTPException(status_code=400, detail="沒有符合條件的節點")
        title = f"部署全部節點（{len(keys)} 台）"
    elif body.scope == "node":
        if not body.key or body.key not in nodes:
            raise HTTPException(status_code=400, detail="節點不存在")
        keys = [body.key]
        title = f"部署節點 {body.key}"
    else:
        raise HTTPException(status_code=400, detail="scope 只能是 all 或 node")

    if not shutil.which("ssh"):
        raise HTTPException(status_code=400, detail="本機沒有 ssh 指令，無法遠端部署")

    job = Job(body.scope, title, keys)
    JOBS[job.id] = job
    CURRENT["job"] = job
    audit("DEPLOY", request.client.host if request.client else "-",
          f"{job.id} {body.scope} {','.join(keys)}")
    asyncio.create_task(run_deploy(job, keys, MASTER_IP))
    return {"job_id": job.id, "title": title, "keys": keys}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, _=Depends(require_perm("deploy", write=False))):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任務不存在")
    return {**job.summary(), "lines": list(job.lines)[-200:]}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, _=Depends(require_perm("deploy", write=True))):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任務不存在")
    if job.status != "running":
        return {"ok": False, "detail": "任務已結束"}
    job.cancel_flag = True
    if job.proc and job.proc.returncode is None:
        try:
            job.proc.kill()
        except Exception:
            pass
    audit("CANCEL", "-", job_id)
    return {"ok": True}


@app.get("/api/jobs/{job_id}/stream")
async def stream_job(job_id: str, request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登入")
    if not has_perm(user, "deploy", write=False):
        raise HTTPException(status_code=403, detail="沒有部署終端檢視權限")
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任務不存在")

    queue: asyncio.Queue = asyncio.Queue(maxsize=2000)

    async def event_stream():
        for entry in list(job.lines):
            yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
        if job.status != "running":
            yield "event: end\ndata: {}\n\n"
            return
        job.subs.add(queue)
        try:
            while True:
                try:
                    entry = await asyncio.wait_for(queue.get(), 15)
                except asyncio.TimeoutError:
                    if job.status != "running" and queue.empty():
                        yield "event: end\ndata: {}\n\n"
                        return
                    yield ": keepalive\n\n"
                    continue
                if entry.get("end"):
                    yield "event: end\ndata: {}\n\n"
                    return
                yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
        finally:
            job.subs.discard(queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/session")
async def session_info(request: Request):
    users = load_users().get("users", {})
    user = current_user(request)
    return {
        "authed": user is not None,
        "setup_required": len(users) == 0,
        "user": _user_public(user["username"], user) if user else None,
    }


# ---------------------------------------------------------------- 靜態資源

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("WEB_HOST", "0.0.0.0"),
        port=int(os.getenv("WEB_PORT", "8080")),
        log_level="info",
    )
