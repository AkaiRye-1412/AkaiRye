# AkaiRye · 个人售后工作台

> 单人、本机优先的售后工作台：以网页界面呈现，由本地后台服务提供文件、索引、解析、终端等能力；围绕 **客户 → 项目 → 售后记录** 主线，把看板、RAG 检索、笔记、PDF 手册、终端、Git 状态收拢到一个入口。

- 运行形态：本地 **Windows 10+** 单机，浏览器访问 `http://127.0.0.1:8686`（仅监听回环地址，单用户、无登录）
- 数据真相源：本地 Obsidian vault 中的 Markdown 文件；SQLite 单文件存放索引、向量、会话与配置（派生数据，可重建）
- 需求基线见 [`项目需求文档.md`](项目需求文档.md)，设计与规则见 [`docs/`](docs/)

---

## 功能概览

| 模块 | 说明 |
|---|---|
| 首页台面 | 进行中项目（按客户分组）、数据看板（进度/趋势/客户分布）、英中翻译卡片、代码仓库折叠条、全局提问框 |
| 售后笔记 | 直接读写 vault 中的 `.md`；结构化头部字段、单栏即时渲染编辑器、自动保存、冲突三选、品牌标签、内嵌图片、Wiki 链接、软删除（移入 `.trash`） |
| 个人笔记 | 随手笔记，可写在任意绝对路径目录，与售后笔记分列表展示 |
| 知识库与 RAG | 笔记自动索引 + PDF 手册入库队列；混合检索（FTS5 + sqlite-vec → RRF）→ 查询扩展 / 目录映射 / 页级回填 → 可选精排 → LLM 生成带来源引用的回答；无依据明确「未找到」 |
| 知识助手（C1） | 全局常驻 dock 面板：多轮会话、范围切换、来源角标与跳转、追问记忆、零命中时可选博查联网兜底（默认关） |
| 草稿箱（C3） | 右侧 dock 速记面板（与知识助手互斥）：纯正文、自动保存、不入库；「本周整理」可生成整理稿进草稿箱 |
| PDF 手册浏览 | 扫描 PDF 目录、筛选、未入库预览与一键入库；已入库手册可跳页查看 |
| 终端 | 本地真实 shell（ConPTY）+ xterm.js 多标签；页面刷新后恢复标签/目录/输出 |
| 项目开发 / 代码仓库 | Git 只读展示（分支、未提交数、staged/unstaged/untracked），watchdog 监听自动刷新，支持从目录直达终端 |
| 存量整理 | 扫描旧笔记 → 预览头部字段补齐 → 写入（自动备份）→ 一键回滚 |
| 系统设置 | LLM / Embedding / 联网搜索配置与测试连接、索引路径与白名单、快捷键、主题壁纸、备份 |

---

## 技术栈

| 层 | 选型 |
|---|---|
| 后端 | Python 3.11+ · FastAPI · Uvicorn · Pydantic Settings |
| 前端 | Vue 3 · Vite · TypeScript · Pinia · vue-router · xterm.js · marked + DOMPurify + KaTeX · ECharts |
| 存储 | SQLite 单文件（业务表 + FTS5 全文检索 + sqlite-vec 向量检索），进程内缓存与任务队列 |
| RAG | 自写轻量管线：多路召回 + RRF 融合 + 范围过滤 + 可选本地 BGE 精排；统一 OpenAI 兼容客户端接入 LLM / Embedding |
| PDF 解析 | PyMuPDF（默认，文本型 PDF 页文本 + 标题识别 + 节级切块）；MinerU 保留为可选增强 |
| 向量化 | 默认本地 Ollama（Qwen3-Embedding，4B→2560 维 / 8B→4096 维），可切云端 OpenAI 兼容接口 |
| 联网兜底 | 博查 Web Search API（按次计费，需单独开关与 Key） |
| 文件监听 | watchdog（vault 与 Git 仓库双监听 + 防抖） |
| 实时通信 | WebSocket：`/ws/events`（状态推送/上下文联动）、`/ws/terminal/{tab_id}`（PTY 流） |
| 启动方式 | `start-kb.vbs` 静默自启 → `start-kb.bat`（按需构建前端并启动后端）；`stop-kb.bat` 停止 |

---

## 目录结构

```text
AkaiRye/
├─ 项目需求文档.md          # 需求基线（v1.2，已按实现回填）
├─ CLAUDE.md                # 项目协作规则
├─ start-kb.vbs / .bat      # 静默启动 / 构建+启动（127.0.0.1:8686）
├─ stop-kb.bat              # 停止服务
├─ docs/
│  ├─ design/               # 01 功能模块 ~ 10 检索基线报告
│  └─ rules/                # database-rules.md / api-rules.md
├─ frontend/                # Vue 3 SPA
│  ├─ src/
│  │  ├─ api/               # REST 封装（http.ts / index.ts）与 WS 客户端
│  │  ├─ stores/            # Pinia：rag / config / drafts / editor / shortcuts / theme / ui
│  │  ├─ views/             # home / notes / memos / kb / pdf / terminal / repos / cleanup / settings
│  │  ├─ rag/               # C1 RAG 面板 + Markdown 渲染
│  │  ├─ components/        # PdfManuals / DraftsPanel / LiveMarkdown / GlobalAsk / Icon …
│  │  ├─ router/ utils/ styles/ types/
│  ├─ package.json / vite.config.ts / tsconfig.json
├─ backend/                 # FastAPI 后台服务
│  ├─ app/
│  │  ├─ main.py            # 入口：路由注册、WS、SPA 静态托管、生命周期
│  │  ├─ core/              # 运行参数（host/port）、路径、日志
│  │  ├─ api/               # REST 端点（notes/memos/kb/manuals/rag/terminal/repos/…）
│  │  ├─ services/          # 业务服务（vault/indexer/rag_service/pdf_parse/terminal/…）
│  │  ├─ ws/                # events（状态推送）、terminal（PTY）
│  │  └─ db/                # 连接、迁移、schema.sql
│  ├─ tests/                # pytest 测试（约 30 个测试文件）
│  ├─ scripts/              # 检索评测与诊断脚本
│  ├─ eval/                 # 评测集与基线
│  ├─ pyproject.toml
│  ├─ c.example.json        # 业务配置结构示例（实际配置存 workbench.db 的 config 表）
│  └─ run.py                # 启动入口（127.0.0.1:8686）
├─ scripts/                 # dev.bat/dev.sh、seed_demo.py、patch_gguf_pooling.py 等
├─ prototype/               # 交互原型（参考保留）
└─ data/                    # 运行时数据（.gitignore，自动创建）
   ├─ workbench.db          # SQLite 单文件
   ├─ instance.json         # 数据库文件位置等实例级配置
   ├─ backups/              # 每日备份（保留 7 份）
   ├─ logs/                 # server.log
   ├─ demo_vault/           # 5 篇虚构演示笔记
   ├─ backgrounds/          # 壁纸目录
   └─ pdf_library/          # PDF 目录
```

---

## 快速开始

### 环境要求

- **Windows 10+**（终端能力依赖 ConPTY）
- **Python 3.11+**
- **Node.js 18+**（仅构建前端时需要）
- 可选：**Ollama**（默认本地向量化，需 `embedding` 能力模型，如 `qwen3-embed-4b` / `qwen3-embed-8b`）
- 可选：**Git**（代码仓库页只读展示）、本地 LLM 或云端 OpenAI 兼容 LLM 服务

### 1. 安装后端依赖

```bat
cd backend
python -m venv .venv
.venv\Scripts\activate
pip install -e .

REM 可选：终端 PTY（ConPTY）
pip install -e ".[pty]"

REM 可选：本地精排（BGE cross-encoder；torch 请按平台单独安装，见 pyproject.toml 说明）
pip install -e ".[ml]"

REM 开发/测试
pip install -e ".[dev]"
```

> 也可以用 `python -m venv` 创建的任意 Python 3.11+ 环境；`start-kb.bat` 会调用 PATH 中的 `python`。

### 2. 构建前端

```bat
cd frontend
npm install
npm run build
```

构建产物输出到 `frontend/dist/`，由 FastAPI 同源托管。`start-kb.bat` 也会在 `dist/index.html` 缺失或前端源码比产物新时自动执行 `npm install` + `npm run build`。

### 3. 启动

**日常使用（推荐）**：双击 `start-kb.vbs`（无控制台窗口；把它的副本放到 `shell:startup` 可开机自启），或运行：

```bat
start-kb.bat
```

访问 <http://127.0.0.1:8686>。日志写入 `data\logs\server.log`。

**停止**：

```bat
stop-kb.bat
```

**开发模式**（后端 + Vite 热更新）：

```bat
scripts\dev.bat
```

后端 `http://127.0.0.1:8686`，前端 <http://localhost:5173>（`/api`、`/ws` 代理到后端）。

### 4. 首次配置

打开界面右下角/设置的「系统设置」页：

1. **路径**：配置 Obsidian vault 根目录、售后笔记文件夹、个人笔记目录、数据库索引位置、PDF 手册目录、代码仓库根目录；
2. **模型**：配置 LLM（OpenAI 兼容：火山方舟 / DeepSeek / 阿里云百炼等），Embedding 选择「本地 Ollama」或云端（云端需 API Key）；向量模型切换后会清空旧向量并标记全量重建；
3. **联网兜底**（可选）：开启博查 Web Search 并填写 Key；
4. 保存后配置热生效，无需重启服务。

> 配置结构示例见 [`backend/c.example.json`](backend/c.example.json)。真实配置（含 API Key）只存在本机 `data/workbench.db` 的 `config` 表里，不会进入版本库。

### 5. 新环境演示数据（可选）

```bash
python scripts/seed_demo.py
```

把 `paths.vault_root` 指向 `data/demo_vault`（5 篇虚构售后笔记）并设置白名单，启动后笔记页/首页即可看到内容；不会读写任何 API Key。若已配置过其他 vault 根目录，需加 `--yes`。

---

## 配置说明

### 运行参数（环境变量，前缀 `WORKBENCH_`）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `WORKBENCH_HOST` | `127.0.0.1` | 监听地址（安全铁律：仅回环） |
| `WORKBENCH_PORT` | `8686` | 监听端口 |
| `WORKBENCH_LOG_LEVEL` | `INFO` | 日志级别 |
| `WORKBENCH_ENABLE_VEC_EXT` | `true` | 是否加载 sqlite-vec 向量扩展（失败时降级为仅关键词检索） |
| `WORKBENCH_DATA_DIR` | `<项目根>/data` | 运行时数据目录（测试隔离用） |
| `WORKBENCH_DB_PATH` | 无 | 显式指定 SQLite 文件路径 |

### 实例级配置

`data/instance.json` 的 `db_file_dir` 可把 `workbench.db` 放到项目外目录（设置页可切换）。它不同于设置页的「数据库索引位置」（指知识库要解析的资料目录）。

### 本地向量化（Ollama）

1. 准备带 `embedding` 能力的模型（第三方 Qwen3-Embedding GGUF 若缺 `pooling_type` 元数据，可用 `scripts/patch_gguf_pooling.py` 补齐，详见 [`docs/design/07.本地向量化（Ollama）.md`](docs/design/07.本地向量化（Ollama）.md)）；
2. 设置页 → 向量化模型 → 运行方式选「本地 Ollama」，地址填 `http://127.0.0.1:11434/v1`，选择模型后维度自动回填；
3. 点击「测试连接」验证。

### 隐私边界

- 默认本地向量化：笔记与 PDF 切块不出本机；
- 若切到云端 Embedding：切块内容会发送至 Embedding 厂商；
- 问答时：检索命中的片段会发送至 LLM 厂商；
- 开启联网兜底时：问题会发送至博查（公网搜索）。

---

## 数据、备份与恢复

- `data/workbench.db`：SQLite 单文件（业务表 + FTS5 + sqlite-vec + 会话 + 配置）。索引与向量可重建，**配置与会话不可**，请勿手工删除；
- 自动备份：服务启动时如距上次备份超过 24 小时会补跑；每日备份使用 `VACUUM INTO` 写入 `data/backups/`，默认保留 7 份；
- 存量整理批量写头部前会复用备份服务自动备份，支持一键回滚；
- vault 文件是业务数据唯一真相源；SQLite 中索引数据可由 vault / PDF 目录重建。

---

## 测试与评测

```bash
cd backend
pytest
```

- 测试通过 `WORKBENCH_DATA_DIR` 使用独立临时目录，不污染真实运行数据；
- 检索评测脚本（`backend/scripts/`）：
  - `eval_retrieval.py`：召回层评测（默认关闭 LLM，确定性、免费；`--allow-llm` 为生产口径）；
  - `eval_materials.py`：材料层评测（走真实 `/api/rag/ask` 读取 trace，看最终喂给模型的片段）；
  - `retrieval_eval.py` / `retrieval_report.py` / `catalog_report.py` / `diag_trace.py`：评测集运行、报告与 trace 诊断；
- 评测方法与基线见 [`docs/design/08.检索评测与归因.md`](docs/design/08.检索评测与归因.md)、[`docs/design/08.知识助手检索改造设计变更.md`](docs/design/08.知识助手检索改造设计变更.md) 及 `docs/design/10.*` 基线报告。

---

## 文档索引

| 文档 | 内容 |
|---|---|
| [`项目需求文档.md`](项目需求文档.md) | 需求基线（术语、功能需求、隐私边界、验收） |
| [`docs/design/01.功能模块梳理.md`](docs/design/01.功能模块梳理.md) | 11 个一级模块 + 3 个常驻组件 |
| [`docs/design/02.整体架构设计.md`](docs/design/02.整体架构设计.md) | 技术选型、分层架构、运行时流程、目录设计、决策记录 |
| [`docs/design/03.数据库设计.md`](docs/design/03.数据库设计.md) | 表结构、索引、迁移 |
| [`docs/design/04.API设计.md`](docs/design/04.API设计.md) | REST / WebSocket 接口契约 |
| [`docs/design/05.设计方案评审结果.md`](docs/design/05.设计方案评审结果.md) | 评审问题与整改 |
| [`docs/design/06.Spike验证结论.md`](docs/design/06.Spike验证结论.md) | sqlite-vec / FTS5 中文分词验证 |
| [`docs/design/07.本地向量化（Ollama）.md`](docs/design/07.本地向量化（Ollama）.md) | 本地向量化部署与 GGUF 修复 |
| [`docs/design/08.检索评测与归因.md`](docs/design/08.检索评测与归因.md) | 检索评测集与每路召回归因 |
| [`docs/design/08.知识助手检索改造设计变更.md`](docs/design/08.知识助手检索改造设计变更.md) | 检索改造设计变更 |
| [`docs/design/09.知识助手检索评测集与候选清单.md`](docs/design/09.知识助手检索评测集与候选清单.md) | 评测题集与候选清单 |
| [`docs/design/10.*`](docs/design) | 检索基线报告与材料层对照 |
| [`docs/rules/database-rules.md`](docs/rules/database-rules.md) | 数据库设计规则 |
| [`docs/rules/api-rules.md`](docs/rules/api-rules.md) | API 设计规则 |
| [`prototype/README.md`](prototype/README.md) | 交互原型说明 |
| [`data/README.md`](data/README.md) | 运行时数据目录说明 |

---

## 已知边界与说明

- 仅支持 Windows 10+ 单机单用户，不提供多用户、权限、远程访问和多设备同步；
- Git 页为只读展示，不做 git 操作；代码编辑与 git 操作通过内置终端或外部工具；
- MinerU 为可选增强，默认使用 PyMuPDF 解析文本型 PDF；扫描版 PDF 的解析质量取决于 PDF 本身；
- 打印/高亮等 PDF 增强阅读能力未做，PDF 查看使用浏览器原生查看器（iframe + `#page`）；
- `start-kb.vbs` 中内置了项目根目录回退路径，项目移动目录后需同步修改该文件以及 `shell:startup` 中的副本。
