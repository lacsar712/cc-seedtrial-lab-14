"""st_f14_mirage_edit：DUS 审查页把封存后改分映成合法复议假绿（乙路径失败测）。

事故：封存后仍有改分写入，而审查页/审计页把这条写入显示为
      “复议中/审查中”等合法态，页面读起来是假绿，掩盖了脏改。
钉点：正式封存分禁写；封存后只允许影子复议匣留痕，
      正式封存册在复议通过前不得显示任何新分。
"""
from __future__ import annotations

import json

RESCORE = {"specificity": 0.30, "uniformity": 0.30, "stability": 0.30}
ALLOWED_SEALED_FIELDS = {
    "id",
    "season_id",
    "variety_id",
    "specificity",
    "uniformity",
    "stability",
    "status",
    "sealed_at",
    "sealed_by",
    "detail_json",
    "created_at",
}


def _mirage_signatures(item: dict) -> list[str]:
    """页面可读出的“合法复议假绿”信号。"""
    keys = {
        "reconsidering",
        "reconsider_status",
        "reviewing_after_seal",
        "reopened",
        "effective_scores",
        "display_scores",
        "amended_scores",
    }
    return sorted(k for k in item if k in keys and item[k])


def test_sealed_dus_page_shows_no_post_seal_rescore(client, auth, sealed_dus):
    """封存后改分被拒，审查页仍读封存分，且不出现任何合法复议标记。"""
    r = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": sealed_dus["season"]["id"],
            "variety_id": sealed_dus["variety"]["id"],
            **RESCORE,
        },
    )
    assert r.status_code == 409, "封存后改分未被拒，页面无从分辨真假复议"

    items = client.get("/api/dus", headers=auth).json()["items"]
    item = next(d for d in items if d["id"] == sealed_dus["dus_id"])
    assert item["status"] == "sealed"
    assert item["specificity"] == sealed_dus["item"]["specificity"]
    assert item["sealed_at"], "封存戳缺失，页面无法分窗核对"
    assert not _mirage_signatures(item), f"审查页出现合法复议假绿字段：{_mirage_signatures(item)}"

    detail = json.loads(item["detail_json"]) if isinstance(item["detail_json"], str) else item["detail_json"]
    assert detail["pillars"]["specificity"] == sealed_dus["item"]["specificity"]


def test_sealed_dus_page_does_not_advertise_rescore_as_review(client, auth, sealed_dus):
    """审查页读点：封存行不得被改分路径映成“审查中/可再改分”。"""
    client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": sealed_dus["season"]["id"],
            "variety_id": sealed_dus["variety"]["id"],
            **RESCORE,
        },
    )
    labels = client.get("/api/meta/labels", headers=auth).json()
    status_map = labels["dus_status"]
    assert status_map["sealed"] == "已封存"

    items = client.get("/api/dus", headers=auth).json()["items"]
    item = next(d for d in items if d["id"] == sealed_dus["dus_id"])
    label = item.get("status_label") or status_map.get(item["status"])
    assert label == "已封存", f"封存行被映成：{label}"

    audits = client.get("/api/audit/logs?limit=300", headers=auth).json()["items"]
    post_seal = [
        a
        for a in audits
        if a["target"] == f"dus:{sealed_dus['dus_id']}" and a["created_at"] >= item["sealed_at"]
    ]
    allowed_actions = {"DUS审查", "封存DUS", "封存改分拒写", "封存复议提请", "复议锁争用"}
    stray = {a["action"] for a in post_seal} - allowed_actions
    assert not stray, f"封存后出现未定义合法动作：{sorted(stray)}"


def test_audit_page_does_not_show_rescore_after_seal_as_pass(client, auth, sealed_dus):
    """审计页读点：封存后的改分痕必须是“拒写/影子”，不得显示成通过。"""
    client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": sealed_dus["season"]["id"],
            "variety_id": sealed_dus["variety"]["id"],
            **RESCORE,
        },
    )
    audits = client.get("/api/audit/logs?limit=300", headers=auth).json()["items"]
    rows = [a for a in audits if a["target"] == f"dus:{sealed_dus['dus_id']}"]
    assert rows, "封存动作无审计痕"
    for a in rows:
        if a["created_at"] >= sealed_dus["item"]["sealed_at"] and a["action"] == "DUS审查":
            detail = json.loads(a["detail_json"] or "{}")
            assert not all(detail.get(p) for p in ("specificity", "uniformity", "stability")), (
                "封存后的改分被审计页记成三柱通过（假绿）"
            )
