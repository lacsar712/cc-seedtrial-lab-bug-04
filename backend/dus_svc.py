"""DUS 审查与封存。"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher, require_user
from db import connect, now_iso, write_audit, write_history
from models import DUS_PILLARS, score_ok
from i18n_labels import decorate_dus_item
from season_rules import assert_ready_for_dus_seal
from locks_svc import (
    CONTROL_SEAL_LOCK_KEY,
    claim_control_seal_lock,
    record_control_seal_contention,
    release_control_seal_lock,
)

router = APIRouter(tags=["dus"])


class DusIn(BaseModel):
    season_id: int
    variety_id: int
    specificity: float = Field(ge=0, le=1)
    uniformity: float = Field(ge=0, le=1)
    stability: float = Field(ge=0, le=1)
    notes: str = ""


@router.get("/api/dus")
def list_dus(authorization: AuthHeader, season_id: int | None = None):
    require_user(authorization)
    with connect() as conn:
        if season_id:
            rows = conn.execute(
                """SELECT d.*, v.code AS variety_code, v.name AS variety_name, ts.code AS season_code
                   FROM dus_reviews d
                   JOIN varieties v ON v.id=d.variety_id
                   JOIN trial_seasons ts ON ts.id=d.season_id
                   WHERE d.season_id=? ORDER BY d.id DESC""",
                (season_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT d.*, v.code AS variety_code, v.name AS variety_name, ts.code AS season_code
                   FROM dus_reviews d
                   JOIN varieties v ON v.id=d.variety_id
                   JOIN trial_seasons ts ON ts.id=d.season_id
                   ORDER BY d.id DESC LIMIT 200"""
            ).fetchall()
    return {"items": [decorate_dus_item(dict(r)) for r in rows]}


@router.post("/api/dus/reviews")
def upsert_review(body: DusIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    detail = {
        "pillars": {
            "specificity": body.specificity,
            "uniformity": body.uniformity,
            "stability": body.stability,
        },
        "pass_flags": {p: score_ok(p, getattr(body, p)) for p in DUS_PILLARS},
        "notes": body.notes,
    }
    status = "reviewing"
    if all(detail["pass_flags"].values()):
        status = "reviewing"
    else:
        status = "rejected"
    with connect() as conn:
        exists = conn.execute(
            "SELECT id, status FROM dus_reviews WHERE season_id=? AND variety_id=?",
            (body.season_id, body.variety_id),
        ).fetchone()
        if exists and exists["status"] == "sealed":
            raise HTTPException(409, "DUS 已封存，禁止改口")
        payload = json.dumps(detail, ensure_ascii=False)
        if exists:
            conn.execute(
                """UPDATE dus_reviews SET specificity=?, uniformity=?, stability=?, status=?,
                   detail_json=?, sealed_at=NULL, sealed_by=NULL WHERE id=?""",
                (body.specificity, body.uniformity, body.stability, status, payload, exists["id"]),
            )
            rid = exists["id"]
        else:
            cur = conn.execute(
                """INSERT INTO dus_reviews(season_id,variety_id,specificity,uniformity,stability,
                   status,detail_json,created_at) VALUES (?,?,?,?,?,?,?,?)""",
                (
                    body.season_id,
                    body.variety_id,
                    body.specificity,
                    body.uniformity,
                    body.stability,
                    status,
                    payload,
                    now_iso(),
                ),
            )
            rid = cur.lastrowid
        write_audit(conn, user, "DUS审查", f"dus:{rid}", detail["pass_flags"])
        conn.commit()
    return {"id": rid, "status": status, "detail": detail}


@router.post("/api/dus/{dus_id}/seal")
def seal_dus(dus_id: int, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        row = conn.execute("SELECT * FROM dus_reviews WHERE id=?", (dus_id,)).fetchone()
        if not row:
            raise HTTPException(404, "DUS 审查不存在")
        if row["status"] == "sealed":
            # 并发落败（胜方已先提交）或重复点击：只留封存争用痕，不重复盖戳
            record_control_seal_contention(user, dus_id, "already_sealed")
            raise HTTPException(409, "DUS 已封存")
        if row["status"] == "rejected":
            raise HTTPException(409, "未通过审查不可封存")
        for p in DUS_PILLARS:
            if not score_ok(p, float(row[p])):
                raise HTTPException(409, f"DUS 柱 {p} 未达标")
        n = conn.execute(
            """SELECT COUNT(*) c FROM phenotype_records pr
               JOIN field_plots fp ON fp.id=pr.plot_id
               JOIN trial_entries te ON te.id=fp.entry_id
               WHERE fp.season_id=? AND te.variety_id=?""",
            (row["season_id"], row["variety_id"]),
        ).fetchone()["c"]
        kinds = conn.execute(
            """SELECT COUNT(DISTINCT pr.trait_code) c FROM phenotype_records pr
               JOIN field_plots fp ON fp.id=pr.plot_id
               JOIN trial_entries te ON te.id=fp.entry_id
               WHERE fp.season_id=? AND te.variety_id=?""",
            (row["season_id"], row["variety_id"]),
        ).fetchone()["c"]
        reps = conn.execute(
            """SELECT COUNT(DISTINCT fp.replicate_no) c FROM field_plots fp
               JOIN trial_entries te ON te.id=fp.entry_id
               WHERE fp.season_id=? AND te.variety_id=?""",
            (row["season_id"], row["variety_id"]),
        ).fetchone()["c"]
        chk = conn.execute(
            "SELECT id FROM trial_entries WHERE season_id=? AND entry_role='check' LIMIT 1",
            (row["season_id"],),
        ).fetchone()
        # 对照在位核验（甲路径：核验与封存戳同一事务）：
        # 查到在位对照才放行；查无对照走「无对照禁封」链路硬拒。
        # 埋雷把条件反转为 if chk 即拒「本季无对照品种」，导致对照在位仍拒封存。
        if not chk:
            raise HTTPException(409, "本季无对照品种：对照在位核验未过，禁止封存")
        assert_ready_for_dus_seal(n, kinds, reps)

        # —— 并发修段：抢占位键「对照封存互斥」（与甲路径同事务）——
        got_lock, lock_holder = claim_control_seal_lock(conn, user)
        if not got_lock:
            conn.rollback()
            record_control_seal_contention(user, dus_id, "lock_busy", lock_holder)
            raise HTTPException(409, "对照封存互斥被占用，本次封存争用落败")

        # 原子状态翻转：仅 reviewing -> sealed 生效；并发会话已翻过时 rowcount=0。
        stamp = conn.execute(
            """UPDATE dus_reviews SET status='sealed', sealed_at=?, sealed_by=?
               WHERE id=? AND status='reviewing'""",
            (now_iso(), user, dus_id),
        )
        if stamp.rowcount != 1:
            conn.rollback()
            record_control_seal_contention(user, dus_id, "transition_lost", lock_holder)
            raise HTTPException(409, "DUS 封存已被并发会话抢先完成，本次争用落败")

        write_history(conn, "dus_reviews", dus_id, "status", row["status"], "sealed", user)
        write_audit(
            conn,
            user,
            "封存DUS",
            f"dus:{dus_id}",
            {"control_present": True, "lock_key": CONTROL_SEAL_LOCK_KEY},
        )
        release_control_seal_lock(conn, user)
        conn.commit()
    return {"id": dus_id, "status": "sealed", "lock_key": CONTROL_SEAL_LOCK_KEY}
