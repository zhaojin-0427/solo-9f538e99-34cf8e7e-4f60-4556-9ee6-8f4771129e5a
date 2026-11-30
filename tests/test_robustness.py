"""并发、提交失败、状态不变量与文档可达性。"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import pytest

from tests.conftest import add_legacy, add_targets, codes_of, issue, revoke, set_combos


def _setup_two_targets(c, student="S1"):
    legacy = add_legacy(c, student, {"L0": "旧0", "L1": "旧1", "L2": "旧2"})
    targets = add_targets(c, student, {"T1": "必修1", "T2": "必修2"})
    # 两门必修课可共用同一门旧课，由占用规则决定谁能拿到
    set_combos(c, targets["T1"]["id"], [["L0"], ["L1"]])
    set_combos(c, targets["T2"]["id"], [["L1"], ["L2"]])
    return legacy, targets


def test_docs_and_openapi(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    for p in ["/students/{student_id}/legacy-courses",
              "/students/{student_id}/target-courses",
              "/targets/{target_id}/combinations",
              "/exemptions",
              "/exemptions/{exemption_id}",
              "/legacy-courses/{legacy_id}/revoke"]:
        assert p in paths


def test_state_invariants_hold_after_operations(client):
    legacy, targets = _setup_two_targets(client)
    issue(client, targets["T1"]["id"], group_id=None)
    issue(client, targets["T2"]["id"], group_id=None)
    revoke(client, legacy["L1"]["id"])
    state = client.get("/students/S1/state").json()
    valid = [e for e in state["exemptions"] if e["status"] == "valid"]
    targets_seen = [e["target"]["id"] for e in valid]
    assert len(targets_seen) == len(set(targets_seen))       # 每门必修最多一单
    all_members = [m["legacy_id"] for e in valid for m in e["current_basis"]["members"]]
    assert len(all_members) == len(set(all_members))         # 旧课不重复支撑
    for e in valid:
        for m in e["current_basis"]["members"]:
            assert m["status"] == "active"


def test_commit_failure_keeps_legacy_and_exemptions(client_factory, monkeypatch):
    c, path = client_factory(raise_server_exceptions=False)
    legacy, targets = _setup_two_targets(c)
    e1 = issue(c, targets["T1"]["id"], group_id=None)
    e2 = issue(c, targets["T2"]["id"], group_id=None)
    before = c.get("/students/S1/state").json()

    import app.service as svc

    real_apply = svc._apply_occupancy

    def fail_on_second(conn, eid, target_id, members):
        if eid != e1["id"]:
            raise sqlite3.OperationalError("simulated write failure")
        return real_apply(conn, eid, target_id, members)

    monkeypatch.setattr(svc, "_apply_occupancy", fail_on_second)
    r = c.post(f"/legacy-courses/{legacy['L0']['id']}/revoke", json={})
    assert r.status_code == 503
    monkeypatch.setattr(svc, "_apply_occupancy", real_apply)

    after = c.get("/students/S1/state").json()
    assert after["legacy_courses"] == before["legacy_courses"]
    assert after["exemptions"] == before["exemptions"]
    assert c.get(f"/exemptions/{e1['id']}").json()["status"] == "valid"
    assert c.get(f"/exemptions/{e2['id']}").json()["status"] == "valid"


def test_concurrent_issue_only_one_wins(client_factory):
    c, path = client_factory()
    add_legacy(c, "S1", {"L0": "旧0", "L1": "旧1"})
    targets = add_targets(c, "S1", {"T1": "必修1", "T2": "必修2"})
    set_combos(c, targets["T1"]["id"], [["L0"]])
    set_combos(c, targets["T2"]["id"], [["L0"]])

    results = []

    def worker(target_id):
        try:
            r = c.post("/exemptions", json={"target_id": target_id})
            results.append(r.status_code)
        except Exception as exc:  # pragma: no cover
            results.append(str(exc))

    threads = [threading.Thread(target=worker, args=(t["id"],))
               for t in (targets["T1"], targets["T2"])]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [200, 409]

    state = c.get("/students/S1/state").json()
    valid = [e for e in state["exemptions"] if e["status"] == "valid"]
    assert len(valid) == 1
    assert codes_of(valid[0]["current_basis"]) == ["L0"]


def test_group_retirement_keeps_backing_group(client):
    add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"], ["L1"]])
    ex = issue(client, t["id"], group_id=None)
    assert codes_of(ex["current_basis"]) == ["L0"]
    backing = ex["current_basis"]["group_id"]

    # 新方案里不再列出 [L0]，但它正支撑有效单，必须保留（不退休），
    # 当前依据保持 [L0]；原来纯粹的 [L1] 组合被新方案复用。
    r = client.put(f"/targets/{t['id']}/combinations", json={
        "combinations": [{"legacy_codes": ["L1"], "label": "only L1"},
                         {"legacy_codes": ["L0", "L1"], "label": "L0+L1"}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert backing in body["retained_backing_group_ids"]
    listed = {g["group_id"] for g in body["target"]["combinations"]}
    assert backing in listed              # 仍活动、可查验
    assert body["retired_group_ids"] == []

    v = client.get(f"/exemptions/{ex['id']}").json()
    assert v["status"] == "valid"
    assert v["current_basis"]["group_id"] == backing
    assert codes_of(v["current_basis"]) == ["L0"]
    assert v["basis_changed"] is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root 无视文件只读权限")
def test_real_storage_failure_rolls_back(client_factory, tmp_path):
    """用只读数据库制造真实写入失败（非 mock），验证两者都照旧。"""
    c, path = client_factory(raise_server_exceptions=False)
    legacy, targets = _setup_two_targets(c)
    e1 = issue(c, targets["T1"]["id"], group_id=None)
    e2 = issue(c, targets["T2"]["id"], group_id=None)
    before = c.get("/students/S1/state").json()

    import app.db as dbmod

    ro_dir = tmp_path / "ro"
    ro_dir.mkdir()
    ro = ro_dir / "db.sqlite3"
    shutil.copyfile(path, ro)
    os.chmod(ro, 0o444)
    os.chmod(ro_dir, 0o555)
    original_db = c.app.state.db
    try:
        c.app.state.db = dbmod.Database(str(ro))
        r = c.post(f"/legacy-courses/{legacy['L0']['id']}/revoke", json={})
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "storage_unavailable"
    finally:
        c.app.state.db = original_db
        os.chmod(ro_dir, 0o755)

    after = c.get("/students/S1/state").json()
    assert after["legacy_courses"] == before["legacy_courses"]
    assert after["exemptions"] == before["exemptions"]
    assert c.get(f"/exemptions/{e1['id']}").json()["status"] == "valid"
    assert c.get(f"/exemptions/{e2['id']}").json()["status"] == "valid"


def test_storage_schema_is_idempotent(tmp_path):
    """同一路径重复初始化（进程重启）不会丢数据、不会报错。"""
    import app.db as dbmod

    path = tmp_path / "x.sqlite3"
    db1 = dbmod.Database(str(path))
    db1.init_schema()
    conn = db1.connect()
    conn.execute("INSERT INTO student(id, name, major, created_at) "
                 "VALUES ('S1', 'x', 'y', 'now')")
    conn.close()

    db2 = dbmod.Database(str(path))
    db2.init_schema()
    conn2 = db2.connect()
    row = conn2.execute("SELECT name FROM student WHERE id='S1'").fetchone()
    assert row["name"] == "x"
    conn2.close()
