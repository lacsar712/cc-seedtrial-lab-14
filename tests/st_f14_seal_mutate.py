"""st_f14_seal_mutate：已封存 DUS 仍被改分（封存后禁改口 · 甲路径失败测）。

事故：DUS 封存完成之后，服务端仍接受正式审查分的二次写入，
      审定库卷的正式分数被脏改（sealed_at / sealed_by 被清空，行退回 rejected）。
钉点：封存闸与审查分写口同事务；封存后 formal 审查分零脏改。
"""
import json

ROOT_ACTIONS = ("DUS审查", "封存DUS", "封存改分拒写")


def _history_rows(client, auth, dus_id):
    return [
        h
        for h in client.get("/api/audit/history?table=dus_reviews", headers=auth).json()["items"]
        if h["row_id"] == dus_id
    ]


def _storage_row(sealed_dus):
    """取落库行（脱开 HTTP 装饰层，直接读表）。"""
    import db as dbmod

    with dbmod.connect() as conn:
        return dict(
            conn.execute("SELECT * FROM dus_reviews WHERE id=?", (sealed_dus["dus_id"],)).fetchone()
        )


def test_sealed_dus_scores_are_immutable_after_seal(client, auth, sealed_dus):
    """正式审查分封存后禁写：脏改必须被拒，封存记号不得被抹。"""
    item = sealed_dus["item"]
    assert item["status"] == "sealed"
    before = _storage_row(sealed_dus)
    assert before["sealed_at"] and before["sealed_by"], "封存时未落 sealed_at/sealed_by"

    r = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": sealed_dus["season"]["id"],
            "variety_id": sealed_dus["variety"]["id"],
            "specificity": 0.30,
            "uniformity": 0.30,
            "stability": 0.30,
            "notes": "封存后复议改分",
        },
    )
    assert r.status_code == 409, f"封存后改分未被拒：{r.status_code} {r.text}"

    after = _storage_row(sealed_dus)
    assert after["status"] == "sealed", "封存态被改分路径改写"
    assert after["specificity"] == before["specificity"], "特异性分被脏改"
    assert after["uniformity"] == before["uniformity"], "一致性分被脏改"
    assert after["stability"] == before["stability"], "稳定性分被脏改"
    assert after["sealed_at"] == before["sealed_at"], "sealed_at 被清空"
    assert after["sealed_by"] == before["sealed_by"], "sealed_by 被清空"
    assert json.loads(after["detail_json"]) == json.loads(before["detail_json"]), "detail_json 被改分路径改写"


def test_sealed_rescore_attempt_leaves_trace_not_score(client, auth, sealed_dus):
    """封存后改分须留拒写痕：正式分不动，审计/变更历史能读出这次企图。"""
    before = _storage_row(sealed_dus)
    r = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": sealed_dus["season"]["id"],
            "variety_id": sealed_dus["variety"]["id"],
            "specificity": 0.95,
            "uniformity": 0.95,
            "stability": 0.95,
            "notes": "二次改分",
        },
    )
    assert r.status_code == 409

    after = _storage_row(sealed_dus)
    assert after["specificity"] == before["specificity"]

    logs = client.get("/api/audit/logs?action=封存改分拒写", headers=auth).json()["items"]
    assert logs, "封存后改分企图无审计痕（封存时刻与改分痕对不上）"
    assert any(f"dus:{sealed_dus['dus_id']}" == x["target"] for x in logs)

    hist = _history_rows(client, auth, sealed_dus["dus_id"])
    assert any(h["field"] == "specificity" for h in hist), "改分意图在变更史里无可读痕"


def test_sealed_row_rejects_late_formal_score_write(client, auth, sealed_dus):
    """即便绕过入口直接调服务函数，封存行也不接受正式审查分改写。"""
    import dus_svc
    from fastapi import HTTPException

    before = _storage_row(sealed_dus)
    body = dus_svc.DusIn(
        season_id=sealed_dus["season"]["id"],
        variety_id=sealed_dus["variety"]["id"],
        specificity=0.10,
        uniformity=0.10,
        stability=0.10,
    )
    raised = None
    try:
        dus_svc.upsert_review(body, f"Bearer {auth['Authorization'][7:]}")
    except HTTPException as e:  # noqa: PERF203 - 预期拒写
        raised = e
    assert raised is not None and raised.status_code == 409, "服务层未拦封存后改分"

    after = _storage_row(sealed_dus)
    assert after["specificity"] == before["specificity"]
    assert after["status"] == "sealed"
