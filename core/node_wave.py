"""在節點本機直接跑 JMeter 的波次執行器。

為什麼不用分散式
----------------
JMeter 分散式需要 master 用 RMI 指揮引擎，但同一台機器上只能有一個 master
（jmeter.properties 的 client.rmi.localport 是固定的），第二個 master 在
rconfigure() 就會失敗：

    java.rmi.MarshalException ... NotSerializableException

而「壓測中追加節點」天生就是第二個行程。所以波次改成：SSH 進目標節點，
在那台機器上直接 `jmeter -n` 跑，不經 RMI。

好處
----
- 完全不會跟主測試的 master 衝突
- 流量仍然從那台節點出去（來源 IP 正確）
- 單節點本來就不需要分散式

代價
----
計畫要上傳到節點，跑完要把 JTL 抓回來。
"""
from __future__ import annotations

import io
import threading
import time
from pathlib import Path
from typing import Callable

import paramiko

REMOTE_JMETER = "/opt/jmeter/bin/jmeter"
REMOTE_DIR = "/tmp/loadtest-wave"


def _connect(host: str, port: int, user: str, password: str, private_key: str,
             timeout: float = 20.0) -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs = {
        "hostname": host,
        "port": port,
        "username": user or "root",
        "timeout": timeout,
        "banner_timeout": timeout,
        "auth_timeout": timeout,
        "allow_agent": False,
        "look_for_keys": False,
    }
    if private_key:
        kwargs["pkey"] = paramiko.Ed25519Key.from_private_key(io.StringIO(private_key))
    else:
        kwargs["password"] = password
    client.connect(**kwargs)
    return client


def _run_one(host: str, port: int, user: str, password: str, private_key: str,
             plan_bytes: bytes, plan_name: str, plan_args: list[str],
             threads: int, ramp: int, duration: int, tag: str,
             local_jtl: Path, on_progress: Callable[[int], None],
             poll: float = 3.0) -> dict:
    """在單一節點上跑一場 JMeter，回傳結果摘要。"""
    stem = f"wave-{tag}"
    remote_jtl = f"{REMOTE_DIR}/{stem}.jtl"
    remote_log = f"{REMOTE_DIR}/{stem}.log"
    remote_plan = f"{REMOTE_DIR}/{stem}.jmx"

    client = None
    try:
        client = _connect(host, port, user, password, private_key)
        sftp = client.open_sftp()
        try:
            sftp.stat(REMOTE_DIR)
        except IOError:
            client.exec_command(f"mkdir -p {REMOTE_DIR}")[1].channel.recv_exit_status()
        with sftp.open(remote_plan, "wb") as fh:
            fh.write(plan_bytes)
        sftp.close()

        args = " ".join(plan_args)
        cmd = (
            f"rm -f {remote_jtl} {remote_log}; "
            f"cd {REMOTE_DIR} && nohup {REMOTE_JMETER} -n -t {remote_plan} {args} "
            f"-Jthreads={threads} -Jramp={ramp} -Jduration={duration} "
            f"-l {remote_jtl} > {remote_log} 2>&1 & echo $!"
        )
        _, stdout, _ = client.exec_command(cmd, timeout=30)
        pid = stdout.read().decode().strip().splitlines()[-1].strip()

        deadline = time.time() + duration + 90
        last = 0
        while time.time() < deadline:
            time.sleep(poll)
            _, out, _ = client.exec_command(
                f"wc -l < {remote_jtl} 2>/dev/null || echo 0; "
                f"kill -0 {pid} 2>/dev/null && echo alive || echo gone",
                timeout=20,
            )
            body = out.read().decode().strip().splitlines()
            count = int((body[0] or "0").strip() or 0) if body else 0
            if count > last:
                last = count
                on_progress(count)
            if len(body) > 1 and body[1].strip() == "gone":
                break

        # 抓回 JTL（有就抓，沒有代表完全沒送出去）
        local_jtl.parent.mkdir(parents=True, exist_ok=True)
        rows = 0
        try:
            sftp = client.open_sftp()
            sftp.get(remote_jtl, str(local_jtl))
            sftp.close()
            with open(local_jtl, encoding="utf-8", errors="replace") as fh:
                rows = max(0, sum(1 for _ in fh) - 1)
        except IOError:
            rows = 0
            local_jtl.write_text("", encoding="utf-8")

        # 失敗時把遠端日誌尾段帶回來，方便判斷原因
        tail = ""
        if rows == 0:
            _, out, _ = client.exec_command(f"tail -6 {remote_log} 2>/dev/null", timeout=20)
            tail = out.read().decode("utf-8", "replace").strip()[:500]

        return {"host": host, "rows": rows, "log_tail": tail}
    finally:
        if client is not None:
            client.close()


def run_wave_local(nodes: list, plan_bytes: bytes, plan_name: str,
                   plan_args: list[str], threads_per_node: int, duration: int,
                   tag: str, out_dir: Path,
                   on_progress: Callable[[int], None]) -> dict:
    """多節點並行：每個節點各跑一場本機 JMeter，進度累加。

    nodes: [{"host","port","user","password","private_key","name"}]
    """
    total = {"rows": 0}
    lock = threading.Lock()

    def worker(node: dict) -> dict:
        ramp = max(5, min(threads_per_node // 2 or 5, max(5, duration // 3)))

        def bump(count: int) -> None:
            with lock:
                total["rows"] += max(0, count - getattr(bump, "last_" + node["name"], 0))
                setattr(bump, "last_" + node["name"], count)
                on_progress(total["rows"])

        return _run_one(
            host=node["host"], port=int(node.get("port", 22)),
            user=node.get("user", "root"), password=node.get("password", ""),
            private_key=node.get("private_key", ""),
            plan_bytes=plan_bytes, plan_name=plan_name, plan_args=plan_args,
            threads=threads_per_node, ramp=ramp, duration=duration,
            tag=f"{tag}-{node['name']}",
            local_jtl=out_dir / f"{tag}-{node['name']}.jtl",
            on_progress=bump,
        )

    results = []
    errors = []
    threads = []
    for node in nodes:
        t = threading.Thread(target=lambda n=node: results.append(worker(n)), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()

    rows = sum(r.get("rows", 0) for r in results)
    tails = [r.get("log_tail", "") for r in results if r.get("log_tail")]
    return {"rows": rows, "nodes": results, "errors": errors, "log_tail": " | ".join(tails)[:600]}

def run_shards(shards: list, plan_bytes: bytes, plan_name: str, duration: int,
               out_dir: Path, on_progress: Callable[[int], None]) -> dict:
    """多組分流：每組一個代理入口，各自跑一個 JMeter 行程。

    為什麼要拆行程：JMeter 的代理設定是行程層級的（-GproxyHost），
    同一行程內所有執行緒只能共用一個代理。要「600 條走 A 地區、600 條走
    B 地區」，只能一個地區一個行程。

    shards: [{"name","node":{host,port,user,password,private_key},"threads","plan_args"}]
    """
    lock = threading.Lock()
    total = {"rows": 0}
    counters: dict[str, int] = {}

    def worker(shard: dict) -> dict:
        name = shard["name"]
        counters[name] = 0
        node = shard["node"]

        def bump(count: int) -> None:
            with lock:
                total["rows"] += max(0, count - counters[name])
                counters[name] = count
                on_progress(total["rows"])

        return _run_one(
            host=node["host"], port=int(node.get("port", 22)),
            user=node.get("user", "root"), password=node.get("password", ""),
            private_key=node.get("private_key", ""),
            plan_bytes=plan_bytes, plan_name=plan_name,
            plan_args=shard["plan_args"],
            threads=int(shard["threads"]),
            ramp=max(5, min(int(shard["threads"]) // 2 or 5, max(5, duration // 3))),
            duration=duration, tag=f"{shard['tag']}-{name}",
            local_jtl=out_dir / f"{shard['tag']}-{name}.jtl",
            on_progress=bump,
        )

    results = []
    threads = []
    for shard in shards:
        t = threading.Thread(target=lambda s=shard: results.append(worker(s)), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()

    rows = sum(r.get("rows", 0) for r in results)
    tails = [r.get("log_tail", "") for r in results if r.get("log_tail")]
    return {"rows": rows, "shards": results, "log_tail": " | ".join(tails)[:600]}
