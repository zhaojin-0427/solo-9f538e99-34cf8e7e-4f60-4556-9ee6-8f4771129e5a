"""测试夹具与工具函数。"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client_factory(tmp_path, monkeypatch):
    """每个用例独立的 SQLite 文件 + 独立 app 实例。"""
    counter = {"n": 0}

    def make(db_path: Path | None = None, *, raise_server_exceptions: bool = True):
        counter["n"] += 1
        path = db_path or tmp_path / f"db{counter['n']}.sqlite3"
        monkeypatch.setenv("EXEMPTION_DB", str(path))
        # 整个进程只保留一份 app 模块：重新导入会让别处持有的模块引用与
        # 路由实际使用的模块不是同一对象，monkeypatch 会打偏。
        main = sys.modules.get("app.main") or importlib.import_module("app.main")
        main.DEFAULT_DB_PATH = str(path)
        from fastapi.testclient import TestClient
        ctx = TestClient(main.app, raise_server_exceptions=raise_server_exceptions)
        ctx.__enter__()
        return ctx, path

    return make


@pytest.fixture()
def client(client_factory):
    c, _ = client_factory()
    return c


# ---------------------------------------------------------------------------
# 领域小工具：让用例读起来像业务叙述
# ---------------------------------------------------------------------------
def add_legacy(c, student, mapping: dict[str, str], credits: float = 2.0):
    """mapping: code -> title"""
    r = c.post(f"/students/{student}/legacy-courses", json={
        "courses": [
            {"code": code, "title": title, "credits": credits, "grade": "80"}
            for code, title in mapping.items()
        ]
    })
    assert r.status_code == 200, r.text
    return {x["code"]: x for x in r.json()}


def add_targets(c, student, mapping: dict[str, str]):
    r = c.post(f"/students/{student}/target-courses", json={
        "courses": [{"code": code, "title": title, "credits": 4.0}
                    for code, title in mapping.items()]
    })
    assert r.status_code == 200, r.text
    return {x["code"]: x for x in r.json()}


def set_combos(c, target_id, combos: list[list[str]], labels=None):
    payload = {"combinations": [
        {"label": (labels[i] if labels else None), "legacy_codes": codes}
        for i, codes in enumerate(combos)
    ]}
    r = c.put(f"/targets/{target_id}/combinations", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def issue(c, target_id, group_id=None):
    r = c.post("/exemptions", json={"target_id": target_id, "group_id": group_id})
    assert r.status_code == 200, r.text
    return r.json()


def revoke(c, legacy_id, reason="成绩录入错误"):
    r = c.post(f"/legacy-courses/{legacy_id}/revoke", json={"reason": reason})
    assert r.status_code == 200, r.text
    return r.json()


def codes_of(basis: dict) -> list[str]:
    return [m["code"] for m in basis["members"]]
