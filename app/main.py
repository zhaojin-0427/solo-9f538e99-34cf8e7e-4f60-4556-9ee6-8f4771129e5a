"""FastAPI 应用：路由、依赖注入、错误映射、/docs。

启动时自动建表（幂等）。数据库路径由环境变量 EXEMPTION_DB 指定，
默认 /data/exemptions.sqlite3（docker compose 挂载持久卷）。
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Iterator

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import service
from .db import DEFAULT_DB_PATH, Database
from .errors import ApiError, BadRequest
from .models import (
    CombinationsIn,
    IssueIn,
    LegacyBatchIn,
    RevokeLegacyIn,
    StudentIn,
    TargetBatchIn,
)

DESCRIPTION = """
转专业学生旧课认定 / 免修单管理。

约束摘要
--------
- 每名学生最多录入 **16 门已通过旧课**、**8 门新专业必修课**；
  每门必修课最多 **4 种等效的旧课组合**。
- 一门必修课**最多一张有效免修单**；一门旧课**只能支撑一张有效免修单**。
- 撤销旧课时，在事务内一次性完成"撤销 + 为所有有效单改配依据"：
  最大化保住的单数；同分时按签发先后（`issued_seq` 升序）逐张优先保留。
- 保住的单**沿用原单号**；查验时并列给出 `issued_basis`（签发时依据）与
  `current_basis`（当前依据）。其余单作废，原单仍可查询，重办发新单号。
- 后续签发按改配后的占用判断；数据在 SQLite 中持久化，重启后仍可查验。
- 撤销与改配在同一事务中提交，任一步写入/提交失败则整体回滚，
  旧课状态与免修单保持原样。
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = Database(DEFAULT_DB_PATH)
    app.state.db.init_schema()
    yield


app = FastAPI(
    title="转专业旧课认定与免修单 API",
    version="1.0.0",
    description=DESCRIPTION,
    lifespan=lifespan,
)


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_conn(db: Database = Depends(get_db)) -> Iterator[sqlite3.Connection]:
    conn = db.connect()
    try:
        yield conn
    finally:
        if not db.is_memory:
            conn.close()


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message,
                           "detail": exc.message}},
    )


@app.exception_handler(sqlite3.IntegrityError)
async def integrity_error_handler(request: Request,
                                  exc: sqlite3.IntegrityError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"error": {"code": "conflict",
                           "message": "数据约束冲突，操作已整体回滚",
                           "detail": str(exc)}},
    )


@app.exception_handler(sqlite3.Error)
async def sqlite_error_handler(request: Request,
                               exc: sqlite3.Error) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"error": {"code": "storage_unavailable",
                           "message": "数据库写入失败，本次操作已整体回滚",
                           "detail": str(exc)}},
    )


# ---------------------------------------------------------------------------
# 录入
# ---------------------------------------------------------------------------
@app.put("/students/{student_id}", tags=["录入"], summary="创建/更新学生")
def put_student(student_id: str, body: StudentIn,
                db: Database = Depends(get_db),
                conn: sqlite3.Connection = Depends(get_conn)):
    if body.id is not None and body.id != student_id:
        raise BadRequest(f"body.id={body.id} 与路径参数 {student_id} 不一致")
    with db.write_tx(conn):
        service.ensure_student(conn, student_id, body.name, body.major)
    row = conn.execute("SELECT * FROM student WHERE id = ?", (student_id,)).fetchone()
    return {"id": row["id"], "name": row["name"], "major": row["major"],
            "created_at": row["created_at"]}


@app.post("/students/{student_id}/legacy-courses", tags=["录入"],
          summary="批量录入已通过旧课（至多 16 门，可重复调用补录）")
def post_legacy(student_id: str, body: LegacyBatchIn,
                db: Database = Depends(get_db),
                conn: sqlite3.Connection = Depends(get_conn)):
    return service.add_legacy_courses(
        conn, student_id, [c.model_dump() for c in body.courses], db
    )


@app.get("/students/{student_id}/legacy-courses", tags=["录入"],
         summary="列出旧课")
def get_legacy(student_id: str,
               conn: sqlite3.Connection = Depends(get_conn)):
    return service.list_legacy(conn, student_id)


@app.post("/students/{student_id}/target-courses", tags=["录入"],
          summary="批量录入新专业必修课（至多 8 门）")
def post_targets(student_id: str, body: TargetBatchIn,
                 db: Database = Depends(get_db),
                 conn: sqlite3.Connection = Depends(get_conn)):
    return service.add_target_courses(
        conn, student_id, [c.model_dump() for c in body.courses], db
    )


@app.get("/students/{student_id}/target-courses", tags=["录入"],
         summary="列出必修课")
def get_targets(student_id: str,
                conn: sqlite3.Connection = Depends(get_conn)):
    return service.list_targets(conn, student_id)


@app.put("/targets/{target_id}/combinations", tags=["录入"],
         summary="设置某必修课的等效旧课组合（至多 4 种，整体替换）")
def put_combinations(target_id: str, body: CombinationsIn,
                     db: Database = Depends(get_db),
                     conn: sqlite3.Connection = Depends(get_conn)):
    return service.set_combinations(
        conn, target_id,
        [c.model_dump() for c in body.combinations], db,
    )


# ---------------------------------------------------------------------------
# 签发 / 查验
# ---------------------------------------------------------------------------
@app.post("/exemptions", tags=["签发"], summary="为必修课签发免修单")
def post_exemption(body: IssueIn,
                   db: Database = Depends(get_db),
                   conn: sqlite3.Connection = Depends(get_conn)):
    return service.issue_exemption(conn, body.target_id, body.group_id, db)


@app.get("/exemptions/{exemption_id}", tags=["查验"],
         summary="查验免修单（并列展示签发时与当前依据）")
def get_exemption(exemption_id: str,
                  db: Database = Depends(get_db),
                  conn: sqlite3.Connection = Depends(get_conn)):
    # 整个查单跑在一个只读快照事务里：查单期间即使有撤销提交，
    # 本次返回的状态、依据与流水也取自同一个已提交状态。
    with db.read_tx(conn):
        return service.exemption_view(conn, exemption_id)


@app.get("/students/{student_id}/exemptions", tags=["查验"],
         summary="列出该生全部免修单（含已作废）")
def get_student_exemptions(student_id: str,
                           db: Database = Depends(get_db),
                           conn: sqlite3.Connection = Depends(get_conn)):
    with db.read_tx(conn):
        return service.student_exemption_views(conn, student_id)


@app.get("/students/{student_id}/state", tags=["查验"],
         summary="学生全量状态：旧课、必修课、组合、免修单")
def get_state(student_id: str,
              conn: sqlite3.Connection = Depends(get_conn)):
    return service.student_state(conn, student_id)


# ---------------------------------------------------------------------------
# 撤销
# ---------------------------------------------------------------------------
@app.post("/legacy-courses/{legacy_id}/revoke", tags=["撤销"],
          summary="撤销旧课认定，并在同一事务内完成全部有效单的改配")
def post_revoke(legacy_id: str, body: RevokeLegacyIn | None = None,
                db: Database = Depends(get_db),
                conn: sqlite3.Connection = Depends(get_conn)):
    reason = body.reason if body is not None else None
    return service.revoke_legacy(conn, legacy_id, reason, db)


@app.get("/healthz", tags=["运维"], summary="健康检查")
def healthz(conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("SELECT 1")
    return {"status": "ok"}
