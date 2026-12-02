"""seedtrial-bugfix-04 · 失败测甲（tests/st_b04_check_miss.py）

埋雷夹具：「对照在位仍报无对照」。
盯主链路：对照品种已在本季入试（trial_entries.entry_role='check'）时，
DUS 正式封存戳与后续正式审定戳必须落库成功。

甲路径约定（本题选定且唯一贯彻）：
  对照在位核验 + 封存校验 + 正式封存戳在同一事务内完成；
  任一校验失败则回滚，dus_reviews 无新 sealed 戳、certificates 无新正式行。
"""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

PASS_SCORES = {"specificity": 0.92, "uniformity": 0.88, "stability": 0.84}


def _rice_fixture(client, auth):
    """返回 (season, candidate VN-RY-01, check 品种)，并断言埋雷前提：对照在位。"""
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = next(s for s in seasons if s["code"] == "SQ-2025A")
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    candidate = next(v for v in varieties if v["code"] == "VN-RY-01")
    entries = client.get(
        f"/api/trials/seasons/{season['id']}/entries", headers=auth
    ).json()["items"]
    checks = [e for e in entries if e["entry_role"] == "check"]
    assert checks, "埋雷夹具前提不成立：SQ-2025A 必须存在在位对照(entry_role='check')"
    check_variety = next(v for v in varieties if v["id"] == checks[0]["variety_id"])
    assert "CK" in check_variety["code"], f"在位对照应为 CK 品种，实际 {check_variety['code']}"
    return season, candidate, check_variety


def _make_review(client, auth, season_id, variety_id, scores=None):
    scores = scores or PASS_SCORES
    r = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={"season_id": season_id, "variety_id": variety_id, **scores},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_control_present_must_not_reject_formal_seal(client, auth):
    season, candidate, check = _rice_fixture(client, auth)
    sid, vid = season["id"], candidate["id"]

    dus_id = _make_review(client, auth, sid, vid)

    # 甲路径第一戳：DUS 正式封存。缺陷表现为对照在位却 409「本季无对照品种」。
    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
    assert seal.status_code == 200, (
        f"对照 {check['code']} 已在位，封存仍被误拒：{seal.status_code} {seal.text}"
    )
    assert seal.json().get("status") == "sealed"

    # 账实联查①：对照入试账 与 DUS 封存戳 同库可对
    import db as dbmod

    with dbmod.connect() as conn:
        drow = conn.execute(
            "SELECT status, sealed_at, sealed_by FROM dus_reviews WHERE id=?",
            (dus_id,),
        ).fetchone()
        assert drow["status"] == "sealed"
        assert drow["sealed_at"], "封存必须落 sealed_at 时间戳"
        assert drow["sealed_by"] == "dispatcher"
        check_n = conn.execute(
            "SELECT COUNT(*) c FROM trial_entries WHERE season_id=? AND entry_role='check'",
            (sid,),
        ).fetchone()["c"]
        assert check_n >= 1, "对照入试账必须存在"

    # 甲路径第二戳：正式审定证（post_formal 与已封存 DUS 同链）
    certs = client.get(
        "/api/certificates", headers=auth, params={"season_id": sid}
    ).json()["items"]
    before_n = sum(
        1 for c in certs if c["cert_kind"] == "formal" and c["variety_id"] == vid
    )
    formal = client.post(
        "/api/certificates/post_formal",
        headers=auth,
        json={
            "season_id": sid,
            "variety_id": vid,
            "conclusion": "对照在位、差异可辨，DUS 三柱达标，予以审定通过",
        },
    )
    assert formal.status_code == 200, formal.text
    body = formal.json()
    assert body["formal_before"] == before_n
    assert body["formal_after"] == before_n + 1

    # 账实联查②：正式封存戳计数 + 审计动作齐全，且无「对照缺失误拒」痕
    with dbmod.connect() as conn:
        formal_n = conn.execute(
            """SELECT COUNT(*) c FROM certificates
               WHERE season_id=? AND variety_id=? AND cert_kind='formal'""",
            (sid, vid),
        ).fetchone()["c"]
        assert formal_n == 1, "甲路径成功后正式证表恰增一行"
        actions = [r["action"] for r in conn.execute("SELECT action FROM audit_logs")]
        assert "封存DUS" in actions
        assert "正式审定发证" in actions
        false_reject_n = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE detail_json LIKE '%本季无对照品种%'"
        ).fetchone()["c"]
        assert false_reject_n == 0, "对照在位时审计不得落「无对照」误拒记录"


def test_failed_seal_leaves_no_new_stamp(client, auth):
    """甲路径事务性：封存校验失败时不得产生新封存戳。"""
    season, candidate, _ = _rice_fixture(client, auth)
    dus_id = _make_review(
        client,
        auth,
        season["id"],
        candidate["id"],
        {"specificity": 0.10, "uniformity": 0.10, "stability": 0.10},
    )
    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
    assert seal.status_code == 409
    import db as dbmod

    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT status, sealed_at FROM dus_reviews WHERE id=?", (dus_id,)
        ).fetchone()
        assert row["status"] == "rejected"
        assert row["sealed_at"] is None


def test_genuinely_missing_control_still_blocks_seal(client, auth):
    """消缺札丁：「无对照禁封」是另一条链路，修方向不得反转为无对照也放行。"""
    created = client.post(
        "/api/trials/seasons",
        headers=auth,
        json={
            "code": "SQ-B04-NOCTRL",
            "crop": "水稻",
            "region": "长江中游",
            "year": 2026,
        },
    )
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    candidate = next(v for v in varieties if v["code"] == "VN-RY-02")
    ent = client.post(
        "/api/trials/entries",
        headers=auth,
        json={"season_id": sid, "variety_id": candidate["id"], "entry_role": "candidate"},
    )
    assert ent.status_code == 200, ent.text

    dus_id = _make_review(client, auth, sid, candidate["id"])
    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
    assert seal.status_code == 409
    assert "对照" in seal.json()["detail"]
    import db as dbmod

    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT status, sealed_at FROM dus_reviews WHERE id=?", (dus_id,)
        ).fetchone()
        assert row["sealed_at"] is None, "无对照核验未过，不得盖封存戳"
