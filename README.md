# 图录出版 API（FastAPI + SQLite + Docker Compose）

一个 FastAPI 服务承载两个图录出版业务域：

1. **用图许可登记 + 印厂加印开单（本次新增，主交付）**：编辑登记“可用图号清单 + 这些图共用的用图次数”；加印开单填写付印记录号、该页图号清单、加印份数；每印一份、每幅图各用一次额度；同一幅图可从多份许可凑，所有图能一起凑足才开单；多种扣法时取确定性的一种，回单逐图写明从哪份许可扣了多少，凭单号可查；并发开单按生效时余额核准，单据与扣额同事务入库；开不成给出原因，原余额与旧单保留。
2. **图录合校（既有能力，保持可用）**：多位校对员按字符区间提交/撤回替换意见，区间相交自动合组、编辑裁定、重组退旧裁定，裁完合并付印正文（9 个 pytest + 42 断言端到端脚本，本次回归全过）。

- 技术栈：FastAPI 0.115.6 + Pydantic 2.10.4 + Uvicorn 0.34.0 + 标准库 sqlite3（规划器只用标准库实现 Dinic 最大流，无新增依赖）
- 容器：`Dockerfile`（python:3.11-slim）+ `docker-compose.yml`（宿主 8000 → 容器 8000，SQLite 数据卷 `./data:/data`，healthcheck 打 `/health`）
- 交互文档：启动后打开 <http://localhost:8000/docs>（Swagger UI，按“用图许可与加印开单”分组即可试跑），另有 `/redoc`、`/openapi.json`、`/health`

---

## 1. 题目需求 → 实现对照

| 题目要求 | 实现 |
| --- | --- |
| 编辑先登记用图许可，填可用的图号和这些图共用的用图次数 | `POST /api/licenses`：`{license_no?, registrar?, image_numbers:[图号...], usage_count:正整数, note?}`。`usage_count` 是清单内所有图**共用的额度池**总量；图号存 `license_images` 多对多子表，服务端去空/去重/限长，重复图号 422 |
| 加个开单 API，填付印记录号、该页图号清单、加印份数 | `POST /api/orders`（别名 `POST /api/print-orders`、`/api/reprint-orders`）：`{print_record_no, image_numbers:[...], copies}`；`copies≥1`、图号非空不重复，校验失败 422 |
| 每印一份，每幅图各用一次额度 | 单含 m 幅图、K 份 ⇒ 每张图需求恰为 K，总需求 m·K；规划器按此建流 |
| 同一幅图可以从几份许可凑够 | 图→许可为多对多覆盖关系；一张图的 K 个单位可由任意多份覆盖它的许可分摊，回单逐许可列 `amount` |
| 只要所有图能一起凑足就开单 | 联合可行性判定为二分图最大流（源→图容量 K、图→许可容量 K、许可→汇容量=剩余池）；最大流 = m·K 才开单。**共享池跨图耦合**也被正确处理（见 §2 的贪心陷阱） |
| 有多种扣法时选一种 | 确定性 Dinic：许可按 `(created_at, rowid)` 编号、图按清单顺序、邻接表固定顺序；相同输入永远得到同一扣法（测试中两次规划逐笔一致） |
| 回单逐图写明从哪份许可扣了多少 | 回单 `by_image[].deductions[]`（每条形如 `{license_id, license_no, amount}`）+ 平表 `deductions[]`（含 `allocation_id`）+ `licenses_after[]` 扣后余额 |
| 凭单号可查 | 单号 `ord_<12hex>`；`GET /api/orders/{order_id}`（别名 `/api/print-orders/{id}`、`/api/reprint-orders/{id}`、`/api/receipts/{id}`）返回与开单响应逐字一致的持久化回单；`GET /api/orders?print_record_no=` 可按付印记录号列单 |
| 并发开单按生效时的余额核准 | 每个开单在 `BEGIN IMMEDIATE` 写事务内**重新读取全部许可与已扣汇总** → 规划 → 插单据/扣额 → 提交；SQLite 写锁 + `busy_timeout=30000` 让并发请求串行，后到者看到前者已提交余额。实测 20 并发抢 5 额度恰好 5 成 15 败，无超扣、无 5xx（§6） |
| 单据和扣额一起入库 | `print_orders` 与 `license_allocations` 在同一事务 `commit`；失败/异常 `rollback`；余额不设可变列，由扣额明细 `SUM` 派生，杜绝余额与明细漂移 |
| 开不成就说明原因 | `409 ORDER_NOT_FEASIBLE`，`details` 含中文原因、`required_units`、`max_achievable_units`、`total_remaining_units`、逐图 `image_status`（覆盖许可与各自剩余）、`unmet_images`（缺口）、`exhausted_licenses`（打满的池） |
| 原余额和旧单照常保留 | 不可行路径只做只读核算后回滚，不写任何表；测试与脚本断言失败后各许可 `used_count` 不变、成功旧单仍可查、失败记录不存在 |
| 用 Docker Compose 启动，在 /docs 演示 | `docker compose up --build -d` 后 <http://localhost:8000/docs>；另附播种脚本与一键断言脚本（§4） |
| 交付前核对改动、自测交叉许可和并发争用、说明结果与余项 | 见 §5–§8：21 个 pytest（含 300 组随机暴力对拍与真实 uvicorn 并发子进程）、59 条真实 HTTP 断言、42 条旧流程回归断言、核对清单与余项 |

> 字段命名兼容：除规范字段外，请求体还接受常见别名——许可：`image_ids/image_nos/images/image_list/...`、`quota/usage_limit/total_quota/count/...`、`license_code/license_number/code`、`editor/owner/...`；开单：`print_record_id/record_no/press_record_no/...`、`reprint_copies/copy_count/quantity/qty/count/...`、`editor/operator/...`。路径另有 `/api/image-licenses`、`/api/print-orders`、`/api/reprint-orders`、`/api/receipts` 别名。别名在 `/docs` 中隐藏以免干扰，但全部真实可用（有测试覆盖）。

---

## 2. 核心语义与算法

### 2.1 “共用次数” = 许可的共享额度池

一份许可 `L` 登记图号集合 `I_L` 与次数 `Q_L`，其剩余余额为

```
b_L = Q_L − Σ(amount) over license_allocations where license_id=L
```

求和**跨该许可覆盖的所有图、所有历史单据**。即许可 A 列了 `[图01, 图02]`、次数 6，则图 01 用掉 4 次后，图 02 最多只能再用 2 次——这正是“这些图共用的用图次数”。

### 2.2 联合凑额 = 二分图最大流

一张单：图 `i=1..m` 各需 `K=copies`；许可 `l` 剩余 `b_l`，只对其覆盖的图供额。建网：

```
源 S ──容量 K──► 图节点 i ──容量 K──► 许可节点 l ──容量 b_l──► 汇 T
                     （仅当 l 覆盖 i）
```

- 最大流 `F = m·K` ⇔ 所有图都凑足 ⇔ 开单；整数容量保证整数扣额。
- 从残量网络还原每条“图→许可”边的实际流量，即一条扣额 `(license_id, image_number, amount)`。
- 求解器 `app/allocation.py` 是确定性 Dinic（约 150 行标准库），并带 `check_plan` 独立校验器。

**为什么不能逐图贪心**（自测中的“贪心陷阱”，有精确断言）：

```
许可 LT1={Y,X} 池 1；许可 LT2={Y} 池 1；本单图号清单故意写成 [Y, X]，K=1。
逐图先占“第一个覆盖许可”会让 Y 拿走 LT1 的唯一额度，X（只被 LT1 覆盖）无额可凑 → 误判失败。
联合最大流给出唯一可行扣法：X←LT1(1)，Y←LT2(1)。
```

另一个确定性分摊示例：单图 Z 被三许可覆盖、余额 `2/3/4`，开 7 份 ⇒ 固定扣法 `2+3+2`。

### 2.3 并发与事务

```
请求（每请求一个 sqlite3 连接）
  └─ conn.isolation_level=None; BEGIN IMMEDIATE     # 立即取 RESERVED 写锁
       ├─ 读 image_licenses / license_images / SUM(allocations)   # 生效时余额
       ├─ plan_allocations(...)                      # 纯计算
       │    └─ 不可行 → ROLLBACK → 409 ORDER_NOT_FEASIBLE（无任何写入）
       ├─ INSERT print_orders（含完整 receipt_json）
       ├─ INSERT license_allocations × N
       └─ COMMIT
```

- SQLite 同一时刻只允许一个写事务；`BEGIN IMMEDIATE` 让并发开单在锁上排队，`busy_timeout=30000` 内等待，后到事务的读发生在前事务提交之后，核准的就是最新余额。
- 连接以 `check_same_thread=False` 创建：FastAPI 把同步依赖的进入、同步端点、yield 清理调度到 anyio 线程池的**不同工作线程**；每个请求独占一个连接且生命周期内串行使用，跨线程交接安全（这是实测并发时发现并修复的真实问题，见 §6.3）。
- WAL 模式 + 每请求短连接；读不阻塞写、写串行化。

---

## 3. 用 Docker Compose 启动（题目指定方式）

在 `/workspace`（含 `Dockerfile`、`docker-compose.yml`）执行：

```bash
docker compose up --build -d      # 构建并后台启动
docker compose ps                 # proofread-collab-api healthy
docker compose logs -f            # 看 uvicorn 日志
```

然后浏览器打开 **<http://localhost:8000/docs>**，在 **“用图许可与加印开单”** 标签组里交互试跑；根路径 `/` 自动跳转 `/docs`。

- 容器内监听 `0.0.0.0:8000`，宿主映射 `8000:8000`；启动命令与 `Dockerfile` 一致：`uvicorn app.main:app --host 0.0.0.0 --port 8000`。
- SQLite 落在宿主 `./data/proofread.db`（bind mount `/data`，`DB_PATH=/data/proofread.db`），容器重建数据不丢；`GET /health` 即容器 healthcheck。
- 停止：`docker compose down`；**彻底重置演示数据**：`docker compose down && rm -rf ./data && docker compose up --build -d`，启动后跑 `python3 scripts/seed_license_demo.py`（宿主机 Python 仅需标准库）或在容器内 `docker compose exec proofread-api python scripts/...`（镜像只 COPY 了 `app/`，脚本在宿主侧运行即可，HTTP 打映射端口）。

### 无 Docker 时的本地裸跑（本沙箱即以此完成全部实测）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt            # 运行时锁定版本
pip install -r requirements-dev.txt       # 跑测试才需要：pytest + httpx
DB_PATH=./data/proofread.db python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

---

## 4. 在 /docs 演示：两套现成数据与一键脚本

交付时工作区 `./data/proofread.db` 已用最终代码播种好两套**可直接试**的数据：

- **加印许可演示（本次）**：4 份交叉许可、0 张单，可在 `/docs` 直接开单：

| 许可号 | id | 图号 | 共用次数 |
| --- | --- | --- | --- |
| LIC-2026-1108-A | `lic_43f629e17ca7` | TL-P03-01, TL-P03-02 | 6 |
| LIC-2026-1108-B | `lic_cc393fc0febf` | TL-P03-02, TL-P03-03 | 4 |
| LIC-2026-1108-C | `lic_6f3dde44f8db` | TL-P03-03, TL-P03-04 | 3 |
| LIC-2026-1108-D | `lic_1493c7dc3dc3` | TL-P03-04 | 2 |

  完整操作单与真实 id 见 `verification/license_seed_output.txt`；一份成功回单样例见 `verification/license_sample_receipt.json`。

- **合校演示（既有）**：1 份 38 字中文图录底稿 + 6 条意见（3 个相交对、未裁定），文档 id `doc_ef833f70e095`，操作单见 `verification/seed_output.txt`。

### 方式 A：播种 + Swagger 手工点击

```bash
python3 scripts/seed_license_demo.py        # 若 data 已重置，重新播种并打印操作单
```

按打印的 6 步在 `/docs` 操作：`GET /api/image-balances` → `POST /api/orders` 成功单（`[TL-P03-01,02,03]` ×2）→ `GET /api/orders/{id}` 查回单 → 故意提交 `[01,02,03,04]` ×4 看 `409 ORDER_NOT_FEASIBLE` 与逐图原因、余额不变 → 提交清单顺序颠倒的陷阱单 `[02,01]` ×1 看联合规划 → 跑并发脚本。

### 方式 B：一键自动实测（推荐交付复核）

```bash
python3 scripts/demo_license_flow.py                 # 默认 http://127.0.0.1:8000
# 或 BASE_URL=http://localhost:8000 python3 scripts/demo_license_flow.py
```

脚本只用标准库，自建随机后缀数据（可重复执行），对真实 HTTP 服务断言 **59 个检查点**，覆盖：文档/OpenAPI、422 校验、别名、场景 A 精确确定性扣法、场景 B 贪心陷阱、场景 C 三许可 `2+3+2`、场景 D 失败原因与状态保留、凭单号回单一致性、场景 E/F 两组多线程并发争用。退出码 0 即全过；本次实录 `verification/license_flow.log`（`通过 59，失败 0`）。

合校旧流程的一键脚本仍可用：`python3 scripts/demo_flow.py`（42 断言，本次在改动后的服务上重跑全过，实录 `verification/demo_run.log`）。

---

## 5. HTTP API 一览（新增域）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/licenses` | 登记用图许可 → 201 许可视图（含 `remaining_count`） |
| GET | `/api/licenses` | 许可列表；`?image_number=TL-P03-02` 只列覆盖该图的许可 |
| GET | `/api/licenses/{license_id}` | 许可详情 + 逐笔扣额流水（含单号/付印记录号） |
| GET | `/api/image-balances` | 逐图汇总覆盖许可与剩余（附共享池提示） |
| POST | `/api/orders` | **开加印单** → 201 完整回单；别名 `/api/print-orders`、`/api/reprint-orders` |
| GET | `/api/orders` | 单据摘要列表；`?print_record_no=...` 精确过滤 |
| GET | `/api/orders/{order_id}` | 凭单号查回单；别名 `/api/print-orders/{id}`、`/api/reprint-orders/{id}`、`/api/receipts/{id}` |
| GET | `/health` `/docs` `/redoc` `/openapi.json` | 健康检查与交互文档 |

统一错误信封（与既有域一致）：`{"error":{"code":"...","message":"...","details":{...}}}`。新业务码：`LICENSE_NOT_FOUND`（404）、`ORDER_NOT_FOUND`（404）、`ORDER_NOT_FEASIBLE`（409）；请求体 schema/约束失败为 FastAPI 标准 422。

成功回单示例（节选自 `verification/license_sample_receipt.json`，请求 `[TL-P03-01,02,03]` ×2）：

```json
{
  "order_id": "ord_a4860dcb0117",
  "print_record_no": "PR-2026-1108-P03",
  "copies": 2,
  "summary": {"image_count": 3, "required_units": 6, "allocation_rows": 3, "licenses_used": 2},
  "by_image": [
    {"image_number": "TL-P03-01", "required": 2, "allocated": 2,
     "deductions": [{"license_id": "lic_7b32…", "license_no": "LIC-2026-1108-A", "amount": 2}]},
    {"image_number": "TL-P03-02", "required": 2, "allocated": 2,
     "deductions": [{"license_id": "lic_7b32…", "license_no": "LIC-2026-1108-A", "amount": 2}]},
    {"image_number": "TL-P03-03", "required": 2, "allocated": 2,
     "deductions": [{"license_id": "lic_e09c…", "license_no": "LIC-2026-1108-B", "amount": 2}]}
  ],
  "licenses_after": [
    {"license_no": "LIC-2026-1108-A", "usage_count": 6, "used_after": 4, "remaining_after": 2},
    {"license_no": "LIC-2026-1108-B", "usage_count": 4, "used_after": 2, "remaining_after": 2}
  ]
}
```

失败示例（4 图 ×4 份、全新许可池合计 15 < 需求 16）：

```json
{"error": {"code": "ORDER_NOT_FEASIBLE",
 "message": "加印 4 份、本页 4 幅图共需 16 个额度单位；相关许可的共用余额合计 15 个单位，……最多只能同时凑出 …… 无法为所有图一起凑足，本单未开、余额未动。",
 "details": {"reason": "INSUFFICIENT_LICENSE_QUOTA", "required_units": 16,
             "image_status": [{"image_number": "TL-P03-01", "required": 4,
               "covering_licenses": [{"license_id": "lic_43f6…", "remaining": 6}, …], …}],
             "unmet_images": [...], "exhausted_licenses": [...]}}}
```

---

## 6. 自测与实测结果（交付前已真实执行）

> 环境：本沙箱为 Python 3.11.2（Debian 12）容器，**无 Docker CLI/守护进程、无 `/var/run/docker.sock`、非 root**（与上一版交付记录的限制相同）。因此未能实际执行 `docker compose up`；作为等价验证，用 `requirements.txt` 锁定的同一批版本建 venv（fastapi 0.115.6 / pydantic 2.10.4 / uvicorn 0.34.0），以 Dockerfile 中完全相同的 `uvicorn app.main:app` 命令真实起服，再用 HTTP 客户端与 pytest 打真实接口。Compose 已用 PyYAML 做结构断言（端口/`DB_PATH`/bind 卷/healthcheck 齐全），Dockerfile 仅装锁定依赖 + 拷贝 `app/` + 同一启动命令，新代码零新增第三方依赖。

### 6.1 自动化测试：21 passed，连跑 3 次稳定

```bash
$ python -m pytest tests/ -q
21 passed, 1 warning in 3.68s        # 连跑 3 次均 21 passed（3.82s / 4.65s / 3.67s）
```

完整 `-v` 实录：`verification/pytest_all.log`。构成：

| 测试文件 | 用例数 | 覆盖 |
| --- | --- | --- |
| `tests/test_api.py`（既有，未改逻辑） | 9 | 合校/合组/令牌失效/付印等原能力回归 |
| `tests/test_licenses.py`（新增） | 10 | 许可登记与校验、别名（字段+路径）、交叉许可强制分摊、三许可 `2+3+2` 确定性、联合规划+SQLite 三方一致、409 诊断与状态保留、未覆盖图、开单校验、**规划器 vs 暴力枚举 300 组随机小实例一致性 + 确定性重放** |
| `tests/test_license_concurrency.py`（新增） | 2 | 起真实 uvicorn 子进程 + 屏障多线程：20 抢 5、10 抢 3+3 两组争用 |

其中随机对拍用 `itertools.product` 枚举所有 `图→许可` 扣额组合作为参考可行性，断言 Dinic 结论与暴力一致、可行方案全部通过 `check_plan` 约束校验。

### 6.2 端到端脚本（对运行中的真实 HTTP 服务）

```bash
$ python scripts/demo_license_flow.py http://127.0.0.1:8000
实测断言：通过 59，失败 0     # 退出码 0；完整输出 verification/license_flow.log
```

关键实测记录（后缀 `51eff27d`）：

- 场景 A `[A,B,C]`×2（许可池 `{A,B}=4 / {B,C}=3 / {C,D}=2`）→ 201，确定性扣法精确为 `A←L1=2、B←L1=2、C←L2=2`，回单汇总 6 单位/3 明细/2 许可，扣后 `L1=0、L2=1、L3=2`；`GET /api/orders/{id}` 与开单响应**逐字一致**；
- 场景 B 贪心陷阱（清单 `[Y,X]`）→ `Y←LT2(1)、X←LT1(1)`，正是唯一合法解；
- 场景 C 单图三许可 `2/3/4` 开 7 → `2+3+2`；
- 场景 D 超凑 → `409 ORDER_NOT_FEASIBLE`，`required_units=40`、逐图状态与打满许可齐全；失败后 `L1/L2/L3` 已用仍为 `4/2/0`，旧单可查、失败单过滤为 0；单许可余额 2 开 3 → 409 且缺口 1、余额仍为 2；
- **并发 E**：20 线程屏障齐发、单许可图 Q 额度 5 → 状态分布 `{201:5, 409:15}`，无 5xx；许可 `used=5/remaining=0`；5 张成功单回单各扣 1；
- **并发 F**：同图两许可各 3、10 线程齐发 → `{201:6, 409:4}`；两份许可各 `used=3/remaining=0`；6 单扣额总额 6，无超扣；
- 收尾守恒：本运行 13 份许可全部 `used ≤ usage_count`；服务日志中 `Traceback` 0 条、`500` 0 条。

### 6.3 并发实测中发现并修复的真实缺陷（核对改动时的重要一条）

初次并发测试全部 500，服务日志定位到：

```
sqlite3.ProgrammingError: SQLite objects created in a thread can only be used
in that same thread. ... app/license_routes.py db_conn → conn.close()
```

原因是 FastAPI 把同步 yield 依赖的进入、同步端点、依赖清理分别放到 anyio 线程池的不同工作线程，而 `sqlite3.connect` 默认 `check_same_thread=True`。值得注意的是该缺陷在低并发串行请求下概率性不触发（曾有 1 单在同线程复用下提交、却在跨线程 close 时仍返回 500——客户端视角是“失败但已开单”，更凸显并发核准必须严谨）。修复：`app/db.py:get_conn()` 统一加 `check_same_thread=False`（每请求独占连接、生命周期串行使用）。修复后同一 20 并发复现得到精确 `5×201 / 15×409`、日志零异常；pytest 并发子进程两组用例稳定通过（连跑 3 轮全量 21 passed）。此修复同时消除了既有合校 API 在并发请求下的同一隐患。

### 6.4 既有能力回归

- `python -m pytest tests/test_api.py -q` → **9 passed**（改动 `db.py`/`main.py` 后）；
- `python scripts/demo_flow.py http://127.0.0.1:8000` → **实测断言：通过 42，失败 0**（`verification/demo_run.log` 已用最终代码重新生成），合组→合组→旧裁定退回→拆组→重审→付印全流程不变；
- 所有 Python 文件 `py_compile` 通过；`docker-compose.yml` 通过 YAML 结构断言；`GET /docs` 200（Swagger 页面）、`/openapi.json` 可见 19 个正式路径（14 旧 + 5 新规范路径；7 个别名路径已注册但在 schema 中隐藏）。

---

## 7. 目录与改动清单

```
/workspace
├── app/
│   ├── main.py              # 【改】挂载 license_router；标题/描述/版本→2.0.0（既有合校路由不动）
│   ├── db.py                # 【改】新增 4 张表+索引（image_licenses/license_images/
│   │                        #      print_orders/license_allocations）；get_conn 加 check_same_thread=False
│   ├── allocation.py        # 【新】确定性 Dinic 最大流凑额规划 + 不可行诊断 + check_plan
│   ├── license_schemas.py   # 【新】LicenseCreate/OrderCreate（规范字段 + 别名兼容 + 校验）
│   ├── license_service.py   # 【新】许可登记/查询、BEGIN IMMEDIATE 开单事务、回单组装
│   ├── license_routes.py    # 【新】APIRouter：/api/licenses、/api/orders 等及别名
│   ├── schemas.py           # 未改（复用 APIError 信封）
│   ├── grouping.py / service.py / __init__.py   # 既有合校逻辑，未改
├── tests/
│   ├── test_api.py                  # 既有 9 用例（未改，全过）
│   ├── test_licenses.py            # 【新】10 用例（含 300 组暴力对拍）
│   └── test_license_concurrency.py  # 【新】2 用例（真实 uvicorn 子进程并发争用）
├── scripts/
│   ├── seed_license_demo.py  # 【新】播种 4 份交叉许可并打印 /docs 操作单（纯标准库）
│   ├── demo_license_flow.py  # 【新】59 断言端到端 + 两组并发（纯标准库）
│   ├── seed_demo.py / demo_flow.py  # 既有合校脚本（回归通过）
├── requirements.txt          # 未改（运行时锁定依赖，新功能零新增依赖）
├── requirements-dev.txt     # 【新】pytest==9.2.0、httpx==0.29.0（跑测试用）
├── docker-compose.yml / Dockerfile / .dockerignore / .gitignore  # 未改（现有配置直接适用）
├── data/proofread.db        # 已用最终代码播种两套演示数据（见 §4；*.db 被 gitignore）
└── verification/
    ├── license_seed_output.txt     # 【新】许可播种真实输出（含交付库中的真实 id）
    ├── license_flow.log             # 【新】59 断言实测实录（含并发分布）
    ├── license_sample_receipt.json  # 【新】成功回单样例
    ├── pytest_all.log               # 【新】21 passed 详细实录
    ├── seed_output.txt / demo_run.log  # 已用最终代码重新生成（合校演示 id/42 断言）
    └── ...（旧产物保留）
```

---

## 8. 余项与限制（如实说明）

1. **Docker Compose 未在本沙箱实际执行**：环境无 Docker 二进制/守护进程/socket、非 root。已用锁定的同版本依赖 + 与 Dockerfile 相同的 uvicorn 命令完成真实 HTTP 全量验证（21 pytest + 59 + 42 断言、两组并发），Compose/Dockerfile 仅做静态结构校验。请在装有 Docker 的交付环境执行 `docker compose up --build`，打开 `/docs` 复核；`scripts/demo_license_flow.py` 可直接对映射后的 8000 端口跑断言。
2. **“共用次数”按共享额度池实现**：题目原文“这些图**共用**的用图次数”是本实现的语义依据——一份许可的次数在其所列全部图之间共享、跨图占用互相影响，因此需要联合最大流。若业务实际是“每份许可对其每个图各给 N 次独立额度”（按图独立、互不占用），规划器可简化为逐图贪心；当前版本未提供该模式开关，如需要可在 `LicenseCreate` 增加 `quota_scope="shared|per_image"`。
3. **无登录/鉴权/角色**：`registrar`/`creator` 仅为署名字段，未做认证与操作授权；多用户环境建议在反向代理或 FastAPI 依赖层加鉴权。
4. **SQLite 单写者**：已用 `BEGIN IMMEDIATE` + `busy_timeout` 把开单串行化，满足本任务的并发正确性（实测 20/10 线程争用精确）；若未来是极高并发开单（每秒数百写），可迁移 PostgreSQL 并把余额核算改为行级 `SELECT ... FOR UPDATE` 或原子 `UPDATE ... WHERE remaining>=?`。
5. **失败开单不留审计单据**：不可行请求只返回结构化原因（并回滚），未写 `order_failures` 表；如评审需要失败留痕，可在同一事务外/独立表追加。许可也暂未提供停用、删除、额度调整接口（题目未要求；历史扣额依赖许可行，故未做物理删除）。
6. **Swagger UI 走 FastAPI 默认 CDN**（`cdn.jsdelivr.net`）：纯离线浏览器中 `/docs` 的样式/脚本可能加载不全，但 `/openapi.json` 与全部 API 不依赖外网；需要完全离线可本地化 swagger-ui-dist 静态资源。
7. **演示库状态**：`./data/proofread.db` 是交付工作区里的 SQLite 文件（被 `.gitignore` 忽略 `*.db`，但当前工作区保留），内含 §4 的两套播种数据；自动化脚本使用随机后缀或临时库，不依赖该文件。评审可 `rm -rf data` 后用 Compose 全新启动再跑两个 seed 脚本。
