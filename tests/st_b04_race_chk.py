"""seedtrial-bugfix-04 · 争用失败测（tests/st_b04_race_chk.py）

并发修段（另起，不写入甲/乙路径取舍正文）：占位键「对照封存互斥」。

验证：两路并发抢同一封存口时，无锁会双成（两个 200、重复盖戳）= 未收口；
修后必须由服务端原子互斥收口——仅一路成功，落败路得 409 且只留
「封存争用痕」（audit 争用记录 / 占位键痕迹），正式误拒栏
（对照在位却落「本季无对照品种」）禁止再落。

P6 压迫（>110 路）由仓库根的 race_st_b04_chk.py 对真实 uvicorn 双请求脚本执行；
本文件覆盖两路核心争用、占位键原子性与八路加压。
"""
from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

MUTEX_KEY = "对照封存互斥"
PASS_SCORES = {"specificity": 0.91, "uniformity": 0.87, "stability": 0.83}


def _prepare_review(client, auth):
    """埋雷夹具下准备一条三柱达标的 reviewing DUS（SQ-2025A / VN-RY-01，对照在位）。"""
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = next(s for s in seasons if s["code"] == "SQ-2025A")
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    candidate = next(v for v in varieties if v["code"] == "VN-RY-01")
    entries = client.get(
        f"/api/trials/seasons/{season['id']}/entries", headers=auth
    ).json()["items"]
    assert any(e["entry_role"] == "check" for e in entries), "夹具须对照在位"
    r = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={"season_id": season["id"], "variety_id": candidate["id"], **PASS_SCORES},
    )
    assert r.status_code == 200, r.text
    return season["id"], candidate["id"], r.json()["id"]


def _concurrent_seal(client, auth, dus_id, n):
    barrier = threading.Barrier(n)

    def fire():
        barrier.wait(timeout=15)
        resp = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
        return resp.status_code

    with ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(fire) for _ in range(n)]
        return [f.result(timeout=60) for f in futures]


def _chain_state(dus_id):
    import db as dbmod

    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT status, sealed_at, sealed_by FROM dus_reviews WHERE id=?",
            (dus_id,),
        ).fetchone()
        transitions = conn.execute(
            """SELECT COUNT(*) c FROM change_history
               WHERE table_name='dus_reviews' AND row_id=?
                 AND field='status' AND new_value='sealed'""",
            (dus_id,),
        ).fetchone()["c"]
        traces = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action LIKE '%争用%' OR target=?",
            (MUTEX_KEY,),
        ).fetchone()["c"]
        false_reject = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE detail_json LIKE '%本季无对照品种%'"
        ).fetchone()["c"]
        locks = conn.execute(
            "SELECT lock_key, holder FROM row_locks WHERE lock_key=?", (MUTEX_KEY,)
        ).fetchall()
    return {
        "status": row["status"],
        "sealed_at": row["sealed_at"],
        "sealed_by": row["sealed_by"],
        "seal_transitions": transitions,
        "contention_traces": traces,
        "false_rejects": false_reject,
        "locks": [dict(r) for r in locks],
    }


def test_mutex_placeholder_key_is_atomic_exclusive(client):
    """占位键「对照封存互斥」必须是真互斥：已被持有时第二路原子抢占失败。"""
    import db as dbmod
    import locks_svc as locks

    assert locks.CONTROL_SEAL_LOCK_KEY == MUTEX_KEY
    with dbmod.connect() as c1:
        ok1, holder1 = locks.claim_control_seal_lock(c1, "dispatcher")
        assert ok1 is True and holder1 is None
        c1.commit()
    try:
        with dbmod.connect() as c2:
            ok2, holder2 = locks.claim_control_seal_lock(c2, "dispatcher")
            assert ok2 is False, "占位键已被持有，第二路不得抢成功"
            assert holder2 == "dispatcher"
            c2.rollback()
        with dbmod.connect() as c3:
            locks.release_control_seal_lock(c3, "dispatcher")
            c3.commit()
        with dbmod.connect() as c4:
            ok3, _ = locks.claim_control_seal_lock(c4, "dispatcher")
            assert ok3 is True, "释放后应可再次抢占"
            locks.release_control_seal_lock(c4, "dispatcher")
            c4.commit()
    finally:
        with dbmod.connect() as c5:
            c5.execute("DELETE FROM row_locks WHERE lock_key=?", (MUTEX_KEY,))
            c5.commit()


def test_two_concurrent_seals_single_winner_with_contention_trace(client, auth):
    _, _, dus_id = _prepare_review(client, auth)
    codes = _concurrent_seal(client, auth, dus_id, 2)

    wins = [c for c in codes if c == 200]
    losses = [c for c in codes if c != 200]
    assert len(wins) == 1, f"两路抢「{MUTEX_KEY}」须收口为单成，实际状态码 {codes}"
    assert len(losses) == 1 and losses[0] == 409, f"落败路须收到 409 争用，实际 {codes}"

    state = _chain_state(dus_id)
    assert state["status"] == "sealed"
    assert state["sealed_at"], "胜方须盖正式封存戳"
    assert state["seal_transitions"] == 1, f"封存状态翻转只许一次，实际 {state['seal_transitions']}"
    assert state["contention_traces"] >= 1, "落败会话仅须留下封存争用痕"
    assert state["false_rejects"] == 0, "对照在位：正式误拒栏禁止再落「无对照」"


def test_eight_way_concurrent_seals_still_single_winner(client, auth):
    _, _, dus_id = _prepare_review(client, auth)
    codes = _concurrent_seal(client, auth, dus_id, 8)
    assert codes.count(200) == 1, f"八路争用仍须单成，实际 {codes}"
    assert all(c == 409 for c in codes if c != 200), f"败方一律 409，实际 {codes}"
    state = _chain_state(dus_id)
    assert state["seal_transitions"] == 1
    assert state["false_rejects"] == 0
