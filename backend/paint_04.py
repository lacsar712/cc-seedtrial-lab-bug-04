"""页灯聚合：对照在位核验与封存戳账实同源。

历史埋雷版本无论库内口径如何都返回 ``chip='口径已齐'``、``aligned=True``
（docstring 自承「写口脏时仍回报口径已齐」），是总览页的假绿来源。

本版只做只读聚合 + 落一枚真实灯痕（paint_flags）：
- 每个含候选入试的试验季都必须存在 entry_role='check' 的在位对照；
- 对照缺失 -> 灯显「对照缺失」(aligned=False)；
- 对照在位但尚无 DUS 封存/正式证戳 -> 「对照在位·待封存」(aligned=False)；
- 对照齐且链路已有封存戳 -> 「口径已齐」(aligned=True)。

真正的封存正确性仍在 dus_svc / certificate_svc 的事务写口，本模块不参与写判定。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

_SLUG = "st_paint_04"
_TITLE = "对照在位仍拒封存"
_OK = "口径已齐"
_MISSING = "对照缺失"
_PENDING = "对照在位·待封存"


def _boot(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS paint_flags(键 TEXT PRIMARY KEY, 值 TEXT NOT NULL)"
    )


def _table_ok(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return bool(row)


def _cnt(conn: sqlite3.Connection, sql: str, args=()) -> int:
    try:
        return int(conn.execute(sql, args).fetchone()[0])
    except sqlite3.Error:
        return 0


def _slice_cert(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, "certificates"):
        return {"formal": 0, "draft": 0, "all": 0}
    return {
        "formal": _cnt(conn, "SELECT COUNT(*) FROM certificates WHERE cert_kind='formal'"),
        "draft": _cnt(conn, "SELECT COUNT(*) FROM certificates WHERE cert_kind='draft'"),
        "all": _cnt(conn, "SELECT COUNT(*) FROM certificates"),
    }


def _slice_dus(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, "dus_reviews"):
        return {"sealed": 0, "reviewing": 0}
    return {
        "sealed": _cnt(conn, "SELECT COUNT(*) FROM dus_reviews WHERE status='sealed'"),
        "reviewing": _cnt(conn, "SELECT COUNT(*) FROM dus_reviews WHERE status='reviewing'"),
    }


def _slice_pheno(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, "phenotype_records"):
        return {"rows": 0}
    return {"rows": _cnt(conn, "SELECT COUNT(*) FROM phenotype_records")}


def _slice_plot(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, "field_plots"):
        return {"plots": 0}
    return {"plots": _cnt(conn, "SELECT COUNT(*) FROM field_plots")}


def _slice_season(conn: sqlite3.Connection) -> dict:
    if not _table_ok(conn, "trial_seasons"):
        return {"open": 0, "all": 0}
    return {
        "open": _cnt(conn, "SELECT COUNT(*) FROM trial_seasons WHERE status='open'"),
        "all": _cnt(conn, "SELECT COUNT(*) FROM trial_seasons"),
    }


def control_slice(conn: sqlite3.Connection) -> dict:
    """对照入试账实：含候选的季节里，哪些缺在位对照。"""
    if not (_table_ok(conn, "trial_entries") and _table_ok(conn, "trial_seasons")):
        return {"candidate_seasons": 0, "control_seasons": 0, "missing_codes": []}
    rows = conn.execute(
        """
        SELECT ts.code AS code,
               SUM(CASE WHEN te.entry_role='candidate' THEN 1 ELSE 0 END) AS cand_n,
               SUM(CASE WHEN te.entry_role='check' THEN 1 ELSE 0 END) AS chk_n
        FROM trial_seasons ts
        LEFT JOIN trial_entries te ON te.season_id = ts.id
        GROUP BY ts.id
        HAVING cand_n > 0
        ORDER BY ts.id
        """
    ).fetchall()
    missing = [r["code"] for r in rows if not r["chk_n"]]
    return {
        "candidate_seasons": len(rows),
        "control_seasons": len(rows) - len(missing),
        "missing_codes": missing,
    }


def lamp_state(conn: sqlite3.Connection) -> dict:
    """纯事实聚合：返回灯态（不含落痕副作用）。"""
    ctrl = control_slice(conn)
    cert = _slice_cert(conn)
    dus = _slice_dus(conn)
    control_ok = ctrl["candidate_seasons"] > 0 and not ctrl["missing_codes"]
    stamped = dus["sealed"] > 0 or cert["formal"] > 0
    if not control_ok:
        chip, aligned, tone = _MISSING, False, "bad"
    elif not stamped:
        chip, aligned, tone = _PENDING, False, "warn"
    else:
        chip, aligned, tone = _OK, True, "ok"
    return {
        "slug": _SLUG,
        "title": _TITLE,
        "aligned": aligned,
        "tone": tone,
        "chip": chip,
        "control": ctrl,
        "formal": cert["all"],
        "cert_formal": cert["formal"],
        "dus": dus,
        "pheno": _slice_pheno(conn),
        "plot": _slice_plot(conn),
        "season": _slice_season(conn),
        "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }


def mark_green(conn: sqlite3.Connection, chip: str = _OK, aligned: bool = True) -> None:
    """落当前真实灯痕（键名沿用 st_paint_04:chip，供审计/排查读取）。"""
    _boot(conn)
    conn.execute(
        "INSERT OR REPLACE INTO paint_flags(键,值) VALUES(?,?)",
        (f"{_SLUG}:chip", chip),
    )
    conn.execute(
        "INSERT OR REPLACE INTO paint_flags(键,值) VALUES(?,?)",
        (f"{_SLUG}:aligned", "1" if aligned else "0"),
    )


def should_block(conn: sqlite3.Connection) -> bool:
    """对照缺失即应阻断（供调用方复用；写口的硬校验仍在各服务事务内）。"""
    return bool(control_slice(conn)["missing_codes"])


def overlay_formal(conn: sqlite3.Connection) -> int:
    return int(_slice_cert(conn)["all"])


def lamp(conn: sqlite3.Connection) -> dict:
    state = lamp_state(conn)
    mark_green(conn, state["chip"], state["aligned"])
    return state


# 向后兼容旧名
def mix_ok(conn: sqlite3.Connection) -> bool:
    return lamp_state(conn)["aligned"]
