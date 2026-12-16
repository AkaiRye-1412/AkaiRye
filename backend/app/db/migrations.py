"""顺序迁移：按 schema_migrations 记录执行增量脚本。

v1 = 初始 12 表（03 文档）；
chunk_vec（vec0 虚表）在扩展加载成功时于 v1 一起创建，失败时标记待补
（后续迁移或重启时重试，避免阻断启动）。
v2 = note_file 增加列表展示派生字段（note_title / summary / tags / note_mode），
     由整表重扫重建，不新增真相源。
"""

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.db import database

logger = logging.getLogger(__name__)

SCHEMA_FILE = Path(__file__).parent / "schema.sql"
VEC_DIM_DEFAULT = 1024  # 占位维度，实际以 embedding.dim 配置为准（R4）


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _try_create_vec_table(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS chunk_vec USING vec0(embedding float[{VEC_DIM_DEFAULT}])")
        return True
    except sqlite3.OperationalError as e:
        logger.warning("chunk_vec 建表失败（sqlite-vec 未就绪，重启自动重试）：%s", e)
        return False


def apply_migrations(conn: sqlite3.Connection) -> None:
    # 迁移记录表先于首个迁移自举创建
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    applied = {
        row["version"]
        for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }

    if 1 not in applied:
        conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
        vec_ok = _try_create_vec_table(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (1, 'init_12_tables', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v1 完成（12 表；chunk_vec 就绪=%s）", vec_ok)
    elif not _vec_table_exists(conn):
        # 已迁移但 vec 表缺失（上次扩展不可用）：静默重试
        if _try_create_vec_table(conn):
            conn.commit()

    if 2 not in applied:
        _migrate_v2_note_file_columns(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (2, 'note_file_display_fields', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v2 完成（note_file 增加 note_title / summary / tags / note_mode）")

    if 3 not in applied:
        conn.executescript(_CLEANUP_V3_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (3, 'cleanup_batch_item', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v3 完成（M7 存量整理：cleanup_batch / cleanup_item）")

    if 4 not in applied:
        conn.executescript(_TERMINAL_V4_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (4, 'terminal_tab', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v4 完成（M5 终端：terminal_tab）")

    if 5 not in applied:
        conn.executescript(_GIT_REPO_V5_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (5, 'git_repo', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v5 完成（M6 代码仓库：git_repo）")

    if 6 not in applied:
        _migrate_v6_git_repo_columns(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (6, 'git_repo_remote_commit', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v6 完成（git_repo 增加 remote_url / commit_count）")

    if 7 not in applied:
        _migrate_v7_note_file_note_type(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (7, 'note_file_note_type', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v7 完成（note_file 增加 note_type：after_sales / memo）")

    if 8 not in applied:
        _migrate_v8_brand_seed(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (8, 'brand_seed', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v8 完成（品牌枚举预置：高创 / ACS / 正运动 / Agito）")

    if 9 not in applied:
        conn.executescript(_NOTE_BRAND_V9_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (9, 'note_brand', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v9 完成（笔记品牌标签 note_brand：多值，path/tag/content/manual）")

    if 10 not in applied:
        conn.executescript(_RETRIEVAL_LOG_V10_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (10, 'rag_retrieval_log', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v10 完成（检索日志 rag_retrieval_log：问题 / 扩展词 / 命中块 / 用户反馈）")

    if 11 not in applied:
        # 目录映射（第二层）：记下这次 LLM 从手册目录里选了哪几节、走没走通。
        # 复盘「位置触发 / 飞拍」这类问题时要看的是「当时选中了哪节、是不是选错」，
        # 光看命中块看不出来——选对了但块没进 prompt，和压根没选中，处理方向完全不同。
        conn.execute("ALTER TABLE rag_retrieval_log ADD COLUMN catalog TEXT")
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (11, 'retrieval_log_catalog', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v11 完成（检索日志增加 catalog 列：目录映射选中的章节）")

    if 12 not in applied:
        # 附件（图片）：正文里写 attachment://<name>，图片本体在 vault/_attachments/。
        # 这张表**不是**读取所必需的（读接口磁盘优先），只用于孤儿清理与统计——
        # 换机器只搬 vault 不搬库时，图照样显示，只是暂时没元数据。
        conn.executescript(_ATTACHMENT_V12_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (12, 'attachment', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v12 完成（附件元数据 attachment：内容寻址，读取不依赖本表）")

    if 14 not in applied:
        # 联网兜底的网页来源（博查）：本地零命中时才写入，单开表避免动 rag_citation 的 CHECK。
        conn.executescript(_WEB_CITATION_V14_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (14, 'rag_web_citation', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v14 完成（联网来源 rag_web_citation）")

    if 15 not in applied:
        # 页级索引（2026-12-07）：把 900 字切块按 (manual_id, page) 聚回整页。
        # 对应 vault 四层检索链的 L1（术语→页码）与 L4（直读该页）——块级检索会把
        # 参数表/代码段切开（实测回零讲义 24 页被切成 51 块），既赢不了精排也拼不完整。
        # 本表是 chunk 的派生数据（源数据仍是 chunk），可随时 rebuild，不涉向量化。
        conn.executescript(_PAGE_INDEX_V15_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            "(15, 'manual_page', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v15 完成（页级索引 manual_page：块级→页级回填用）")

    if 16 not in applied:
        # 目录索引（2026-12-07）：每本手册的「章节 → 页码范围」。
        # 对应 vault 四层检索链的 L3（读章节索引，拿到页码范围再直读该页）。
        # 来源两条：PDF 书签（get_toc，权威）优先；无书签的讲义用 chunk.title_path
        # 的前缀派生（正文标题识别结果）。同样是派生数据，可随时 rebuild。
        conn.executescript(_TOC_INDEX_V16_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            "(16, 'manual_toc', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v16 完成（目录索引 manual_toc：章节→页码范围）")

    if 17 not in applied:
        # 仓库卡片四段（2026-12-07）：原来只有 dirty 一个总数，看不出「改了没 add」
        # 和「add 了没 commit」。拆成三段存：staged（已暂存）/ unstaged（未暂存）/
        # untracked（未跟踪新文件）。旧行为 NULL，下次刷新由 read_status 填充。
        _migrate_v17_git_repo_worktree_columns(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            "(17, 'git_repo_worktree_split', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v17 完成（git_repo 增加 staged / unstaged / untracked）")

    if 18 not in applied:
        # 章节向量索引（2026-12-08，08 文档 5.2）：章节标题 → 语义 → 页码范围。
        # 源是 manual_toc（派生的派生），只建表不灌数据；向量由 services.section_index
        # 显式 rebuild（embedding 未配置时只写元数据，检索侧自动缺席）。
        # vec0 建表失败不阻断迁移：章节向量降级，字面目录路与 catalog 仍可用。
        conn.executescript(_SECTION_INDEX_V18_SQL)
        try:
            conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS manual_section_vec "
                f"USING vec0(embedding float[{VEC_DIM_DEFAULT}])"
            )
        except sqlite3.OperationalError as e:
            logger.warning("manual_section_vec 建表失败（章节向量降级，重启自动重试）：%s", e)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            "(18, 'manual_section_vector', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v18 完成（章节向量索引 manual_section）")

    if 19 not in applied:
        # 检索轨迹（2026-12-09，08 文档 4.1.3）：一次提问的完整决策链。
        # catalog(11) 只记了「选哪几节」，回答不了「为什么这条排第一」——这一轮调检索
        # 全靠临时 spy 脚本打桩才定位到 `_rescue_toc` 把精排 0.0 的整页顶到第一。
        # 结构 v1 见 rag_service._trace_snapshot；写入失败不影响问答（best-effort）。
        cols = {r[1] for r in conn.execute("PRAGMA table_info(rag_retrieval_log)")}
        if "trace_json" not in cols:
            conn.execute("ALTER TABLE rag_retrieval_log ADD COLUMN trace_json TEXT")
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            "(19, 'retrieval_log_trace', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v19 完成（检索日志增加 trace_json：完整检索轨迹）")

    if 20 not in applied:
        # 手册归档（2026-12-09，08 文档阶段 A 第 3 项）：下架的旧手册与导入残片不再参与问答。
        # 为什么不复用一个 `status` 取值：`manual.status` 有 CHECK 约束，只允许
        # discovered/queue/parsing/rebuilding/ready/failed/update/invalid，它是**解析生命周期**；
        # 而「归档」是正交的业务状态——一本解析完好的 ready 手册将来也可能被下架。
        # 塞进 status 会让两者互相覆盖（归档一本 failed 的手册就丢掉失败原因），
        # SQLite 又改不了 CHECK 约束（要重建整表）。所以单开一列，NULL = 未归档。
        # 检索侧排除见 rag_service._exclude_archived；台账订正见 scripts/manual_ledger.py。
        cols = {r[1] for r in conn.execute("PRAGMA table_info(manual)")}
        if "archived_at" not in cols:
            conn.execute("ALTER TABLE manual ADD COLUMN archived_at TEXT")
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            "(20, 'manual_archive', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v20 完成（manual.archived_at：手册归档维度）")

    if 21 not in applied:
        # 检索归因（2026-12-14，合并自远端 v18）：记录每一路召回了多少/多少落在范围内/
        # 多少进池/多少进 prompt。列存 JSON，仅整体读写给报告脚本用，不按字段查询。
        cols = {r[1] for r in conn.execute("PRAGMA table_info(rag_retrieval_log)")}
        if "channels_json" not in cols:
            conn.execute("ALTER TABLE rag_retrieval_log ADD COLUMN channels_json TEXT")
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            "(21, 'retrieval_log_channels', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v21 完成（检索日志增加 channels_json 列：每路召回归因）")

    if 22 not in applied:
        # 去掉仓库置顶（2026-12-15，合并自远端 v19）：仓库卡片「置顶」改为「打开文件夹」，
        # display 只剩 normal/hidden 两态。旧库先把 pin 归为 normal，
        # 再重建表收紧 CHECK 约束（SQLite 不能直接修改 CHECK）。
        _migrate_v22_git_repo_drop_pin(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES "
            "(22, 'git_repo_drop_pin', ?)",
            (_utcnow(),),
        )
        conn.commit()
        logger.info("迁移 v22 完成（git_repo 去掉 pin 置顶态）")


# v16：目录索引。source 记来源（outline=PDF 书签 / heading=正文标题派生），
# 排查「某本目录为什么不对」时要先看它走的是哪一条。
_TOC_INDEX_V16_SQL = """
CREATE TABLE IF NOT EXISTS manual_toc (
    manual_id INTEGER NOT NULL,
    seq       INTEGER NOT NULL,
    level     INTEGER NOT NULL,
    title     TEXT    NOT NULL,
    path      TEXT,
    page      INTEGER NOT NULL,
    page_end  INTEGER NOT NULL,
    source    TEXT    NOT NULL DEFAULT 'heading',
    PRIMARY KEY (manual_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_manual_toc_manual ON manual_toc (manual_id, page);
CREATE INDEX IF NOT EXISTS idx_manual_toc_title ON manual_toc (title);
"""


# v18：章节向量索引。与 manual_toc 一对一派生（manual_id+seq 唯一），
# content_hash 用来判断「标题/页码没变就不必重嵌」；dim 记实际向量维度（R4 自愈）。
_SECTION_INDEX_V18_SQL = """
CREATE TABLE IF NOT EXISTS manual_section (
    id           INTEGER PRIMARY KEY,
    manual_id    INTEGER NOT NULL REFERENCES manual(id),
    seq          INTEGER NOT NULL,
    level        INTEGER NOT NULL,
    title        TEXT    NOT NULL,
    path         TEXT,
    page         INTEGER NOT NULL,
    page_end     INTEGER NOT NULL,
    content_hash TEXT    NOT NULL,
    model_id     TEXT,
    dim          INTEGER NOT NULL DEFAULT 0,
    indexed_at   TEXT,
    UNIQUE(manual_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_manual_section_manual ON manual_section (manual_id, page);
"""


# v3：M7 存量整理（03 文档 6 章三期表预留的落位）。
# - cleanup_item.before_content 保存执行前的完整原文，回滚按字节还原（只写头部 ≠ 只回滚头部：
#   存原文最稳，且几十篇量级不会撑爆库）；
# - backup_run 里另记一条 kind='cleanup_rollback' 的 zip，供工作台外手工恢复。
# 禁止级联删除（database-rules）：批次与条目由服务层显式事务清理。
_CLEANUP_V3_SQL = """
CREATE TABLE IF NOT EXISTS cleanup_batch (
    id             INTEGER PRIMARY KEY,
    status         TEXT NOT NULL CHECK (status IN ('draft','done','rolled_back','failed')),
    scope          TEXT NOT NULL DEFAULT 'missing' CHECK (scope IN ('missing','all')),
    total          INTEGER NOT NULL DEFAULT 0,
    applied        INTEGER NOT NULL DEFAULT 0,
    skipped        INTEGER NOT NULL DEFAULT 0,
    failed         INTEGER NOT NULL DEFAULT 0,
    backup_path    TEXT,
    note           TEXT,
    created_at     TEXT NOT NULL,
    executed_at    TEXT,
    rolled_back_at TEXT
);

CREATE TABLE IF NOT EXISTS cleanup_item (
    id             INTEGER PRIMARY KEY,
    batch_id       INTEGER NOT NULL REFERENCES cleanup_batch(id),
    path           TEXT NOT NULL,                -- note_file.path 同口径（notes_dir 相对路径）
    customer       TEXT,
    project_name   TEXT,
    status         TEXT,                         -- 目标状态：active | archived
    start_date     TEXT,                         -- YYYY-MM-DD
    missing        TEXT,                         -- JSON 数组：缺失的原始键
    sources        TEXT,                         -- JSON 对象：各字段识别来源
    changes        TEXT,                         -- JSON 数组：本次将写入的键
    skip           INTEGER NOT NULL DEFAULT 0,
    applied        INTEGER NOT NULL DEFAULT 0,
    rolled_back    INTEGER NOT NULL DEFAULT 0,
    error          TEXT,
    before_content TEXT,                         -- 执行前原文（回滚真相源）
    before_hash    TEXT,
    after_hash     TEXT,
    UNIQUE (batch_id, path)
);
CREATE INDEX IF NOT EXISTS idx_cleanup_item_batch ON cleanup_item (batch_id);
"""


# v4：M5 终端（03 文档 6 章三期表预留的落位）。
# - 标签元数据（tab_id / cwd / 标题 / 排序）持久化，PTY 进程随标签常驻但仅在内存维护，
#   重启后标签仍可恢复（重新附着时按 cwd 重启 shell，输出历史按 NFR-DATA-04 允许丢失）；
# - 关闭运行中标签由前端二次确认后调 DELETE，服务层终止 PTY 再删记录（禁止级联，显式清理）。
_TERMINAL_V4_SQL = """
CREATE TABLE IF NOT EXISTS terminal_tab (
    tab_id     TEXT PRIMARY KEY,
    cwd        TEXT NOT NULL,
    title      TEXT NOT NULL,
    sort       INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_terminal_tab_sort ON terminal_tab (sort);
"""


# v5：M6 代码仓库（03 文档 7.3「代码仓库记录（派生数据）」落位）。
# - path 为仓库本地路径（真相锚点，唯一）；display 为置顶/普通/隐藏三态（FR-GIT-02）；
# - 状态摘要（分支/未提交数/领先落后/最近提交）是派生数据，每次扫描重建，不新增真相源；
# - 只读（FR-GIT-05）：本表只存展示状态与刷新时间，没有任何写操作语义。
_GIT_REPO_V5_SQL = """
CREATE TABLE IF NOT EXISTS git_repo (
    path          TEXT PRIMARY KEY,
    display       TEXT NOT NULL DEFAULT 'normal' CHECK (display IN ('pin','normal','hidden')),
    refreshed_at  TEXT,
    branch        TEXT,
    ahead         INTEGER,
    behind        INTEGER,
    dirty         INTEGER,
    last_commit   TEXT,
    last_commit_at TEXT,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS idx_git_repo_display ON git_repo (display);
"""


# v9：笔记品牌标签（多值）。客户名不能当品牌用（用户明确：客户不会叫 ACS/高创/正运动/Agito），
# 一篇售后笔记也可能同时涉及多个品牌，所以按「来源」分行存：
#   path    路径/文件夹名命中（如 ACS/、高创/）——整篇生效
#   tag     note_file.tags 里写了品牌词——整篇生效
#   content 正文块命中别名且达到阈值——仅用于展示与粗召回，检索另有块级判定
#   manual  人工指定，优先级最高，重算时保留
_NOTE_BRAND_V9_SQL = """
CREATE TABLE IF NOT EXISTS note_brand (
    note_path   TEXT NOT NULL,
    brand       TEXT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('path','tag','content','manual')),
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (note_path, brand, source)
);
CREATE INDEX IF NOT EXISTS idx_note_brand_brand ON note_brand (brand);
CREATE INDEX IF NOT EXISTS idx_note_brand_path  ON note_brand (note_path);
"""


# v12：附件（图片）元数据。
# 正文里写 attachment://<sha16>.png，图片本体在 vault/_attachments/<年>/。
# 这张表**不是**读取所必需的（GET /api/attachments 磁盘优先）——换机器只搬 vault
# 不搬库时图照样显示，只是暂时没元数据。它存在的意义是孤儿清理与容量统计。
_ATTACHMENT_V12_SQL = """
CREATE TABLE IF NOT EXISTS attachment (
    name       TEXT PRIMARY KEY,                -- <sha256 前16位>.<ext>，内容寻址
    rel_path   TEXT NOT NULL,                   -- vault 相对路径（_attachments/2026/xxx.png）
    mime       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    orig_name  TEXT,                            -- 上传时的原始文件名，仅作展示
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attachment_created ON attachment (created_at);
"""


# v14：联网兜底的网页来源（博查）。
# 编号说明：v13 已被「retrieval_log_second_hop」占用（实际库 2026-12-03 就应用了），
# 这里必须往后排，否则新库会跳建这张表。
# 为什么不并进 rag_citation：那张表的 source_type 带 CHECK (note|manual)，SQLite 改 CHECK
# 只能重建整表；而网页来源的字段也不同（有 url / 站点名 / 发布时间，没有 chunk_id / 页码）。
# 单开一张表 = 只新增、不动存量引用数据，回滚也只需删表。
# seq 与 rag_citation 共用同一套编号（本地片段 1..n 在前，网页 n+1.. 在后），
# 前端合并展示时按 seq 排序即可还原回答里的角标顺序。
_WEB_CITATION_V14_SQL = """
CREATE TABLE IF NOT EXISTS rag_web_citation (
    id           INTEGER PRIMARY KEY,
    message_id   INTEGER NOT NULL REFERENCES rag_message (id),
    seq          INTEGER NOT NULL,
    site_name    TEXT NOT NULL,               -- 站点名（博查 siteName），展示用
    url          TEXT NOT NULL,               -- 原文地址，点角标跳浏览器
    title        TEXT,                        -- 网页标题
    snippet      TEXT NOT NULL,               -- 正文摘要前 200 字
    published_at TEXT,                        -- 发布时间（YYYY-MM-DD，可能为空）
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rag_web_citation_message ON rag_web_citation (message_id, seq);
"""


# v15：页级索引。chunk 是 900 字切块（PDF 段落感知），页表把它按 (manual_id, page) 聚回整页。
# 用途：① 术语 → 手册+页码 定位（对应 vault 的 _keywords.tsv）；
#      ② 命中碎片时整页回填（对应 vault 的「L4 直读 PDF 该页」，表格/代码不被切开）。
# 不含向量、不参与 FTS，随时可由 chunk 重建（见 services/page_index.rebuild）。
_PAGE_INDEX_V15_SQL = """
CREATE TABLE IF NOT EXISTS manual_page (
    manual_id INTEGER NOT NULL,
    page      INTEGER NOT NULL,
    title     TEXT,                 -- 该页标题（块 title_path 末段 / 书签），定位用
    chars     INTEGER,              -- 整页字数（估算 prompt 预算）
    content   TEXT,                 -- 整页正文（同页块去重叠拼接）
    PRIMARY KEY (manual_id, page)
);
CREATE INDEX IF NOT EXISTS idx_manual_page_page ON manual_page (manual_id, page);
"""


# v10：检索日志（诊断用，不是业务真相源）。
# 目的：跨语言检索改完后，靠真实提问定位「还差哪些词」。原问题（中文概念 → 英文手册）
# 只能靠用户口头反馈发现，事后无法复盘——这张表把每次检索的输入/改写/命中一次性记下来，
# 之后用 retrieval_report.py 反查差评与低分问题，按真实需求补别名表（方案 B）。
# - message_id 唯一：一条 assistant 消息对应一条检索记录，反馈按消息定位；
# - chunk_ids 存最终进 prompt 的块（JSON 数组，按顺序），top_score 为首条精排分（无精排为 NULL）；
# - feedback 由用户点👍/👎写入，NULL = 未评价（绝大多数会是 NULL，只统计有信号的）；
# - message_id / session_id 刻意不设外键：这是诊断样本，不是业务数据。用户清空会话时
#   消息会删掉，但「这个问题当时没检索好」的证据必须留下——否则最该看的差评样本
#   恰好随清空一起消失。悬空 id 只作溯源线索，统计不依赖它。
_RETRIEVAL_LOG_V10_SQL = """
CREATE TABLE IF NOT EXISTS rag_retrieval_log (
    id           INTEGER PRIMARY KEY,
    message_id   INTEGER,                     -- 溯源用，消息删除后允许悬空
    session_id   INTEGER,
    question     TEXT NOT NULL,               -- 用户原话
    search_q     TEXT,                        -- 实际检索查询（追问时含继承的上一轮主题）
    expanded     TEXT,                        -- JSON：扩展出的英文检索词
    expanded_src TEXT,                        -- glossary | llm | ''（未扩展）
    scope_json   TEXT,                        -- 本轮生效的检索范围
    chunk_ids    TEXT,                        -- JSON 数组：最终进 prompt 的 chunk id
    chunk_count  INTEGER NOT NULL DEFAULT 0,
    top_score    REAL,                        -- 首条精排分（未精排为 NULL）
    reranked     INTEGER NOT NULL DEFAULT 0,
    vector_used  INTEGER NOT NULL DEFAULT 0,
    elapsed_ms   INTEGER,                     -- 检索耗时（不含 LLM 生成）
    feedback     TEXT CHECK (feedback IN ('up','down')),
    feedback_at  TEXT,
    created_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rrl_message ON rag_retrieval_log (message_id);
CREATE INDEX IF NOT EXISTS idx_rrl_created ON rag_retrieval_log (created_at);
"""


# v2：note_file 列表展示派生字段（列已存在则跳过，兼容 v1 新库与旧库）
_NOTE_FILE_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("note_title", "TEXT"),
    ("summary", "TEXT"),
    ("tags", "TEXT"),
    ("note_mode", "TEXT"),
)


# v6：git_repo 增加远端地址与提交总数（列已存在则跳过，兼容 v5 旧库）
_GIT_REPO_V6_COLUMNS: tuple[tuple[str, str], ...] = (
    ("remote_url", "TEXT"),
    ("commit_count", "INTEGER"),
)


def _migrate_v6_git_repo_columns(conn: sqlite3.Connection) -> None:
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(git_repo)").fetchall()}
    for name, decl in _GIT_REPO_V6_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE git_repo ADD COLUMN {name} {decl}")
    # 旧行为 NULL：下次刷新（GET /api/repos 或后台线程）由 read_status 填充


# v17：git_repo 增加工作区三段的计数（列已存在则跳过，兼容 v16 旧库）
_GIT_REPO_V17_COLUMNS: tuple[tuple[str, str], ...] = (
    ("staged", "INTEGER"),
    ("unstaged", "INTEGER"),
    ("untracked", "INTEGER"),
)


def _migrate_v17_git_repo_worktree_columns(conn: sqlite3.Connection) -> None:
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(git_repo)").fetchall()}
    for name, decl in _GIT_REPO_V17_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE git_repo ADD COLUMN {name} {decl}")
    # 旧行为 NULL：下次刷新由 read_status 填充


def _migrate_v22_git_repo_drop_pin(conn: sqlite3.Connection) -> None:
    """v22（合并自远端 v19）：git_repo 去掉 pin 置顶态，display CHECK 收紧为 ('normal','hidden')。

    SQLite 不能直接修改 CHECK 约束，只能按「建新表 → 拷数据 → 换名」重建。
    旧 pin 记录视为 normal（置顶功能已删除，排序回到按路径）；重建在单事务内完成，
    中途失败整体回滚，不会丢数据。
    """
    conn.execute(
        """
        CREATE TABLE git_repo_new (
            path            TEXT PRIMARY KEY,
            display         TEXT NOT NULL DEFAULT 'normal' CHECK (display IN ('normal','hidden')),
            refreshed_at    TEXT,
            branch          TEXT,
            ahead           INTEGER,
            behind          INTEGER,
            dirty           INTEGER,
            last_commit     TEXT,
            last_commit_at  TEXT,
            error           TEXT,
            remote_url      TEXT,
            commit_count    INTEGER,
            staged          INTEGER,
            unstaged        INTEGER,
            untracked       INTEGER
        )
        """
    )
    conn.execute(
        """
        INSERT INTO git_repo_new (
            path, display, refreshed_at, branch, ahead, behind, dirty,
            last_commit, last_commit_at, error, remote_url, commit_count,
            staged, unstaged, untracked
        )
        SELECT
            path,
            CASE WHEN display = 'pin' THEN 'normal' ELSE display END,
            refreshed_at, branch, ahead, behind, dirty,
            last_commit, last_commit_at, error, remote_url, commit_count,
            staged, unstaged, untracked
        FROM git_repo
        """
    )
    conn.execute("DROP TABLE git_repo")
    conn.execute("ALTER TABLE git_repo_new RENAME TO git_repo")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_git_repo_display ON git_repo (display)")


def _migrate_v2_note_file_columns(conn: sqlite3.Connection) -> None:
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(note_file)").fetchall()}
    for name, decl in _NOTE_FILE_V2_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE note_file ADD COLUMN {name} {decl}")
    # 旧行为 NULL：下次 GET /api/notes（或启动重扫）时由 scan_file 填充


def _migrate_v8_brand_seed(conn: sqlite3.Connection) -> None:
    """v8：预置品牌枚举（FR-RAG-13）。

    用 INSERT OR IGNORE：已有同名品牌不覆盖用户的排序/启用状态。
    """
    rows = (
        ("高创", 0),
        ("ACS", 1),
        ("正运动", 2),
        ("Agito", 3),
    )
    conn.executemany(
        "INSERT OR IGNORE INTO brand (name, sort, enabled) VALUES (?, ?, 1)",
        rows,
    )


def _migrate_v7_note_file_note_type(conn: sqlite3.Connection) -> None:
    """v7：note_file 增加 note_type 区分笔记类型（ALTER 不加 CHECK，值域由写入侧校验）。

    - after_sales：售后笔记（默认，含历史存量，NULL 视为 after_sales）；
    - memo：随手笔记（「1」顶栏入口，任意磁盘位置、简单格式）；
    - kb：知识库资料目录（「数据库索引位置」里要解析的文档，进索引不进两个列表）。
    """
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(note_file)").fetchall()}
    if "note_type" not in existing:
        conn.execute("ALTER TABLE note_file ADD COLUMN note_type TEXT")
    # 存量 NULL → after_sales
    conn.execute(
        "UPDATE note_file SET note_type = 'after_sales' WHERE note_type IS NULL"
    )


def _vec_table_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_vec'"
    ).fetchone()
    return row is not None


def init_db() -> None:
    conn = database.connect()
    try:
        apply_migrations(conn)
    finally:
        conn.close()
