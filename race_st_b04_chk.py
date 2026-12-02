#!/usr/bin/env python3
"""seedtrial-bugfix-04 · race_st_b04_chk
并发双请求脚本：两路 / P6(>110) 路并发抢占位键「对照封存互斥」。

收口判据：同一 DUS 审查的并发封存请求中恰好一路 200（盖一次封存戳），
其余全部 409；落败会话只留下「封存争用痕」（audit action 含「争用」或
target=对照封存互斥，且 detail 绑定本 dus_id），不得出现
「本季无对照品种」正式误拒记录。

用法：
  # 自建临时库 + 临时 uvicorn（默认，需用装了 requirements 的解释器运行）
  python race_st_b04_chk.py --self --pressure 120
  # 打已在运行的服务（如 docker compose 起的 12720）
  python race_st_b04_chk.py --base-url http://127.0.0.1:12720 --pressure 120

退出码 0 = 争用已收口；1 = 仍双成/未收口或环境不可用。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT / "backend"
MUTEX_KEY = "对照封存互斥"
ACCOUNT = os.environ.get("ST_B04_USER", "dispatcher")
PASSWORD = os.environ.get("ST_B04_PASS", "seedtrial")
PASS_SCORES = {"specificity": 0.92, "uniformity": 0.88, "stability": 0.84}


def http(method: str, url: str, token: str | None = None, body: dict | None = None, timeout: int = 30):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw).get("detail")
        except Exception:
            detail = raw[:200]
        return e.code, {"detail": detail}
    except Exception as e:  # 连接层失败也要计入，便于判红
        return 0, {"detail": f"connection-error: {e}"}


def wait_health(base: str, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        code, _ = http("GET", f"{base}/api/health", timeout=5)
        if code == 200:
            return True
        time.sleep(0.5)
    return False


def login(base: str) -> str:
    code, body = http("POST", f"{base}/api/auth/login",
                      body={"username": ACCOUNT, "password": PASSWORD})
    if code != 200:
        raise RuntimeError(f"登录失败 {code}: {body}")
    return body["token"]


def prepare_review(base: str, token: str, variety_code: str = "VN-RY-01"):
    _, seasons = http("GET", f"{base}/api/trials/seasons", token)
    season = next(s for s in seasons["items"] if s["code"] == "SQ-2025A")
    _, varieties = http("GET", f"{base}/api/trials/varieties", token)
    cand = next(v for v in varieties["items"] if v["code"] == variety_code)
    code, entries = http("GET", f"{base}/api/trials/seasons/{season['id']}/entries", token)
    assert code == 200 and any(e["entry_role"] == "check" for e in entries["items"]), \
        "埋雷夹具前提不成立：SQ-2025A 无在位对照"
    code, body = http("POST", f"{base}/api/dus/reviews", token,
                      {"season_id": season["id"], "variety_id": cand["id"], **PASS_SCORES})
    assert code == 200, f"准备 DUS 审查失败 {code}: {body}"
    return season["id"], cand["id"], body["id"]


def fire_burst(base: str, token: str, dus_id: int, n: int):
    barrier = threading.Barrier(n)

    def one(_idx):
        barrier.wait(timeout=20)
        t0 = time.time()
        code, body = http("POST", f"{base}/api/dus/{dus_id}/seal", token, body={}, timeout=60)
        return {"code": code, "detail": body.get("detail"), "ms": int((time.time() - t0) * 1000)}

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(one, range(n)))
    return results, int((time.time() - t0) * 1000)


def audit_traces_for(base: str, token: str, dus_id: int):
    code, body = http("GET", f"{base}/api/audit/logs?limit=300", token)
    if code != 200:
        return [], 0
    traces, false_reject = [], 0
    for a in body.get("items", []):
        detail = a.get("detail_json") or ""
        if isinstance(detail, dict):
            detail_s = json.dumps(detail, ensure_ascii=False)
            dus_in_detail = detail.get("dus_id") == dus_id
        else:
            detail_s = str(detail)
            dus_in_detail = f'"dus_id": {dus_id}' in detail_s or f'"dus_id":{dus_id}' in detail_s
        if ("争用" in (a.get("action") or "") or a.get("target") == MUTEX_KEY) and dus_in_detail:
            traces.append(a)
        if "本季无对照品种" in detail_s:
            false_reject += 1
    return traces, false_reject


def db_crosscheck(db_path: str, dus_id: int):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT status, sealed_at FROM dus_reviews WHERE id=?", (dus_id,)).fetchone()
        transitions = conn.execute(
            "SELECT COUNT(*) c FROM change_history WHERE table_name='dus_reviews' AND row_id=? AND field='status' AND new_value='sealed'",
            (dus_id,)).fetchone()["c"]
        traces = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action LIKE '%争用%' OR target=?", (MUTEX_KEY,)
        ).fetchone()["c"]
        false_reject = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE detail_json LIKE '%本季无对照品种%'"
        ).fetchone()["c"]
        lock_rows = conn.execute("SELECT lock_key, holder FROM row_locks WHERE lock_key=?", (MUTEX_KEY,)).fetchall()
        return {
            "status": row["status"] if row else None,
            "sealed_at": row["sealed_at"] if row else None,
            "seal_transitions": transitions,
            "mutex_traces_total": traces,
            "false_rejects": false_reject,
            "lock_rows": [dict(r) for r in lock_rows],
        }
    finally:
        conn.close()


def run_burst(label: str, base: str, token: str, pressure: int, db_path: str | None,
              variety_code: str = "VN-RY-01"):
    print(f"\n=== [{label}] 并发 {pressure} 路抢「{MUTEX_KEY}」（品种 {variety_code}） ===")
    _, _, dus_id = prepare_review(base, token, variety_code)
    print(f"准备 reviewing DUS id={dus_id}（SQ-2025A/VN-RY-01，对照 VN-CK-R 在位）")
    results, wall_ms = fire_burst(base, token, dus_id, pressure)
    codes = [r["code"] for r in results]
    wins = codes.count(200)
    losses_409 = codes.count(409)
    other = [c for c in codes if c not in (200, 409)]
    print(f"状态码分布: 200x{wins}  409x{losses_409}  其他x{len(other)} {sorted(set(other)) if other else ''}")
    print(f"墙钟耗时 {wall_ms} ms；败方样例: {[r['detail'] for r in results if r['code'] == 409][:3]}")
    time.sleep(0.3)
    traces, false_reject_api = audit_traces_for(base, token, dus_id)
    print(f"本 dus 争用痕 audit 行数: {len(traces)}；API 可见「无对照」误拒: {false_reject_api}")

    db_info = db_crosscheck(db_path, dus_id) if db_path else None
    if db_info:
        print(f"账实联查: {db_info}")

    ok = wins == 1 and losses_409 == pressure - 1 and not other
    ok = ok and len(traces) >= pressure - 1
    ok = ok and false_reject_api == 0
    if db_info:
        ok = ok and db_info["status"] == "sealed" and bool(db_info["sealed_at"])
        ok = ok and db_info["seal_transitions"] == 1
        ok = ok and db_info["false_rejects"] == 0
    print(f"[{label}] 判定: {'收口 PASS' if ok else '未收口 FAIL'}")
    return ok, {"label": label, "pressure": pressure, "codes": codes, "wins": wins,
                "losses_409": losses_409, "traces": len(traces),
                "false_reject_api": false_reject_api, "db": db_info}


def start_self_server(port: int):
    tmp = tempfile.mkdtemp(prefix="st_b04_race_")
    db_path = Path(tmp) / "race_seedtrial.db"
    log_path = Path(tmp) / "uvicorn.log"
    env = os.environ.copy()
    env["SEEDTRIAL_DB"] = str(db_path)
    env["SEEDTRIAL_STATIC"] = str(ROOT / "frontend")
    # 临时压测库启用 WAL+NORMAL 快写档（db.connect 内环境门控），
    # 避免 P6=120 路争用痕在 delete/FULL 下串行 fsync 耗尽 busy_timeout。
    env["ST_B04_SQLITE_FAST"] = "1"
    log_fh = open(log_path, "wb")  # 日志落文件，避免 PIPE 缓冲填满反压服务器
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--app-dir", str(BACKEND),
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "info"],
        cwd=str(BACKEND), env=env,
        stdout=log_fh, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    if not wait_health(base):
        log_fh.close()
        out = log_path.read_text("utf-8", "replace")[-4000:] if log_path.exists() else ""
        proc.terminate()
        raise RuntimeError(f"自建 uvicorn 未就绪（{sys.executable}），日志 {log_path}:\n{out}")
    return proc, base, str(db_path), str(log_path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="seedtrial-b04 对照封存互斥并发核查")
    ap.add_argument("--base-url", default=os.environ.get("ST_B04_BASE_URL", "http://127.0.0.1:12720"))
    ap.add_argument("--self", action="store_true", help="自建临时库与 uvicorn")
    ap.add_argument("--port", type=int, default=12799)
    ap.add_argument("--pressure", type=int, default=120, help="P6 压迫路数，目标 >110（默认 120）")
    ap.add_argument("--skip-dual", action="store_true", help="只跑 P6 压迫段")
    args = ap.parse_args(argv)

    if args.pressure <= 110:
        print(f"[warn] P6 压迫目标要求 >110，当前 --pressure={args.pressure}")

    proc = None
    db_path = None
    log_path = None
    if args.self:
        proc, base, db_path, log_path = start_self_server(args.port)
        print(f"自建服务 {base}，临时库 {db_path}，服务日志 {log_path}，解释器 {sys.executable}")
    else:
        base = args.base_url.rstrip("/")
        if not wait_health(base, timeout=8):
            print(f"[fatal] 服务不可达 {base}；可用 --self 让脚本自建，或先启动服务。")
            return 2
        print(f"打现网服务 {base}")

    results = []
    try:
        token = login(base)
        print(f"登录成功账号={ACCOUNT}")
        if not args.skip_dual:
            ok_dual, info_dual = run_burst("双请求", base, token, 2, db_path, "VN-RY-01")
            results.append(ok_dual)
        ok_p6, info_p6 = run_burst(f"P6压迫>{110}", base, token, args.pressure, db_path, "VN-RY-02")
        results.append(ok_p6)
    except Exception as e:
        print(f"[fatal] 核查脚本异常: {e}")
        return 2
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    passed = all(results)
    print("\n" + ("=" * 60))
    print("race_st_b04_chk 结论：", "全部收口 ✅" if passed else "存在双成/误拒，未收口 ❌")
    if not passed and log_path and Path(log_path).exists():
        print("\n--- 服务日志尾部（排查压迫失败） ---")
        try:
            print("\n".join(Path(log_path).read_text("utf-8", "replace").splitlines()[-25:]))
        except Exception:
            pass
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
