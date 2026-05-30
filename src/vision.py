"""视觉识别：角色定位、格子检测、织梦兔定位、转向判断。

基于 HSV 草地排除 + 前景连通域分析。
核心思路：游戏背景是均匀绿色草地，所有格子/角色/兔子都与草地有明显色差。
经实际录屏帧验证的参数和流程。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import cv2
import numpy as np


# ------------------------------------------------------------------
# 数据结构
# ------------------------------------------------------------------
@dataclass
class Tile:
    """一个格子（落脚平台）。"""

    center: tuple[int, int]          # 顶面中心像素坐标（客户区内）
    index: int                       # 沿当前跳跃方向的序号（0=角色当前格）
    is_bunny: bool = False           # 是否是织梦兔所在格
    contour: np.ndarray | None = None  # 顶面轮廓
    area: float = 0.0                # 顶面面积


@dataclass
class TurnInfo:
    """转向信息：在哪个格子之后角色会改变跳跃方向。"""

    turn_after_index: int | None = None   # None=本段路径无转向
    new_direction: tuple[float, float] | None = None  # 转向后的单位方向向量


@dataclass
class SceneState:
    """单帧识别出的完整场景。"""

    player_center: tuple[int, int]
    tiles: list[Tile] = field(default_factory=list)   # 沿当前方向排序
    bunny_index: int | None = None                    # tiles 中织梦兔的序号
    turn: TurnInfo = field(default_factory=TurnInfo)
    direction: tuple[float, float] | None = None       # 当前跳跃方向单位向量


# ------------------------------------------------------------------
# 内部工具函数
# ------------------------------------------------------------------
def _build_foreground_mask(bgr: np.ndarray, cfg_vision: dict) -> tuple[np.ndarray, np.ndarray]:
    """HSV 草地排除 + UI 区域遮蔽，得到前景 mask。

    所有参数均可通过 cfg_vision 字典配置（GUI 视觉调试 Tab 实时传入）。

    返回 (fg_mask, hsv_image)。
    """
    h, w = bgr.shape[:2]
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)

    # 草地 HSV 范围（全部可配置）
    grass_h_lo = cfg_vision.get("grass_h_lower", 30)
    grass_h_hi = cfg_vision.get("grass_h_upper", 65)
    grass_s_lo = cfg_vision.get("grass_s_lower", 30)
    grass_s_hi = cfg_vision.get("grass_s_upper", 180)
    grass_v_lo = cfg_vision.get("grass_v_lower", 80)
    grass_v_hi = cfg_vision.get("grass_v_upper", 255)

    grass_mask = cv2.inRange(
        hsv,
        np.array([grass_h_lo, grass_s_lo, grass_v_lo], dtype=np.uint8),
        np.array([grass_h_hi, grass_s_hi, grass_v_hi], dtype=np.uint8),
    )

    # 排除纯白/极亮
    bright_v = cfg_vision.get("bright_v_threshold", 230)
    bright_s = cfg_vision.get("bright_s_threshold", 30)
    bright_mask = cv2.inRange(
        hsv, np.array([0, 0, bright_v], dtype=np.uint8),
        np.array([179, bright_s, 255], dtype=np.uint8)
    )

    # 排除极暗
    dark_v = cfg_vision.get("dark_v_threshold", 50)
    dark_mask = cv2.inRange(
        hsv, np.array([0, 0, 0], dtype=np.uint8),
        np.array([179, 255, dark_v], dtype=np.uint8)
    )

    # 前景 = 非草地 & 非纯白 & 非极暗
    fg_mask = cv2.bitwise_not(grass_mask) & cv2.bitwise_not(bright_mask) & cv2.bitwise_not(dark_mask)

    # 遮蔽 UI 区域（单个矩形：左上角计分板）
    ui_top_ratio = cfg_vision.get("ui_top_ratio", 0.08)
    ui_left_w_ratio = cfg_vision.get("ui_left_w_ratio", 0.15)
    ui_left_h_ratio = cfg_vision.get("ui_left_h_ratio", 0.35)

    ui_top = int(h * ui_top_ratio)
    ui_left_w = int(w * ui_left_w_ratio)
    ui_left_h = int(h * ui_left_h_ratio)
    # 单个矩形遮蔽：从 (0, ui_top) 到 (ui_left_w, ui_left_h)
    fg_mask[ui_top:ui_left_h, :ui_left_w] = 0

    # 形态学清理（核大小可配置）
    open_k = cfg_vision.get("morph_open_k", 7)
    close_k = cfg_vision.get("morph_close_k", 9)
    if open_k >= 1:
        k_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (open_k, open_k))
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, k_open)
    if close_k >= 1:
        k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (close_k, close_k))
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, k_close)

    return fg_mask, hsv


def _extract_tile_top_center(
    component_mask: np.ndarray, hsv: np.ndarray,
    top_y: int, bh: int, centroid_y: float
) -> tuple[np.ndarray | None, tuple[int, int] | None]:
    """从单个前景连通域中提取格子顶面中心。

    策略：取 blob 上部 55% + 亮度高于中位数的区域作为顶面。
    """
    # 只保留上部 55%
    cutoff_y = top_y + int(bh * 0.55)
    top_mask = component_mask.copy()
    top_mask[cutoff_y:, :] = 0

    # 亮度过滤：保留高于 blob 中位亮度的像素
    v_channel = hsv[:, :, 2]
    blob_pixels_v = v_channel[component_mask > 0]
    if len(blob_pixels_v) == 0:
        return None, None
    v_median = float(np.median(blob_pixels_v))
    top_mask = top_mask & ((v_channel > max(v_median - 10, 50)).astype(np.uint8) * 255)

    # 形态学清理
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    top_mask = cv2.morphologyEx(top_mask, cv2.MORPH_CLOSE, k)

    contours, _ = cv2.findContours(top_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None, None

    cnt = max(contours, key=cv2.contourArea)
    area = cv2.contourArea(cnt)
    if area < 1000:
        return None, None

    M = cv2.moments(cnt)
    if M["m00"] == 0:
        return None, None
    cx = int(M["m10"] / M["m00"])
    cy = int(M["m01"] / M["m00"])
    return cnt, (cx, cy)


# ------------------------------------------------------------------
# 公开识别函数
# ------------------------------------------------------------------
def detect_tiles_and_player(bgr: np.ndarray, cfg_vision: dict) -> tuple[list[Tile], tuple[int, int]]:
    """检测格子并定位角色所在格子。

    角色检测策略：above_ratio（blob 重心以上高度占比最大的格子有角色）。

    返回 (tiles_list, player_center)。tiles 未排序（index=-1）。
    """
    fg_mask, hsv = _build_foreground_mask(bgr, cfg_vision)
    h, w = bgr.shape[:2]

    num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(fg_mask)

    min_tile_area = cfg_vision.get("min_tile_area", 5000)
    max_tile_area = cfg_vision.get("max_tile_area", 80000)

    tiles: list[Tile] = []
    tile_above_ratios: list[float] = []

    for i in range(1, num_labels):
        area = stats[i, cv2.CC_STAT_AREA]
        bw = stats[i, cv2.CC_STAT_WIDTH]
        bh = stats[i, cv2.CC_STAT_HEIGHT]
        aspect = bw / max(bh, 1)

        # 面积和宽高比过滤（去除横条状 UI 元素）
        if not (min_tile_area < area < max_tile_area and 0.4 < aspect < 2.5):
            continue

        # 提取顶面
        component_mask = (labels == i).astype(np.uint8) * 255
        top_y = stats[i, cv2.CC_STAT_TOP]
        cnt, center = _extract_tile_top_center(
            component_mask, hsv, top_y, bh, centroids[i][1]
        )
        if center is None:
            continue

        tile = Tile(
            center=center,
            index=-1,
            contour=cnt,
            area=cv2.contourArea(cnt) if cnt is not None else 0.0,
        )
        tiles.append(tile)

        # 计算 above_ratio 用于角色检测
        cy = int(centroids[i][1])
        above_ratio = (cy - top_y) / max(bh, 1)
        tile_above_ratios.append(above_ratio)

    if not tiles:
        raise RuntimeError("detect_tiles_and_player: 未检测到任何格子。")

    # 角色检测：above_ratio 最高的格子（角色站在上面增加了向上的延伸）
    player_tile_idx = int(np.argmax(tile_above_ratios))
    player_center = tiles[player_tile_idx].center

    return tiles, player_center


def locate_player(bgr: np.ndarray, hsv_lower, hsv_upper) -> tuple[int, int]:
    """兼容接口：定位角色。内部调用 detect_tiles_and_player。"""
    _, player_center = detect_tiles_and_player(bgr, {})
    return player_center


def locate_bunny(bgr: np.ndarray, hsv_lower, hsv_upper) -> tuple[int, int] | None:
    """找织梦兔中心；不在画面则返回 None。

    织梦兔特征：小型粉白色像素风格精灵，有粉色耳朵/蝴蝶结。
    与格子上的装饰图案区分：兔子是独立的小精灵，不在格子顶面内部。
    """
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h, w = bgr.shape[:2]

    # 粉色范围（兔子的耳朵/蝴蝶结）
    pink1 = cv2.inRange(hsv, np.array([0, 50, 150], dtype=np.uint8),
                        np.array([12, 255, 255], dtype=np.uint8))
    pink2 = cv2.inRange(hsv, np.array([155, 50, 150], dtype=np.uint8),
                        np.array([179, 255, 255], dtype=np.uint8))
    # 白色范围（兔子身体）
    white = cv2.inRange(hsv, np.array([0, 0, 210], dtype=np.uint8),
                        np.array([179, 45, 255], dtype=np.uint8))

    bunny_mask = pink1 | pink2 | white

    # 如果提供了自定义阈值
    if hsv_lower is not None and hsv_upper is not None:
        custom = cv2.inRange(hsv, np.array(hsv_lower, dtype=np.uint8),
                             np.array(hsv_upper, dtype=np.uint8))
        bunny_mask = bunny_mask | custom

    # 形态学
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    bunny_mask = cv2.morphologyEx(bunny_mask, cv2.MORPH_CLOSE, k)

    # 排除 UI 区域
    ui_top = int(h * 0.08)
    bunny_mask[:ui_top, :] = 0

    contours, _ = cv2.findContours(bunny_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None

    # 兔子面积范围
    min_area = (h * w) * 0.0003
    max_area = (h * w) * 0.015

    candidates = []
    for cnt in contours:
        area = cv2.contourArea(cnt)
        if min_area < area < max_area:
            x, y, bw, bh = cv2.boundingRect(cnt)
            aspect = bw / max(bh, 1)
            if 0.4 < aspect < 2.5:
                candidates.append((cnt, area))

    if not candidates:
        return None

    best_cnt = max(candidates, key=lambda c: c[1])[0]
    M = cv2.moments(best_cnt)
    if M["m00"] == 0:
        return None
    cx = int(M["m10"] / M["m00"])
    cy = int(M["m01"] / M["m00"])
    return (cx, cy)


def detect_tiles(bgr: np.ndarray, params: dict) -> list[Tile]:
    """检测画面中的格子（兼容接口）。"""
    tiles, _ = detect_tiles_and_player(bgr, params)
    return tiles


def _order_tiles_by_direction(
    tiles: list[Tile], player_pos: tuple[int, int], prev_direction: tuple[float, float] | None
) -> tuple[list[Tile], tuple[float, float] | None]:
    """从角色位置出发，按最近邻链排序格子，推断跳跃方向。"""
    if not tiles:
        return [], None

    # 找到角色所在的格子（最近的）
    dists = [math.hypot(t.center[0] - player_pos[0], t.center[1] - player_pos[1]) for t in tiles]
    current_idx = int(np.argmin(dists))

    # 最近邻链构建路径
    ordered = [tiles[current_idx]]
    remaining = [t for i, t in enumerate(tiles) if i != current_idx]
    max_neighbor_dist = 400

    while remaining:
        last = ordered[-1]
        best_dist = float("inf")
        best_idx = -1
        for i, t in enumerate(remaining):
            d = math.hypot(t.center[0] - last.center[0], t.center[1] - last.center[1])
            if d < best_dist:
                best_dist = d
                best_idx = i

        if best_dist > max_neighbor_dist:
            break

        ordered.append(remaining.pop(best_idx))

    # 如果有先验方向，验证排序方向
    if len(ordered) >= 2 and prev_direction is not None:
        dx = ordered[1].center[0] - ordered[0].center[0]
        dy = ordered[1].center[1] - ordered[0].center[1]
        d = math.hypot(dx, dy)
        if d > 0:
            dir_vec = (dx / d, dy / d)
            dot = dir_vec[0] * prev_direction[0] + dir_vec[1] * prev_direction[1]
            if dot < -0.3:
                ordered.reverse()

    # 更新 index
    for i, t in enumerate(ordered):
        t.index = i

    # 推断方向
    direction = None
    if len(ordered) >= 2:
        dx = ordered[1].center[0] - ordered[0].center[0]
        dy = ordered[1].center[1] - ordered[0].center[1]
        d = math.hypot(dx, dy)
        if d > 0:
            direction = (dx / d, dy / d)

    return ordered, direction


def detect_turn(tiles: list[Tile], bgr: np.ndarray) -> TurnInfo:
    """检测路径中的转向点。

    转向定义：连续格子间的方向向量角度变化超过 40 度。
    """
    if len(tiles) < 3:
        return TurnInfo()

    angle_threshold = 40.0

    for i in range(len(tiles) - 2):
        a = tiles[i].center
        b = tiles[i + 1].center
        c = tiles[i + 2].center

        v1 = (b[0] - a[0], b[1] - a[1])
        v2 = (c[0] - b[0], c[1] - b[1])

        len1 = math.hypot(*v1)
        len2 = math.hypot(*v2)
        if len1 < 1 or len2 < 1:
            continue

        cos_angle = (v1[0] * v2[0] + v1[1] * v2[1]) / (len1 * len2)
        cos_angle = max(-1.0, min(1.0, cos_angle))
        angle = math.degrees(math.acos(cos_angle))

        if angle > angle_threshold:
            new_dir = (v2[0] / len2, v2[1] / len2)
            return TurnInfo(
                turn_after_index=tiles[i + 1].index,
                new_direction=new_dir,
            )

    return TurnInfo()


def analyze_scene(bgr: np.ndarray, cfg: dict) -> SceneState:
    """整合一帧的完整识别，产出 SceneState 供规划层使用。"""
    vision_cfg = cfg.get("vision", {})
    tile_params = vision_cfg.get("tile_detect", {})

    # 合并顶层 vision 配置
    merged_params = dict(tile_params)
    for key in ("min_tile_area", "max_tile_area", "grass_h_lower", "grass_h_upper",
                "ui_top_ratio", "ui_left_w_ratio", "ui_left_h_ratio"):
        if key in vision_cfg and key not in merged_params:
            merged_params[key] = vision_cfg[key]

    # 1+2. 检测格子并定位角色
    raw_tiles, player = detect_tiles_and_player(bgr, merged_params)

    # 3. 按方向排序格子
    tiles, direction = _order_tiles_by_direction(raw_tiles, player, None)

    # 4. 检测转向
    turn = detect_turn(tiles, bgr)

    # 5. 检测织梦兔
    bunny_hsv_lower = vision_cfg.get("bunny_hsv_lower")
    bunny_hsv_upper = vision_cfg.get("bunny_hsv_upper")
    bunny = locate_bunny(bgr, bunny_hsv_lower, bunny_hsv_upper)

    bunny_index = None
    if bunny is not None and tiles:
        bunny_index = min(
            range(len(tiles)),
            key=lambda i: (tiles[i].center[0] - bunny[0]) ** 2
            + (tiles[i].center[1] - bunny[1]) ** 2,
        )
        tiles[bunny_index].is_bunny = True

    return SceneState(
        player_center=player,
        tiles=tiles,
        bunny_index=bunny_index,
        turn=turn,
        direction=direction,
    )
