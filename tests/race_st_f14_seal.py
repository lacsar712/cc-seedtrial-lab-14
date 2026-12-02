"""race_st_f14_seal：封存 × 改分 并发双请求脚本。

两条写路：
  1. 封存路 POST /api/dus/{id}/seal
  2. 改分路 POST /api/dus/reviews

两路必须同抢占位键「封存改分互斥」；缺持锁时两路仍双成即为事故。
脚本可在 pytest 内被 st_f14_race_edit 复用，也可独立压测（--target > 110）。

独立压测默认拒绝触碰现网库：必须显式设置 SEEDTRIAL_DB 指向临时库，
并与被压 uvicorn 进程使用同一个库文件。
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

SEAL_MUTATE_LOCK_KEY = "封存改分互斥"

BASELINE_SCORES = {"specificity": 0.90, "uniformity": 0.88, "stability": 0.82}
RESCORE_SCORES = {"specificity": 0.10, "uniformity": 0.12, "stability": 0.11}


def seed_ready_pair(*, index: int, crop: str = "水稻") -> dict:
    """建一季一品种，凑齐封存前置（2 重复 × 3 性状）。"""
    import db as dbmod

    now = dbmod.now_iso()
    with dbmod.connect() as conn:
        vcur = conn.execute(
            "INSERT INTO varieties(code,name,crop,breeder) VALUES (?,?,?,?)",
            (f"VN-RACE-{index:04d}", f"竞态品种{index:04d}", crop, "竞态测试站"),
        )
        vid = vcur.lastrowid
        scur = conn.execute(
            """INSERT INTO trial_seasons(code,crop,region,year,status,created_at)
               VALUES (?,?,?,?,?,?)""",
            (f"SQ-RACE-{index:04d}", crop, "长江中游", 2025, "open", now),
        )
        sid = scur.lastrowid
        ecur = conn.execute(
            "INSERT INTO trial_entries(season_id,variety_id,entry_role,created_at) VALUES (?,?,?,?)",
            (sid, vid, "candidate", now),
        )
        eid = ecur.lastrowid
        for rep in (1, 2):
            pcur = conn.execute(
                """INSERT INTO field_plots(season_id,entry_id,plot_code,replicate_no,plot_role,area_m2)
                   VALUES (?,?,?,?,?,?)""",
                (sid, eid, f"P-RACE-{index:04d}-{rep}", rep, "candidate", 20.0),
            )
            pid = pcur.lastrowid
            for trait, base in (("T-PH", 100.0), ("T-YL", 500.0), ("T-RS", 3.0)):
                conn.execute(
                    """INSERT INTO phenotype_records(plot_id,trait_code,value_num,observer,observed_at,note)
                       VALUES (?,?,?,?,?,?)""",
                    (pid, trait, base + rep * 0.5, "race_seed", now, "竞态夹具"),
                )
        conn.commit()
    return {"season_id": sid, "variety_id": vid, "index": index}


def create_review(client, headers, ctx: dict, scores: dict | None = None):
    scores = scores or BASELINE_SCORES
    return client.post(
        "/api/dus/reviews",
        headers=headers,
        json={
            "season_id": ctx["season_id"],
            "variety_id": ctx["variety_id"],
            **scores,
            "notes": "race baseline",
        },
    )


def run_pair(client, headers, dus_id: int, ctx: dict, rescore: dict | None = None) -> dict:
    """两路同时起跑（barrier 对齐），返回两路响应与落库终态。"""
    rescore = rescore or RESCORE_SCORES
    out: dict = {}
    barrier = threading.Barrier(2)

    def do_seal():
        barrier.wait(timeout=10)
        out["seal"] = client.post(f"/api/dus/{dus_id}/seal", headers=headers)

    def do_rescore():
        barrier.wait(timeout=10)
        out["rescore"] = client.post(
            "/api/dus/reviews",
            headers=headers,
            json={
                "season_id": ctx["season_id"],
                "variety_id": ctx["variety_id"],
                **rescore,
                "notes": "封存后改分",
            },
        )

    t1 = threading.Thread(target=do_seal, name="race-seal")
    t2 = threading.Thread(target=do_rescore, name="race-rescore")
    t1.start()
    t2.start()
    t1.join(15)
    t2.join(15)
    out["final"] = read_final_row(dus_id)
    out["dus_id"] = dus_id
    out["seal_status"] = out["seal"].status_code
    out["rescore_status"] = out["rescore"].status_code
    return out


def read_final_row(dus_id: int) -> dict:
    import db as dbmod

    with dbmod.connect() as conn:
        row = conn.execute("SELECT * FROM dus_reviews WHERE id=?", (dus_id,)).fetchone()
        return dict(row) if row else {}


def corruption_reasons(result: dict, baseline: dict | None = None, rescore: dict | None = None) -> list[str]:
    """返回终态中可判定的落库分岔（空列表=无脏改）。"""
    baseline = baseline or BASELINE_SCORES
    rescore = rescore or RESCORE_SCORES
    final = result["final"]
    problems: list[str] = []
    if not final:
        return ["dues review row missing"]
    status = final["status"]
    if status not in ("reviewing", "sealed"):
        problems.append(f"unexpected status {status}")
    if status == "sealed" and not final["sealed_at"]:
        problems.append("sealed row without sealed_at")
    if status == "reviewing" and final["sealed_at"]:
        problems.append("reviewing row carrying sealed_at")
    scores = {p: final[p] for p in ("specificity", "uniformity", "stability")}
    if scores != baseline and scores != rescore:
        problems.append(f"formal scores diverge from both snapshots: {scores}")
    if result["seal_status"] == 200 and result["rescore_status"] == 200:
        # 双成仅在两路顺序合法（先改分后封存）时允许，且封存戳必须在位。
        if status != "sealed" or not final["sealed_at"]:
            problems.append("both paths succeeded but final row not cleanly sealed")
    if result["seal_status"] == 200 and scores == rescore and status == "sealed":
        # 封存后仍落改分分值为脏改（封存应锁住封存时的正式分）。
        problems.append("sealed with post-seal rescore scores")
    return problems


def _seed_pressure(args) -> int:
    if not os.environ.get("SEEDTRIAL_DB"):
        print("拒绝压测现网库：请先设置 SEEDTRIAL_DB 指向临时库，并与服务进程一致。", file=sys.stderr)
        return 2
    if args.target <= 110:
        print(f"P6 压迫目标须大于 110，当前 {args.target}", file=sys.stderr)
        return 2
    import httpx

    base = args.base_url.rstrip("/")
    with httpx.Client(base_url=base, timeout=30) as client:
        login = client.post(
            "/api/auth/login", json={"username": "dispatcher", "password": "seedtrial"}
        )
        login.raise_for_status()
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        contexts = [seed_ready_pair(index=10000 + i) for i in range(args.target)]
        reviews = []
        for ctx in contexts:
            r = create_review(client, headers, ctx)
            if r.status_code != 200:
                print(f"seed review failed: {r.status_code} {r.text}", file=sys.stderr)
                return 2
            reviews.append((ctx, r.json()["id"]))

        def one(item):
            ctx, dus_id = item
            return run_pair(client, headers, dus_id, ctx)

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            results = list(pool.map(one, reviews))

    bad = [(r, corruption_reasons(r)) for r in results if corruption_reasons(r)]
    both = [r for r in results if r["seal_status"] == 200 and r["rescore_status"] == 200]
    denied = [r for r in results if 409 in (r["seal_status"], r["rescore_status"])]
    print(
        f"pressure target={args.target} pairs, workers={args.workers}, "
        f"both_succeeded={len(both)}, denied_pairs={len(denied)}, corrupt={len(bad)}"
    )
    for r, why in bad[:10]:
        print("  corrupt:", r["dus_id"], why, r["seal_status"], r["rescore_status"], file=sys.stderr)
    return 1 if bad else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="封存×改分并发双请求压测")
    parser.add_argument("--base-url", default=os.environ.get("SEEDTRIAL_BASE_URL", "http://127.0.0.1:12720"))
    parser.add_argument("--target", type=int, default=120, help="并发对目标，须 > 110")
    parser.add_argument("--workers", type=int, default=24)
    args = parser.parse_args()
    return _seed_pressure(args)


if __name__ == "__main__":
    raise SystemExit(main())
