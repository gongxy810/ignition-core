"""前端静态托管：index.html no-cache、/assets 长期缓存、/api 不被遮挡、防目录穿越。临时目录，不碰 frontend/dist。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import _mount_frontend


def _app(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!DOCTYPE html><div id=root></div>", encoding="utf-8")
    (dist / "assets" / "index-abc123.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")
    app = FastAPI()

    @app.get("/api/ping")
    async def ping():
        return {"ok": True}

    _mount_frontend(app, dist)
    return TestClient(app)


def test_index_no_cache(tmp_path):
    c = _app(tmp_path)
    r = c.get("/")
    assert r.status_code == 200 and "root" in r.text
    assert r.headers["cache-control"] == "no-cache"


def test_assets_immutable(tmp_path):
    r = _app(tmp_path).get("/assets/index-abc123.js")
    assert r.status_code == 200
    assert "immutable" in r.headers["cache-control"] and "max-age=31536000" in r.headers["cache-control"]


def test_api_not_shadowed_and_unknown_api_404(tmp_path):
    c = _app(tmp_path)
    assert c.get("/api/ping").json() == {"ok": True}
    assert c.get("/api/nope").status_code == 404


def test_spa_fallback_root_files_and_traversal(tmp_path):
    c = _app(tmp_path)
    assert c.get("/favicon.svg").text == "<svg/>"
    assert "root" in c.get("/some/route").text
    r = c.get("/..%2Fsecret.txt")
    assert "nope" not in r.text


def test_missing_dist_is_noop(tmp_path):
    app = FastAPI()
    _mount_frontend(app, tmp_path / "missing")
    assert TestClient(app).get("/").status_code == 404
