"""查单路径的优化测试。

覆盖需求：
- 按学生查单最多 6 条 SELECT；按单号查单同样批量、无 N+1；
- 只取回所查免修单当前引用的组合及其成员，停用且不再被引用的组合不读入；
- 停用依据（组合停用、旧课撤销、旧课资料变更）在查单时可见；
- 查单期间可以办完撤销：单次查单返回的状态、依据、流水取自同一已提交状态
  （读快照事务），下一次查单看到撤销后的新状态。
"""

from __future__ import annotations

import threading

from tests.conftest import (
    add_legacy,
    add_targets,
    codes_of,
    issue,
    revoke,
    set_combos,
)


# ---------------------------------------------------------------------------
# 语句计数连接：只统计 SELECT，记录每条语句文本以便断言查询范围
# ---------------------------------------------------------------------------
class TracingConn:
    def __init__(self, real):
        self._real = real
        self.selects = 0
        self.statements: list[str] = []
        # 测试门闩：首次命中 gate_sql 时调用 gate_hook（可按连接/线程决定是否阻塞）
        self.gate_sql = None
        self.gate_hook = None
        self._gate_armed = True

    def execute(self, sql, params=(), /, **kw):
        text = " ".join(sql.split())
        # SELECT 与 WITH ... SELECT 各算一次到 SQLite 的查询往返
        if text.lstrip().upper().startswith(("SELECT", "WITH")):
            self.selects += 1
            self.statements.append(text)
        cur = self._real.execute(sql, params, **kw)
        if (self.gate_hook is not None and self.gate_sql is not None
                and self._gate_armed and self.gate_sql in text):
            self._gate_armed = False
            self.gate_hook(self)
        return cur

    def executescript(self, script):
        return self._real.executescript(script)

    def __getattr__(self, name):
        return getattr(self._real, name)


def install_tracer(client, monkeypatch, gate_sql=None, gate_hook=None):
    import app.db as dbmod

    orig = dbmod.Database._new_conn
    holders = []

    def _new(self):
        t = TracingConn(orig(self))
        t.gate_sql = gate_sql
        t.gate_hook = gate_hook
        holders.append(t)
        return t

    monkeypatch.setattr(dbmod.Database, "_new_conn", _new)
    return holders


def _setup_two_exemptions(c):
    """两张单 + 每个 target 两次设置组合，留下停用的历史组合。"""
    legacy = add_legacy(c, "S1", {f"L{i}": f"旧{i}" for i in range(6)})
    targets = add_targets(c, "S1", {"T1": "必修1", "T2": "必修2"})
    for code in ("T1", "T2"):
        set_combos(c, targets[code]["id"],
                   [["L0"], ["L1"]] if code == "T1" else [["L1"], ["L2"]])
    e1 = issue(c, targets["T1"]["id"])
    e2 = issue(c, targets["T2"]["id"])
    for code in ("T1", "T2"):
        set_combos(c, targets[code]["id"],
                   [["L0"], ["L4"]] if code == "T1" else [["L2"], ["L5"]])
    return legacy, targets, e1, e2


def test_student_query_uses_at_most_six_selects(client, monkeypatch):
    holders = install_tracer(client, monkeypatch)
    legacy, targets, e1, e2 = _setup_two_exemptions(client)

    holders.clear()
    r = client.get("/students/S1/exemptions")
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body) == 2
    assert {e["id"] for e in body} == {e1["id"], e2["id"]}
    total = sum(h.selects for h in holders)
    assert total <= 6, f"按学生查单发出 {total} 条 SELECT"

    # 每条 SELECT 都必须限定在所查学生/单据范围内，不允许全表扫历史组合
    for h in holders:
        for sql in h.statements:
            upper = sql.upper()
            if "EQUIV_GROUP" in upper:
                assert "JOIN EXEMPTION" in upper
                assert "EXEMPTION_SCOPE" in upper or "IN (SELECT" in upper
            if "EQUIV_GROUP_MEMBER" in upper:
                assert "JOIN EXEMPTION" in upper


def test_exemption_id_query_is_batched_and_bounded(client, monkeypatch):
    holders = install_tracer(client, monkeypatch)
    legacy, targets, e1, e2 = _setup_two_exemptions(client)

    holders.clear()
    r = client.get(f"/exemptions/{e1['id']}")
    assert r.status_code == 200, r.text
    total = sum(h.selects for h in holders)
    assert total <= 6, f"按单号查单发出 {total} 条 SELECT"
    # 不再逐单调 load_snapshot（那会是每单 6 条）
    assert total < 8


def test_query_does_not_load_retired_unreferenced_groups(client, monkeypatch):
    install_tracer(client, monkeypatch)
    legacy, targets, e1, e2 = _setup_two_exemptions(client)

    body = client.get("/students/S1/exemptions").json()

    from app import service

    db = client.app.state.db
    conn = db.connect()
    try:
        bundle = service._fetch_view_bundle(conn, student_id="S1")
        referenced = {e1["current_basis"]["group_id"],
                      e2["current_basis"]["group_id"]}
        # 查单只装载两张单当前引用的组合
        assert set(bundle.groups) == referenced
        # 库里确实存在停用组合，但查单没有把它们读进来
        all_group_count = conn.execute(
            "SELECT COUNT(*) AS n FROM equiv_group").fetchone()["n"]
        assert all_group_count > len(referenced)
        retired_unreferenced = conn.execute(
            "SELECT COUNT(*) AS n FROM equiv_group WHERE active = 0").fetchone()["n"]
        assert retired_unreferenced >= 1
    finally:
        if not db.is_memory:
            conn.close()

    # 视图里的当前依据仍然完整
    for e in body:
        assert e["current_basis"]["group_id"] in referenced
        assert e["current_basis"]["members"]


def test_voided_exemption_still_returns_basis_events_and_reissue_link(client):
    """作废单、重办关联和流水照常返回。"""
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"], ["L1"]])
    ex = issue(client, t["id"])
    revoke(client, legacy["L0"]["id"])  # 改配到 L1，单仍有效
    # 再造一张作废单：撤销 L1 后无可用组合
    revoke(client, legacy["L1"]["id"])
    old = client.get(f"/exemptions/{ex['id']}").json()
    assert old["status"] == "voided"
    assert old["voided_at"] and old["void_reason"]
    assert old["issued_basis"]["group_id"] != old["current_basis"]["group_id"]
    kinds = [e["kind"] for e in old["events"]]
    assert "issued" in kinds and "voided" in kinds

    # 重办发新号，reissued_from 指回原单；按学生查单两张都在
    add_legacy(client, "S1", {"L2": "旧2"})
    set_combos(client, t["id"], [["L2"]])
    new = issue(client, t["id"])
    assert new["id"] != ex["id"]
    assert new["reissued_from"] == ex["id"]

    lst = client.get("/students/S1/exemptions").json()
    ids = {e["id"]: e for e in lst}
    assert set(ids) == {ex["id"], new["id"]}
    assert ids[ex["id"]]["status"] == "voided"
    assert ids[new["id"]]["status"] == "valid"
    assert any(e["kind"] == "reissued_as" for e in ids[ex["id"]]["events"])


def test_revoked_legacy_status_visible_in_current_basis(client):
    """旧课撤销并提交后，查单能在当前依据成员里看到 revoked 状态。"""
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"], ["L1"]])
    ex = issue(client, t["id"])
    revoke(client, legacy["L0"]["id"])  # 改配 L0 -> L1
    view = client.get(f"/exemptions/{ex['id']}").json()
    assert codes_of(view["current_basis"]) == ["L1"]
    assert view["current_basis"]["members"][0]["status"] == "active"

    # 再撤销当前依据 L1：单据作废，但当前依据仍可查且成员状态为 revoked
    revoke(client, legacy["L1"]["id"])
    view = client.get(f"/exemptions/{ex['id']}").json()
    assert view["status"] == "voided"
    member = view["current_basis"]["members"][0]
    assert member["code"] == "L1"
    assert member["status"] == "revoked"
    # 签发时依据快照原样保留
    assert codes_of(view["issued_basis"]) == ["L0"]
    assert "status" not in view["issued_basis"]["members"][0]


def test_legacy_data_edits_are_visible_on_next_query(client):
    """旧课资料一经更改并提交，之后的查单看到变更后的当前依据。"""
    add_legacy(client, "S1", {"L0": "旧0"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"]])
    ex = issue(client, t["id"])
    before = client.get(f"/exemptions/{ex['id']}").json()
    assert before["current_basis"]["members"][0]["grade"] == "80"

    # 资料更正：同一 code 重新提交
    client.post("/students/S1/legacy-courses", json={"courses": [
        {"code": "L0", "title": "旧0（更正）", "credits": 3.5, "grade": "95"}]})
    after = client.get(f"/exemptions/{ex['id']}").json()
    m = after["current_basis"]["members"][0]
    assert m["title"] == "旧0（更正）"
    assert m["credits"] == 3.5 and m["grade"] == "95"
    # 签发快照不受影响
    assert before["issued_basis"] == after["issued_basis"]


def test_student_not_found_and_empty_student(client):
    r = client.get("/students/NOPE/exemptions")
    assert r.status_code == 404
    client.put("/students/SEMPTY", json={"name": "无单学生"})
    r = client.get("/students/SEMPTY/exemptions")
    assert r.status_code == 200 and r.json() == []
    r = client.get("/exemptions/EX-999999")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# 查单期间办完撤销：整单响应取自同一个已提交快照
#
# TestClient 把所有同步端点串行化在一条 AnyIO worker 上，无法在同一进程里
# "边阻塞读、边 HTTP 写"。因此读路径放在独立线程 + 独立 SQLite 连接上直接
# 驱动 service，并在第一条 SELECT 后挂起；撤销仍走 HTTP（另一条连接）。
# 这等价于 uvicorn 下两个并发请求各持一条连接的真实情形。
# ---------------------------------------------------------------------------
def _assert_same_snapshot(view, expected_before):
    assert view["status"] == expected_before["status"]
    assert view["current_basis"] == expected_before["current_basis"]
    assert view["events"] == expected_before["events"]
    assert view["updated_at"] == expected_before["updated_at"]


def install_reader_gate(monkeypatch, release: threading.Event,
                        tripped: threading.Event, gate_sql: str):
    """让新连接在首条命中 gate_sql 的 SELECT 后阻塞，直到 release 置位。

    只对显式带 `_reader_hook` 的连接生效；HTTP 写路径的连接不受影响。
    门闩一次性触发（`tripped` 保证），避免后续同类语句重复挂起。
    """
    import app.db as dbmod

    orig_new = dbmod.Database._new_conn

    def _new(self):
        tracer = TracingConn(orig_new(self))
        tracer._test_release = release
        tracer._test_tripped = tripped

        def gate_hook(conn):
            if getattr(conn, "_reader_hook", False) and not tripped.is_set():
                tripped.set()
                conn._test_release.wait(timeout=10)

        tracer.gate_sql = gate_sql
        tracer.gate_hook = gate_hook
        return tracer

    monkeypatch.setattr(dbmod.Database, "_new_conn", _new)


def _blocked_reader(client, release, *, student_id=None, exemption_id=None):
    """独立线程/连接执行真实路由函数，第一条命中 SELECT 后在门闩上挂起。

    直接调用 `app.main` 的路由处理函数（而非 service 层），确保经过与线上
    完全相同的 `db.read_tx()` 边界。
    """
    from app import main as main_mod

    db = client.app.state.db
    box: dict = {}
    started = threading.Event()

    def worker():
        conn = db.connect()
        tracer = getattr(conn, "_tracer", None) or conn
        try:
            tracer._reader_hook = True
            started.set()
            if student_id is not None:
                box["views"] = main_mod.get_student_exemptions(
                    student_id, db=db, conn=conn)
            else:
                box["view"] = main_mod.get_exemption(
                    exemption_id, db=db, conn=conn)
        except Exception as exc:  # pragma: no cover
            import traceback
            box["error"] = repr(exc)
            box["tb"] = traceback.format_exc()
        finally:
            if not db.is_memory:
                conn.close()

    th = threading.Thread(target=worker)
    th.start()
    assert started.wait(timeout=10)
    return th, box


def test_revoke_committed_during_student_query_keeps_single_snapshot(
        client_factory, monkeypatch):
    c, path = client_factory()
    legacy = add_legacy(c, "S1", {"L0": "旧0", "L1": "旧1", "L2": "旧2"})
    targets = add_targets(c, "S1", {"T1": "必修1", "T2": "必修2"})
    set_combos(c, targets["T1"]["id"], [["L0"], ["L1"]])
    set_combos(c, targets["T2"]["id"], [["L1"], ["L2"]])
    e1 = issue(c, targets["T1"]["id"])
    e2 = issue(c, targets["T2"]["id"])

    before = {e["id"]: e for e in c.get("/students/S1/exemptions").json()}

    release = threading.Event()
    tripped = threading.Event()
    install_reader_gate(monkeypatch, release, tripped,
                        gate_sql="FROM exemption WHERE student_id")

    # 1) 读事务先开始，第一条 SELECT 后挂起，读快照定格在撤销前
    reader, box = _blocked_reader(c, release, student_id="S1")
    assert tripped.wait(timeout=10)

    # 2) 查单期间在另一条连接上把"撤销 + 改配"整个事务提交
    revoke(c, legacy["L0"]["id"])

    # 3) 放行查单剩余 SELECT：与第一条同属一个读快照事务，
    #    返回内容必须仍是撤销前的已提交状态
    release.set()
    reader.join(timeout=10)
    assert not reader.is_alive()
    assert "error" not in box, box.get("tb")

    during = {e["id"]: e for e in box["views"]}
    _assert_same_snapshot(during[e1["id"]], before[e1["id"]])
    _assert_same_snapshot(during[e2["id"]], before[e2["id"]])

    # 4) 下一次查单（新快照）看到撤销提交后的状态
    after = {e["id"]: e for e in c.get("/students/S1/exemptions").json()}
    assert after[e1["id"]]["status"] == "valid"
    assert codes_of(after[e1["id"]]["current_basis"]) == ["L1"]
    assert after[e2["id"]]["status"] == "valid"
    assert codes_of(after[e2["id"]]["current_basis"]) == ["L2"]
    assert any(ev["kind"] == "rebased"
               for ev in after[e1["id"]]["events"])


def test_revoke_committed_during_id_query_keeps_single_snapshot(
        client_factory, monkeypatch):
    c, path = client_factory()
    legacy = add_legacy(c, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(c, "S1", {"T1": "必修1"})["T1"]
    set_combos(c, t["id"], [["L0"], ["L1"]])
    ex = issue(c, t["id"])
    before = c.get(f"/exemptions/{ex['id']}").json()

    release = threading.Event()
    tripped = threading.Event()
    install_reader_gate(monkeypatch, release, tripped,
                        gate_sql="FROM exemption WHERE id")

    reader, box = _blocked_reader(c, release, exemption_id=ex["id"])
    assert tripped.wait(timeout=10)

    revoke(c, legacy["L0"]["id"])  # 查单期间提交撤销 + 改配
    release.set()
    reader.join(timeout=10)
    assert not reader.is_alive()
    assert "error" not in box, box.get("tb")

    # 读快照在撤销前定格：整单（状态/依据/流水/时间戳）仍是旧状态
    _assert_same_snapshot(box["view"], before)

    after = c.get(f"/exemptions/{ex['id']}").json()
    assert codes_of(after["current_basis"]) == ["L1"]
    assert after["basis_changed"] is True
    assert any(ev["kind"] == "rebased" for ev in after["events"])
