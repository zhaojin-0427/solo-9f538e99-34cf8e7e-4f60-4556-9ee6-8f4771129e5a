"""核心业务规则测试。"""

from __future__ import annotations

import sqlite3

from tests.conftest import (
    add_legacy,
    add_targets,
    codes_of,
    issue,
    revoke,
    set_combos,
)


def test_limits_legacy_and_targets(client):
    legacy = add_legacy(client, "S1", {f"L{i:02d}": f"旧课{i}" for i in range(16)})
    assert len(legacy) == 16
    r = client.post("/students/S1/legacy-courses", json={
        "courses": [{"code": "L99", "title": "第17门"}]})
    assert r.status_code == 400 and "最多 16" in r.json()["error"]["message"]

    targets = add_targets(client, "S1", {f"T{i}": f"必修{i}" for i in range(8)})
    assert len(targets) == 8
    r = client.post("/students/S1/target-courses", json={
        "courses": [{"code": "T99", "title": "第9门"}]})
    assert r.status_code == 400 and "最多 8" in r.json()["error"]["message"]


def test_schema_rejects_more_than_16_in_one_batch(client):
    r = client.post("/students/S1/legacy-courses", json={
        "courses": [{"code": f"L{i}", "title": f"旧{i}"} for i in range(17)]})
    assert r.status_code == 422


def test_combinations_limit_four(client):
    add_legacy(client, "S1", {f"L{i}": f"旧{i}" for i in range(5)})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"], ["L1"], ["L2"], ["L3"]])
    r = client.put(f"/targets/{t['id']}/combinations", json={
        "combinations": [{"legacy_codes": [f"L{i}"]} for i in range(5)]})
    assert r.status_code == 422

    r = client.put(f"/targets/{t['id']}/combinations", json={
        "combinations": [{"legacy_codes": ["L0", "L1"]},
                         {"legacy_codes": ["L1", "L0"]}]})
    assert r.status_code == 409  # 重复组合


def test_issue_one_valid_per_target(client):
    add_legacy(client, "S1", {"L0": "旧0"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"]])
    first = issue(client, t["id"])
    assert first["status"] == "valid"
    r = client.post("/exemptions", json={"target_id": t["id"]})
    assert r.status_code == 409
    assert first["id"] in r.json()["error"]["message"]


def test_one_legacy_supports_only_one_valid_exemption(client):
    add_legacy(client, "S1", {"L0": "旧0"})
    targets = add_targets(client, "S1", {"T1": "必修1", "T2": "必修2"})
    set_combos(client, targets["T1"]["id"], [["L0"]])
    set_combos(client, targets["T2"]["id"], [["L0"]])
    issue(client, targets["T1"]["id"])
    r = client.post("/exemptions", json={"target_id": targets["T2"]["id"]})
    assert r.status_code == 409
    assert "没有可用" in r.json()["error"]["message"]


def test_revoke_keeps_number_and_reports_both_bases(client):
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"], ["L1"]])
    ex = issue(client, t["id"], group_id=None)
    assert codes_of(ex["issued_basis"]) == ["L0"]

    result = revoke(client, legacy["L0"]["id"])
    assert result["counts"]["valid_before"] == 1
    assert result["counts"]["preserved"] == 1
    assert result["counts"]["reassigned"] == 1

    view = client.get(f"/exemptions/{ex['id']}").json()
    assert view["id"] == ex["id"]           # 沿用原号
    assert view["status"] == "valid"
    assert codes_of(view["issued_basis"]) == ["L0"]
    assert codes_of(view["current_basis"]) == ["L1"]
    assert view["basis_changed"] is True
    assert view["current_basis"]["members"][0]["status"] == "active"


def test_revoke_voids_when_no_alternative_then_reissue_gets_new_number(client):
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"]])
    ex = issue(client, t["id"])
    result = revoke(client, legacy["L0"]["id"])
    assert result["counts"]["preserved"] == 0
    assert result["counts"]["voided"] == 1

    old = client.get(f"/exemptions/{ex['id']}").json()
    assert old["status"] == "voided"       # 原单照查
    assert old["void_reason"]

    # 补录/改组合后重办，单号必须不同
    client.put(f"/targets/{t['id']}/combinations", json={
        "combinations": [{"legacy_codes": ["L1"]}]})
    new = issue(client, t["id"])
    assert new["id"] != ex["id"]
    assert new["reissued_from"] == ex["id"]
    old = client.get(f"/exemptions/{ex['id']}").json()
    assert any(e["kind"] == "reissued_as"
               and e["detail"]["new_exemption_id"] == new["id"]
               for e in old["events"])


def test_two_exemptions_rebased_together(client):
    """交付前自测场景：撤销一门旧课，两张单连带换依据。

    T1 签发在 L0 上，T2 签发在 L1 上；T1 的备选恰是 T2 当前占用的 L1，
    T2 的备选是 L2。撤销 L0 后，若只改 T1 会撞上 T2 的占用，所以两张单
    必须在同一次事务里一并改配：T1 -> L1、T2 -> L2。
    """
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1", "L2": "旧2"})
    targets = add_targets(client, "S1", {"T1": "必修1", "T2": "必修2"})
    set_combos(client, targets["T1"]["id"], [["L0"], ["L1"]])
    set_combos(client, targets["T2"]["id"], [["L1"], ["L2"]])
    e1 = issue(client, targets["T1"]["id"], group_id=None)
    e2 = issue(client, targets["T2"]["id"], group_id=None)
    assert codes_of(e1["issued_basis"]) == ["L0"]
    assert codes_of(e2["issued_basis"]) == ["L1"]

    r = revoke(client, legacy["L0"]["id"])
    assert r["counts"]["valid_before"] == 2
    assert r["counts"]["preserved"] == 2
    assert r["counts"]["reassigned"] == 2
    assert {x["exemption_id"] for x in r["reassigned"]} == {e1["id"], e2["id"]}

    v1 = client.get(f"/exemptions/{e1['id']}").json()
    v2 = client.get(f"/exemptions/{e2['id']}").json()
    assert v1["id"] == e1["id"] and v2["id"] == e2["id"]   # 沿用原号
    assert v1["status"] == v2["status"] == "valid"
    assert codes_of(v1["issued_basis"]) == ["L0"]          # 签发时依据不变
    assert codes_of(v2["issued_basis"]) == ["L1"]
    assert codes_of(v1["current_basis"]) == ["L1"]         # 当前依据
    assert codes_of(v2["current_basis"]) == ["L2"]
    assert v1["basis_changed"] and v2["basis_changed"]


def test_same_legacy_shared_by_two_targets_forces_reassignment(client):
    """一张旧课同时被两张单使用（历史脏数据）时，撤销第三门应触发联动重配。"""
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1", "L2": "旧2"})
    targets = add_targets(client, "S1", {"T1": "必修1", "T2": "必修2"})
    set_combos(client, targets["T1"]["id"], [["L0"]])
    set_combos(client, targets["T2"]["id"], [["L0"], ["L1"]])
    issue(client, targets["T1"]["id"])
    e2 = issue(client, targets["T2"]["id"], group_id=None)
    # T2 自动选组时 L0 已占用 => 只能落到 L1
    assert codes_of(e2["current_basis"]) == ["L1"]

    set_combos(client, targets["T2"]["id"], [["L0"], ["L1"], ["L2"]])
    r = revoke(client, legacy["L1"]["id"])
    assert r["counts"]["preserved"] == 2
    # L1 不可用：T2 只能改配到 L2（不能抢 T1 已占用的 L0）
    v2 = client.get(f"/exemptions/{e2['id']}").json()
    assert codes_of(v2["current_basis"]) == ["L2"]


def test_maximize_preserved_and_tie_break_by_issue_order(client):
    """两单争抢同一门旧课：保留数相同，签发更早的一张优先保留。"""
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1", "L9": "旧9"})
    targets = add_targets(client, "S1", {"T1": "必修1", "T2": "必修2"})
    # T1 在 L9 上有单；T2 也有单在 L9。撤销 L9 后两单都只能改配到 L0，
    # 而 L0 只够一张：按签发顺序保留 T1。
    set_combos(client, targets["T1"]["id"], [["L9"], ["L0"]])
    set_combos(client, targets["T2"]["id"], [["L9"], ["L0"]])
    e1 = issue(client, targets["T1"]["id"], group_id=None)   # 落到 L9
    assert codes_of(e1["issued_basis"]) == ["L9"]
    # 让 T2 先签一张别处的单，制造"更早签发"，再重签
    e_first = issue(client, targets["T2"]["id"], group_id=None)
    assert codes_of(e_first["issued_basis"]) == ["L0"]

    # 现在 T1（EX-000001）占 L9，T2（EX-000002）占 L0。撤销 L9 后两单
    # 候选都只剩 L0，必然作废一张。保留数同为 1，按签发先后逐张优先：
    # 先签的 T1 保留、后签的 T2 作废。
    r = revoke(client, legacy["L9"]["id"])
    assert r["counts"]["preserved"] == 1
    kept = {x["exemption_id"] for x in r["preserved"]}
    assert kept == {e1["id"]}
    assert {x["exemption_id"] for x in r["voided"]} == {e_first["id"]}


def test_tie_break_lexicographic_not_greedy(client):
    """贪心按签发顺序逐张保留，但保留数优先于先后。"""
    # T1: 只能 L0；T2: L0 或 L1；T3: L1。
    # 全部已签。撤销不涉及。改配场景：T1/T2 抢 L0、T3 抢 L1，
    # 已由 occupancy 保证互斥，这里验证解里保留数最大化。
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1", "L2": "旧2"})
    targets = add_targets(client, "S1", {"T1": "必修1", "T2": "必修2", "T3": "必修3"})
    set_combos(client, targets["T1"]["id"], [["L2"], ["L0"]])
    set_combos(client, targets["T2"]["id"], [["L2"], ["L0"], ["L1"]])
    set_combos(client, targets["T3"]["id"], [["L2"], ["L1"]])
    e1 = issue(client, targets["T1"]["id"], group_id=None)  # L2
    e2 = issue(client, targets["T2"]["id"], group_id=None)  # L0
    e3 = issue(client, targets["T3"]["id"], group_id=None)  # L1
    assert codes_of(e1["current_basis"]) == ["L2"]
    assert codes_of(e2["current_basis"]) == ["L0"]
    assert codes_of(e3["current_basis"]) == ["L1"]

    r = revoke(client, legacy["L2"]["id"])
    # 撤销 L2 后三张单都仍有解：T1->L0，T2->L1，T3->L0 冲突，需重排。
    # 最优保留数 = 3：T1->L0, T2->L1? T3 只剩 L1/L2，L2 不可用，L1 被 T2 用。
    # => 最多 2 张。优先保留 T1、T2（签发更早），T3 作废。
    assert r["counts"]["valid_before"] == 3
    assert r["counts"]["preserved"] == 2
    kept = {x["exemption_id"] for x in r["preserved"]}
    assert kept == {e1["id"], e2["id"]}


def test_issue_after_revoke_uses_new_occupancy(client):
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1"})
    targets = add_targets(client, "S1", {"T1": "必修1", "T2": "必修2"})
    set_combos(client, targets["T1"]["id"], [["L0"], ["L1"]])
    set_combos(client, targets["T2"]["id"], [["L1"], ["L0"]])
    issue(client, targets["T1"]["id"], group_id=None)        # T1 占 L0
    r = revoke(client, legacy["L0"]["id"])                   # T1 -> L1
    assert r["counts"]["reassigned"] == 1
    # 改配后 L1 被 T1 占用、L0 已撤销，T2 两个组合都不可用
    r = client.post("/exemptions", json={"target_id": targets["T2"]["id"]})
    assert r.status_code == 409

    # 补一门 L2 并加入 T2 组合后签发成功
    add_legacy(client, "S1", {"L2": "旧2"})
    client.put(f"/targets/{targets['T2']['id']}/combinations", json={
        "combinations": [{"legacy_codes": ["L1"], "label": "原"},
                         {"legacy_codes": ["L2"], "label": "补"}]})
    e2 = issue(client, targets["T2"]["id"])
    assert codes_of(e2["current_basis"]) == ["L2"]


def test_revoke_failure_rolls_back_everything(client_factory, monkeypatch):
    """写入失败时旧课状态与免修单照旧。"""
    client, _ = client_factory(raise_server_exceptions=False)
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["L0"], ["L1"]])
    issue(client, t["id"], group_id=None)
    before = client.get("/students/S1/state").json()

    from app import service as service_mod

    original = service_mod._apply_occupancy

    def boom(conn, *a, **kw):
        raise sqlite3.OperationalError("disk I/O error (simulated)")

    monkeypatch.setattr(service_mod, "_apply_occupancy", boom)
    r = client.post(f"/legacy-courses/{legacy['L0']['id']}/revoke",
                    json={"reason": "x"})
    assert r.status_code == 503
    monkeypatch.setattr(service_mod, "_apply_occupancy", original)

    after = client.get("/students/S1/state").json()
    assert after["legacy_courses"] == before["legacy_courses"]
    assert after["exemptions"] == before["exemptions"]
    assert after["target_courses"] == before["target_courses"]

    # 回滚后仍可正常撤销
    r = client.post(f"/legacy-courses/{legacy['L0']['id']}/revoke", json={})
    assert r.status_code == 200


def test_persistence_across_restart(tmp_path, client_factory):
    c, path = client_factory()
    legacy = add_legacy(c, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(c, "S1", {"T1": "必修1"})["T1"]
    set_combos(c, t["id"], [["L0"], ["L1"]])
    ex = issue(c, t["id"], group_id=None)
    revoke(c, legacy["L0"]["id"])
    c.__exit__(None, None, None)

    # 同一数据库文件，全新 app 实例 => 模拟重启
    c2, path2 = client_factory(path)
    assert path2 == path
    view = c2.get(f"/exemptions/{ex['id']}")
    assert view.status_code == 200
    body = view.json()
    assert codes_of(body["issued_basis"]) == ["L0"]
    assert codes_of(body["current_basis"]) == ["L1"]
    assert body["basis_changed"] is True
    c2.__exit__(None, None, None)


def test_revoke_idempotency_conflict(client):
    legacy = add_legacy(client, "S1", {"L0": "旧0"})
    revoke(client, legacy["L0"]["id"])
    r = client.post(f"/legacy-courses/{legacy['L0']['id']}/revoke", json={})
    assert r.status_code == 409


def test_combination_with_revoked_legacy_rejected(client):
    legacy = add_legacy(client, "S1", {"L0": "旧0", "L1": "旧1"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    revoke(client, legacy["L0"]["id"])
    r = client.put(f"/targets/{t['id']}/combinations", json={
        "combinations": [{"legacy_codes": ["L0"]}]})
    assert r.status_code == 409


def test_validation_errors(client):
    r = client.post("/exemptions", json={"target_id": "nope"})
    assert r.status_code == 404
    r = client.get("/students/nope/legacy-courses")
    assert r.status_code == 404
    add_legacy(client, "S1", {"L0": "旧0"})
    r = client.put("/targets/nope/combinations", json={
        "combinations": [{"legacy_codes": ["L0"]}]})
    assert r.status_code == 404
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    r = client.put(f"/targets/{t['id']}/combinations", json={
        "combinations": [{"legacy_codes": ["NOPE"]}]})
    assert r.status_code == 400


def test_priority_beats_later_grouping_even_at_equal_count(client):
    """保留数相同时，宁可作废后签的单，也要保住先签的单。

    T1: [A] 或 [B]；T2: [A]；T3: [B]。
    撤销 A 之后：T1 可去 B，但那会挤掉 T3；另一个解是 T2 与 T3 各占 A/B。
    两种解都保 2 张，按签发先后应优先保 T1。
    """
    add_legacy(client, "S1", {"A": "旧A", "B": "旧B", "C": "旧C"})
    targets = add_targets(client, "S1", {"T1": "必修1", "T2": "必修2", "T3": "必修3"})
    set_combos(client, targets["T1"]["id"], [["C"], ["A"], ["B"]])
    set_combos(client, targets["T2"]["id"], [["A"]])
    set_combos(client, targets["T3"]["id"], [["B"]])
    e1 = issue(client, targets["T1"]["id"])           # C
    # T2 自动选 A；T3 自动选 B
    e2 = issue(client, targets["T2"]["id"])
    e3 = issue(client, targets["T3"]["id"])
    assert [codes_of(e1["issued_basis"])] == [["C"]]
    assert [codes_of(e2["issued_basis"])] == [["A"]]
    assert [codes_of(e3["issued_basis"])] == [["B"]]

    legacy = {x["code"]: x for x in client.get("/students/S1/legacy-courses").json()}
    r = revoke(client, legacy["A"]["id"])
    # 撤销 A 后：T2 无路可走；T1 可去 B（挤掉 T3）或留在 C。
    # 保留 C 的话 T1/T3 都活，保留 3？ A 被撤销、T2 只剩 A => T2 必死。
    # 所以最优保 2 张：T1->B 且 T3 死，或 T1 留 C 且 T3 活 => T1,T3。
    # 两种都保 2，先签的 T1 必须在；T1 留 C 时 T3 也活，因此应选 T1+T3。
    assert r["counts"]["valid_before"] == 3
    assert r["counts"]["preserved"] == 2
    kept = {x["exemption_id"] for x in r["preserved"]}
    assert e1["id"] in kept
    assert e3["id"] in kept
    assert {x["exemption_id"] for x in r["voided"]} == {e2["id"]}


def test_revoke_member_of_multi_legacy_basis(client):
    """组合由两门旧课构成时，撤销其中一门必须整组换掉。"""
    add_legacy(client, "S1", {"A": "旧A", "B": "旧B", "C": "旧C", "D": "旧D"})
    t = add_targets(client, "S1", {"T1": "必修1"})["T1"]
    set_combos(client, t["id"], [["A", "B"], ["C", "D"]])
    ex = issue(client, t["id"])
    assert codes_of(ex["issued_basis"]) == ["A", "B"]

    legacy = {x["code"]: x for x in client.get("/students/S1/legacy-courses").json()}
    r = revoke(client, legacy["B"]["id"])
    assert r["counts"]["preserved"] == 1
    v = client.get(f"/exemptions/{ex['id']}").json()
    assert v["status"] == "valid"
    assert codes_of(v["issued_basis"]) == ["A", "B"]
    assert codes_of(v["current_basis"]) == ["C", "D"]
    # 撤销后 A 空出来但 B 已失效：组合 [A,B] 不再可用
    state = client.get("/students/S1/state").json()
    tview = next(x for x in state["target_courses"] if x["id"] == t["id"])
    ab = next(g for g in tview["combinations"] if codes_of(g) == ["A", "B"])
    assert ab["valid"] is False
