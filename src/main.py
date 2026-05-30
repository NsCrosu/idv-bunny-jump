"""第五人格"跳一跳"辅助工具入口。

命令：
  python src/main.py gui             # 启动 GUI 控制面板（主要使用方式）
  python src/main.py list-windows    # 列出所有可见窗口
  python src/main.py run --config config.yaml  # 全自动运行（需标定参数）
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any

import yaml


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if not isinstance(cfg, dict):
        raise ValueError(f"配置文件格式错误: {path}")
    return cfg


def setup_logging(cfg: dict[str, Any]) -> None:
    level_name = str(cfg.get("runtime", {}).get("log_level", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def cmd_gui(args: argparse.Namespace) -> int:
    """启动 GUI 控制面板。"""
    from gui import launch_gui
    config_path = Path(args.config)
    launch_gui(config_path)
    return 0


def cmd_list_windows(args: argparse.Namespace) -> int:
    """列出所有可见窗口。"""
    from game_io.capture import list_windows

    windows = list_windows()
    if not windows:
        print("未找到任何可见窗口。")
        return 1

    print(f"\n{'序号':<5}{'窗口标题':<50}{'类名':<25}{'尺寸':<15}{'HWND':<12}")
    print("-" * 107)
    for i, w in enumerate(windows):
        title_display = w["title"][:48]
        class_display = w["class_name"][:23]
        size_str = f"{w['width']}x{w['height']}"
        print(f"{i:<5}{title_display:<50}{class_display:<25}{size_str:<15}{w['hwnd']:<12}")
    print(f"\n共 {len(windows)} 个可见窗口。")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """全自动运行（需要标定参数已填写）。"""
    cfg = load_config(Path(args.config))
    setup_logging(cfg)

    calib = cfg.get("calibration", {})
    if calib.get("k") is None:
        print("错误：标定参数未设置。请在 GUI 中完成手动标定。")
        return 1

    from core.state_machine import BotContext, BunnyJumpBot
    from game_io.capture import make_capturer, list_windows
    from game_io.input import make_input_backend
    from ocr import make_ocr_backend

    window = cfg["window"]
    windows = list_windows()
    keyword = window["title_keyword"].lower()
    matches = [w for w in windows if keyword in w["title"].lower()]
    if not matches:
        print(f"未找到标题包含 '{window['title_keyword']}' 的窗口。")
        return 1
    hwnd = matches[0]["hwnd"]

    margin = window.get("client_margin")
    capturer = make_capturer(hwnd, margin, backend=cfg.get("capture_backend", "printwindow"))
    input_backend = make_input_backend(cfg.get("input", {}).get("backend", "window_pos"))
    ocr = make_ocr_backend()

    ctx = BotContext(cfg=cfg, capturer=capturer, input_backend=input_backend, ocr=ocr)
    bot = BunnyJumpBot(ctx)

    max_cycles = getattr(args, "cycles", 0)
    bot.run(max_cycles=max_cycles)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="第五人格跳一跳辅助工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("gui", help="启动 GUI 控制面板（推荐）")
    p.add_argument("--config", default="config.yaml")
    p.set_defaults(func=cmd_gui)

    p = sub.add_parser("list-windows", help="列出所有可见窗口")
    p.set_defaults(func=cmd_list_windows)

    p = sub.add_parser("run", help="全自动运行（需标定参数）")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--cycles", type=int, default=0, help="最大循环次数，0=无限")
    p.set_defaults(func=cmd_run)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
