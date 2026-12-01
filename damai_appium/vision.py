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
from typing import Any

import numpy as np

from damai_appium.matcher import UiNode

_OCR_ENGINE: Any | None = None
_OCR_INIT_FAILED: bool = False


def get_ocr_engine() -> Any | None:
    """懒加载模块级单例 RapidOCR 引擎；初始化失败时返回 None 以便平滑降级。"""
    global _OCR_ENGINE, _OCR_INIT_FAILED
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    if _OCR_INIT_FAILED:
        return None
    try:
        # 抑制 rapidocr/onnxruntime 启动时多余的调试日志
        logging.getLogger("RapidOCR").setLevel(logging.WARNING)
        from rapidocr_onnxruntime import RapidOCR

        _OCR_ENGINE = RapidOCR()
        return _OCR_ENGINE
    except Exception:
        _OCR_INIT_FAILED = True
        return None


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


def ocr_recognize_nodes(
    driver: Any,
    target_nodes: list[UiNode],
    engine: Any | None = None,
) -> dict[int, str]:
    """
    对目标节点集合执行局部截屏 OCR 并按几何归属映射到各节点 index。

    策略：
    1. 计算所有有效节点 bounds 的联合包围盒（带 4px 安全边距），整块只截屏并推理 1 次；
    2. 将每个识别文本块中心点归属到包含它的 node.bounds；
    3. 若仍有未归属到任何文字的节点，对其单格做一次精确补查。
    """
    valid_nodes = [n for n in target_nodes if n.bounds is not None]
    if not valid_nodes:
        return {}

    ocr = engine if engine is not None else get_ocr_engine()
    if ocr is None:
        return {}

    try:
        pil_img = driver.screenshot()
    except Exception:
        return {}
    if pil_img is None or not hasattr(pil_img, "size") or not hasattr(pil_img, "crop"):
        return {}

    img_w, img_h = pil_img.size
    min_x = max(0, min(n.bounds[0] for n in valid_nodes if n.bounds) - 4)
    min_y = max(0, min(n.bounds[1] for n in valid_nodes if n.bounds) - 4)
    max_x = min(img_w, max(n.bounds[2] for n in valid_nodes if n.bounds) + 4)
    max_y = min(img_h, max(n.bounds[3] for n in valid_nodes if n.bounds) + 4)

    result_map: dict[int, list[str]] = {n.index: [] for n in valid_nodes}
    try:
        hits = _run_ocr_on_crop(ocr, pil_img, (min_x, min_y, max_x, max_y))
    except Exception:
        return {}

    for abs_x, abs_y, txt in hits:
        for node in valid_nodes:
            x1, y1, x2, y2 = node.bounds  # type: ignore[misc]
            if x1 <= abs_x <= x2 and y1 <= abs_y <= y2:
                result_map[node.index].append(txt)
                break

    # 若部分格子的文字因排版紧凑在整块裁剪中未归属到该格，针对空白格做单格补查
    for node in valid_nodes:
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

    return {idx: " ".join(parts).strip() for idx, parts in result_map.items() if parts}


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
