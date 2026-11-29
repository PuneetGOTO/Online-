"""讀取節點 SSH 憑證（與 web/app.py 共用同一份加密檔）。

壓測波次要直接 SSH 進節點跑 JMeter，需要節點的使用者名稱與密碼/金鑰。
憑證由網頁端的部署流程寫入 config/credentials.json，以 WEB_TOKEN 派生金鑰加密。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
CRED_FILE = PROJECT_DIR / "config" / "credentials.json"


def _fernet():
    from cryptography.fernet import Fernet

    token = (os.getenv("WEB_TOKEN") or "").strip()
    if not token:
        return None
    key = base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest())
    return Fernet(key)


def get_cred(key: str) -> dict | None:
    """回傳 {user, password, private_key}；找不到或無法解密回 None。"""
    try:
        data = json.loads(CRED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    item = data.get(key)
    if not item:
        return None
    f = _fernet()
    out = {"user": item.get("user", "root"), "password": "", "private_key": ""}
    for field in ("password", "private_key"):
        raw = item.get(field) or ""
        if not raw:
            continue
        if f is None:
            continue
        try:
            out[field] = f.decrypt(raw.encode()).decode()
        except Exception:
            out[field] = ""
    return out
