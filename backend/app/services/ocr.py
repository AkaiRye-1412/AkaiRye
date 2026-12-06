"""OCR 兜底：给「整本转图 / 扫描件」PDF 提供文本层（2026-12-06）。

为什么需要它：
- `pdf_parse` 的判据是「平均字符/页 < 30」即视为扫描件并报错（宁可失败也不入空块）。
  实际资料里有一批 **数字排版稿被整体转成位图** 的 PDF（画面很清晰、就是没有文本层），
  按扫描件拒绝入库等于 334 页有价值内容全部丢失。
- 试过系统内置 OCR（zh-Hans-CN，走 winrt 包）：速度极快（159ms/页），但会把拉丁字母
  映射成汉字部件（`c→〔`、`r→「`、`por→阉`），`Copyright` 变 `〔0「PO阉ted`，
  EtherCAT / ACSPL / SPiiPlus 这类术语全毁 —— 对本知识库不可用。
- 选用 RapidOCR（PP-OCR 模型，中英混排）：约 2.4s/页（CPU，200dpi），中文干净、
  英文完整；已知瑕疵是英文词间空格偶尔丢失、截图里小字号数字易混（o/0、l/1）。

设计取向：
- **懒加载**：RapidOCR 首次构造要加载 3 个 onnx 模型（数秒），不能让服务启动变慢，
  也不能让没装依赖的环境 import 失败。
- **单例 + 锁**：onnxruntime 的 session 是线程安全的，但构造过程放锁里避免重复加载。
- 本模块只负责「一页 → 若干行文本」，不含切块与标题判定——那是 pdf_parse 的事。
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

# 渲染分辨率：200dpi 实测足够（正文 12pt 字高约 33px），再高只增加耗时
OCR_DPI = 200
# 低于该置信度的识别结果直接丢：多为水印/装饰线条/极小字号噪声
MIN_SCORE = 0.4

_lock = threading.Lock()
_engine = None
_unavailable = False


def _get_engine():
    """惰性构造 RapidOCR 引擎；不可用时缓存失败状态，避免每页都重试 import。"""
    global _engine, _unavailable
    if _engine is not None or _unavailable:
        return _engine
    with _lock:
        if _engine is None and not _unavailable:
            try:
                from rapidocr_onnxruntime import RapidOCR

                _engine = RapidOCR()
                logger.info("OCR 引擎就绪（RapidOCR）")
            except Exception as e:  # noqa: BLE001 —— 缺依赖/模型损坏都降级为「不可用」
                _unavailable = True
                logger.warning("OCR 引擎不可用（%s），扫描件将继续报无文本层", str(e)[:160])
    return _engine


def available() -> bool:
    """OCR 是否可用（会把引擎加载起来，供入库前的能力探测使用）。"""
    return _get_engine() is not None


def _box_bounds(box) -> tuple[float, float, float, float]:
    xs = [float(pt[0]) for pt in box]
    ys = [float(pt[1]) for pt in box]
    return min(xs), min(ys), max(xs), max(ys)


def _merge_line_boxes(items: list[tuple[list, str, float]]) -> list[str]:
    """把同一视觉行上的多个框合并成一行（表格单元格/分栏标题常被切成几段）。

    合并条件：垂直方向重叠超过较矮框高度的 60%，且水平间隙 < 1.5 倍行高。
    宁可少合并也不要跨行合并——跨行合并会把两行不同内容粘成一句。
    """
    boxes = []
    for box, text, score in items:
        if score < MIN_SCORE or not text.strip():
            continue
        x0, y0, x1, y1 = _box_bounds(box)
        boxes.append((y0, x0, x1, y1, text.strip()))
    boxes.sort(key=lambda b: (b[0], b[1]))

    lines: list[str] = []
    cur: list[tuple[float, float, float, float, str]] = []
    for b in boxes:
        if not cur:
            cur = [b]
            continue
        top, left, right, bottom, _ = cur[-1]
        h_cur = max(bottom - top, 1.0)
        h_new = max(b[3] - b[0], 1.0)
        overlap = min(bottom, b[3]) - max(top, b[0])
        same_line = overlap > 0.6 * min(h_cur, h_new) and (b[1] - right) < 1.5 * min(h_cur, h_new)
        if same_line:
            cur.append(b)
            continue
        cur.sort(key=lambda x: x[1])
        lines.append(" ".join(x[4] for x in cur))
        cur = [b]
    if cur:
        cur.sort(key=lambda x: x[1])
        lines.append(" ".join(x[4] for x in cur))
    return lines


def ocr_page(page, dpi: int = OCR_DPI) -> list[str]:
    """识别一页 → 按阅读顺序返回文本行。引擎不可用或本页识别失败时返回 []。"""
    engine = _get_engine()
    if engine is None:
        return []
    try:
        png = page.get_pixmap(dpi=dpi).tobytes("png")
    except Exception as e:  # noqa: BLE001 —— 单页渲染失败不拖垮整本
        logger.warning("第 %s 页渲染失败，跳过 OCR：%s", getattr(page, "number", "?"), str(e)[:120])
        return []
    try:
        result, _ = engine(png)
    except Exception as e:  # noqa: BLE001
        logger.warning("第 %s 页 OCR 失败，跳过：%s", getattr(page, "number", "?"), str(e)[:120])
        return []
    if not result:
        return []
    return _merge_line_boxes([(r[0], r[1], float(r[2])) for r in result])
