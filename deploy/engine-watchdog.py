#!/usr/bin/env python3
"""壓測引擎看門狗。

用途
----
JMeter 分散式的遠端引擎是獨立行程，master 消失不會讓它停，它會照原本的
時長一路跑完。實際發生過：主機 OOM 殺掉 bot，節點上的引擎又繼續打了十幾
分鐘，把目標網站打到 502。

bot 自己會在開機、中止、開測前清引擎，但如果 bot 根本沒重啟（主機卡死、
斷電、systemd 沒拉起來），就沒有人收尾。這個腳本每兩分鐘檢查一次：

  沒有壓測在跑，但節點上還有連線 → 重啟該節點的 jmeter-server

判斷依據只看狀態檔與實際連線數，不依賴 bot 是否活著。
"""
from __future__ import annotations

import io
import sys
import time
from pathlib import Path

PROJECT = Path("/opt/loadtest-platform")
sys.path.insert(0, str(PROJECT))

import paramiko  # noqa: E402

import web.app as A  # noqa: E402

PROXY_PORTS = (":6666", ":443")


def _connect(cfg: dict, cred: dict) -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs = {
        "hostname": cfg["host"],
        "port": int(cfg.get("ssh_port", 22)),
        "username": cred.get("user", "root"),
        "timeout": 12,
        "banner_timeout": 12,
        "auth_timeout": 12,
        "allow_agent": False,
        "look_for_keys": False,
    }
    if cred.get("private_key"):
        kwargs["pkey"] = paramiko.Ed25519Key.from_private_key(io.StringIO(cred["private_key"]))
    else:
        kwargs["password"] = cred.get("password", "")
    client.connect(**kwargs)
    return client


def main() -> int:
    status = A.loadtest_status()
    if status.get("state") == "running":
        return 0  # 正常壓測中，不要動

    nodes = A.load_config().get("nodes", {})
    if not nodes:
        return 0

    fixed = 0
    for key, cfg in nodes.items():
        cred = A.get_cred(key) or {}
        try:
            client = _connect(cfg, cred)
        except Exception:
            continue
        try:
            pattern = "|".join(PROXY_PORTS)
            _, out, _ = client.exec_command(
                f"ss -tn state established 2>/dev/null | grep -cE '{pattern}' || true",
                timeout=20,
            )
            raw = out.read().decode("utf-8", "replace").strip()
            count = int(raw or 0)
            if count <= 0:
                continue
            client.exec_command(
                "systemctl restart jmeter-server >/dev/null 2>&1; "
                "pkill -f 'ApacheJMeter.jar -n' 2>/dev/null; true",
                timeout=40,
            )[1].channel.recv_exit_status()

            # 重啟後再確認一次：正常情況連線應該歸零。
            # 若還在，代表來源不是 JMeter，重啟引擎沒有用——記下來讓人有線索，
            # 而不是每兩分鐘安安靜靜地重啟一次。
            time.sleep(2)
            _, out2, _ = client.exec_command(
                f"ss -tnp state established 2>/dev/null | grep -E '{pattern}' "
                f"| grep -oE 'pid=[0-9]+' | sort -u | head -3; "
                f"ss -tn state established 2>/dev/null | grep -cE '{pattern}' || true",
                timeout=20,
            )
            body = out2.read().decode("utf-8", "replace").strip().splitlines()
            pids = [b.strip() for b in body if b.startswith("pid=")]
            left = int(body[-1]) if body and body[-1].strip().isdigit() else 0

            if left > 0:
                A.audit("WATCHDOG-STUCK", key,
                        f"重啟引擎後仍有 {left} 條連線，來源不是 JMeter：{','.join(pids) or '未知'}")
            else:
                A.audit("WATCHDOG", key, f"狀態為 {status.get('state')} 但仍有 {count} 條連線，已重啟引擎")
                fixed += 1
        except Exception as exc:
            A.audit("WATCHDOG-ERR", key, f"{type(exc).__name__}: {exc}"[:120])
        finally:
            client.close()

    if fixed:
        print(f"已停止 {fixed} 台節點上殘留的壓測")
    return 0


if __name__ == "__main__":
    sys.exit(main())
