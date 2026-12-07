# 几何证明板书（Proof Board）

一个用 **Flask + SQLite + SSE** 实现的几何证明教学网页：老师逐步揭开证明步骤，
每一步必须在其所有前提步骤都已公开后才能揭开；讲错需要改写某步时，
该步及其所有直接 / 间接依赖它的步骤会被一起收起，无关步骤保留；
学生页实时跟随，断线重连自动追上当前板书，迟到的旧更新不会把已收起的步骤放回来。
讲师连点“揭开此步”时，短时间内的点击会合成一组一次发出，回包丢失可按原组重试，
已处理的步骤不会重复揭开。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
# 查看日志
docker compose logs -f web
```

打开浏览器：

- 首页（创建 / 查看课堂）：<http://localhost:8000/>
- 讲师页（内置示例课堂）：<http://localhost:8000/teacher/demo>
- 学生观看页（内置示例课堂）：<http://localhost:8000/student/demo>

也可以在首页创建新课堂，或直接访问 `/teacher/<课堂码>`、`/student/<课堂码>`。
课堂码即访问凭证；学生链接可在讲师页一键复制。

数据保存在 Docker 命名卷 `proofboard-data` 中的 `/data/board.db`（SQLite，WAL 模式），
重建容器不丢课堂。宿主机端口可用 `PORT=5000 docker compose up --build` 覆盖。

停止 / 清理：

```bash
docker compose down            # 停止，保留数据卷
docker compose down -v         # 停止并删除数据库卷（清空所有课堂）
```

## 本地直接运行（不用 Docker）

需要 Python 3.11+：

```bash
pip install -r requirements.txt
# 方式一：gunicorn（与容器内相同的启动方式，支持 SSE 长连接）
DB_PATH=./data/board.db gunicorn -w 1 -k gthread --threads 64 \
  --timeout 3600 --graceful-timeout 30 --no-control-socket \
  -b 0.0.0.0:8000 server:app
# 方式二：Flask 自带服务器（便于开发）
DB_PATH=./data/board.db python server.py --host 0.0.0.0 --port 8000
```

首次启动会自动建表，并写入固定课堂码为 `demo` 的示例证明
（“等腰三角形两底角相等”，6 个步骤、含一条适合演示拦截与级联的依赖图）。
设置 `DEMO_SEED=0` 可跳过示例。

## 讲师操作流程

1. 打开讲师页，底部“录入新的证明步骤”：填写正文，勾选**本步用到的前提步骤**
   （前提必须是已录入的步骤；不勾选表示该步无需前提）。
2. 每张步骤卡片有两个操作：
   - **揭开此步**：点击不会立即发请求——约 0.45 秒窗口内的连点会**合成一组**
     一次发出（卡片先标“待处理”，发出后标“提交中…”）。服务端按点击顺序
     逐步处理，每步都用处理到该步时的板书核对前提：
     - 条件满足 → 步骤变为“已公开”，学生端立刻出现；
     - 条件不满足 → 该步记为“被拦”，卡片内列出还缺哪几步
       （位置、正文摘要、当前状态），**同组后续点击照常处理**，板书只反映成功揭开的步骤。
   - 整组只返回一份完整讲师板书；回包丢失时页面出现重试条，可按原组重试
     （详见下文“连点合发与丢回包重试”）。
   - **改写**：先调用级联收起接口，把目标步骤与依赖图中所有直接 / 间接使用它的
     步骤全部置为“已收起·待重揭”（琥珀色），随后卡片切换为编辑表单，
     正文预填、前提可调整（保存时做环检测，循环依赖会被拒绝并回滚）。
3. 保存改写后，被收起的步骤不会自动公开：按前提顺序逐一点“揭开此步”恢复
   （例如先揭开被改写的基础步，再揭开下游）。
4. “重置整板”可把所有步骤收回为“未揭开”，内容与依赖保留，方便再讲一遍。

## 学生页同步机制（关键正确性设计）

- 服务端每次状态变更都在一个 SQLite 事务内完成：改状态 → 课堂 `version + 1`
  → 追加 `events` 事件，事件负载中**固化本次操作后的完整公开板书快照**
  （只含 `state='revealed'` 的步骤）。
- 学生页通过 `GET /api/stream/<code>`（SSE）接收：
  - 连接建立先收一帧 `snapshot`（当前权威板书 + 版本）——断线重连靠它追上现状；
  - 之后按事件序收到 `update`，每帧自带单调 `version` 与操作后快照；
  - 另有每 15 秒 SSE 心跳。
- 前端 `static/sync.js` 是纯版本守卫归约器：**只接受 `version` 严格大于当前值的帧**，
  同版本去重、更旧的帧（迟到的收起前快照）判为 `stale` 丢弃。
- 学生页同时每 5 秒轮询 `GET /api/boards/<code>`、在页面重新可见 / 浏览器 online 时
  立即拉取权威快照作为兜底；按键（step id）差量渲染，新步骤有粉笔淡入，
  收起的步骤播放淡出后移除。
- 讲师页每 4 秒核对一次版本；编辑表单打开期间暂停自动重渲染，避免打断输入。

### 连点合发与丢回包重试（幂等设计）

- 讲师页把约 0.45 秒窗口内的多次“揭开此步”点击合并为一个
  `POST /api/rooms/<code>/reveal-batch` 请求，请求体为
  `{"batch_id": "<客户端生成的幂等键>", "step_ids": [按点击顺序]}`；
  整组只返回一份完整讲师板书。等回包期间继续点击的步骤标为“待处理”，
  会作为下一组自动发出。
- 服务端在一个事务内按数组顺序逐步处理：每步用**处理到该步时**的板书状态
  核对前提（同组前序揭开即时生效）；缺前提的步骤记入 `results`（`blocked` +
  `missing`）并继续后续步骤；每次成功揭开各自写入一条事件（版本 +1、
  内嵌操作后公开快照），因此学生端仍**按顺序收到每一步的公开板书**。
- `batch_id` 是幂等键：处理结果（含每步状态与缺失清单）存入
  `reveal_batches` 表。回包丢失后用原 `batch_id` 重试时，服务端**不做任何写入**，
  直接返回当时存下的结果与**当前**完整板书（`replayed: true`）——
  所以已处理的步骤沿用当时的结果；若另一窗口已把其中一步收起，重试后它仍收着。
  同一 `batch_id` 携带不同内容重放会被 `409 batch_conflict` 拒绝。

### 级联收起算法

依赖边方向为“使用方 → 前提”（步骤 S 用到 P，记 `S -> P`）。
改写步骤 T 时，在依赖图的**反向边**上从 T 做 BFS，得到
`{T} ∪ {所有直接/间接以 T 为前提的步骤}`，全部置为 `collapsed`；
集合外的步骤（包括 T 的前提与无关分支）状态不变。
保存改写接口会再次强制执行同一不变量（即使客户端跳过了前置收起调用）。

## 目录结构

```
.
├── Dockerfile                # python:3.12-slim + gunicorn(gthread)，含健康检查
├── docker-compose.yml        # 服务 + 命名卷 /data + 端口 + 健康检查
├── requirements.txt          # Flask 3.1.3 / gunicorn 27.0.1（已按验证版本锁定）
├── server.py                 # Flask 应用：页面、JSON API、SSE 流、事务包装
├── proofboard/
│   ├── db.py                 # SQLite schema（含幂等批次表）、连接、WAL、demo 引导
│   ├── logic.py              # 依赖图、揭开校验、批量揭开/幂等、级联收起、环检测、版本事件
│   └── seed.py               # 示例证明（等腰三角形两底角相等）
├── templates/                # base / index / teacher / student（Jinja）
├── static/
│   ├── styles.css            # 讲师管理界面 + 学生黑板主题与动画
│   ├── sync.js               # 版本守卫快照归约器（浏览器 + Node 可测）
│   ├── teacher.js            # 讲师页全部交互
│   └── student.js            # 学生页 SSE + 轮询兜底 + 差量渲染
└── tests/
    ├── test_logic.py         # 19 个 unittest（Flask test client + 临时 SQLite）
    ├── test_sync.js          # BoardSync 6 组 Node 断言
    └── selfcheck_http.py     # 对运行中服务的 63 项端到端自检（纯标准库）
```

## HTTP API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/`、`/teacher/<code>`、`/student/<code>` | 三个页面 |
| `GET` | `/api/health` | 健康检查 |
| `GET` | `/api/rooms` | 课堂列表（含步骤/公开计数） |
| `POST` | `/api/rooms` | 创建课堂（`{title, sample}`），返回 `state.code` |
| `GET` | `/api/rooms/<code>` | 讲师完整状态（含 hidden/collapsed 与依赖） |
| `GET` | `/api/boards/<code>` | 学生权威公开快照（仅 revealed + version） |
| `POST` | `/api/rooms/<code>/steps` | 录入步骤 `{content, prereq_ids}` |
| `POST` | `/api/rooms/<code>/reveal-batch` | 连点合发：`{batch_id, step_ids}`，按序处理、整组返回一份板书；同 `batch_id` 重试幂等 |
| `POST` | `/api/steps/<id>/reveal` | 单步揭开；前提缺失返回 409 与 `missing` |
| `POST` | `/api/steps/<id>/collapse` | 改写前级联收起，返回 `collapsed_ids` |
| `PUT` | `/api/steps/<id>` | 保存改写 `{content, prereq_ids}`（环检测 + 级联不变量） |
| `POST` | `/api/rooms/<code>/reset` | 全部收回为 hidden |
| `GET` | `/api/stream/<code>` | SSE：`snapshot` / `update` 帧 |

错误体统一为 `{"ok": false, "error": "...", "message": "..."}`；
`reveal_blocked` 额外带 `missing: [{id,pos,state,content,snippet}]`；
`batch_conflict` 表示幂等键被另一组内容不同的请求占用。
批量接口的逐步结果在 `results: [{step_id,pos,status,missing?}]` 中，
`status` 为 `revealed` / `already_revealed` / `blocked`。

## 自测

### 1. Python 集成测试（不需要启动服务器）

```bash
pip install -r requirements.txt
python3 -m unittest discover -s tests -v
```

覆盖：demo 种子、页面渲染、缺前提拦截与板书不变、按序揭开、
级联收起集合与无关步骤保留、改写后按序重揭、循环依赖回滚、
非法输入、重置、事件版本单调与事件内嵌快照、SSE 首帧，
以及批量揭开（按点击顺序核对前提、被拦续行、幂等重试、
他端收起后重试不复活、batch_id 冲突与参数校验、重复 id 去重）。

### 2. 前端版本守卫纯逻辑测试

```bash
node tests/test_sync.js
```

覆盖首帧接受、版本递增、同版本去重、**迟到旧帧（收起前 v2）在当前 v3 下被丢弃、
已收起步骤不复活**、重连跳版本追上、非法帧拒绝。

### 3. 运行中服务的端到端自检

先启动服务（Docker Compose 或 gunicorn / `python server.py`），然后：

```bash
python3 tests/selfcheck_http.py --base http://127.0.0.1:8000 --demo-flow
```

脚本自建随机课堂并用真实 SSE 客户端走查全流程，包括连点合发
（一组一请求、学生端按序收每步帧、被拦续行）与**真实丢回包**
（客户端发完请求即断开、不读响应，服务器照常提交，随后原组重试验证幂等）；
`--demo-flow` 会对内置 demo 做一次完整揭开并在结束后重置。仅使用 Python 标准库。

### 4. 可选：jsdom DOM 接线冒烟

```bash
# 先启动服务；然后：
cd tests && npm install          # 仅安装可选的 jsdom 依赖
node dom_smoke.cjs               # 或：npm run dom-smoke
```

该脚本用 jsdom 挂载仓库里真实的 `teacher.js` / `student.js` / `sync.js`
与运行中的真实 API，模拟点击“揭开 / 改写 / 保存 / 提交录入”、SSE 帧派发、
收起动画与旧帧丢弃，以及连点合发（一窗一请求、待处理/提交中标记、
等回包期间继续点、丢回包后原组重试且复用同一 batch_id），不需要真实浏览器。
`node test_sync.js` 不依赖任何 npm 包。

### 本次交付环境的实测记录（2026-12-07，连点合发更新）

在本工作沙箱（Python 3.11.2 / Node 22 / 无 Docker 守护进程）中实际执行：

| 验证 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| Python 集成测试 | `python3 -m unittest discover -s tests` | **19/19 通过**（含 8 个批量揭开用例） |
| 同步守卫测试 | `node tests/test_sync.js` | **6/6 组通过** |
| JS 语法 | `node --check` 三个脚本 | 全部通过 |
| 生产同款启动 | 与 Dockerfile 相同的 gunicorn 参数（1 worker / gthread / 64 线程）+ 全新 SQLite | 健康检查 200 |
| HTTP 端到端 | `tests/selfcheck_http.py --demo-flow`（真实 SSE 采集线程 + 真实丢回包） | **63/63 通过，0 失败** |
| 浏览器 DOM 接线冒烟 | `node tests/dom_smoke.cjs`（jsdom 24，挂载真实页面脚本 + 真实 API） | **46/46 通过**（含连点合发一窗一请求、等回包继续点、丢回包原组重试复用 batch_id 且 replayed=true） |
| 手动演示 | 对 demo 课堂发一组 3 步批量揭开 → 学生板书逐步到位；同 batch_id 重试 → replayed=true、版本不变 | 通过 |

丢回包场景的自检方式：客户端把请求完整发出后立即断开 TCP、不读响应；
gunicorn 线程 worker 照常把请求处理并提交（版本 +2），随后用同一 `batch_id`
重试，断言 `replayed=true`、结果与当时一致、版本不再变化；
再经另一“窗口”收起其中一步后重试，该步仍保持收起。

## 验证边界与未完成项

- **本沙箱没有 Docker 守护进程 / 容器运行时，也没有 root**，因此未能在这里实际执行
  `docker compose up --build` 构建镜像；`docker-compose.yml` 已用官方 Compose 插件
  做配置渲染校验，应用则用 Dockerfile 中**完全相同的 gunicorn 命令与参数**在本机
  实测通过（容器基础镜像为 `python:3.12-slim`，依赖均为已锁定版本，含 wheel）。
  在装有 Docker 的环境中按上面的“快速开始”即可启动；如构建遇到网络问题，
  配置可复用本机已验证的 `requirements.txt` 版本。
- 未做真实 Chrome / Playwright 浏览器 E2E（环境无浏览器）；前端通过 Node 纯逻辑测试
  + jsdom DOM 冒烟覆盖，建议在有浏览器的环境再人工过一遍两个页面的观感与动画。
- 当前无登录 / 权限体系：知道课堂码即可访问讲师页（课堂码为随机 6 位或固定 `demo`），
  定位是课堂演示 / 可信网络场景；若要公网部署，建议前置反向代理加鉴权或加教师口令。
- 部署形态为单 gunicorn worker（SSE 长连接 + SQLite 轮询事件表），适合一间教室
  数十名学生；更大规模或多副本部署需把事件通知换成 Redis pub/sub / WebSocket，
  并把 SQLite 换成 PostgreSQL 等。
- 步骤正文为纯文本（保留换行，可直接输入 `∠ △ ≅ ° ∥ ⊥` 等符号），暂未内置
  LaTeX / 公式渲染、步骤拖拽排序与删除（重置整板可用）；这些可作为后续迭代。
- SSE 重连策略是“新连接首帧下发当前权威快照”，不回放断线期间的中间事件帧
  （学生只需追上当前板书）；前端另有 5 秒轮询兜底。

## 许可与归属

本项目为课程演示交付物，代码可自由用于教学场景。
