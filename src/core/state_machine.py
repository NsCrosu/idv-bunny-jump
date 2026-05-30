"""运行状态机：开局原地跳 -> 等待织梦兔 -> 自动规划跳跃 -> 循环。

每只织梦兔刷新都重新累计 10 次原地跳。
完整循环：阶段A(10跳) -> 阶段B(OCR等待) -> 阶段C(追兔) -> 回到阶段A...
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import Enum, auto

from game_io.capture import ScreenCapturer, WindowRect
from game_io.input import InputBackend
from ocr import OCRBackend, parse_steps_remaining
from planner import is_on_bunny, plan_next_jump
from vision import analyze_scene


class BotPhase(Enum):
    PHASE_A_LOCAL_JUMPS = auto()
    PHASE_B_WAIT_BUNNY = auto()
    PHASE_C_CHASE_BUNNY = auto()
    DONE = auto()


@dataclass
class BotContext:
    cfg: dict
    capturer: ScreenCapturer
    input_backend: InputBackend
    ocr: OCRBackend | None = None


class BunnyJumpBot:
    """把 I/O、OCR、视觉识别与规划串起来的主状态机。"""

    def __init__(self, ctx: BotContext) -> None:
        self.ctx = ctx
        self.phase = BotPhase.PHASE_A_LOCAL_JUMPS
        self.log = logging.getLogger("bunny_jump.bot")
        self.bunny_count = 0  # 已成功捕获的织梦兔数量

    def _tap_point(self, rect: WindowRect) -> tuple[int, int]:
        p = self.ctx.cfg["input"]["tap_point_norm"]
        return rect.norm_to_screen(float(p["x"]), float(p["y"]))

    def _press(self, rect: WindowRect, hold_ms: int) -> float:
        x, y = self._tap_point(rect)
        if self.ctx.cfg["runtime"].get("dry_run", False):
            self.log.info("dry_run: press at (%s,%s) hold=%sms", x, y, hold_ms)
            return float(hold_ms)
        jitter = int(self.ctx.cfg["input"].get("move_jitter_px", 0))
        return self.ctx.input_backend.press(x, y, hold_ms, jitter)

    def _press_at(self, x: int, y: int, hold_ms: int) -> float:
        """在指定屏幕坐标按下（用于阶段C跳向目标格）。"""
        if self.ctx.cfg["runtime"].get("dry_run", False):
            self.log.info("dry_run: press at (%s,%s) hold=%sms", x, y, hold_ms)
            return float(hold_ms)
        jitter = int(self.ctx.cfg["input"].get("move_jitter_px", 0))
        return self.ctx.input_backend.press(x, y, hold_ms, jitter)

    def run_phase_a(self) -> None:
        """阶段 A：开始运行后每隔 0.5s 触摸游戏中心一帧，原地跳 10 次。"""
        cfg = self.ctx.cfg["phase_a"]
        hold_ms = int(self.ctx.cfg["input"].get("press_down_ms", 30))
        count = int(cfg.get("jump_count", 10))
        interval_s = float(cfg.get("interval_s", 0.5))

        self.log.info("=== 阶段 A 开始：原地跳 %d 次 ===", count)

        for i in range(count):
            _, rect = self.ctx.capturer.grab()
            actual = self._press(rect, hold_ms)
            self.log.info("phase A jump %s/%s actual_hold=%.2fms", i + 1, count, actual)
            if i != count - 1:
                time.sleep(interval_s)

        self.phase = BotPhase.PHASE_B_WAIT_BUNNY
        self.log.info("=== 阶段 A 完成，进入阶段 B 等待织梦兔 ===")

    def wait_bunny_prompt(self) -> int:
        """阶段 B：等待 OCR 检测到织梦兔出现与步数剩余。

        返回"步数剩余"的整数。若 OCR 未安装或超时则抛出清晰错误。
        """
        if self.ctx.ocr is None:
            raise RuntimeError("阶段 B 需要 OCR 后端，请安装 PaddleOCR 或 Tesseract。")

        cfg = self.ctx.cfg["phase_b"]
        deadline = time.monotonic() + float(cfg.get("appear_timeout_s", 30.0))
        poll = float(cfg.get("poll_interval_s", 0.1))
        saw_appear = False

        self.log.info("=== 阶段 B：等待织梦兔出现提示 ===")

        while time.monotonic() < deadline:
            roi = self.ctx.capturer.grab_roi(cfg["text_roi_norm"])
            text = self.ctx.ocr.read_text(roi)
            if text:
                self.log.debug("OCR top text: %s", text)
            if cfg["appear_keyword"] in text:
                if not saw_appear:
                    self.log.info("检测到：织梦兔出现啦！")
                saw_appear = True
            steps = parse_steps_remaining(text, cfg["steps_keyword"])
            if steps is not None and (saw_appear or steps > 0):
                self.log.info("检测到步数剩余：%d", steps)
                self.phase = BotPhase.PHASE_C_CHASE_BUNNY
                return steps
            time.sleep(poll)

        raise TimeoutError("等待织梦兔提示超时：未识别到顶部文字/步数剩余。")

    def chase_bunny(self, steps_remaining: int) -> bool:
        """阶段 C：每次截图识别场景，按规划跳向织梦兔。

        返回 True 表示成功到达织梦兔，False 表示步数用完未到达。
        """
        steps = steps_remaining
        self.log.info("=== 阶段 C：追踪织梦兔，剩余 %d 步 ===", steps)

        while steps > 0:
            frame, rect = self.ctx.capturer.grab()
            try:
                scene = analyze_scene(frame, self.ctx.cfg)
            except RuntimeError as e:
                self.log.warning("视觉识别异常，重试: %s", e)
                time.sleep(0.2)
                continue

            if is_on_bunny(scene):
                self.log.info("成功到达织梦兔！")
                self.bunny_count += 1
                return True

            plan = plan_next_jump(scene, self.ctx.cfg)
            if plan is None:
                self.log.warning("无法规划下一跳，等待重试...")
                time.sleep(0.3)
                continue

            self.log.info(
                "phase C: %s distance=%.1fpx press=%sms steps_left=%s",
                plan.reason,
                plan.distance_px,
                plan.press_ms,
                steps,
            )
            self._press(rect, plan.press_ms)
            steps -= 1
            # 等待落地和自动转向动画结束，60fps 下 0.4s 约 24 帧
            time.sleep(0.4)

        self.log.warning("步数用完，未能到达织梦兔。")
        return False

    def run_single_cycle(self) -> bool:
        """运行一个完整周期：阶段A -> B -> C。

        返回 True 表示成功捕获织梦兔，False 表示失败（超时/步数不够）。
        """
        self.phase = BotPhase.PHASE_A_LOCAL_JUMPS
        self.run_phase_a()

        try:
            steps = self.wait_bunny_prompt()
        except TimeoutError as e:
            self.log.warning("阶段 B 超时: %s", e)
            return False

        success = self.chase_bunny(steps)
        if success:
            self.phase = BotPhase.DONE
        return success

    def run(self, *, max_cycles: int = 0) -> None:
        """完整循环运行：每只织梦兔刷新都重新累计 10 次跳跃。

        参数：
            max_cycles: 最大循环次数，0=无限循环直到手动停止
        """
        cycle = 0
        self.log.info("开始自动化运行（max_cycles=%s）", max_cycles or "无限")

        while True:
            cycle += 1
            if max_cycles > 0 and cycle > max_cycles:
                break

            self.log.info("===== 第 %d 轮循环开始 =====", cycle)
            success = self.run_single_cycle()

            if success:
                self.log.info(
                    "第 %d 轮成功！累计捕获织梦兔 %d 只。",
                    cycle, self.bunny_count,
                )
            else:
                self.log.info("第 %d 轮未成功，继续下一轮...", cycle)

            # 等待一小段时间让游戏状态稳定（兔子消失动画等）
            time.sleep(1.0)

        self.log.info("运行结束。共 %d 轮，捕获织梦兔 %d 只。", cycle - 1, self.bunny_count)

    def run_phase_a_only(self) -> None:
        """仅执行阶段 A（用于验证窗口捕获和输入）。"""
        self.run_phase_a()
