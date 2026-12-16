"""查询侧跨语言扩展（2026-12-02）：中文提问 → 英文术语，补 FTS 的词汇缺口。

背景：手册（ACSPL+ / SPiiPlus / CDHD / ZBasic）里的 ACS、高创几本都是英文 PDF，
入库只做 bigram 分词，没有中文对照。用户用中文问「回零方式」「反馈类型」时，
FTS 侧 `"回零" OR "零方" OR "方式"` 在英文正文里 0 命中（实测 ACS 手册前 60 条 0 条），
整条链路只剩向量一路，答案经常落在章节概览块上。把中文概念映射成英文术语
（homing / E_TYPE），FTS 立刻就能命中词条本体。

两级来源（先便宜后昂贵）：
1. 内置术语表 GLOSSARY：覆盖伺服/运动控制高频概念，命中即用，零延迟、零成本；
2. LLM 兜底：术语表没命中时，用已配置的 LLM 把中文问题翻成 2-4 个英文检索词，
   按归一化后的中文键缓存（TTL 30 分钟），同一个问题只贵一次。

只做查询侧改写，不碰索引/向量，因此不需要重建索引即可生效。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

from app.services import branding, config_service, textutil

logger = logging.getLogger(__name__)

MAX_TERMS = 4        # 最多扩展出多少个英文词条
MAX_QUERIES = 3      # 最多展开成几条 FTS 查询（每条对应 RRF 里的一路，一个词一条）
CACHE_TTL = 1800.0   # 结果缓存时间（秒）
CACHE_MAX = 512      # 缓存条数上限（个人单机规模足够）

# 中文概念 → 英文术语/命令名。术语按「手册正文里会出现的写法」写：
# 名词短语（encoder type）用于召回，全大写标识符（E_TYPE）用于命中词条本体。
# 顺序无意义；同一概念的中文同义词放一组，命中任一个就整组生效。
GLOSSARY: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # 回零 / 找原点
    (("回零", "回原点", "找零", "归零", "原点回归", "零点回归", "原点复位", "寻零", "回零点"),
     ("homing", "homing method", "HOMEDEF", "datum")),
    # 反馈 / 编码器类型
    (("反馈类型", "反馈方式", "编码器类型", "编码器反馈", "反馈信号", "反馈源"),
     ("E_TYPE", "encoder type", "feedback type", "E2_TYPE")),
    # 使能 / 断使能
    (("使能", "上使能", "断使能", "下使能", "伺服使能", "电机使能"),
     ("enable", "motor on", "MOTOR", "disable")),
    # 抱闸 / 制动
    (("抱闸", "刹车", "制动", "松闸", "抱闸释放", "抱闸信号"),
     ("brake", "brake release", "OUTBRAKE", "BRK")),
    # 位置触发 / 飞拍（PEG）：车间黑话，手册里叫 Position Event Generation。
    # 以前只靠 catalog（LLM 猜章节）和章节向量兜，两路都不稳：catalog 要 2~4s 且同一问题两次
    # 选不同节；章节向量对「位置触发怎么配置 / 飞拍」最高只到 0.436（<0.45 证据线），#111 讲义
    # 进不了候选 —— 于是本地被判「证据过弱」，整批被库外清噪丢掉，答案全靠联网。
    # 这里有稳定的中英对照，进术语表最省事：扩出 PEG 后 FTS 直接命中 PEG 章节。
    # 不放「位置」这个单字：会撞上「关闭对位置误差检测」这类 2-gram 假命中。
    (("位置触发", "飞拍", "位置事件", "位置比较输出"),
     ("PEG", "position event", "position event generation")),
    # 限位 / 软限位
    (("限位", "正限位", "负限位", "硬限位", "极限开关", "限位开关"),
     ("limit switch", "hard stop", "limit", "LLIMIT")),
    (("软限位", "软件限位"), ("soft limit", "software limit")),
    # 增益 / 环
    (("增益", "比例增益", "积分增益", "微分增益", "pid"),
     ("gain", "proportional gain", "KP", "KI")),
    (("速度环", "电流环", "位置环"), ("velocity loop", "current loop", "position loop")),
    # 「全闭环」是独立的配置功能（位置环改走光栅尺），实测把它并进「闭环」那组会让
    # 中文问「全闭环怎么配置」被扩成 velocity/current/position loop 三路英文召回，
    # 把真正讲配置步骤的【3-7】ACS全闭环配置与调试挤出候选池（2026-12-13 评测集发现）。
    # dual loop 是手册里的叫法，full closed loop 是直译，两个都留着。
    (("全闭环", "双闭环"), ("dual loop", "full closed loop", "SLVRAT")),
    # 误差
    (("跟随误差", "位置误差", "跟踪误差"),
     ("following error", "position error", "PE")),
    # 电子齿轮 / 传动比
    (("电子齿轮", "齿轮比", "传动比", "减速比"),
     ("electronic gear", "gear ratio", "reduction ratio")),
    # 点动
    (("点动", "手动运行", "手动移动", "寸动"), ("jog", "JOG")),
    # 急停 / 报警
    (("急停", "紧急停止"), ("emergency stop", "E_STOP", "abort")),
    (("报警", "故障", "错误码", "故障码", "报错"),
     ("error code", "alarm", "fault", "error")),
    # 总线 / 通信
    (("通信", "总线", "以太网", "工业以太网"),
     ("EtherCAT", "communication", "PDO", "SDO")),
    # 多轴 / 龙门 / 同步
    (("多轴", "龙门", "双驱", "同步轴", "主从"),
     ("gantry", "multi-axis", "master slave", "sync")),
    # 插补
    (("插补", "直线插补", "圆弧插补", "圆弧"),
     ("interpolation", "linear", "arc", "ARC")),
    # 力矩 / 电流
    (("力矩", "扭矩", "转矩", "电流限幅", "峰值电流"),
     ("torque", "current limit", "peak current")),
    # 编码器分辨率 / 单位
    (("分辨率", "脉冲当量", "编码器分辨率", "每转脉冲"),
     ("encoder resolution", "counts", "ENCRES")),
    (("绝对值编码器", "绝对式编码器"), ("absolute encoder", "absolute", "ABS")),
    (("增量式编码器", "增量编码器", "增量式"),
     ("incremental encoder", "incremental")),
    # 位置触发 / 飞拍：手册里叫 PEG（Position Event Generator）
    # 这一组必须进术语表而不能指望 LLM（2026-12-13 评测集实测）：不在表里时
    # LLM 每次给出的英文都不同（position trigger / touch probe / PSW），探针语义的
    # touch probe/PSW 会把 PEG 的召回带偏，同一题两次结果不一样。术语表命中后
    # 稳定命中 PEG 词条本体（ASSIGNPEG / STARTPEG），且不再触发目录映射。
    (("位置触发", "位置比较", "位置输出", "位置事件", "飞拍"),
     ("PEG", "position event", "position compare", "ASSIGNPEG", "STARTPEG")),
    # 探针 / 锁存
    (("探针", "锁存", "位置捕获", "高速输入"), ("probe", "latch", "REGIST", "MARK")),
    # 加加速度 / 加减速
    (("加速度", "减速度", "加减速"), ("acceleration", "deceleration", "ACC", "DEC")),
    (("加加速度", "jerk"), ("jerk",)),
    # 状态位
    (("状态位", "状态字", "轴状态"), ("status", "AST", "MFLAGS")),
    # IO
    (("数字输入", "数字输出", "开关量", "输入输出"),
     ("digital input", "digital output", "IN", "OUT")),
    (("模拟量", "模拟输入", "模拟输出"), ("analog input", "analog output", "AIN")),
    # 调参 / 整定
    (("整定", "自整定", "调参", "参数整定"), ("tuning", "autotuning", "tune")),
    # 换相
    (("换相", "换相角", "相位", "电角度"), ("commutation", "phase", "commutation offset")),
    # 保存参数
    (("保存参数", "掉电保存", "断电保存", "写入flash"),
     ("save parameters", "flash", "NVRAM")),
    # 实时状态 / 监视（松下「怎么看 CS 的实时状态」= 看 I/O 监视器）
    (("实时状态", "实时监视", "状态监视", "状态监控", "监视器", "实时监控", "状态显示"),
     ("real-time status", "status monitor", "monitor display", "statusword")),
    # 单位
    (("单位换算", "用户单位", "工程单位"), ("user unit", "unit conversion", "scale")),
)

# 缩写词：GLOSSARY 是纯子串匹配，"cs" 会命中 css / crs_stat / vcs 这类无关写法，
# 只能单独用词边界正则。CS 在伺服语境里是 Chip Select（编码器片选信号），
# 而公共搜索会把它当计算机领域的 CS——联网查询必须显式带领域词，
# 否则博查按「cs 实时状态」返回的是 Oracle RAC crs_stat、华为交换机 CSS。
_ABBREV_TERMS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"(?<![a-z0-9])cs(?![a-z0-9])"), ("chip select", "CS signal")),
    (re.compile(r"(?<![a-z0-9])hall(?![a-z0-9])"), ("hall sensor", "hall signal")),
)

_SYSTEM = (
    "你是伺服/运动控制手册的检索助手，负责把用户的中文问题转成英文检索词。\n"
    "只输出一个 JSON 数组，元素是 2-4 个英文技术词或手册参数名"
    "（例如 [\"homing method\", \"HOMEDEF\"]、[\"encoder type\", \"E_TYPE\"]），"
    "不要输出任何解释、不要用 Markdown 代码块。\n"
    "要求：\n"
    "1. 优先用英文手册正文里会出现的名词短语；\n"
    "2. 型号、命令名、参数名保持原样（如 E_TYPE、HOMEDEF、PDO）；\n"
    "3. 不要输出 the / command / manual / function 这类泛词；\n"
    "4. 每个元素不超过 4 个单词；宁少勿滥，不确定就不要给。"
)

# chunk 级缓存：归一化后的中文键 → (写入时间, terms, queries, source)
_cache: dict[str, tuple[float, list[str], list[str], str]] = {}
_cache_lock = threading.Lock()

_TERM_OK_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.+#\- ]{0,39}$")


# ---- 归一化 -------------------------------------------------------------------

def normalize(question: str) -> str:
    """检索用归一：剥品牌词与疑问/指令词，只留概念本身（「ACS 的回零方式有哪些」→「回零方式」）。

    与 rag_service._focus_query 的区别：那边是给 FTS 打 bigram 的「检索串」，这里是
    术语表的匹配键，所以要更狠地剥：品牌、疑问词、语气词、标点都不该参与匹配。
    """
    text = branding.strip_brand_names(question or "")
    text = textutil.INSTRUCTION_RE.sub(" ", text)
    text = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", " ", text)
    return " ".join(text.split())


def has_cjk(text: str) -> bool:
    return re.search(r"[\u4e00-\u9fff]", text or "") is not None


# ---- 术语表 -------------------------------------------------------------------

def glossary_terms(text: str) -> list[str]:
    """术语表命中：返回英文词条（按概念分组展开后拍平，最多 MAX_TERMS 个）。

    缩写组（`_ABBREV_TERMS`）**排在前面**：它们最容易被公共搜索误解（CS → 计算机），
    而联网查询只取前两个词（`topic_carry.build_query`），消歧词必须排在最前。
    """
    out: list[str] = []
    used: set[str] = set()
    low = text.lower()
    for pat, terms in _ABBREV_TERMS:
        if not pat.search(low):
            continue
        for t in terms:
            if t.lower() in used:
                continue
            used.add(t.lower())
            out.append(t)
    for cn_words, en_terms in GLOSSARY:
        if not any(w and w in text for w in cn_words):
            continue
        for t in en_terms:
            if t.lower() in used:
                continue
            used.add(t.lower())
            out.append(t)
        if len(out) >= MAX_TERMS * 2:   # 概念多得离谱时收一收，别把召回摊薄
            break
    return out[: MAX_TERMS * 2]


def glossary_groups(text: str) -> list[list[str]]:
    """命中的概念组，**每组保留分组**（中文键 + 英文词）。

    与 `glossary_terms` 的区别：那个拍平成英文词给 FTS 用；这个给「本地片段到底
    覆盖了问题里的哪几个概念」用。用户问「PLC 的探针回零」，本地命中 6 个块全是
    PLC 章节概览（精排 0.818，因为 PLC 这个大字对上了），可里面 probe/latch/探针/回零
    一个都没有——**命中大词不等于答得上**，得分高也看不出来。
    调用方（rag_service）拿每组去片段里找，缺任意一组就按未命中处理、转联网。

    只走内置术语表：LLM 扩展的词序和分组都不可靠，拿它判覆盖会误判。
    """
    out: list[list[str]] = []
    for cn_words, en_terms in GLOSSARY:
        hit = [w for w in cn_words if w and w in text]
        if hit:
            out.append([*hit, *en_terms])
    return out


# ---- LLM 兜底 -----------------------------------------------------------------

def _parse_terms(raw: str) -> list[str]:
    """从模型返回里抠出词条列表：优先当 JSON 解析，退化为按行/逗号切。"""
    s = (raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)
    items: list[str] = []
    try:
        data = json.loads(s)
        if isinstance(data, list):
            items = [x for x in data if isinstance(x, str)]
        elif isinstance(data, dict):
            items = [x for x in data.get("terms") or [] if isinstance(x, str)]
    except json.JSONDecodeError:
        start, end = s.find("["), s.rfind("]")
        if 0 <= start < end:
            try:
                data = json.loads(s[start:end + 1])
                if isinstance(data, list):
                    items = [x for x in data if isinstance(x, str)]
            except json.JSONDecodeError:
                items = []
        if not items:
            items = [x for x in re.split(r"[,，;；\n]+", s)]
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        term = " ".join(str(it).strip().strip("\"'").split())
        if not term or not _TERM_OK_RE.match(term):
            continue
        key = term.lower()
        if key in seen or key in {"the", "command", "manual", "function"}:
            continue
        seen.add(key)
        out.append(term)
        if len(out) >= MAX_TERMS:
            break
    return out


def llm_terms(conn, text: str) -> list[str]:
    """让已配置的 LLM 把中文问题翻成英文检索词；未配置/失败一律返回空（静默降级）。"""
    cfg = config_service.get_raw(conn, "llm")
    if not cfg.get("base_url") or not cfg.get("model"):
        return []
    try:
        from openai import OpenAI

        # 超时 3.5s + 不重试（2026-12-09 实测校准）：这一步是**可选增强**，术语表已覆盖常见
        # 概念，它只管漏网的，却同步阻塞在检索链上。实测本机模型极不稳定：3 条里 2 条 8s 也超时，
        # 快的 3.2s 才回。所以取 3.5s——够到得住快的那批，慢的宁可放弃。
        # **只改超时不管用**：OpenAI SDK 默认 max_retries=2，超时会被放大成 3 次尝试 + 退避，
        # 实测单题仍要 10.7s（q10/q11/q32/q34 都在 10s 档），必须一起关掉重试。
        client = OpenAI(base_url=cfg["base_url"], api_key=cfg.get("api_key") or "sk-empty",
                        timeout=3.5, max_retries=0)
        resp = client.chat.completions.create(
            model=cfg["model"],
            messages=[
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": text},
            ],
            temperature=0.0,
        )
        raw = (resp.choices[0].message.content or "") if resp.choices else ""
        return _parse_terms(raw)
    except Exception as e:  # noqa: BLE001 —— 扩展失败绝不能阻断检索
        logger.warning("查询扩展 LLM 失败（按无扩展继续）：%s", str(e)[:160])
        return []


# ---- 对外入口 -----------------------------------------------------------------

def _cached(key: str) -> tuple[list[str], list[str], str] | None:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is None:
            return None
        ts, terms, queries, source = hit
        if now - ts > CACHE_TTL:
            _cache.pop(key, None)
            return None
        return list(terms), list(queries), source


def _store(key: str, terms: list[str], queries: list[str], source: str) -> None:
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            # 简单淘汰：清掉最旧的一半，个人规模不必上 LRU
            for k in sorted(_cache, key=lambda k: _cache[k][0])[: CACHE_MAX // 2]:
                _cache.pop(k, None)
        _cache[key] = (time.monotonic(), list(terms), list(queries), source)


def clear_cache() -> None:
    """清空扩展缓存（改术语表/换模型后由调用方触发，测试也用它）。"""
    with _cache_lock:
        _cache.clear()


def expand(conn, question: str, *, allow_llm: bool = True) -> dict:
    """把中文问题扩展成英文检索查询。

    返回 {terms, queries, vec_text, source, glossary_hit}：
    - terms：英文词条列表（给日志/调试看）；
    - queries：可直接交给 textutil.phrase_expr 的查询串（每条对应 FTS 的一路召回）；
    - vec_text：拼成一句给 embedding 的英文检索串；
    - source："glossary" / "llm" / ""（没扩展）；
    - glossary_hit：是否被内置术语表认出来了。调用方据此决定还要不要走目录映射
      （术语表已覆盖的概念，词元对齐已经成立，再花 2~4s 选章节性价比不高）。

    纯英文问题、或扩展关闭时返回空结构（retrieve 侧据此跳过额外两路召回）。
    """
    empty = {"terms": [], "queries": [], "vec_text": "", "source": "", "glossary_hit": False}
    text = normalize(question)
    if not text or not has_cjk(text):
        return empty

    hit = _cached(text)
    if hit is None:
        glossary = glossary_terms(text)
        terms = glossary
        source = "glossary" if terms else ""
        if not terms and allow_llm:
            terms = llm_terms(conn, text)
            source = "llm" if terms else ""
        # 一个词一条 FTS 查询，而不是把若干词拼成一句 OR：
        # 拼一句时 bm25 偏爱「命中词种最多」的块，`homing homing method HOMEDEF datum`
        # 会把 Homing Methods 表压到一堆变量清单后面（实测 10861 直接掉出前 20）；
        # 一个词一路则各自保留自己的排名，RRF 再合，词条本体才顶得上来。
        queries = terms[:MAX_QUERIES]
        # **空结果不缓存**（2026-12-09）：LLM 超时/网络失败也会走进来（`llm_terms` 静默返回空），
        # 缓存 30 分钟等于把一次偶发失败钉死半小时——实测「抖动怎么处理」在基线里撞上一次超时后，
        # 之后 30 分钟内的检索都看不到 fts_expand 那两路。空了就下次重试（最多 2.5s，不重试）。
        if terms:
            _store(text, terms, queries, source)
        glossary_hit = bool(glossary)
    else:
        terms, queries, source = hit
        glossary_hit = source == "glossary"

    if not queries:
        return {**empty, "glossary_hit": glossary_hit}
    return {"terms": terms, "queries": queries, "vec_text": " ".join(terms),
            "source": source, "glossary_hit": glossary_hit}
