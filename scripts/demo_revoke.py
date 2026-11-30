#!/usr/bin/env python3
"""端到端演示/自测：撤销一门旧课，两张免修单连带换依据。

场景：
  旧课  OLD-DS / OLD-DB / OLD-ALG / OLD-NET
  必修1 NEW-DS：组合 [OLD-DS]、[OLD-DB]
  必修2 NEW-DB：组合 [OLD-DB]、[OLD-NET]

  签发：EX-000001 依据 OLD-DS；EX-000002 依据 OLD-DB。
  教务撤销 OLD-DS。EX-000001 唯一的替代是 OLD-DB，而 OLD-DB 正被
  EX-000002 占用，于是必须连带把 EX-000002 移到 OLD-NET：

      EX-000001: [OLD-DS] -> [OLD-DB]
      EX-000002: [OLD-DB] -> [OLD-NET]

  两张单在同一事务内换依据，单号沿用，签发时与当前依据并列可查。

用法（直接驱动 ASGI 应用，无需先起服务）：
    EXEMPTION_DB=/tmp/demo.sqlite3 .venv/bin/python scripts/demo_revoke.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB = os.environ.get("EXEMPTION_DB") or str(
    Path(tempfile.mkdtemp(prefix="exemption-demo-")) / "demo.sqlite3")
os.environ["EXEMPTION_DB"] = DB

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def codes(exemption: dict, which: str) -> list[str]:
    return [m["code"] for m in exemption[which]["members"]]


def main() -> None:
    with TestClient(app) as c:
        print(f"数据库: {DB}\n")

        # 1) 录入：4 门旧课、2 门新专业必修课
        c.post("/students/S-2024-001/legacy-courses", json={"courses": [
            {"code": "OLD-DS", "title": "数据结构（原专业）", "credits": 4, "grade": "86"},
            {"code": "OLD-DB", "title": "数据库原理（原专业）", "credits": 3, "grade": "91"},
            {"code": "OLD-ALG", "title": "算法设计（原专业）", "credits": 3, "grade": "78"},
            {"code": "OLD-NET", "title": "计算机网络（原专业）", "credits": 3, "grade": "83"},
        ]})
        targets = {
            t["code"]: t for t in c.post(
                "/students/S-2024-001/target-courses", json={"courses": [
                    {"code": "NEW-DS", "title": "数据结构（新专业）", "credits": 4},
                    {"code": "NEW-DB", "title": "数据库系统（新专业）", "credits": 4},
                ]}).json()
        }
        t_ds, t_db = targets["NEW-DS"], targets["NEW-DB"]

        # 2) 每门必修课至多 4 种等效组合
        c.put(f"/targets/{t_ds['id']}/combinations", json={"combinations": [
            {"label": "数据结构", "legacy_codes": ["OLD-DS"]},
            {"label": "数据库原理", "legacy_codes": ["OLD-DB"]},
        ]})
        c.put(f"/targets/{t_db['id']}/combinations", json={"combinations": [
            {"label": "数据库原理", "legacy_codes": ["OLD-DB"]},
            {"label": "计算机网络", "legacy_codes": ["OLD-NET"]},
        ]})

        # 3) 签发两张单：EX-000001 -> OLD-DS；EX-000002 -> OLD-DB
        e1 = c.post("/exemptions", json={"target_id": t_ds["id"]}).json()
        e2 = c.post("/exemptions", json={"target_id": t_db["id"]}).json()
        print(f"签发 {e1['id']}: 依据 {codes(e1, 'current_basis')}")
        print(f"签发 {e2['id']}: 依据 {codes(e2, 'current_basis')}\n")

        # 4) 教务撤销 OLD-DS —— 一次事务内完成撤销 + 两张单联动改配
        legacy = {x["code"]: x for x in
                  c.get("/students/S-2024-001/legacy-courses").json()}
        result = c.post(
            f"/legacy-courses/{legacy['OLD-DS']['id']}/revoke",
            json={"reason": "原专业成绩录入错误，教务撤销通过认定"},
        ).json()

        print("撤销 OLD-DS 结果:")
        print(f"  有效单 {result['counts']['valid_before']} -> "
              f"{result['counts']['valid_after']}；"
              f"改配 {result['counts']['reassigned']}，"
              f"作废 {result['counts']['voided']}")
        for item in result["reassigned"]:
            print(f"  改配 {item['exemption_id']} ({item['target_code']}): "
                  f"{item['from_group_id']} -> {item['to_group_id']}")
        for item in result["voided"]:
            print(f"  作废 {item['exemption_id']}: {item['old_group_id']}")

        print("\n查验两张单（签发时依据 / 当前依据）:")
        for eid in (e1["id"], e2["id"]):
            v = c.get(f"/exemptions/{eid}").json()
            print(f"  {v['id']} 状态={v['status']} 单号沿用={v['id'] == eid} "
                  f"依据变更={v['basis_changed']}")
            print(f"    签发时: {codes(v, 'issued_basis')}")
            print(f"    当前:   {codes(v, 'current_basis')}")

        print("\n改配后签发规则仍生效（同一旧课不能支撑第二张有效单）:"
              f" {c.post('/exemptions', json={'target_id': t_db['id']}).status_code}"
              "（409 表示已有有效单）")

        print("\n学生状态摘要:")
        state = c.get("/students/S-2024-001/state").json()
        for ex in state["exemptions"]:
            print(f"  {ex['id']} {ex['target']['code']} {ex['status']} "
                  f"current={codes(ex, 'current_basis')}")


if __name__ == "__main__":
    main()
