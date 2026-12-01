# -*- coding: UTF-8 -*-
"""
大麦 App 局部截屏离线 OCR 识别模块（基于 rapidocr-onnxruntime）。

用途：
新版大麦客户端会将场次日期和票档文字从无障碍控件树中隐藏（text/content-desc 均为空串）。
本模块仅对目标控件的联合包围盒做一次局部裁剪并执行离线 PP-OCR 推理，
按文本框中心点坐标精确映射回各控件 index，从而同时解决：
1. 多场次隐藏日期识别（如准确选中 2026-12-31 而非其他日期）；
2. 同价不同区票档区分（如准确区分「内场980元」与「看台980元」）。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import numpy as np

from damai_appium.matcher import UiNode

_OCR_ENGINE: Any | None = None
_OCR_INIT_FAILED: bool = False
_OCR_WARMED_UP: bool = False
_OCR_LOCK = threading.Lock()
_WARMUP_THREAD: threading.Thread | None = None


def get_ocr_engine() -> Any | None:
    """线程安全懒加载单例 RapidOCR 引擎（关闭方向分类器以大幅提速）；初始化失败时返回 None 以便平滑降级。"""
    global _OCR_ENGINE, _OCR_INIT_FAILED
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    if _OCR_INIT_FAILED:
        return None
    with _OCR_LOCK:
        if _OCR_ENGINE is not None:
            return _OCR_ENGINE
        if _OCR_INIT_FAILED:
            return None
        try:
            # 抑制 rapidocr/onnxruntime 启动时多余的调试日志
            logging.getLogger("RapidOCR").setLevel(logging.WARNING)
            from rapidocr_onnxruntime import RapidOCR

            _OCR_ENGINE = RapidOCR(use_cls=False)
            return _OCR_ENGINE
        except Exception:
            _OCR_INIT_FAILED = True
            return None


def _is_rapidocr_instance(engine: Any) -> bool:
    """判断引擎是否为真实 RapidOCR 实例（避免对单测 FakeOcrEngine 传入额外关键字参数）。"""
    return hasattr(engine, "text_rec")


def warmup_ocr_engine() -> bool:
    """预加载 RapidOCR 并用极小哑图触发 ONNX Runtime 会话编译与缓存，消除首次识别冷启动卡顿。"""
    global _OCR_WARMED_UP
    if _OCR_WARMED_UP and _OCR_ENGINE is not None:
        return True
    ocr = get_ocr_engine()
    if ocr is None:
        return False
    with _OCR_LOCK:
        if _OCR_WARMED_UP:
            return True
        try:
            dummy = np.full((64, 64, 3), 255, dtype=np.uint8)
            if _is_rapidocr_instance(ocr):
                ocr(dummy, use_det=True, use_cls=False, use_rec=True)
            else:
                ocr(dummy)
            _OCR_WARMED_UP = True
            return True
        except Exception:
            return False


def warmup_ocr_engine_async() -> None:
    """在后台守护线程异步预热 RapidOCR，不阻塞倒计时与抢票主流程。"""
    global _WARMUP_THREAD
    if _OCR_WARMED_UP and _OCR_ENGINE is not None:
        return
    if _WARMUP_THREAD is not None and _WARMUP_THREAD.is_alive():
        return
    th = threading.Thread(target=warmup_ocr_engine, name="damai-ocr-warmup", daemon=True)
    _WARMUP_THREAD = th
    th.start()


def capture_screenshot(driver: Any) -> Any | None:
    """安全获取设备当前截屏 PIL 图像，供多步同屏复用，失败返回 None。"""
    try:
        pil_img = driver.screenshot()
    except Exception:
        return None
    if pil_img is None or not hasattr(pil_img, "size") or not hasattr(pil_img, "crop"):
        return None
    return pil_img


def _box_center(box: list[list[float]] | tuple[Any, ...]) -> tuple[float, float] | None:
    """计算四点多边形框 [[x1,y1], [x2,y2], [x3,y3], [x4,y4]] 的中心坐标。"""
    if not box:
        return None
    try:
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        return sum(xs) / len(xs), sum(ys) / len(ys)
    except Exception:
        return None


def _run_ocr_on_crop(
    engine: Any,
    pil_img: Any,
    crop_box: tuple[int, int, int, int],
) -> list[tuple[float, float, str]]:
    """
    在给定裁剪区域上运行 1 次 OCR，并将识别框中心坐标还原到整屏绝对坐标系。

    Returns:
        [(abs_cx, abs_cy, text), ...]
    """
    cx1, cy1, cx2, cy2 = crop_box
    if cx2 <= cx1 or cy2 <= cy1:
        return []
    cropped = pil_img.crop((cx1, cy1, cx2, cy2))
    if getattr(cropped, "mode", "RGB") != "RGB":
        cropped = cropped.convert("RGB")
    arr = np.asarray(cropped)
    if _is_rapidocr_instance(engine):
        raw_res, _ = engine(arr, use_det=True, use_cls=False, use_rec=True)
    else:
        raw_res, _ = engine(arr)
    if not raw_res:
        return []

    mapped: list[tuple[float, float, str]] = []
    for item in raw_res:
        if not item or len(item) < 2:
            continue
        box, text = item[0], str(item[1] or "").strip()
        if not text:
            continue
        center = _box_center(box)
        if center is None:
            continue
        mapped.append((cx1 + center[0], cy1 + center[1], text))
    return mapped


def _run_fast_cell_rec(
    engine: Any,
    pil_img: Any,
    valid_nodes: list[UiNode],
    min_score: float = 0.72,
) -> tuple[dict[int, str], list[UiNode]]:
    """
    跳过 DBNet 检测，直接对每个已知 bounds 的单格裁剪图做高速 rec-only 识别。
    返回 (高置信度命中字典, 需回退到检测+识别的节点列表)。
    """
    img_w, img_h = pil_img.size
    hits: dict[int, str] = {}
    fallback_nodes: list[UiNode] = []

    for node in valid_nodes:
        nx1, ny1, nx2, ny2 = node.bounds  # type: ignore[misc]
        pad_x = 6 if (nx2 - nx1) > 24 else 0
        pad_y = 6 if (ny2 - ny1) > 24 else 0
        cx1 = max(0, nx1 + pad_x)
        cy1 = max(0, ny1 + pad_y)
        cx2 = min(img_w, nx2 - pad_x)
        cy2 = min(img_h, ny2 - pad_y)
        if cx2 <= cx1 or cy2 <= cy1:
            fallback_nodes.append(node)
            continue

        cropped = pil_img.crop((cx1, cy1, cx2, cy2))
        if getattr(cropped, "mode", "RGB") != "RGB":
            cropped = cropped.convert("RGB")
        cell_arr = np.asarray(cropped)
        try:
            raw_res, _ = engine(cell_arr, use_det=False, use_cls=False, use_rec=True)
        except Exception:
            fallback_nodes.append(node)
            continue

        texts: list[str] = []
        low_conf = False
        if raw_res:
            for item in raw_res:
                if not item or len(item) < 2 or not isinstance(item[0], str):
                    continue
                txt = item[0].strip()
                try:
                    score = float(item[1])
                except Exception:
                    score = 0.0
                if txt and score >= min_score:
                    texts.append(txt)
                elif txt:
                    low_conf = True

        if texts and not low_conf:
            hits[node.index] = " ".join(texts)
        else:
            fallback_nodes.append(node)

    return hits, fallback_nodes


def ocr_recognize_nodes_with_meta(
    driver: Any,
    target_nodes: list[UiNode],
    engine: Any | None = None,
    *,
    screenshot_img: Any | None = None,
    fast_rec_first: bool = True,
) -> tuple[dict[int, str], bool]:
    """
    对目标节点集合执行局部截屏 OCR 并返回 `(映射字典, 是否已执行过 det+rec 检测)`。

    策略：
    1. 支持传入复用的 screenshot_img，省去同屏多次截屏耗时；
    2. 对真实 RapidOCR 实例在 fast_rec_first=True 时优先走单格 rec-only 极速通道（跳过 DBNet）；
       若有置信度不足或未命中的格子，再对其联合包围盒执行一次 det+rec 兜底；
    3. 防空屏雪崩剪枝：若整块 det+rec 未检出任何文字（not hits），直接返回，不再逐格盲跑 N 次 det。
    """
    valid_nodes = [n for n in target_nodes if n.bounds is not None]
    if not valid_nodes:
        return {}, False

    ocr = engine if engine is not None else get_ocr_engine()
    if ocr is None:
        return {}, False

    pil_img = screenshot_img if screenshot_img is not None else capture_screenshot(driver)
    if pil_img is None or not hasattr(pil_img, "size") or not hasattr(pil_img, "crop"):
        return {}, False

    result_map: dict[int, list[str]] = {n.index: [] for n in valid_nodes}
    target_for_det = valid_nodes

    if fast_rec_first and _is_rapidocr_instance(ocr):
        fast_hits, fallback_nodes = _run_fast_cell_rec(ocr, pil_img, valid_nodes)
        for idx_k, txt in fast_hits.items():
            result_map[idx_k].append(txt)
        if not fallback_nodes:
            return {idx: " ".join(parts).strip() for idx, parts in result_map.items() if parts}, False
        target_for_det = fallback_nodes

    img_w, img_h = pil_img.size
    min_x = max(0, min(n.bounds[0] for n in target_for_det if n.bounds) - 4)
    min_y = max(0, min(n.bounds[1] for n in target_for_det if n.bounds) - 4)
    max_x = min(img_w, max(n.bounds[2] for n in target_for_det if n.bounds) + 4)
    max_y = min(img_h, max(n.bounds[3] for n in target_for_det if n.bounds) + 4)

    try:
        hits = _run_ocr_on_crop(ocr, pil_img, (min_x, min_y, max_x, max_y))
    except Exception:
        return {idx: " ".join(parts).strip() for idx, parts in result_map.items() if parts}, True

    if not hits:
        # 整块裁剪未检测到任何文字（常见于动画未落稳或骨架屏），避免对每个空格雪崩重跑 det+rec
        return {idx: " ".join(parts).strip() for idx, parts in result_map.items() if parts}, True

    for abs_x, abs_y, txt in hits:
        for node in target_for_det:
            x1, y1, x2, y2 = node.bounds  # type: ignore[misc]
            if x1 <= abs_x <= x2 and y1 <= abs_y <= y2:
                result_map[node.index].append(txt)
                break

    # 仅在整块裁剪已有文本输出的前提下，对少数漏归属空白格做单格精确补查
    for node in target_for_det:
        if result_map[node.index]:
            continue
        nx1, ny1, nx2, ny2 = node.bounds  # type: ignore[misc]
        box = (max(0, nx1), max(0, ny1), min(img_w, nx2), min(img_h, ny2))
        try:
            cell_hits = _run_ocr_on_crop(ocr, pil_img, box)
        except Exception:
            cell_hits = []
        if cell_hits:
            result_map[node.index].extend(t for _, _, t in cell_hits)

    return {idx: " ".join(parts).strip() for idx, parts in result_map.items() if parts}, True


def ocr_recognize_nodes(
    driver: Any,
    target_nodes: list[UiNode],
    engine: Any | None = None,
    *,
    screenshot_img: Any | None = None,
    fast_rec_first: bool = True,
) -> dict[int, str]:
    """对目标节点集合执行局部截屏 OCR 并按几何归属映射到各节点 index（向后兼容接口）。"""
    result, _ = ocr_recognize_nodes_with_meta(
        driver,
        target_nodes,
        engine=engine,
        screenshot_img=screenshot_img,
        fast_rec_first=fast_rec_first,
    )
    return result


def enrich_container_nodes_with_ocr(
    nodes: list[UiNode],
    ocr_map: dict[int, str],
    container_id: str,
) -> list[UiNode]:
    """
    将 OCR 识别文本回填到指定容器下直接子节点的副本中（保留原 subtree_text 中的缺货标记），
    以便直接复用 find_best_date_node / find_best_price_node 精准匹配算法。
    """
    if not ocr_map:
        return list(nodes)

    enriched: list[UiNode] = []
    for n in nodes:
        if n.direct_parent_resource_id == container_id and n.clickable and n.index in ocr_map:
            ocr_txt = ocr_map[n.index]
            merged_text = f"{n.text} {ocr_txt}".strip() if n.text else ocr_txt
            enriched.append(
                UiNode(
                    text=merged_text,
                    content_desc=n.content_desc,
                    resource_id=n.resource_id,
                    class_name=n.class_name,
                    clickable=n.clickable,
                    selected=n.selected,
                    checked=n.checked,
                    enabled=n.enabled,
                    bounds=n.bounds,
                    index=n.index,
                    parent_resource_id=n.parent_resource_id,
                    direct_parent_resource_id=n.direct_parent_resource_id,
                    subtree_text=n.subtree_text,
                    package=n.package,
                )
            )
        else:
            enriched.append(n)
    return enriched
