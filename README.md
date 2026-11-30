# 转专业旧课认定与免修单 API

FastAPI + SQLite，`/docs` 可直接交互调用。目标场景：转专业学生的一门旧课成绩
被录错，教务要撤销这门课的通过认定，同时尽量保住已签发的免修单。

## 启动

```bash
docker compose up --build
# 交互文档： http://localhost:8000/docs
# 健康检查： http://localhost:8000/healthz
```

SQLite 文件放在命名卷 `exemption-data`（容器内 `/data/exemptions.sqlite3`），
重启容器后数据仍在。本机不用 Docker 时：

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
EXEMPTION_DB=./data/exemptions.sqlite3 .venv/bin/uvicorn app.main:app --reload
```

## 规则与实现对应

| 业务约束 | 实现位置 |
| --- | --- |
| 每生至多 16 门旧课、8 门必修课、每门必修至多 4 种等效组合 | `service.add_legacy_courses` / `add_target_courses` / `set_combinations`，Pydantic 层另有 `max_length` |
| 同一必修课最多一张有效单 | `exemption` 上 `status='valid'` 的部分唯一索引 + 事务内检查 |
| 一门旧课只能支撑一张有效单 | `occupancy.legacy_id` 主键；改配时先整体腾空再落新占用 |
| 撤销旧课时保留单数最多 | `plan_rebase` 精确搜索（DFS + 旧课位掩码记忆化），`tests/test_optimality.py` 与穷举对拍 |
| 同分按签发先后逐张优先保留 | 搜索按 `issued_seq` 升序比较保留向量（字典序） |
| 保住的单沿用原号 | 只更新 `exemption.group_id`，不改 `id` |
| 查验时列出签发时与当前依据 | `issued_basis_json` 快照 + `current_basis` 现算，`GET /exemptions/{id}` |
| 查单只读当前引用组合、不反复读历史停用组合 | `service._fetch_view_bundle` 以"所查单据当前 `group_id`"为范围批量取组合/成员；按学生查单固定 6 条 SELECT、按单号 5 条 |
| 查单期间撤销提交，整单仍取自同一已提交状态 | 查单跑在 `Database.read_tx`（`BEGIN DEFERRED` 只读快照事务）里，状态/依据/流水同一快照；下次查单看到新状态 |
| 其余单作废、原单照查、重办发新号 | `status='voided'` 保留记录；`meta.exemption_counter` 只增不减；新单 `reissued_from` 指向原单 |
| 后续签发按改配后的占用判断 | 签发只认 `occupancy` 表 |
| 撤销与改配一并生效，失败则照旧 | 单个 `BEGIN IMMEDIATE` 事务；`Database.write_tx` 异常整体回滚 |

### 关键接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/students/{student_id}` | 建/改学生 |
| POST | `/students/{id}/legacy-courses` | 批量录入旧课（≤16） |
| POST | `/students/{id}/target-courses` | 批量录入必修课（≤8） |
| PUT | `/targets/{target_id}/combinations` | 设置等效组合（≤4，整体替换） |
| POST | `/exemptions` | 签发；`group_id` 可留空自动选第一个可用组合 |
| GET | `/exemptions/{id}` | 查验：状态、签发时依据、当前依据、事件流水 |
| GET | `/students/{id}/state` | 全量状态，便于核对 |
| POST | `/legacy-courses/{legacy_id}/revoke` | 撤销旧课并联动改配（一个事务） |

### 撤销时的改配策略

1. 候选：只保留仍活动、成员旧课全部有效（不含本次撤销的）、且未被他生占用的组合；
   当前组合排在最前。
2. 搜索：按签发顺序逐张决定"作废 / 选某个组合"，状态用已占用旧课位掩码，
   规模很小（≤8 单 × ≤4 组），精确最优。
3. 比较顺序：保留单数 ↓ → 保留向量（按签发顺序的 0/1 序列，字典序）↓ →
   未改配的单数（仅在前两级完全相同时减少无谓改动）。
4. 落库：同一事务内更新旧课状态、改单的组合、重写占用量；提交失败整体回滚。

## 自测

```bash
.venv/bin/python -m pytest tests -q
.venv/bin/python scripts/demo_revoke.py   # 撤销一门旧课 + 两张单连带换依据
```

`scripts/demo_revoke.py` 的输出会打印两张单改配前后的依据与单号沿用情况。

## 已知取舍 / 未做

- 未做鉴权与多租户；接口假定在内网或经网关保护。
- 旧课撤销不可逆（接口层面），需要恢复只能重新录入新代码；这是刻意的审计取向。
- 并发写入依赖 SQLite 的单写者模型（`BEGIN IMMEDIATE` + WAL），适合单实例；
  多实例部署应换成 PostgreSQL 或把写路径集中到单写者。
- 组合成员判定为"全部同时修过"（AND 语义），不支持 OR 组合或权重。
- 自动选组取"录入顺序第一个可用组合"，不做跨必修课的全局最优签发规划。
