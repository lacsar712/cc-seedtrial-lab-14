import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

os.environ["SEEDTRIAL_DB"] = str(ROOT / "data" / "test_seedtrial.db")
os.environ["SEEDTRIAL_STATIC"] = str(ROOT / "frontend")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    monkeypatch.setenv("SEEDTRIAL_DB", str(db))
    import db as dbmod
    import app as appmod

    dbmod.DB_PATH = db
    dbmod.init_db(force=True)
    with TestClient(appmod.app) as c:
        yield c


@pytest.fixture()
def token(client):
    r = client.post("/api/auth/login", json={"username": "dispatcher", "password": "seedtrial"})
    assert r.status_code == 200
    return r.json()["token"]


@pytest.fixture()
def auth(token):
    return {"Authorization": f"Bearer {token}"}


SEALED_SCORES = {"specificity": 0.90, "uniformity": 0.88, "stability": 0.82}


@pytest.fixture()
def rice_ctx(client, auth):
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = next(s for s in seasons if s["code"] == "SQ-2025A")
    varieties = client.get("/api/trials/varieties", headers=auth).json()["items"]
    variety = next(v for v in varieties if v["code"] == "VN-RY-01")
    return {"season": season, "variety": variety}


def _dus_item(client, auth, dus_id):
    items = client.get("/api/dus", headers=auth).json()["items"]
    return next(d for d in items if d["id"] == dus_id)


def _submit(client, auth, ctx, scores):
    body = {
        "season_id": ctx["season"]["id"],
        "variety_id": ctx["variety"]["id"],
        **scores,
    }
    return client.post("/api/dus/reviews", headers=auth, json=body)


@pytest.fixture()
def reviewing_dus(client, auth, rice_ctx):
    r = _submit(client, auth, rice_ctx, SEALED_SCORES)
    assert r.status_code == 200, r.text
    dus_id = r.json()["id"]
    return {**rice_ctx, "dus_id": dus_id, "item": _dus_item(client, auth, dus_id)}


@pytest.fixture()
def sealed_dus(client, auth, reviewing_dus):
    seal = client.post(f"/api/dus/{reviewing_dus['dus_id']}/seal", headers=auth)
    assert seal.status_code == 200, seal.text
    return {**reviewing_dus, "item": _dus_item(client, auth, reviewing_dus["dus_id"])}
