"""seedtrial-bugfix-04 · 失败测乙（tests/st_b04_mirage_chk.py）

盯「对照差异页把对照在位映成缺失假红」（mirage）。

撕裂点有两层，须同时收口：
1. 对照差异服务 /api/compare/... 在对照在位时反转判空，查到 check 反而 404
   「本季无对照品种」，页面 catch 后弹红，把在位对照映成缺失；
2. 对照差异页/应用脚本没有显式的「对照在位」事实映射，红态只能来自错误响应。

本文件既盯服务端事实口径，也盯页面源码的在位映射；
真正无对照时仍应 404（另一条「无对照禁封」链路不得被顺手反转）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _control_fixture(client, auth):
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = next(s for s in seasons if s["code"] == "SQ-2025A")
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    candidate = next(v for v in varieties if v["code"] == "VN-RY-01")
    entries = client.get(
        f"/api/trials/seasons/{season['id']}/entries", headers=auth
    ).json()["items"]
    chk_entry = next(e for e in entries if e["entry_role"] == "check")
    check = next(v for v in varieties if v["id"] == chk_entry["variety_id"])
    return season, candidate, check


def test_compare_api_maps_present_control_to_present(client, auth):
    season, candidate, check = _control_fixture(client, auth)
    r = client.get(
        f"/api/compare/season/{season['id']}/variety/{candidate['id']}",
        headers=auth,
    )
    assert r.status_code == 200, (
        f"对照 {check['code']} 在位，对照差异接口却报缺失：{r.status_code} {r.text}"
    )
    body = r.json()
    # 返回的对照必须是入试的 CK 品种本体，而不是回退成候选自身
    assert body["check"]["id"] == check["id"]
    assert body["check"]["code"] == "VN-CK-R"
    assert body.get("check_present") is True
    assert body.get("check_entry_role") == "check"

    yl = next(it for it in body["items"] if it["trait_code"] == "T-YL")
    assert yl["candidate"]["mean"] is not None
    assert yl["check"]["mean"] is not None
    assert yl["delta_mean"] is not None
    # 对照均值来自对照稻 CK 的三个重复小区（种子基数与候选不同），不得同值冒充
    assert yl["check"]["mean"] != yl["candidate"]["mean"]


def test_compare_page_has_truthful_present_control_mapping():
    view = (FRONTEND / "js" / "views" / "compare_view.js").read_text(encoding="utf-8")
    appjs = (FRONTEND / "js" / "app.js").read_text(encoding="utf-8")
    # 页面须显式渲染「对照在位」事实灯，而不是只靠错误红闪表达
    assert "对照在位" in view, "对照差异页缺少「对照在位」映射，在位会被映成缺失假红"
    assert "check_present" in view
    # 应用层须保存对照态并按接口事实更新
    assert "compareCheckState" in appjs
    assert "check_present" in appjs


def test_compare_api_still_reports_missing_when_control_absent(client, auth):
    created = client.post(
        "/api/trials/seasons",
        headers=auth,
        json={
            "code": "SQ-B04-NOCHK",
            "crop": "水稻",
            "region": "华南",
            "year": 2026,
        },
    )
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    candidate = next(v for v in varieties if v["code"] == "VN-RY-01")
    ent = client.post(
        "/api/trials/entries",
        headers=auth,
        json={"season_id": sid, "variety_id": candidate["id"], "entry_role": "candidate"},
    )
    assert ent.status_code == 200, ent.text

    r = client.get(
        f"/api/compare/season/{sid}/variety/{candidate['id']}", headers=auth
    )
    assert r.status_code == 404
    assert "无对照" in r.json()["detail"]
