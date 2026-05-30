"""路径规划：把“当前场景 -> 织梦兔”分解为一串带长按时长的跳跃。

这一层不依赖具体像素识别细节，只消费 vision.SceneState 的几何信息，
因此逻辑可以现在就确定下来，并用单元测试覆盖：

核心约束（来自需求）：
 3. 转向：若织梦兔在转向之后的格子上，必须先跳到“转向前最后一格”，
    落地重新识别后再判断能否直达织梦兔（不能跨着转向点一次规划完）。
 4. 最远跳跃距离：单跳目标超过 max_distance_px 时，需在中间格子分多跳。

press_ms = k * distance_px + b （标定得到 k,b）
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from vision import SceneState, Tile


@dataclass
class JumpPlan:
    """一次跳跃指令。"""

    target_center: tuple[int, int]   # 目标格中心
    distance_px: float               # 与角色当前格的像素距离
    press_ms: int                    # 长按时长
    reason: str                      # 决策说明（日志/调试）


def distance(a: tuple[int, int], b: tuple[int, int]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def press_ms_for_distance(dist_px: float, k: float, b: float) -> int:
    """线性标定模型：press = k*dist + b，向下取整到毫秒，最小 1ms。"""
    if k is None or b is None:
        raise RuntimeError("标定参数缺失：请先运行标定得到 calibration.k / calibration.b。")
    return max(1, int(round(k * dist_px + b)))


def plan_next_jump(scene: SceneState, cfg: dict) -> JumpPlan | None:
    """根据当前场景决定“下一跳”。返回 None 表示已到达织梦兔（无需再跳）。

    决策顺序：
      1. 若织梦兔未识别 -> 无法规划，返回 None（由上层报错/重试）。
      2. 计算到织梦兔的“可达目标序号”：
         - 若路径中存在转向点且织梦兔在转向点之后 -> 目标限制为“转向前最后一格”。
         - 否则目标就是织梦兔格。
      3. 在“目标序号”范围内，从远到近选第一个满足最远跳跃距离的格子，
         保证每跳尽量大但不超距（最少跳数）。
    """
    calib = cfg["calibration"]
    k, b = calib["k"], calib["b"]
    max_dist = calib["max_distance_px"]
    if max_dist is None:
        raise RuntimeError("标定参数缺失：calibration.max_distance_px。")

    if scene.bunny_index is None or not scene.tiles:
        return None

    player = scene.player_center
    bunny_idx = scene.bunny_index

    # --- 约束3：转向。确定本次可规划到的最远格子序号 ---
    reachable_limit = bunny_idx
    turn_after = scene.turn.turn_after_index
    crossed_turn = turn_after is not None and bunny_idx > turn_after
    if crossed_turn:
        # 织梦兔在转向之后：本段只能跳到“转向前最后一格”。
        reachable_limit = turn_after

    # 角色当前格视为 index 0；候选目标是 1..reachable_limit
    candidates = [t for t in scene.tiles if 0 < t.index <= reachable_limit]
    if not candidates:
        # 已在转向前最后一格 / 已在织梦兔格相邻——若 reachable_limit==0 表示已到位
        if reachable_limit == 0:
            return None
        return None

    # --- 约束4：最远距离。从远到近选第一个 <= max_dist 的格子（最少跳数）---
    candidates.sort(key=lambda t: t.index, reverse=True)
    chosen: Tile | None = None
    for t in candidates:
        d = distance(player, t.center)
        if d <= max_dist:
            chosen = t
            break
    if chosen is None:
        # 连最近的可达格都超距：异常，交上层处理（可能识别错误）
        nearest = min(candidates, key=lambda t: distance(player, t.center))
        d = distance(player, nearest.center)
        raise RuntimeError(
            f"最近候选格距离 {d:.0f}px 仍超过最远跳跃 {max_dist}px，疑似识别异常。"
        )

    d = distance(player, chosen.center)
    reason = (
        f"跳到序号{chosen.index}格"
        + ("(转向前最后一格)" if crossed_turn and chosen.index == turn_after else "")
        + ("(织梦兔格)" if chosen.index == bunny_idx else "")
    )
    return JumpPlan(
        target_center=chosen.center,
        distance_px=d,
        press_ms=press_ms_for_distance(d, k, b),
        reason=reason,
    )


def is_on_bunny(scene: SceneState) -> bool:
    """角色是否已站在织梦兔格（bunny_index == 0 表示当前格即兔子格）。"""
    return scene.bunny_index == 0
