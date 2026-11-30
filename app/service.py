"""业务核心：录入、组合、签发、撤销与"最大保留"改配。

撤销旧课时的改配问题可以抽象为：

- 每位学生最多 8 张有效单（每门必修课一张），每张单可改配到该必修课的若干
  等效组合之一；每个组合由一组旧课构成。
- 任意两门旧课（同一学生内）只能支撑一张有效单，因此被选中的组合两两不相交，
  且不能碰到未参与改配的有效单已占用的旧课。
- 目标是保留的单数最多；单数相同时，按签发先后逐张优先保留（签发序号越小
  越优先）。

这是小规模的精确集合打包问题。这里按签发顺序做 DFS + 状态记忆（已占用旧课
位掩码）求精确最优，依次比较 `(保留数, 保留向量, 未变单数)`，其中保留向量按
签发顺序做字典序比较，正好实现"逐张优先保留"。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable

from .db import Database, utcnow
from .errors import BadRequest, Conflict, NotFound

MAX_LEGACY = 16
MAX_TARGETS = 8
MAX_COMBINATIONS = 4


# ---------------------------------------------------------------------------
# 读取快照
# ---------------------------------------------------------------------------
@dataclass
class Group:
    id: str
    target_id: str
    label: str | None
    active: bool
    created_at: str
    priority: int = 0
    members: list[str] = field(default_factory=list)
    mask: int = 0


@dataclass
class ExemptionRow:
    id: str
    target_id: str
    group_id: str
    issued_at: str
    issued_seq: int
    issued_basis: dict


@dataclass
class Snapshot:
    student: sqlite3.Row
    legacy: dict[str, sqlite3.Row]
    legacy_index: dict[str, int]
    targets: dict[str, sqlite3.Row]
    groups: dict[str, Group]
    groups_by_target: dict[str, list[Group]]
    exemptions: list[ExemptionRow]


def load_snapshot(conn: sqlite3.Connection, student_id: str) -> Snapshot:
    student = conn.execute("SELECT * FROM student WHERE id = ?", (student_id,)).fetchone()
    if student is None:
        raise NotFound(f"学生 {student_id} 不存在")

    legacy_rows = conn.execute(
        "SELECT * FROM legacy_course WHERE student_id = ? ORDER BY code, id", (student_id,)
    ).fetchall()
    legacy = {r["id"]: r for r in legacy_rows}
    legacy_index = {lid: i for i, lid in enumerate(legacy)}

    target_rows = conn.execute(
        "SELECT * FROM target_course WHERE student_id = ? ORDER BY code, id", (student_id,)
    ).fetchall()
    targets = {r["id"]: r for r in target_rows}

    group_rows = conn.execute(
        """SELECT g.* FROM equiv_group g
           JOIN target_course t ON t.id = g.target_id
           WHERE t.student_id = ?
           ORDER BY g.priority, g.created_at, g.id""",
        (student_id,),
    ).fetchall()
    group_members = conn.execute(
        """SELECT m.group_id, m.legacy_id, lc.code FROM equiv_group_member m
           JOIN equiv_group g ON g.id = m.group_id
           JOIN target_course t ON t.id = g.target_id
           JOIN legacy_course lc ON lc.id = m.legacy_id
           WHERE t.student_id = ?
           ORDER BY lc.code, lc.id""",
        (student_id,),
    ).fetchall()
    members_by_group: dict[str, list[str]] = {}
    for m in group_members:
        members_by_group.setdefault(m["group_id"], []).append(m["legacy_id"])

    groups: dict[str, Group] = {}
    groups_by_target: dict[str, list[Group]] = {}
    for r in group_rows:
        members = members_by_group.get(r["id"], [])
        mask = 0
        for lid in members:
            mask |= 1 << legacy_index[lid]
        g = Group(
            id=r["id"],
            target_id=r["target_id"],
            label=r["label"],
            active=bool(r["active"]),
            created_at=r["created_at"],
            priority=r["priority"],
            members=members,
            mask=mask,
        )
        groups[g.id] = g
        groups_by_target.setdefault(g.target_id, []).append(g)

    ex_rows = conn.execute(
        """SELECT * FROM exemption WHERE student_id = ? AND status = 'valid'
           ORDER BY issued_seq ASC, id ASC""",
        (student_id,),
    ).fetchall()
    exemptions = [
        ExemptionRow(
            id=r["id"],
            target_id=r["target_id"],
            group_id=r["group_id"],
            issued_at=r["issued_at"],
            issued_seq=r["issued_seq"],
            issued_basis=json.loads(r["issued_basis_json"]),
        )
        for r in ex_rows
    ]

    return Snapshot(
        student=student,
        legacy=legacy,
        legacy_index=legacy_index,
        targets=targets,
        groups=groups,
        groups_by_target=groups_by_target,
        exemptions=exemptions,
    )


def group_is_valid(group: Group, snap: Snapshot,
                   revoked_ids: Iterable[str] = ()) -> bool:
    revoked = set(revoked_ids)
    if not group.active or not group.members:
        return False
    for lid in group.members:
        row = snap.legacy.get(lid)
        if row is None or row["status"] != "active" or lid in revoked:
            return False
    return True


def members_basis(snap: Snapshot, legacy_ids: Iterable[str],
                  *, include_status: bool = False) -> list[dict[str, Any]]:
    out = []
    for lid in legacy_ids:
        row = snap.legacy.get(lid)
        if row is None:
            item: dict[str, Any] = {
                "legacy_id": lid, "code": None, "title": None,
                "credits": None, "grade": None,
            }
            if include_status:
                item["status"] = "missing"
            out.append(item)
            continue
        item = {
            "legacy_id": row["id"],
            "code": row["code"],
            "title": row["title"],
            "credits": row["credits"],
            "grade": row["grade"],
        }
        if include_status:
            item["status"] = row["status"]
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 最优改配
# ---------------------------------------------------------------------------
@dataclass
class RebasePlan:
    assignments: dict[str, str | None]           # exemption_id -> group_id / None
    preserved: int
    voided: list[str]
    candidates: dict[str, list[str]]


def _solve_rebase(order: list[str],
                  candidates: dict[str, list[frozenset[str] | str]],
                  masks: dict[str, list[int]],
                  current: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """搜索内核（纯函数，便于对拍）。

    `order` 已按签发先后排列；`candidates[eid]` 与 `masks[eid]` 一一对应，
    表示该单可选依据及其旧课位掩码；`current[eid]` 为当前依据，用于
    "保留数、优先序都相同时尽量少改配"的最后一级比较。

    返回 (保留单数, {exemption_id: 依据或 None})。
    """
    n = len(order)

    def better(a: tuple, b: tuple | None) -> bool:
        if b is None:
            return True
        if a[0] != b[0]:
            return a[0] > b[0]
        if a[1] != b[1]:
            return a[1] > b[1]
        return a[2] > b[2]

    @lru_cache(maxsize=None)
    def solve(i: int, used: int) -> tuple[int, tuple, int, tuple]:
        if i == n:
            return (0, (), 0, ())
        eid = order[i]
        cnt, kept, unch, choice = solve(i + 1, used)
        best = (cnt, (False,) + kept, unch, (None,) + choice)
        for g, mask in zip(candidates[eid], masks[eid]):
            if mask & used:
                continue
            c2, k2, u2, ch2 = solve(i + 1, used | mask)
            cand = (c2 + 1, (True,) + k2,
                    u2 + (1 if g == current.get(eid) else 0), (g,) + ch2)
            if better(cand, best):
                best = cand
        return best

    best = solve(0, 0)
    assignments = {eid: best[3][i] for i, eid in enumerate(order)}
    return best[0], assignments


def plan_rebase(conn: sqlite3.Connection, student_id: str,
                revoked_ids: Iterable[str] = ()) -> RebasePlan:
    """求撤销若干旧课后的最优改配。

    `revoked_ids` 是"本次将要撤销、但尚未落库"的旧课，连同库中已撤销旧课
    一起视为不可用。
    """
    revoked = set(revoked_ids)
    snap = load_snapshot(conn, student_id)

    locked = 0
    rows = conn.execute(
        """SELECT o.legacy_id FROM occupancy o
           JOIN exemption e ON e.id = o.exemption_id
           WHERE e.student_id <> ? AND e.status = 'valid'""",
        (student_id,),
    ).fetchall()
    for r in rows:
        idx = snap.legacy_index.get(r["legacy_id"])
        if idx is not None:
            locked |= 1 << idx

    candidates: dict[str, list[Group]] = {}
    for ex in snap.exemptions:
        opts = [
            g for g in snap.groups_by_target.get(ex.target_id, [])
            if group_is_valid(g, snap, revoked) and not (g.mask & locked)
        ]
        # 当前组合优先，尽量避免无谓改配；其余按建立时间稳定排序。
        opts.sort(key=lambda g: (0 if g.id == ex.group_id else 1,
                                 g.priority, g.created_at, g.id))
        candidates[ex.id] = opts

    ex_list = snap.exemptions
    order = [ex.id for ex in ex_list]
    # 搜索按 group_id 进行，比较当前依据时也统一用 group_id
    cand_ids = {ex.id: [g.id for g in candidates[ex.id]] for ex in ex_list}
    cand_masks = {ex.id: [g.mask for g in candidates[ex.id]] for ex in ex_list}
    current = {ex.id: ex.group_id for ex in ex_list}

    preserved_count, by_id = _solve_rebase(order, cand_ids, cand_masks, current)
    assignments = {eid: by_id[eid] for eid in order}
    voided = [eid for eid in order if assignments[eid] is None]
    return RebasePlan(
        assignments=assignments,
        preserved=preserved_count,
        voided=voided,
        candidates={eid: [g.id for g in opts] for eid, opts in candidates.items()},
    )


# ---------------------------------------------------------------------------
# 写入辅助
# ---------------------------------------------------------------------------
def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def next_exemption_number(conn: sqlite3.Connection) -> int:
    """单号计数器。放在写事务里，保证并发下不重号、作废后不复用。"""
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('exemption_counter', '0')")
    conn.execute(
        "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
        "WHERE key = 'exemption_counter'"
    )
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'exemption_counter'"
    ).fetchone()
    return int(row["value"])


def add_event(conn: sqlite3.Connection, kind: str, *,
              student_id: str | None = None, exemption_id: str | None = None,
              target_id: str | None = None, detail: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO event(at, kind, student_id, exemption_id, target_id, detail_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (utcnow(), kind, student_id, exemption_id, target_id,
         json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)),
    )


def _occupied_legacy_ids(conn: sqlite3.Connection,
                         exclude_exemption: str | None = None) -> set[str]:
    if exclude_exemption is None:
        rows = conn.execute("SELECT legacy_id FROM occupancy").fetchall()
    else:
        rows = conn.execute(
            "SELECT legacy_id FROM occupancy WHERE exemption_id <> ?",
            (exclude_exemption,),
        ).fetchall()
    return {r["legacy_id"] for r in rows}


def _apply_occupancy(conn: sqlite3.Connection, exemption_id: str,
                     target_id: str, legacy_ids: Iterable[str]) -> None:
    conn.execute("DELETE FROM occupancy WHERE exemption_id = ?", (exemption_id,))
    for lid in legacy_ids:
        conn.execute(
            "INSERT INTO occupancy(legacy_id, exemption_id, target_id) VALUES (?, ?, ?)",
            (lid, exemption_id, target_id),
        )


def _clear_occupancy(conn: sqlite3.Connection, exemption_ids: Iterable[str]) -> None:
    for eid in exemption_ids:
        conn.execute("DELETE FROM occupancy WHERE exemption_id = ?", (eid,))


def _available_groups(conn: sqlite3.Connection, snap: Snapshot,
                      target_id: str) -> list[Group]:
    occupied = _occupied_legacy_ids(conn)
    options = [
        g for g in snap.groups_by_target.get(target_id, [])
        if group_is_valid(g, snap) and not any(m in occupied for m in g.members)
    ]
    options.sort(key=lambda g: (g.priority, g.created_at, g.id))
    return options


# ---------------------------------------------------------------------------
# 视图（查单只读路径）
#
# 查单只需要"所查免修单当前引用的组合及其成员"，历次改设留下、已停用且不再
# 被引用的组合不再读入。两个入口（按单号 / 按学生）共用同一个批量装载器：
# 按学生固定 6 条 SELECT（无单学生 1 条）、按单号 5 条，全部跑在同一个只读
# 快照事务里。
# ---------------------------------------------------------------------------
@dataclass
class ViewBundle:
    """一次查单所需、且仅所需的全部行，均取自同一个已提交快照。"""

    student: sqlite3.Row | None
    exemption_rows: list[sqlite3.Row]
    targets: dict[str, sqlite3.Row]
    groups: dict[str, Group]
    legacy: dict[str, dict[str, Any]]
    events_by_exemption: dict[str, list[sqlite3.Row]]


def _fetch_view_bundle(conn: sqlite3.Connection, *,
                       student_id: str | None = None,
                       exemption_id: str | None = None) -> ViewBundle:
    """按学生或按单号批量装载查单数据。

    所有组合/成员查询都通过 `exemption_scope` CTE 限定在"所查免修单当前
    引用的 group_id"范围内，避免把历次改设留下的停用组合反复读入。
    """
    if student_id is not None:
        scope_clause = "SELECT id AS scope_id FROM exemption WHERE student_id = ?"
        scope_param: Any = student_id
        # 第一条 SELECT 同时承担"学生是否存在"的校验，无单学生只发这一条。
        student = conn.execute(
            "SELECT * FROM student WHERE id = ?", (student_id,)
        ).fetchone()
        if student is None:
            raise NotFound(f"学生 {student_id} 不存在")
        exemption_rows = conn.execute(
            "SELECT * FROM exemption WHERE student_id = ? "
            "ORDER BY issued_seq, id",
            (student_id,),
        ).fetchall()
    else:
        scope_clause = "SELECT id AS scope_id FROM exemption WHERE id = ?"
        scope_param = exemption_id
        student = None
        exemption_rows = conn.execute(
            "SELECT * FROM exemption WHERE id = ?", (exemption_id,)
        ).fetchall()
        if not exemption_rows:
            raise NotFound(f"免修单 {exemption_id} 不存在")

    if not exemption_rows:
        return ViewBundle(student, [], {}, {}, {}, {})

    target_rows = conn.execute(
        """SELECT DISTINCT t.* FROM target_course t
           JOIN exemption e ON e.target_id = t.id
           WHERE e.id IN (""" + scope_clause + ")",
        (scope_param,),
    ).fetchall()
    targets = {r["id"]: r for r in target_rows}

    group_rows = conn.execute(
        """WITH exemption_scope AS (""" + scope_clause + """)
           SELECT DISTINCT g.* FROM equiv_group g
           JOIN exemption e ON e.group_id = g.id
           WHERE e.id IN (SELECT scope_id FROM exemption_scope)""",
        (scope_param,),
    ).fetchall()

    # 成员只取被引用组合的成员；按旧课 code、id 排序，和签发快照的顺序一致。
    # 旧课的展示字段在这一条查询里一并取回，无需再为 legacy_course 单独发一条。
    member_rows = conn.execute(
        """WITH exemption_scope AS (""" + scope_clause + """)
           SELECT DISTINCT m.group_id, m.legacy_id, lc.code AS lc_code,
                  lc.id AS lc_id, lc.title AS lc_title, lc.credits AS lc_credits,
                  lc.grade AS lc_grade, lc.status AS lc_status
           FROM equiv_group_member m
           JOIN equiv_group g ON g.id = m.group_id
           JOIN exemption e ON e.group_id = g.id
           JOIN legacy_course lc ON lc.id = m.legacy_id
           WHERE e.id IN (SELECT scope_id FROM exemption_scope)
           ORDER BY m.group_id, lc.code, lc.id""",
        (scope_param,),
    ).fetchall()
    members_by_group: dict[str, list[str]] = {}
    # legacy_id -> 当前依据成员所需字段（同一旧课可能被多个组合引用，只留一份）
    legacy: dict[str, dict[str, Any]] = {}
    for m in member_rows:
        members_by_group.setdefault(m["group_id"], []).append(m["legacy_id"])
        legacy.setdefault(m["legacy_id"], {
            "id": m["lc_id"],
            "code": m["lc_code"],
            "title": m["lc_title"],
            "credits": m["lc_credits"],
            "grade": m["lc_grade"],
            "status": m["lc_status"],
        })

    groups: dict[str, Group] = {}
    for r in group_rows:
        groups[r["id"]] = Group(
            id=r["id"],
            target_id=r["target_id"],
            label=r["label"],
            active=bool(r["active"]),
            created_at=r["created_at"],
            priority=r["priority"],
            members=members_by_group.get(r["id"], []),
        )

    event_rows = conn.execute(
        """WITH exemption_scope AS (""" + scope_clause + """)
           SELECT * FROM event
           WHERE exemption_id IN (SELECT scope_id FROM exemption_scope)
           ORDER BY id""",
        (scope_param,),
    ).fetchall()
    events_by_exemption: dict[str, list[sqlite3.Row]] = {}
    for e in event_rows:
        events_by_exemption.setdefault(e["exemption_id"], []).append(e)

    return ViewBundle(student, exemption_rows, targets, groups,
                      legacy, events_by_exemption)


def _member_item(legacy: dict[str, dict[str, Any]],
                 legacy_id: str) -> dict[str, Any]:
    row = legacy.get(legacy_id)
    if row is None:
        # 保留兜底：正常外键不会走到这里；缺行时仍按原字段形状返回。
        return {"legacy_id": legacy_id, "code": None, "title": None,
                "credits": None, "grade": None, "status": "missing"}
    return {
        "legacy_id": row["id"],
        "code": row["code"],
        "title": row["title"],
        "credits": row["credits"],
        "grade": row["grade"],
        "status": row["status"],
    }


def _current_basis(bundle: ViewBundle, row: sqlite3.Row,
                   issued: dict) -> dict | None:
    g = bundle.groups.get(row["group_id"])
    if g is None:
        # 组合行查不到（异常数据）时退回签发快照，字段形状保持不变。
        return issued
    target = bundle.targets.get(g.target_id)
    return {
        "group_id": g.id,
        "label": g.label,
        "target": ({"id": target["id"], "code": target["code"],
                    "title": target["title"]} if target is not None else None),
        "members": [_member_item(bundle.legacy, lid) for lid in g.members],
    }


def _assemble_exemption_view(bundle: ViewBundle,
                             row: sqlite3.Row) -> dict[str, Any]:
    target = bundle.targets.get(row["target_id"])
    issued = json.loads(row["issued_basis_json"])
    current = _current_basis(bundle, row, issued)
    basis_changed = issued.get("group_id") != row["group_id"]
    events = [
        {"at": e["at"], "kind": e["kind"], "detail": json.loads(e["detail_json"])}
        for e in bundle.events_by_exemption.get(row["id"], [])
    ]
    return {
        "id": row["id"],
        "status": row["status"],
        "student_id": row["student_id"],
        "target": ({"id": target["id"], "code": target["code"],
                    "title": target["title"], "credits": target["credits"]}
                   if target is not None else None),
        "issued_at": row["issued_at"],
        "issued_seq": row["issued_seq"],
        "issued_basis": issued,
        "current_basis": current,
        "basis_changed": basis_changed,
        "reissued_from": row["reissued_from"],
        "voided_at": row["voided_at"],
        "void_reason": row["void_reason"],
        "updated_at": row["updated_at"],
        "events": events,
    }


def exemption_view(conn: sqlite3.Connection, exemption_id: str) -> dict:
    """按单号查验：状态、签发时依据、当前依据、事件流水（同一快照）。"""
    bundle = _fetch_view_bundle(conn, exemption_id=exemption_id)
    return _assemble_exemption_view(bundle, bundle.exemption_rows[0])


def student_exemption_views(conn: sqlite3.Connection,
                            student_id: str) -> list[dict[str, Any]]:
    """按学生查验全部免修单（含作废单、重办关联与流水），同一快照。"""
    bundle = _fetch_view_bundle(conn, student_id=student_id)
    return [_assemble_exemption_view(bundle, row)
            for row in bundle.exemption_rows]


def legacy_view(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "code": row["code"],
        "title": row["title"],
        "credits": row["credits"],
        "grade": row["grade"],
        "status": row["status"],
        "revoked_at": row["revoked_at"],
        "revoke_reason": row["revoke_reason"],
        "created_at": row["created_at"],
    }


def target_view(conn: sqlite3.Connection, snap: Snapshot, row: sqlite3.Row) -> dict:
    valid_ex = conn.execute(
        "SELECT id, group_id FROM exemption WHERE target_id = ? AND status = 'valid'",
        (row["id"],),
    ).fetchone()
    groups = []
    for g in snap.groups_by_target.get(row["id"], []):
        if not g.active:
            continue
        groups.append({
            "group_id": g.id,
            "label": g.label,
            "members": members_basis(snap, g.members, include_status=True),
            "valid": group_is_valid(g, snap),
            "backs_valid_exemption": bool(valid_ex and valid_ex["group_id"] == g.id),
        })
    return {
        "id": row["id"],
        "code": row["code"],
        "title": row["title"],
        "credits": row["credits"],
        "combinations": groups,
        "valid_exemption_id": valid_ex["id"] if valid_ex else None,
    }


def student_state(conn: sqlite3.Connection, student_id: str) -> dict:
    snap = load_snapshot(conn, student_id)
    exemptions = conn.execute(
        "SELECT id FROM exemption WHERE student_id = ? ORDER BY issued_seq, id", (student_id,)
    ).fetchall()
    return {
        "student": {"id": snap.student["id"], "name": snap.student["name"],
                    "major": snap.student["major"]},
        "legacy_courses": [legacy_view(r) for r in snap.legacy.values()],
        "target_courses": [target_view(conn, snap, t) for t in snap.targets.values()],
        "exemptions": [exemption_view(conn, e["id"]) for e in exemptions],
        "limits": {"max_legacy": MAX_LEGACY, "max_targets": MAX_TARGETS,
                   "max_combinations_per_target": MAX_COMBINATIONS},
    }


# ---------------------------------------------------------------------------
# 撤销旧课 + 一并改配
# ---------------------------------------------------------------------------
def revoke_legacy(conn: sqlite3.Connection, legacy_id: str,
                  reason: str | None, db: Database) -> dict:
    row = conn.execute("SELECT * FROM legacy_course WHERE id = ?", (legacy_id,)).fetchone()
    if row is None:
        raise NotFound(f"旧课 {legacy_id} 不存在")
    if row["status"] != "active":
        raise Conflict(f"旧课 {row['code']} 已是撤销状态")
    student_id = row["student_id"]

    with db.write_tx(conn):
        # 事务内重新读取，避免并发下基于陈旧状态决策
        fresh = conn.execute("SELECT * FROM legacy_course WHERE id = ?",
                             (legacy_id,)).fetchone()
        if fresh["status"] != "active":
            raise Conflict(f"旧课 {fresh['code']} 已是撤销状态")

        snap_before = load_snapshot(conn, student_id)
        before = {e.id: e for e in snap_before.exemptions}
        plan = plan_rebase(conn, student_id, {legacy_id})

        now = utcnow()
        conn.execute(
            "UPDATE legacy_course SET status = 'revoked', revoked_at = ?, "
            "revoke_reason = ? WHERE id = ?",
            (now, reason, legacy_id),
        )
        add_event(conn, "legacy_revoked", student_id=student_id,
                  detail={"legacy_id": legacy_id, "code": fresh["code"],
                          "reason": reason})

        # 先整体腾空本学生所有有效单的占用，再统一落新占用，
        # 这样两张单互换依据时不会撞上 occupancy 的旧课唯一约束。
        _clear_occupancy(conn, list(before.keys()))
        snap_after = load_snapshot(conn, student_id)

        preserved, voided, unchanged, reassigned = [], [], [], []
        for ex in snap_after.exemptions:
            eid = ex.id
            old_group_id = before[eid].group_id
            new_group_id = plan.assignments.get(eid)
            target = snap_after.targets.get(ex.target_id)
            target_code = target["code"] if target is not None else None

            if new_group_id is None:
                conn.execute(
                    "UPDATE exemption SET status = 'voided', voided_at = ?, "
                    "void_reason = ?, updated_at = ? WHERE id = ?",
                    (now,
                     f"旧课 {fresh['code']} 撤销后，无法在保留单数最多的前提下保留本单",
                     now, eid),
                )
                add_event(conn, "voided", student_id=student_id, exemption_id=eid,
                          target_id=ex.target_id,
                          detail={"reason": "revoke_reconfiguration",
                                  "revoked_legacy_id": legacy_id,
                                  "old_group_id": old_group_id})
                voided.append({
                    "exemption_id": eid,
                    "target_code": target_code,
                    "old_group_id": old_group_id,
                })
                continue

            group = snap_after.groups[new_group_id]
            conn.execute(
                "UPDATE exemption SET group_id = ?, updated_at = ? WHERE id = ?",
                (new_group_id, now, eid),
            )
            _apply_occupancy(conn, eid, ex.target_id, group.members)
            preserved.append({
                "exemption_id": eid,
                "target_code": target_code,
                "from_group_id": old_group_id,
                "to_group_id": new_group_id,
            })
            if new_group_id == old_group_id:
                unchanged.append({"exemption_id": eid,
                                  "target_code": target_code,
                                  "group_id": old_group_id})
            else:
                add_event(conn, "rebased", student_id=student_id, exemption_id=eid,
                          target_id=ex.target_id,
                          detail={"reason": "revoke_reconfiguration",
                                  "revoked_legacy_id": legacy_id,
                                  "old_group_id": old_group_id,
                                  "new_group_id": new_group_id})
                reassigned.append({
                    "exemption_id": eid,
                    "target_code": target_code,
                    "from_group_id": old_group_id,
                    "to_group_id": new_group_id,
                })

    refreshed = conn.execute("SELECT * FROM legacy_course WHERE id = ?",
                             (legacy_id,)).fetchone()
    return {
        "legacy": legacy_view(refreshed),
        "policy": {
            "maximize_preserved": True,
            "tie_break": "issued_seq_asc",
            "preserved_count": plan.preserved,
        },
        "preserved": preserved,
        "voided": voided,
        "unchanged": unchanged,
        "reassigned": reassigned,
        "counts": {
            "valid_before": len(before),
            "valid_after": len(preserved),
            "preserved": len(preserved),
            "voided": len(voided),
            "reassigned": len(reassigned),
            "unchanged": len(unchanged),
        },
        "exemptions": [exemption_view(conn, e["id"]) for e in conn.execute(
            "SELECT id FROM exemption WHERE student_id = ? ORDER BY issued_seq, id",
            (student_id,)
        ).fetchall()],
    }


# ---------------------------------------------------------------------------
# 签发
# ---------------------------------------------------------------------------
def issue_exemption(conn: sqlite3.Connection, target_id: str,
                    group_id: str | None, db: Database) -> dict:
    with db.write_tx(conn):
        target = conn.execute("SELECT * FROM target_course WHERE id = ?",
                              (target_id,)).fetchone()
        if target is None:
            raise NotFound(f"必修课 {target_id} 不存在")
        student_id = target["student_id"]

        existing = conn.execute(
            "SELECT id FROM exemption WHERE target_id = ? AND status = 'valid'",
            (target_id,),
        ).fetchone()
        if existing:
            raise Conflict(f"该必修课已有有效免修单 {existing['id']}，同一门最多一张")

        snap = load_snapshot(conn, student_id)
        options = _available_groups(conn, snap, target_id)
        if group_id is not None:
            chosen = next((g for g in options if g.id == group_id), None)
            if chosen is None:
                raise Conflict(
                    "指定组合当前不可用：可能已停用、含已撤销旧课或旧课已被占用"
                )
        else:
            if not options:
                raise Conflict("没有可用且未被占用的等效旧课组合，无法签发")
            chosen = options[0]

        seq = next_exemption_number(conn)
        eid = f"EX-{seq:06d}"
        now = utcnow()
        issued_basis = {
            "group_id": chosen.id,
            "label": chosen.label,
            "target": {"id": target["id"], "code": target["code"],
                       "title": target["title"], "credits": target["credits"]},
            "members": members_basis(snap, chosen.members),
        }
        prior_voided = conn.execute(
            "SELECT id FROM exemption WHERE target_id = ? AND status = 'voided' "
            "ORDER BY issued_seq DESC LIMIT 1", (target_id,)
        ).fetchone()

        conn.execute(
            """INSERT INTO exemption(id, student_id, target_id, group_id, status,
                                     issued_at, issued_seq, issued_basis_json,
                                     updated_at, reissued_from)
               VALUES (?, ?, ?, ?, 'valid', ?, ?, ?, ?, ?)""",
            (eid, student_id, target_id, chosen.id, now, seq,
             json.dumps(issued_basis, ensure_ascii=False, sort_keys=True), now,
             prior_voided["id"] if prior_voided else None),
        )
        _apply_occupancy(conn, eid, target_id, chosen.members)
        add_event(conn, "issued", student_id=student_id, exemption_id=eid,
                  target_id=target_id,
                  detail={"group_id": chosen.id, "members": chosen.members,
                          "reissued_from": prior_voided["id"] if prior_voided else None})
        if prior_voided:
            add_event(conn, "reissued_as", student_id=student_id,
                      exemption_id=prior_voided["id"], target_id=target_id,
                      detail={"new_exemption_id": eid})
    return exemption_view(conn, eid)


# ---------------------------------------------------------------------------
# 录入
# ---------------------------------------------------------------------------
def ensure_student(conn: sqlite3.Connection, student_id: str,
                    name: str = "", major: str = "") -> None:
    conn.execute(
        """INSERT INTO student(id, name, major, created_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               name = CASE WHEN excluded.name <> '' THEN excluded.name
                           ELSE student.name END,
               major = CASE WHEN excluded.major <> '' THEN excluded.major
                            ELSE student.major END""",
        (student_id, name, major, utcnow()),
    )


def add_legacy_courses(conn: sqlite3.Connection, student_id: str,
                       courses: list[dict], db: Database) -> list[dict]:
    with db.write_tx(conn):
        ensure_student(conn, student_id)
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM legacy_course WHERE student_id = ?", (student_id,)
        ).fetchone()["n"]
        existing = conn.execute(
            "SELECT code, status FROM legacy_course WHERE student_id = ?", (student_id,)
        ).fetchall()
        existing_map = {r["code"]: r["status"] for r in existing}
        codes = []
        for c in courses:
            if c["code"] not in codes:
                codes.append(c["code"])
        new_codes = [c for c in codes if c not in existing_map]
        if total + len(new_codes) > MAX_LEGACY:
            raise BadRequest(
                f"旧课最多 {MAX_LEGACY} 门；当前已有 {total} 门，"
                f"本次新增 {len(new_codes)} 门，超出上限"
            )
        for c in courses:
            if existing_map.get(c["code"]) == "revoked":
                raise Conflict(f"旧课 {c['code']} 已被撤销，不能重新录入")
            if c["code"] in existing_map:
                conn.execute(
                    "UPDATE legacy_course SET title = ?, credits = ?, grade = ? "
                    "WHERE student_id = ? AND code = ?",
                    (c["title"], c.get("credits"), c.get("grade"),
                     student_id, c["code"]),
                )
            else:
                conn.execute(
                    """INSERT INTO legacy_course(id, student_id, code, title,
                                                 credits, grade, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'active', ?)""",
                    (new_id("LC"), student_id, c["code"], c["title"],
                     c.get("credits"), c.get("grade"), utcnow()),
                )
        add_event(conn, "legacy_courses_saved", student_id=student_id,
                  detail={"codes": codes})
    return list_legacy(conn, student_id)


def list_legacy(conn: sqlite3.Connection, student_id: str) -> list[dict]:
    student = conn.execute("SELECT 1 FROM student WHERE id = ?", (student_id,)).fetchone()
    if student is None:
        raise NotFound(f"学生 {student_id} 不存在")
    rows = conn.execute(
        "SELECT * FROM legacy_course WHERE student_id = ? ORDER BY code, id", (student_id,)
    ).fetchall()
    return [legacy_view(r) for r in rows]


def add_target_courses(conn: sqlite3.Connection, student_id: str,
                       courses: list[dict], db: Database) -> list[dict]:
    with db.write_tx(conn):
        ensure_student(conn, student_id)
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM target_course WHERE student_id = ?", (student_id,)
        ).fetchone()["n"]
        existing = conn.execute(
            "SELECT code FROM target_course WHERE student_id = ?", (student_id,)
        ).fetchall()
        existing_codes = {r["code"] for r in existing}
        codes = []
        for c in courses:
            if c["code"] not in codes:
                codes.append(c["code"])
        new_codes = [c for c in codes if c not in existing_codes]
        if total + len(new_codes) > MAX_TARGETS:
            raise BadRequest(
                f"新专业必修课最多 {MAX_TARGETS} 门；当前已有 {total} 门，"
                f"本次新增 {len(new_codes)} 门，超出上限"
            )
        for c in courses:
            if c["code"] in existing_codes:
                conn.execute(
                    "UPDATE target_course SET title = ?, credits = ? "
                    "WHERE student_id = ? AND code = ?",
                    (c["title"], c.get("credits"), student_id, c["code"]),
                )
            else:
                conn.execute(
                    """INSERT INTO target_course(id, student_id, code, title,
                                                 credits, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (new_id("TC"), student_id, c["code"], c["title"],
                     c.get("credits"), utcnow()),
                )
        add_event(conn, "target_courses_saved", student_id=student_id,
                  detail={"codes": codes})
    return list_targets(conn, student_id)


def list_targets(conn: sqlite3.Connection, student_id: str) -> list[dict]:
    snap = load_snapshot(conn, student_id)
    out = []
    for row in snap.targets.values():
        groups = [g for g in snap.groups_by_target.get(row["id"], []) if g.active]
        out.append({
            "id": row["id"],
            "code": row["code"],
            "title": row["title"],
            "credits": row["credits"],
            "created_at": row["created_at"],
            "active_combination_count": len(groups),
        })
    return out


def find_target(conn: sqlite3.Connection, target_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM target_course WHERE id = ?",
                       (target_id,)).fetchone()
    if row is None:
        raise NotFound(f"必修课 {target_id} 不存在")
    return row


def set_combinations(conn: sqlite3.Connection, target_id: str,
                     combinations: list[dict], db: Database) -> dict:
    target = find_target(conn, target_id)
    student_id = target["student_id"]
    if len(combinations) > MAX_COMBINATIONS:
        raise BadRequest(f"每门必修课最多 {MAX_COMBINATIONS} 种等效组合")

    retired: list[str] = []
    retained: list[str] = []
    with db.write_tx(conn):
        target = find_target(conn, target_id)
        snap = load_snapshot(conn, student_id)

        # 解析组合成员并校验旧课归属与状态（在事务内做，避免与撤销并发串味）
        resolved: list[tuple[str | None, list[str]]] = []
        seen_sets: set[frozenset[str]] = set()
        for combo in combinations:
            ids: list[str] = []
            for code in combo["legacy_codes"]:
                row = conn.execute(
                    "SELECT * FROM legacy_course WHERE student_id = ? AND code = ?",
                    (student_id, code),
                ).fetchone()
                if row is None:
                    raise BadRequest(f"旧课 {code} 不属于该学生或尚未录入")
                if row["status"] != "active":
                    raise Conflict(f"旧课 {code} 已被撤销，不能作为等效组合")
                ids.append(row["id"])
            key = frozenset(ids)
            if key in seen_sets:
                raise Conflict("存在重复的等效组合")
            seen_sets.add(key)
            resolved.append((combo.get("label"), ids))

        referenced = {
            r["group_id"] for r in conn.execute(
                "SELECT group_id FROM exemption WHERE student_id = ? AND status = 'valid'",
                (student_id,),
            ).fetchall()
        }
        by_members: dict[frozenset[str], Group] = {
            frozenset(g.members): g
            for g in snap.groups_by_target.get(target_id, [])
        }
        # 支撑有效单的组合不能被停用；若本次设置会把它从"活动候选"里拿走，
        # 保留其活动状态，否则有效单的依据会被抽空。
        keep_ids: set[str] = set()
        now = utcnow()
        for pos, (label, ids) in enumerate(resolved):
            key = frozenset(ids)
            existing = by_members.get(key)
            if existing is not None:
                conn.execute(
                    "UPDATE equiv_group SET active = 1, retire_reason = NULL, "
                    "retired_at = NULL, label = ?, priority = ? WHERE id = ?",
                    (label, pos, existing.id),
                )
                keep_ids.add(existing.id)
            else:
                gid = new_id("EG")
                conn.execute(
                    "INSERT INTO equiv_group(id, target_id, label, priority, active, "
                    "created_at) VALUES (?, ?, ?, ?, 1, ?)",
                    (gid, target_id, label, pos, now),
                )
                for lid in ids:
                    conn.execute(
                        "INSERT INTO equiv_group_member(group_id, legacy_id) "
                        "VALUES (?, ?)", (gid, lid),
                    )
                keep_ids.add(gid)

        # 未列入本次设置的活动组合：正支撑有效单的保留，其余退休
        for g in snap.groups_by_target.get(target_id, []):
            if not g.active or g.id in keep_ids:
                continue
            if g.id in referenced:
                retained.append(g.id)
            else:
                conn.execute(
                    "UPDATE equiv_group SET active = 0, retire_reason = 'replaced', "
                    "retired_at = ? WHERE id = ?", (now, g.id),
                )
                retired.append(g.id)
        add_event(conn, "combinations_set", student_id=student_id,
                  target_id=target_id,
                  detail={"group_ids": sorted(keep_ids),
                          "retired": retired, "retained_backing": retained})

    snap = load_snapshot(conn, student_id)
    return {
        "target": target_view(conn, snap, find_target(conn, target_id)),
        "retired_group_ids": retired,
        "retained_backing_group_ids": retained,
    }
