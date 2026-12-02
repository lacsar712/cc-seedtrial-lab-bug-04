"""行级争用锁（审定发证互斥）。"""
from __future__ import annotations

import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher, require_user
from db import connect, now_iso, write_audit

router = APIRouter(tags=["locks"])

# seedtrial-bugfix-04 并发修段（独立于甲/乙落库路径取舍）：
# 对照封存主链路的占位互斥键。两路并发封存抢同一键时只许一路收口，
# 落败会话只留「对照封存争用」审计痕，不得再落对照缺失误拒。
CONTROL_SEAL_LOCK_KEY = "对照封存互斥"
CONTROL_SEAL_TTL_SECONDS = 300

# 争用痕写进程内串行闸：P6=120 路压迫时避免上百个独立连接同时冲写
# audit_logs 形成 SQLite 写锁 convoy；痕写只在此闸内排队，与主封存事务
# 不共享连接、不互相等待线程，故无死锁面。
_CONTENTION_TRACE_LOCK = threading.Lock()


class LockIn(BaseModel):
    lock_key: str
    ttl_seconds: int = 300


def _expiry_cutoff(ttl_seconds: int) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)
    ).replace(microsecond=0).isoformat()


def claim_control_seal_lock(
    conn: sqlite3.Connection, actor: str, ttl_seconds: int = CONTROL_SEAL_TTL_SECONDS
) -> tuple[bool, str | None]:
    """原子抢占「对照封存互斥」占位键（封存主链路专用，非可重入）。

    以 row_locks.lock_key 主键为唯一仲裁：先清过期占位，再用纯 INSERT
    抢位；唯一键冲突即落败。返回 (是否抢到, 当前持锁者)。
    调用方须在同一事务内完成封存戳写入，并在收尾释放本键后提交。
    """
    conn.execute(
        "DELETE FROM row_locks WHERE lock_key=? AND acquired_at < ?",
        (CONTROL_SEAL_LOCK_KEY, _expiry_cutoff(ttl_seconds)),
    )
    try:
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (CONTROL_SEAL_LOCK_KEY, actor, now_iso(), ttl_seconds),
        )
        return True, None
    except sqlite3.IntegrityError:
        row = conn.execute(
            "SELECT holder FROM row_locks WHERE lock_key=?", (CONTROL_SEAL_LOCK_KEY,)
        ).fetchone()
        return False, row["holder"] if row else None


def release_control_seal_lock(conn: sqlite3.Connection, actor: str) -> None:
    conn.execute(
        "DELETE FROM row_locks WHERE lock_key=? AND holder=?",
        (CONTROL_SEAL_LOCK_KEY, actor),
    )


def record_control_seal_contention(
    actor: str, dus_id: int, reason: str, holder: str | None = None
) -> None:
    """落败会话的唯一留痕：封存争用审计（独立事务提交，不随主写回滚）。

    刻意使用独立短连接：主封存事务回滚/落败都不会吞掉争用痕。
    压迫（P6=120）下 SQLite 写锁串行，这里以进程内闸排队 + 对
    ``database is locked`` 有界退避重试；留痕路径自身的残余故障
    只记 stderr，绝不向上抛——否则败方本应得到的 409 争用裁决会被
    留痕异常改写成 500，且争用痕丢失。
    """
    payload = {"dus_id": dus_id, "reason": reason, "holder": holder}
    last_exc: sqlite3.OperationalError | None = None
    with _CONTENTION_TRACE_LOCK:
        for attempt in range(6):
            try:
                with connect() as conn:
                    write_audit(
                        conn,
                        actor,
                        "对照封存争用",
                        CONTROL_SEAL_LOCK_KEY,
                        payload,
                    )
                    conn.commit()
                return
            except sqlite3.OperationalError as exc:  # 写锁忙 / busy_timeout 耗尽
                last_exc = exc
                time.sleep(min(0.02 * (2 ** attempt), 0.5))
    print(
        f"[st_b04] 对照封存争用痕写入失败 dus_id={dus_id} reason={reason} "
        f"holder={holder!r}: {last_exc!r}",
        file=sys.stderr,
        flush=True,
    )


@router.get("/api/locks")
def list_locks(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT lock_key,holder,acquired_at,ttl_seconds FROM row_locks ORDER BY acquired_at DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/locks/acquire")
def acquire(body: LockIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        # 占位键「对照封存互斥」走原子独占：即使同账号的两个并发会话也不得
        # 靠 upsert 重入双成；抢败仅留争用痕并返回 409。
        if body.lock_key == CONTROL_SEAL_LOCK_KEY:
            got, holder = claim_control_seal_lock(conn, user, body.ttl_seconds)
            if not got:
                write_audit(
                    conn, user, "争用失败", body.lock_key,
                    {"holder": holder, "reserved": True},
                )
                conn.commit()
                raise HTTPException(409, "对照封存互斥已被占用")
            write_audit(conn, user, "获取锁", body.lock_key, {"reserved": True})
            conn.commit()
            return {"lock_key": body.lock_key, "holder": user}
        busy = conn.execute(
            "SELECT holder FROM row_locks WHERE lock_key=?", (body.lock_key,)
        ).fetchone()
        if busy and busy["holder"] != user:
            write_audit(conn, user, "争用失败", body.lock_key, {"holder": busy["holder"]})
            conn.commit()
            raise HTTPException(409, "资源已被占用")
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)
               ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
                 acquired_at=excluded.acquired_at, ttl_seconds=excluded.ttl_seconds""",
            (body.lock_key, user, now_iso(), body.ttl_seconds),
        )
        write_audit(conn, user, "获取锁", body.lock_key, {})
        conn.commit()
    return {"lock_key": body.lock_key, "holder": user}


@router.post("/api/locks/release")
def release(body: LockIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        row = conn.execute("SELECT holder FROM row_locks WHERE lock_key=?", (body.lock_key,)).fetchone()
        if not row:
            return {"released": False}
        if row["holder"] != user:
            raise HTTPException(403, "非锁持有人不可释放")
        conn.execute("DELETE FROM row_locks WHERE lock_key=?", (body.lock_key,))
        write_audit(conn, user, "释放锁", body.lock_key, {})
        conn.commit()
    return {"released": True}
