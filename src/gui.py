"""跳一跳辅助工具 GUI 控制面板。

功能：
- 窗口选择（下拉列表选择截图目标窗口）
- 实时预览（标注玩家位置、平台轮廓、各平台到玩家的距离）
- 手动输入按压毫秒数
- 确认跳跃按钮
- 截图/输入后端切换
"""

from __future__ import annotations

import logging
import math
import threading
import time
import tkinter as tk
from tkinter import ttk, scrolledtext
from pathlib import Path
from typing import Any

import cv2
import numpy as np


log = logging.getLogger("bunny_jump.gui")


def cv2_to_tkimage(bgr: np.ndarray, max_w: int, max_h: int) -> tk.PhotoImage:
    """OpenCV BGR -> tkinter PhotoImage (PPM, 无需 Pillow)。"""
    h, w = bgr.shape[:2]
    scale = min(max_w / w, max_h / h, 1.0)
    if scale < 1.0:
        bgr = cv2.resize(bgr, (int(w * scale), int(h * scale)))
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    h2, w2 = rgb.shape[:2]
    header = f"P6 {w2} {h2} 255 ".encode()
    data = header + rgb.tobytes()
    return tk.PhotoImage(data=data, width=w2, height=h2)


class ControlPanel:
    def __init__(self, root: tk.Tk, config_path: Path):
        self.root = root
        self.config_path = config_path

        import yaml
        with config_path.open("r", encoding="utf-8") as f:
            self.cfg = yaml.safe_load(f)

        self.root.title("跳一跳辅助工具")
        self.root.geometry("1200x700")
        self.root.configure(bg="#1e1e24")

        # 状态
        self.capturer = None
        self.input_backend = None
        self.hwnd: int | None = None
        self.preview_running = False
        self.last_scene = None
        self.tk_photo = None  # 防止 GC
        self._auto_restart_enabled = True  # 自动点击"再来一局"
        self._game_over_cooldown = 0.0  # 防止重复点击的冷却时间戳

        # 加载持久化存档
        self._save_file = self.config_path.parent / "gui_save.json"
        self._saved_data = self._load_save()

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        # 顶部工具栏
        toolbar = tk.Frame(self.root, bg="#2a2b36", height=40)
        toolbar.pack(fill="x", padx=5, pady=5)

        # 窗口选择
        tk.Label(toolbar, text="目标窗口:", bg="#2a2b36", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).pack(side="left", padx=(10, 5))

        self.window_var = tk.StringVar()
        self.window_combo = ttk.Combobox(toolbar, textvariable=self.window_var,
                                         width=50, state="readonly")
        self.window_combo.pack(side="left", padx=5)

        ttk.Button(toolbar, text="刷新列表", command=self._refresh_windows).pack(side="left", padx=5)
        ttk.Button(toolbar, text="选定窗口", command=self._select_window).pack(side="left", padx=5)

        # 截图后端选择
        tk.Label(toolbar, text="截图:", bg="#2a2b36", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).pack(side="left", padx=(20, 5))
        self.capture_var = tk.StringVar(value="printwindow")
        ttk.Radiobutton(toolbar, text="DXCam(WGC)", variable=self.capture_var, value="dxcam").pack(side="left")
        ttk.Radiobutton(toolbar, text="PrintWindow", variable=self.capture_var, value="printwindow").pack(side="left")

        # 输入后端选择
        tk.Label(toolbar, text="输入:", bg="#2a2b36", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).pack(side="left", padx=(20, 5))
        self.input_var = tk.StringVar(value="window_pos")
        ttk.Radiobutton(toolbar, text="CursorPos", variable=self.input_var, value="cursor_pos").pack(side="left")
        ttk.Radiobutton(toolbar, text="WindowPos", variable=self.input_var, value="window_pos").pack(side="left")

        # 自动重开开关
        self.auto_restart_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(toolbar, text="自动再来一局", variable=self.auto_restart_var,
                        command=self._toggle_auto_restart).pack(side="left", padx=(20, 5))

        # 主体区域：左预览 + 右控制（使用 Notebook tab）
        body = tk.Frame(self.root, bg="#1e1e24")
        body.pack(fill="both", expand=True, padx=5, pady=5)
        body.columnconfigure(0, weight=7)
        body.columnconfigure(1, weight=3)
        body.rowconfigure(0, weight=1)

        # 左侧：预览画布
        left = tk.LabelFrame(body, text=" 实时预览 ", bg="#1e1e24", fg="#00ffcc",
                             font=("Microsoft YaHei", 11, "bold"), bd=2)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(left, bg="#0d0e15", highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew", padx=5, pady=5)

        # 右侧：Notebook 标签页
        right = tk.Frame(body, bg="#1e1e24")
        right.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TNotebook", background="#1e1e24", borderwidth=0)
        style.configure("TNotebook.Tab", background="#2a2b36", foreground="#f3f3f6",
                        font=("Microsoft YaHei", 10), padding=[10, 4])
        style.map("TNotebook.Tab", background=[("selected", "#00ffcc")],
                  foreground=[("selected", "#1e1e24")])

        self.notebook = ttk.Notebook(right)
        self.notebook.pack(fill="both", expand=True)

        # === Tab 1: 跳跃控制 ===
        tab_jump = tk.Frame(self.notebook, bg="#1e1e24")
        self.notebook.add(tab_jump, text="跳跃控制")

        # 距离信息显示
        info_frame = tk.LabelFrame(tab_jump, text=" 平台距离信息 ", bg="#1e1e24", fg="#00ffcc",
                                   font=("Microsoft YaHei", 11, "bold"), bd=2)
        info_frame.pack(fill="x", padx=5, pady=5)

        self.distance_text = scrolledtext.ScrolledText(
            info_frame, bg="#111216", fg="#d1d2d6", font=("Consolas", 10),
            height=10, bd=0, state="disabled"
        )
        self.distance_text.pack(fill="x", padx=5, pady=5)

        # 跳跃控制
        jump_frame = tk.LabelFrame(tab_jump, text=" 跳跃 ", bg="#1e1e24", fg="#00ffcc",
                                   font=("Microsoft YaHei", 11, "bold"), bd=2)
        jump_frame.pack(fill="x", padx=5, pady=5)

        row1 = tk.Frame(jump_frame, bg="#1e1e24")
        row1.pack(fill="x", padx=10, pady=5)
        tk.Label(row1, text="按压时长(ms):", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 11)).pack(side="left")
        self.ms_var = tk.StringVar(value="500")
        self.ms_entry = tk.Entry(row1, textvariable=self.ms_var, width=8,
                                 font=("Consolas", 14), bg="#2a2b36", fg="#00ffcc",
                                 insertbackground="#00ffcc")
        self.ms_entry.pack(side="left", padx=10)
        self.ms_entry.bind("<Return>", lambda e: self._do_jump())

        self.btn_jump = tk.Button(
            jump_frame, text="确认跳跃", font=("Microsoft YaHei", 12, "bold"),
            bg="#00ffcc", fg="#1e1e24", activebackground="#00cc99",
            command=self._do_jump, height=2
        )
        self.btn_jump.pack(fill="x", padx=10, pady=10)

        # 快捷按钮行
        quick_frame = tk.Frame(jump_frame, bg="#1e1e24")
        quick_frame.pack(fill="x", padx=10, pady=(0, 10))
        for ms in [1, 200, 350, 500, 650, 800, 1000]:
            tk.Button(
                quick_frame, text=str(ms), width=5,
                bg="#2a2b36", fg="#f3f3f6", font=("Consolas", 9),
                command=lambda m=ms: self._quick_jump(m)
            ).pack(side="left", padx=2)

        # 原地跳跃
        local_frame = tk.Frame(jump_frame, bg="#1e1e24")
        local_frame.pack(fill="x", padx=10, pady=(0, 10))
        tk.Label(local_frame, text="原地跳次数:", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).pack(side="left")
        self._local_jump_count_var = tk.StringVar(value="10")
        tk.Entry(local_frame, textvariable=self._local_jump_count_var, width=4,
                 font=("Consolas", 12), bg="#2a2b36", fg="#00ffcc",
                 insertbackground="#00ffcc").pack(side="left", padx=5)
        self.btn_local_jump = tk.Button(
            local_frame, text="原地跳跃", bg="#2a2b36", fg="#f3f3f6",
            font=("Microsoft YaHei", 10), command=self._start_local_jumps
        )
        self.btn_local_jump.pack(side="left", padx=10)

        # 自动跳跃控制
        auto_frame = tk.LabelFrame(tab_jump, text=" 自动跳跃 ", bg="#1e1e24", fg="#00ffcc",
                                   font=("Microsoft YaHei", 11, "bold"), bd=2)
        auto_frame.pack(fill="x", padx=5, pady=5)

        auto_btn_row = tk.Frame(auto_frame, bg="#1e1e24")
        auto_btn_row.pack(fill="x", padx=10, pady=5)

        self.btn_auto_start = tk.Button(
            auto_btn_row, text="开始自动跳跃", bg="#00ffcc", fg="#1e1e24",
            font=("Microsoft YaHei", 11, "bold"), command=self._start_auto_jump
        )
        self.btn_auto_start.pack(side="left", padx=5)

        self.btn_auto_stop = tk.Button(
            auto_btn_row, text="停止", bg="#ff007f", fg="#ffffff",
            font=("Microsoft YaHei", 11, "bold"), command=self._stop_auto_jump,
            state="disabled"
        )
        self.btn_auto_stop.pack(side="left", padx=5)

        self._auto_jump_status = tk.Label(
            auto_frame, text="未运行", bg="#1e1e24", fg="#8a8b9c",
            font=("Microsoft YaHei", 10)
        )
        self._auto_jump_status.pack(padx=10, pady=(0, 5))

        # 日志区域
        log_frame = tk.LabelFrame(tab_jump, text=" 日志 ", bg="#1e1e24", fg="#00ffcc",
                                  font=("Microsoft YaHei", 11, "bold"), bd=2)
        log_frame.pack(fill="both", expand=True, padx=5, pady=5)

        self.log_area = scrolledtext.ScrolledText(
            log_frame, bg="#111216", fg="#d1d2d6", font=("Consolas", 9),
            height=6, bd=0
        )
        self.log_area.pack(fill="both", expand=True, padx=5, pady=5)

        # === Tab 2: 手动标定 ===
        tab_calib = tk.Frame(self.notebook, bg="#1e1e24")
        self.notebook.add(tab_calib, text="手动标定")
        self._build_calibration_tab(tab_calib)

        # === Tab 3: 视觉调试 ===
        tab_vision = tk.Frame(self.notebook, bg="#1e1e24")
        self.notebook.add(tab_vision, text="视觉调试")
        self._build_vision_tab(tab_vision)

        # === Tab 4: 设置 ===
        tab_settings = tk.Frame(self.notebook, bg="#1e1e24")
        self.notebook.add(tab_settings, text="设置")
        self._build_settings_tab(tab_settings)

        # 初始化窗口列表并自动选择"第五人格"窗口
        self._refresh_windows()
        self._auto_select_game_window()

    def _log(self, msg: str):
        self.log_area.insert(tk.END, f"{time.strftime('%H:%M:%S')} {msg}\n")
        self.log_area.see(tk.END)

    def _refresh_windows(self):
        from game_io.capture import list_windows
        self._windows = list_windows()
        display = [f"[{i}] {w['title'][:60]} ({w['width']}x{w['height']})"
                   for i, w in enumerate(self._windows)]
        self.window_combo["values"] = display
        if display:
            self.window_combo.current(0)
        self._log(f"刷新窗口列表：找到 {len(self._windows)} 个窗口")

    def _auto_select_game_window(self):
        """自动选择标题匹配的窗口。优先全字匹配，其次子串匹配（排除非游戏窗口）。"""
        exclude = ["控制台", "辅助工具", "opencode", "vscode", "terminal", "powershell"]
        keyword = self.cfg.get("window", {}).get("title_keyword", "第五人格")
        keyword_lower = keyword.lower()

        # 第一轮：全字匹配（标题完全等于关键字）
        for i, w in enumerate(self._windows):
            if w["title"].strip().lower() == keyword_lower:
                if any(ex in w["title"].lower() for ex in exclude):
                    continue
                self.window_combo.current(i)
                self._select_window()
                return

        # 第二轮：子串匹配
        for i, w in enumerate(self._windows):
            title_lower = w["title"].lower()
            if keyword_lower in title_lower:
                if any(ex in title_lower for ex in exclude):
                    continue
                self.window_combo.current(i)
                self._select_window()
                return

        self._log("未自动找到游戏窗口，请手动选择")

    def _select_window(self):
        idx = self.window_combo.current()
        if idx < 0 or idx >= len(self._windows):
            self._log("请先选择一个窗口")
            return

        w = self._windows[idx]
        self.hwnd = w["hwnd"]
        self._log(f"已选定窗口: {w['title']} (hwnd={self.hwnd})")

        # 创建截图后端
        from game_io.capture import make_capturer
        from game_io.input import make_input_backend

        margin = self.cfg.get("window", {}).get("client_margin")
        try:
            self.capturer = make_capturer(self.hwnd, margin, backend=self.capture_var.get())
            self._log(f"截图后端: {self.capture_var.get()}")
        except Exception as e:
            self._log(f"截图后端创建失败: {e}")
            return

        self.input_backend = make_input_backend(self.input_var.get())
        self._log(f"输入后端: {self.input_var.get()}")

        # 启动预览
        if not self.preview_running:
            self.preview_running = True
            self._preview_loop()

    def _preview_loop(self):
        """每 200ms 截图一次，标注后显示。同时检测游戏结束画面。"""
        if not self.preview_running or self.capturer is None:
            return

        try:
            frame, rect = self.capturer.grab()

            # 根据视觉调试 Tab 的显示模式选择渲染方式
            view_mode = self._view_mode_var.get() if hasattr(self, '_view_mode_var') else "annotated"

            if view_mode == "annotated":
                rendered = self._annotate_frame_with_params(frame)
            elif view_mode == "fg_mask":
                rendered = self._render_fg_mask(frame)
            elif view_mode == "grass_mask":
                rendered = self._render_grass_mask(frame)
            else:  # raw
                rendered = frame.copy()

            self._show_frame(rendered)

            # 检测游戏结束画面（"再来一局"文字）
            if self._auto_restart_enabled:
                self._check_game_over(frame, rect)
        except Exception as e:
            self._log(f"预览异常: {e}")

        self.root.after(200, self._preview_loop)

    def _annotate_frame_with_params(self, frame: np.ndarray) -> np.ndarray:
        """检测：玩家=模板匹配，下一平台=白色圆圈，所有前方平台=前景blob。"""
        from vision import _build_foreground_mask

        debug = frame.copy()
        params = self._get_vision_params() if hasattr(self, '_v_ui_top') else {}

        try:
            fg_mask, hsv = _build_foreground_mask(frame, params)
            h, w = frame.shape[:2]

            # 1. 找玩家
            player = self._detect_player_template(frame)

            # 2. 找白色圆圈（最近的下一平台标记）
            white_mask = cv2.inRange(hsv, np.array([0, 0, 230], dtype=np.uint8),
                                     np.array([179, 40, 255], dtype=np.uint8))
            k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
            white_mask = cv2.morphologyEx(white_mask, cv2.MORPH_OPEN, k)
            ui_top = int(h * params.get("ui_top_ratio", 0.08))
            white_mask[:ui_top, :] = 0

            contours, _ = cv2.findContours(white_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            next_platform = None
            best_area = 0
            for cnt in contours:
                area = cv2.contourArea(cnt)
                if area < 150:
                    continue
                perimeter = cv2.arcLength(cnt, True)
                if perimeter == 0:
                    continue
                circularity = 4 * 3.14159 * area / (perimeter * perimeter)
                if circularity > 0.6 and area > best_area:
                    M = cv2.moments(cnt)
                    if M["m00"] > 0:
                        next_platform = (int(M["m10"] / M["m00"]), int(M["m01"] / M["m00"]))
                        best_area = area

            # 3. 记录白圈位置用于方向判断
            if next_platform:
                self._last_white_circle = next_platform

            # 4. 找所有前方可跳平台（前景blob，排除玩家所在的）
            all_platforms = self._detect_all_platforms(fg_mask, player)

            # 4. 检测兔子
            rabbit_pos = self._detect_rabbit_template(frame)

            # 5. 绘制标注
            if player:
                cv2.circle(debug, player, 12, (255, 0, 0), 3)
                cv2.putText(debug, "Player", (player[0] + 15, player[1] + 5),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 0, 0), 2)

            if rabbit_pos:
                cv2.circle(debug, rabbit_pos, 14, (0, 128, 255), 3)
                cv2.putText(debug, "Rabbit", (rabbit_pos[0] + 15, rabbit_pos[1] - 10),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 128, 255), 2)

            if next_platform:
                cv2.circle(debug, next_platform, 10, (0, 255, 0), 3)
                cv2.putText(debug, "P1", (next_platform[0] + 12, next_platform[1] - 10),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 2)

            # 画所有可跳平台及距离
            distance_lines = []
            for i, plat in enumerate(all_platforms):
                color = (0, 200, 200)
                cv2.circle(debug, plat, 8, color, 2)
                cv2.putText(debug, f"P{i+1}", (plat[0] + 10, plat[1] - 5),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.4, color, 1)
                if player:
                    dist = math.hypot(plat[0] - player[0], plat[1] - player[1])
                    cv2.line(debug, player, plat, color, 1)
                    mid = ((player[0] + plat[0]) // 2, (player[1] + plat[1]) // 2)
                    cv2.putText(debug, f"{dist:.0f}", (mid[0] + 5, mid[1] - 5),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.4, color, 1)
                    distance_lines.append(f"  P{i+1}: {dist:.0f}px")

            # 玩家到白色圆圈连线（主要距离）+ 自动填入按压时长
            if player and next_platform:
                cv2.line(debug, player, next_platform, (0, 255, 255), 2)
                dist = math.hypot(next_platform[0] - player[0], next_platform[1] - player[1])
                mid = ((player[0] + next_platform[0]) // 2, (player[1] + next_platform[1]) // 2)
                cv2.putText(debug, f"{dist:.0f}px", (mid[0] + 8, mid[1] - 8),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
                # 自动填入按压时长
                k = self._calib_k
                if k is None:
                    k = self.cfg.get("calibration", {}).get("k")
                if k and k > 0 and not hasattr(self, '_right_click_target') or self._right_click_target is None:
                    auto_ms = max(1, int(k * dist))
                    self.ms_var.set(str(auto_ms))

            # 玩家到兔子连线
            if player and rabbit_pos:
                cv2.line(debug, player, rabbit_pos, (0, 128, 255), 2)
                dist_r = math.hypot(rabbit_pos[0] - player[0], rabbit_pos[1] - player[1])
                mid_r = ((player[0] + rabbit_pos[0]) // 2, (player[1] + rabbit_pos[1]) // 2)
                cv2.putText(debug, f"{dist_r:.0f}px", (mid_r[0] + 8, mid_r[1] + 12),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 128, 255), 2)

            # 更新距离文本
            self.distance_text.config(state="normal")
            self.distance_text.delete("1.0", tk.END)
            if player:
                self.distance_text.insert(tk.END, f"玩家: {player}\n")
            if next_platform and player:
                dist = math.hypot(next_platform[0] - player[0], next_platform[1] - player[1])
                self.distance_text.insert(tk.END, f"下一平台(白圈): {dist:.0f}px\n")
            if rabbit_pos and player:
                dist_r = math.hypot(rabbit_pos[0] - player[0], rabbit_pos[1] - player[1])
                self.distance_text.insert(tk.END, f"兔子: {dist_r:.0f}px\n")
            if distance_lines:
                self.distance_text.insert(tk.END, f"\n所有可跳平台({len(all_platforms)}个):\n")
                for line in distance_lines:
                    self.distance_text.insert(tk.END, line + "\n")
            self.distance_text.config(state="disabled")

            # 画 ROI 遮蔽区域
            ui_left_w = int(w * params.get("ui_left_w_ratio", 0.15))
            ui_left_h = int(h * params.get("ui_left_h_ratio", 0.35))
            cv2.rectangle(debug, (0, ui_top), (ui_left_w, ui_left_h), (0, 0, 255), 1)

            # 画右键选定的跳跃目标点
            if hasattr(self, '_right_click_target') and self._right_click_target is not None:
                tx, ty, tdist, tms = self._right_click_target
                cv2.drawMarker(debug, (tx, ty), (255, 0, 255), cv2.MARKER_DIAMOND, 16, 3)
                cv2.putText(debug, "Target", (tx + 12, ty - 12),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 0, 255), 2)
                if player and tdist is not None:
                    cv2.line(debug, player, (tx, ty), (255, 0, 255), 2)
                    mid = ((player[0] + tx) // 2, (player[1] + ty) // 2)
                    label = f"{tdist:.0f}px"
                    if tms is not None:
                        label += f" → {tms}ms"
                    cv2.putText(debug, label, (mid[0] + 8, mid[1] - 8),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 0, 255), 2)

        except Exception as e:
            self.last_scene = None
            self._log(f"视觉检测异常: {e}")

        return debug

    def _detect_all_platforms(self, fg_mask: np.ndarray, player: tuple[int, int] | None) -> list[tuple[int, int]]:
        """从前景mask中检测所有可跳平台的中心点。

        排除：玩家所在平台、距离>1000px的、玩家身后的平台。
        返回按距离排序的平台中心列表（近→远）。
        """
        if player is None:
            return []

        num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(fg_mask)
        min_area = 3000
        max_area = 120000

        # 获取白色圆圈位置作为前进方向参考
        # 如果有白圈，前进方向 = player → 白圈
        # 没有白圈则不过滤方向
        forward_dir = None
        if hasattr(self, '_last_white_circle') and self._last_white_circle is not None:
            dx = self._last_white_circle[0] - player[0]
            dy = self._last_white_circle[1] - player[1]
            length = math.hypot(dx, dy)
            if length > 10:
                forward_dir = (dx / length, dy / length)

        platforms = []
        for i in range(1, num_labels):
            area = stats[i, cv2.CC_STAT_AREA]
            if area < min_area or area > max_area:
                continue
            bw = stats[i, cv2.CC_STAT_WIDTH]
            bh = stats[i, cv2.CC_STAT_HEIGHT]
            aspect = bw / max(bh, 1)
            if aspect < 0.3 or aspect > 3.0:
                continue
            cx, cy = int(centroids[i][0]), int(centroids[i][1])
            dist = math.hypot(cx - player[0], cy - player[1])
            # 排除玩家所在平台（距离太近）
            if dist < 50:
                continue
            # 排除距离超过1000px的（不可跳到）
            if dist > 1000:
                continue
            # 排除玩家身后的平台（与前进方向夹角>90度）
            if forward_dir is not None:
                to_plat_x = cx - player[0]
                to_plat_y = cy - player[1]
                dot = to_plat_x * forward_dir[0] + to_plat_y * forward_dir[1]
                if dot < 0:
                    continue  # 在身后
            platforms.append((cx, cy, dist))

        # 按距离排序
        platforms.sort(key=lambda p: p[2])
        return [(p[0], p[1]) for p in platforms]

    def _render_fg_mask(self, frame: np.ndarray) -> np.ndarray:
        """渲染前景 Mask（白色=前景，黑色=背景）。"""
        from vision import _build_foreground_mask
        params = self._get_vision_params() if hasattr(self, '_v_ui_top') else {}
        fg_mask, _ = _build_foreground_mask(frame, params)
        return cv2.cvtColor(fg_mask, cv2.COLOR_GRAY2BGR)

    def _render_grass_mask(self, frame: np.ndarray) -> np.ndarray:
        """渲染草地 Mask（白色=被识别为草地的区域）。"""
        params = self._get_vision_params() if hasattr(self, '_v_ui_top') else {}
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        grass_mask = cv2.inRange(
            hsv,
            np.array([params.get("grass_h_lower", 30), params.get("grass_s_lower", 30), params.get("grass_v_lower", 80)], dtype=np.uint8),
            np.array([params.get("grass_h_upper", 65), params.get("grass_s_upper", 180), params.get("grass_v_upper", 255)], dtype=np.uint8),
        )
        return cv2.cvtColor(grass_mask, cv2.COLOR_GRAY2BGR)

    def _annotate_frame(self, frame: np.ndarray) -> np.ndarray:
        """在帧上标注玩家、平台轮廓、距离。"""
        from vision import analyze_scene

        debug = frame.copy()
        try:
            scene = analyze_scene(frame, self.cfg)
            self.last_scene = scene
        except Exception:
            self.last_scene = None
            return debug

        # 画平台轮廓和中心
        distance_lines = []
        player = scene.player_center

        for tile in scene.tiles:
            color = (0, 255, 0)
            if tile.is_bunny:
                color = (0, 0, 255)

            # 画轮廓
            if tile.contour is not None:
                cv2.drawContours(debug, [tile.contour], -1, color, 2)

            # 画中心点
            cv2.circle(debug, tile.center, 6, color, -1)

            # 标注序号
            cv2.putText(debug, str(tile.index), (tile.center[0] + 8, tile.center[1] - 8),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)

            # 计算到玩家的距离
            if tile.index > 0:  # 跳过玩家当前格
                dist = math.hypot(tile.center[0] - player[0], tile.center[1] - player[1])
                # 画距离线
                cv2.line(debug, player, tile.center, (255, 255, 0), 1)
                mid = ((player[0] + tile.center[0]) // 2, (player[1] + tile.center[1]) // 2)
                cv2.putText(debug, f"{dist:.0f}px", (mid[0] + 5, mid[1] - 5),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 0), 1)
                bunny_mark = " [兔]" if tile.is_bunny else ""
                distance_lines.append(f"  格{tile.index}{bunny_mark}: {dist:.0f}px")

        # 画玩家位置
        cv2.circle(debug, player, 10, (255, 0, 0), 3)
        cv2.putText(debug, "P", (player[0] + 12, player[1] + 5),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 0, 0), 2)

        # 画方向箭头
        if scene.direction and scene.tiles:
            start = scene.tiles[0].center
            end = (int(start[0] + scene.direction[0] * 60),
                   int(start[1] + scene.direction[1] * 60))
            cv2.arrowedLine(debug, start, end, (255, 255, 0), 2)

        # 更新距离信息文本
        self.distance_text.config(state="normal")
        self.distance_text.delete("1.0", tk.END)
        self.distance_text.insert(tk.END, f"玩家位置: {player}\n")
        self.distance_text.insert(tk.END, f"检测到 {len(scene.tiles)} 个平台\n")
        if scene.direction:
            self.distance_text.insert(tk.END, f"方向: ({scene.direction[0]:.2f}, {scene.direction[1]:.2f})\n")
        if scene.turn.turn_after_index is not None:
            self.distance_text.insert(tk.END, f"转向: 在格{scene.turn.turn_after_index}之后\n")
        self.distance_text.insert(tk.END, "\n各平台到玩家距离:\n")
        for line in distance_lines:
            self.distance_text.insert(tk.END, line + "\n")
        self.distance_text.config(state="disabled")

        return debug

    def _show_frame(self, bgr: np.ndarray):
        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        if cw < 50 or ch < 50:
            cw, ch = 640, 480
        try:
            self.tk_photo = cv2_to_tkimage(bgr, cw, ch)
            self.canvas.delete("all")
            self.canvas.create_image(cw // 2, ch // 2, image=self.tk_photo, anchor="center")
        except Exception:
            pass

    def _quick_jump(self, ms: int):
        self.ms_var.set(str(ms))
        self._do_jump()

    def _do_jump(self):
        if self.capturer is None or self.input_backend is None:
            self._log("请先选定窗口！")
            return

        try:
            hold_ms = int(self.ms_var.get())
        except ValueError:
            self._log("请输入有效的毫秒数！")
            return

        if hold_ms < 0:
            self._log("毫秒数不能为负！")
            return

        # 获取点击位置（窗口中心偏下）
        rect = self.capturer.rect()
        tap_norm = self.cfg.get("input", {}).get("tap_point_norm", {"x": 0.5, "y": 0.62})
        x = rect.left + int(round(float(tap_norm["x"]) * rect.width))
        y = rect.top + int(round(float(tap_norm["y"]) * rect.height))

        # 在后台线程执行跳跃（避免阻塞 GUI）
        def do():
            actual = self.input_backend.press(x, y, hold_ms, hwnd=self.hwnd)
            self.root.after(0, lambda: self._log(f"跳跃完成: 按压{hold_ms}ms (实际{actual:.1f}ms)"))
            # 跳跃完成后清除右键选定的目标点
            self._right_click_target = None
            self._manual_target = None

        threading.Thread(target=do, daemon=True).start()
        self._log(f"执行跳跃: {hold_ms}ms @ ({x},{y})")

    def _start_local_jumps(self):
        """原地跳跃 N 次（后台线程）。"""
        if self.capturer is None or self.input_backend is None:
            self._log("请先选定窗口！")
            return
        try:
            count = int(self._local_jump_count_var.get())
        except ValueError:
            self._log("请输入有效的次数！")
            return
        if count <= 0:
            return

        self.btn_local_jump.config(state="disabled")
        self.btn_auto_stop.config(state="normal")
        self._stop_local_jumps = False

        def do():
            rect = self.capturer.rect()
            tap_norm = self.cfg.get("input", {}).get("tap_point_norm", {"x": 0.5, "y": 0.62})
            x = rect.left + int(round(float(tap_norm["x"]) * rect.width))
            y = rect.top + int(round(float(tap_norm["y"]) * rect.height))
            for i in range(count):
                if self._stop_local_jumps:
                    break
                self.input_backend.press(x, y, 1, hwnd=self.hwnd)
                self.root.after(0, lambda i=i: self._log(f"原地跳 {i+1}/{count}"))
                time.sleep(1.0)  # 间隔1秒，等跳跃动画完成
            self.root.after(0, lambda: self.btn_local_jump.config(state="normal"))
            self.root.after(0, lambda: self.btn_auto_stop.config(state="disabled"))
            self.root.after(0, lambda: self._log(f"原地跳跃完成"))
            self._stop_local_jumps = False  # 重置标志，允许下次启动

        threading.Thread(target=do, daemon=True).start()
        self._log(f"开始原地跳跃 {count} 次...")

    def _start_auto_jump(self):
        """开始自动跳跃：完整状态机 A→B→C 循环。"""
        if self.capturer is None or self.input_backend is None:
            self._log("请先选定窗口！")
            return

        calib = self.cfg.get("calibration", {})
        k = calib.get("k")
        if k is None and self._calib_k is not None:
            k = self._calib_k
        if k is None or k <= 0:
            self._log("自动跳跃需要标定参数！请先在'手动标定'Tab完成标定。")
            return

        self._auto_jumping = True
        self._auto_jump_k = k
        self._manual_target = None  # 手动标定的跳跃目标点
        self.btn_auto_start.config(state="disabled")
        self.btn_auto_stop.config(state="normal")
        self._auto_jump_status.config(text="运行中", fg="#00ffcc")

        # 绑定左键点击预览画面选择目标点（手动模式时用）
        self.canvas.bind("<Button-1>", self._on_canvas_left_click)

        threading.Thread(target=self._auto_jump_loop, daemon=True).start()
        self._log("自动跳跃已启动（A→B→C 循环）")

    def _stop_auto_jump(self):
        """停止自动跳跃和原地跳跃。"""
        self._auto_jumping = False
        self._stop_local_jumps = True
        self._log("停止中...")

    def _on_canvas_left_click(self, event):
        """左键点击预览画面：在手动模式下标定跳跃目标点。"""
        if not getattr(self, '_waiting_manual_target', False):
            return
        if self.capturer is None:
            return

        # 将画布坐标转换为游戏画面坐标（考虑缩放和黑边）
        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        rect = self.capturer.rect()
        img_w, img_h = rect.width, rect.height

        # 计算实际图像在画布中的缩放和偏移（居中显示，可能有黑边）
        scale = min(cw / img_w, ch / img_h, 1.0)
        rendered_w = int(img_w * scale)
        rendered_h = int(img_h * scale)
        offset_x = (cw - rendered_w) // 2
        offset_y = (ch - rendered_h) // 2

        # 点击位置减去偏移，再除以缩放，得到游戏画面坐标
        game_x = (event.x - offset_x) / scale
        game_y = (event.y - offset_y) / scale

        # 检查是否在有效范围内
        if game_x < 0 or game_x >= img_w or game_y < 0 or game_y >= img_h:
            return

        self._manual_target = (int(game_x), int(game_y))
        self._waiting_manual_target = False
        self._log(f"手动标定目标点: ({int(game_x)}, {int(game_y)})")

    def _auto_jump_loop(self):
        """自动跳跃主循环：完整状态机 A→B→C。"""
        try:
            while self._auto_jumping:
                # === 阶段 A：原地跳 9 次 ===
                self.root.after(0, lambda: self._auto_jump_status.config(text="阶段A: 原地跳", fg="#00ffcc"))
                count = 9

                rect = self.capturer.rect()
                tap_norm = self.cfg.get("input", {}).get("tap_point_norm", {"x": 0.5, "y": 0.62})
                x = rect.left + int(round(float(tap_norm["x"]) * rect.width))
                y = rect.top + int(round(float(tap_norm["y"]) * rect.height))

                for i in range(count):
                    if not self._auto_jumping:
                        return
                    self.input_backend.press(x, y, 1, hwnd=self.hwnd)
                    self.root.after(0, lambda i=i, c=count: self._log(f"阶段A: 原地跳 {i+1}/{c}"))
                    time.sleep(1.0)  # 每次原地跳间隔1秒，确保每次都生效

                if not self._auto_jumping:
                    return

                # === 阶段 B：等待织梦兔（边跳边OCR检测） ===
                self.root.after(0, lambda: self._auto_jump_status.config(text="阶段B: 等待织梦兔", fg="#ffb300"))
                self.root.after(0, lambda: self._log("阶段B: 边原地跳边等待织梦兔出现..."))

                bunny_detected = False
                deadline = time.time() + 30.0  # 30秒超时
                while self._auto_jumping and time.time() < deadline:
                    # 先跳一次原地
                    self.input_backend.press(x, y, 1, hwnd=self.hwnd)
                    time.sleep(1.5)  # 间隔1.5秒，确保不错过兔子出现

                    if not self._auto_jumping:
                        return

                    # 跳完后截图检测OCR
                    frame, _ = self.capturer.grab()
                    h, w = frame.shape[:2]
                    roi_cfg = self.cfg.get("phase_b", {}).get("text_roi_norm", {"x": 0.25, "y": 0.04, "w": 0.50, "h": 0.12})
                    rx = int(roi_cfg["x"] * w)
                    ry = int(roi_cfg["y"] * h)
                    rw = int(roi_cfg["w"] * w)
                    rh = int(roi_cfg["h"] * h)
                    roi = frame[ry:ry+rh, rx:rx+rw]

                    try:
                        if not hasattr(self, '_ocr_backend'):
                            from ocr import make_ocr_backend
                            self._ocr_backend = make_ocr_backend()
                        text = self._ocr_backend.read_text(roi)
                        if "织梦兔" in text or "步数" in text or "剩余" in text or "追上" in text or "赶紧" in text:
                            bunny_detected = True
                            self.root.after(0, lambda: self._log(f"阶段B: 检测到织梦兔！OCR: {text}"))
                            break
                    except Exception:
                        pass

                if not self._auto_jumping:
                    return
                if not bunny_detected:
                    self.root.after(0, lambda: self._log("阶段B: 等待超时，继续下一轮..."))
                    continue

                # === 阶段 C：自动追兔（最多5步） ===
                self.root.after(0, lambda: self._auto_jump_status.config(text="阶段C: 追兔", fg="#00ffcc"))
                self.root.after(0, lambda: self._log("阶段C: 开始追踪织梦兔（最多5步）"))

                max_jumps = 5

                for jump_i in range(max_jumps):
                    if not self._auto_jumping:
                        return

                    time.sleep(0.3)  # 等画面稳定
                    frame, rect = self.capturer.grab()

                    # 检测玩家
                    player = self._detect_player_template(frame)
                    if player is None:
                        self.root.after(0, lambda: self._log("阶段C: 未检测到玩家，切换手动。"))
                        self._enter_manual_mode("未检测到玩家")
                        if not self._wait_manual_resolution():
                            return
                        continue

                    # 优先检测兔子：如果能直接看到兔子，直接跳到兔子位置
                    rabbit_pos = self._detect_rabbit_template(frame)
                    if rabbit_pos is not None:
                        dist = math.hypot(rabbit_pos[0] - player[0], rabbit_pos[1] - player[1])
                        press_ms = max(1, int(self._auto_jump_k * dist))
                        self.root.after(0, lambda d=dist, ms=press_ms: self._log(
                            f"阶段C[直接跳兔子]: 距离={d:.0f}px → 按压{ms}ms"
                        ))

                        tap_x = rect.left + int(round(float(tap_norm["x"]) * rect.width))
                        tap_y = rect.top + int(round(float(tap_norm["y"]) * rect.height))
                        self.input_backend.press(tap_x, tap_y, press_ms, hwnd=self.hwnd)
                        time.sleep(1.0)

                        # 检查是否成功跳到兔子平台（兔子消失或玩家在兔子附近）
                        frame2, _ = self.capturer.grab()
                        rabbit_after = self._detect_rabbit_template(frame2)
                        player_after = self._detect_player_template(frame2)
                        if rabbit_after is None or (player_after and math.hypot(
                                player_after[0] - rabbit_pos[0], player_after[1] - rabbit_pos[1]) < 80):
                            self.root.after(0, lambda: self._log("阶段C: 成功跳到兔子平台！任务完成，回到阶段A"))
                        else:
                            self.root.after(0, lambda: self._log("阶段C: 已跳向兔子，继续追踪"))
                            continue  # 没跳到，继续追
                        break

                    # 没看到兔子：检测所有前方可跳平台
                    from vision import _build_foreground_mask
                    fg_mask, _ = _build_foreground_mask(frame, self._get_vision_params() if hasattr(self, '_v_ui_top') else {})
                    all_platforms = self._detect_all_platforms(fg_mask, player)

                    if not all_platforms:
                        # 回退到白色圆圈检测
                        next_platform = self._detect_white_circle(frame)
                        if next_platform is None:
                            self.root.after(0, lambda: self._log("阶段C: 未检测到任何平台，切换手动。"))
                            self._enter_manual_mode("未检测到可跳平台")
                            if not self._wait_manual_resolution():
                                return
                            if self._manual_target is not None:
                                next_platform = self._manual_target
                                self._manual_target = None
                            else:
                                continue
                        target = next_platform
                    elif len(all_platforms) >= 2:
                        # 有多块平台可跳：跳到最远的那块
                        target = all_platforms[-1]
                        self.root.after(0, lambda n=len(all_platforms): self._log(
                            f"阶段C: 检测到{n}块平台，跳最远的"
                        ))
                    else:
                        # 只有一块平台：跳到那块
                        target = all_platforms[0]

                    # 计算距离和按压时间
                    dist = math.hypot(target[0] - player[0], target[1] - player[1])
                    press_ms = max(1, int(self._auto_jump_k * dist))

                    self.root.after(0, lambda d=dist, ms=press_ms: self._log(
                        f"阶段C: 距离={d:.0f}px → 按压{ms}ms"
                    ))

                    # 执行跳跃
                    tap_x = rect.left + int(round(float(tap_norm["x"]) * rect.width))
                    tap_y = rect.top + int(round(float(tap_norm["y"]) * rect.height))
                    self.input_backend.press(tap_x, tap_y, press_ms, hwnd=self.hwnd)

                    # 等待落地
                    time.sleep(1.0)

                # 阶段C结束（5步用完或兔子逃跑），回到阶段A
                self.root.after(0, lambda: self._log("阶段C 完成（兔子可能已逃跑），回到阶段A"))
                time.sleep(1.0)

        except Exception as e:
            self.root.after(0, lambda: self._log(f"自动跳跃异常: {e}"))
        finally:
            self._auto_jumping = False
            self._waiting_manual_target = False
            self.root.after(0, self._auto_jump_finished)

    def _detect_white_circle(self, frame: np.ndarray) -> tuple[int, int] | None:
        """检测下一平台的白色圆圈。"""
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        h, w = frame.shape[:2]
        params = self._get_vision_params() if hasattr(self, '_v_ui_top') else {}
        ui_top = int(h * params.get("ui_top_ratio", 0.08))

        white_mask = cv2.inRange(hsv, np.array([0, 0, 230], dtype=np.uint8),
                                 np.array([179, 40, 255], dtype=np.uint8))
        k_morph = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        white_mask = cv2.morphologyEx(white_mask, cv2.MORPH_OPEN, k_morph)
        white_mask[:ui_top, :] = 0

        contours, _ = cv2.findContours(white_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        next_platform = None
        best_area = 0
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < 150:
                continue
            perimeter = cv2.arcLength(cnt, True)
            if perimeter == 0:
                continue
            circularity = 4 * 3.14159 * area / (perimeter * perimeter)
            if circularity > 0.6 and area > best_area:
                M = cv2.moments(cnt)
                if M["m00"] > 0:
                    next_platform = (int(M["m10"] / M["m00"]), int(M["m01"] / M["m00"]))
                    best_area = area
        return next_platform

    def _enter_manual_mode(self, reason: str):
        """进入手动模式：等待用户在预览中点击目标点。"""
        self._waiting_manual_target = True
        self._manual_target = None
        self.root.after(0, lambda: self._auto_jump_status.config(
            text=f"手动模式: {reason}\n点击预览画面选择目标", fg="#ff007f"
        ))

    def _wait_manual_resolution(self) -> bool:
        """等待手动操作完成（用户点击了目标点或停止了自动跳跃）。超时60秒。"""
        deadline = time.time() + 60.0
        while self._auto_jumping and self._waiting_manual_target and time.time() < deadline:
            time.sleep(0.2)
        if not self._auto_jumping:
            return False
        self._waiting_manual_target = False
        return True

    def _auto_jump_finished(self):
        """自动跳跃结束后恢复 UI 状态。"""
        self.btn_auto_start.config(state="normal")
        self.btn_auto_stop.config(state="disabled")
        self._auto_jump_status.config(text="已停止", fg="#ffb300")
        self.canvas.unbind("<Button-1>")

    def _detect_rabbit_template(self, frame: np.ndarray) -> tuple[int, int] | None:
        """使用 rabbit.jpg 模板匹配检测织梦兔位置。返回兔子脚底中心坐标。"""
        if not hasattr(self, '_rabbit_template'):
            tpl_path = self.config_path.parent / "rabbit.jpg"
            if not tpl_path.exists():
                return None
            self._rabbit_template = cv2.imread(str(tpl_path))
            if self._rabbit_template is None:
                return None

        template = self._rabbit_template
        th, tw = template.shape[:2]

        if th > frame.shape[0] or tw > frame.shape[1]:
            return None

        result = cv2.matchTemplate(frame, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)

        if max_val < 0.6 or max_loc is None:
            return None

        # 返回兔子脚底中心
        feet_x = max_loc[0] + tw // 2
        feet_y = max_loc[1] + th
        return (feet_x, feet_y)

    def _on_close(self):
        self.preview_running = False
        self._auto_save()
        self.root.destroy()

    def _detect_player_template(self, frame: np.ndarray) -> tuple[int, int] | None:
        """使用 player.jpg 模板匹配检测玩家位置。返回玩家脚底中心坐标。

        性能优化：只用 scale=1.0 匹配（模板来自同分辨率截图），避免多尺度循环。
        """
        if not hasattr(self, '_player_template'):
            tpl_path = self.config_path.parent / "player.jpg"
            if not tpl_path.exists():
                return None
            self._player_template = cv2.imread(str(tpl_path))
            if self._player_template is None:
                return None

        template = self._player_template
        th, tw = template.shape[:2]

        if th > frame.shape[0] or tw > frame.shape[1]:
            return None

        result = cv2.matchTemplate(frame, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)

        if max_val < 0.6 or max_loc is None:
            return None

        # 返回玩家脚底中心（模板底部中心）
        feet_x = max_loc[0] + tw // 2
        feet_y = max_loc[1] + th
        return (feet_x, feet_y)

    def _toggle_auto_restart(self):
        self._auto_restart_enabled = self.auto_restart_var.get()
        state = "开启" if self._auto_restart_enabled else "关闭"
        self._log(f"自动再来一局: {state}")

    def _check_game_over(self, frame: np.ndarray, rect):
        """检测游戏结束画面，自动点击"再来一局"按钮。

        通过 OCR 检测画面中是否出现"再来一局"文字。
        检测到后点击用户设置的按钮位置。
        有 3 秒冷却防止重复点击。
        """
        # 冷却检查：3 秒内不重复检测
        now = time.time()
        if now - self._game_over_cooldown < 3.0:
            return

        # OCR 检测底部区域（再来一局按钮在底部）
        h, w = frame.shape[:2]
        roi = frame[int(h * 0.6):, :]

        try:
            from ocr import make_ocr_backend
            if not hasattr(self, '_ocr_backend'):
                self._ocr_backend = make_ocr_backend()
            text = self._ocr_backend.read_text(roi)
        except Exception:
            return

        if not text:
            return

        # 检测关键词
        if "再来一局" in text:
            self._game_over_cooldown = now
            self._log("检测到游戏结束，自动点击'再来一局'...")

            # 使用用户设置的按钮位置
            btn_x = float(self._restart_x_var.get())
            btn_y = float(self._restart_y_var.get())
            x = rect.left + int(btn_x * rect.width)
            y = rect.top + int(btn_y * rect.height)

            def do():
                if self.input_backend:
                    self.input_backend.press(x, y, 50, hwnd=self.hwnd)
                    self.root.after(0, lambda: self._log(f"已点击'再来一局'，等待2秒后重新开始..."))
                    time.sleep(2.0)  # 等待2秒让游戏重新加载

            threading.Thread(target=do, daemon=True).start()

    def _build_calibration_tab(self, parent: tk.Frame):
        """构建手动标定 Tab 页面。"""
        # 说明
        tk.Label(parent, text="输入若干组 (像素距离, 按压ms) 数据，自动拟合线性关系",
                 bg="#1e1e24", fg="#8a8b9c", font=("Microsoft YaHei", 9)).pack(padx=10, pady=(10, 5))

        # 输入区域
        input_frame = tk.Frame(parent, bg="#1e1e24")
        input_frame.pack(fill="x", padx=10, pady=5)

        tk.Label(input_frame, text="距离(px):", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).grid(row=0, column=0, padx=5, pady=3)
        self.calib_px_entry = tk.Entry(input_frame, width=10, font=("Consolas", 12),
                                       bg="#2a2b36", fg="#00ffcc", insertbackground="#00ffcc")
        self.calib_px_entry.grid(row=0, column=1, padx=5, pady=3)

        tk.Label(input_frame, text="按压(ms):", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).grid(row=0, column=2, padx=5, pady=3)
        self.calib_ms_entry = tk.Entry(input_frame, width=10, font=("Consolas", 12),
                                       bg="#2a2b36", fg="#00ffcc", insertbackground="#00ffcc")
        self.calib_ms_entry.grid(row=0, column=3, padx=5, pady=3)

        tk.Button(input_frame, text="添加", bg="#2a2b36", fg="#f3f3f6",
                  font=("Microsoft YaHei", 10), command=self._calib_add_sample
                  ).grid(row=0, column=4, padx=10, pady=3)

        # 回车添加
        self.calib_ms_entry.bind("<Return>", lambda e: self._calib_add_sample())

        # 数据表格
        table_frame = tk.Frame(parent, bg="#1e1e24")
        table_frame.pack(fill="both", expand=True, padx=10, pady=5)
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)

        style = ttk.Style()
        style.configure("Calib.Treeview", background="#2a2b36", foreground="#f3f3f6",
                        fieldbackground="#2a2b36", rowheight=24, font=("Consolas", 10))
        style.configure("Calib.Treeview.Heading", background="#343542", foreground="#f3f3f6",
                        font=("Microsoft YaHei", 10, "bold"))

        columns = ("idx", "px", "ms")
        self.calib_tree = ttk.Treeview(table_frame, columns=columns, show="headings",
                                       style="Calib.Treeview", height=8)
        self.calib_tree.grid(row=0, column=0, sticky="nsew")

        self.calib_tree.heading("idx", text="#")
        self.calib_tree.heading("px", text="距离(px)")
        self.calib_tree.heading("ms", text="按压(ms)")
        self.calib_tree.column("idx", width=40, anchor="center")
        self.calib_tree.column("px", width=100, anchor="center")
        self.calib_tree.column("ms", width=100, anchor="center")

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.calib_tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.calib_tree.configure(yscrollcommand=scrollbar.set)

        # 双击编辑
        self.calib_tree.bind("<Double-1>", self._calib_on_double_click)

        # 按钮行
        btn_frame = tk.Frame(parent, bg="#1e1e24")
        btn_frame.pack(fill="x", padx=10, pady=5)

        tk.Button(btn_frame, text="删除选中", bg="#2a2b36", fg="#f3f3f6",
                  font=("Microsoft YaHei", 10), command=self._calib_delete_selected
                  ).pack(side="left", padx=5)
        tk.Button(btn_frame, text="修改选中", bg="#2a2b36", fg="#f3f3f6",
                  font=("Microsoft YaHei", 10), command=self._calib_edit_selected
                  ).pack(side="left", padx=5)
        tk.Button(btn_frame, text="清空全部", bg="#2a2b36", fg="#f3f3f6",
                  font=("Microsoft YaHei", 10), command=self._calib_clear_all
                  ).pack(side="left", padx=5)
        tk.Button(btn_frame, text="计算拟合", bg="#00ffcc", fg="#1e1e24",
                  font=("Microsoft YaHei", 11, "bold"), command=self._calib_compute
                  ).pack(side="right", padx=5)

        # 结果显示
        result_frame = tk.LabelFrame(parent, text=" 拟合结果 ", bg="#1e1e24", fg="#00ffcc",
                                     font=("Microsoft YaHei", 11, "bold"), bd=2)
        result_frame.pack(fill="x", padx=10, pady=10)

        self.calib_result_label = tk.Label(
            result_frame, text="尚未计算（至少需要 2 组数据）",
            bg="#1e1e24", fg="#f3f3f6", font=("Consolas", 11), justify="left"
        )
        self.calib_result_label.pack(padx=10, pady=10, anchor="w")

        tk.Button(result_frame, text="保存到 config.yaml", bg="#2a2b36", fg="#f3f3f6",
                  font=("Microsoft YaHei", 10), command=self._calib_save
                  ).pack(padx=10, pady=(0, 10))

        # 内部数据
        self._calib_samples: list[tuple[float, float]] = []  # (px, ms)
        self._calib_k: float | None = None
        self._calib_b: float | None = None

        # 从存档恢复标定数据
        self._restore_calib_from_save()

    def _calib_add_sample(self):
        try:
            px = float(self.calib_px_entry.get().strip())
            ms = float(self.calib_ms_entry.get().strip())
        except ValueError:
            self._log("标定：请输入有效的数字")
            return

        if px <= 0 or ms <= 0:
            self._log("标定：距离和按压时长必须为正数")
            return

        self._calib_samples.append((px, ms))
        idx = len(self._calib_samples)
        self.calib_tree.insert("", tk.END, values=(idx, f"{px:.0f}", f"{ms:.0f}"))

        # 清空输入框，焦点回到 px
        self.calib_px_entry.delete(0, tk.END)
        self.calib_ms_entry.delete(0, tk.END)
        self.calib_px_entry.focus_set()

        self._log(f"标定：添加样本 #{idx} (距离={px:.0f}px, 按压={ms:.0f}ms)")

    def _calib_delete_selected(self):
        selected = self.calib_tree.selection()
        if not selected:
            return
        # 获取选中行的索引
        for item in selected:
            idx = self.calib_tree.index(item)
            self.calib_tree.delete(item)
            if 0 <= idx < len(self._calib_samples):
                self._calib_samples.pop(idx)
        # 重新编号
        for i, item in enumerate(self.calib_tree.get_children()):
            self.calib_tree.set(item, "idx", i + 1)

    def _calib_clear_all(self):
        self._calib_samples.clear()
        for item in self.calib_tree.get_children():
            self.calib_tree.delete(item)
        self.calib_result_label.config(text="尚未计算（至少需要 2 组数据）")
        self._calib_k = None
        self._calib_b = None
        self._log("标定：已清空所有样本")

    def _calib_edit_selected(self):
        """修改选中的标定样本（由双击触发）。"""
        selected = self.calib_tree.selection()
        if not selected:
            return
        item = selected[0]
        idx = self.calib_tree.index(item)
        if idx < 0 or idx >= len(self._calib_samples):
            return
        self._calib_inline_edit(item, idx)

    def _calib_on_double_click(self, event):
        """双击 Treeview 行，直接在单元格内编辑。"""
        item = self.calib_tree.identify_row(event.y)
        column = self.calib_tree.identify_column(event.x)
        if not item or not column:
            return

        idx = self.calib_tree.index(item)
        if idx < 0 or idx >= len(self._calib_samples):
            return

        # column: #1=idx, #2=px, #3=ms
        col_idx = int(column.replace("#", "")) - 1  # 0=idx, 1=px, 2=ms
        if col_idx == 0:
            return  # 序号列不可编辑

        # 获取单元格位置
        bbox = self.calib_tree.bbox(item, column)
        if not bbox:
            return
        x, y, w, h = bbox

        # 当前值
        old_px, old_ms = self._calib_samples[idx]
        current_val = f"{old_px:.0f}" if col_idx == 1 else f"{old_ms:.0f}"

        # 创建 Entry 覆盖在单元格上
        entry = tk.Entry(self.calib_tree, font=("Consolas", 10), bg="#2a2b36", fg="#00ffcc",
                         insertbackground="#00ffcc", justify="center")
        entry.place(x=x, y=y, width=w, height=h)
        entry.insert(0, current_val)
        entry.select_range(0, tk.END)
        entry.focus_set()

        def _commit(event=None):
            try:
                new_val = float(entry.get())
                if new_val <= 0:
                    raise ValueError
            except ValueError:
                entry.destroy()
                return

            if col_idx == 1:  # px
                self._calib_samples[idx] = (new_val, self._calib_samples[idx][1])
                self.calib_tree.set(item, "px", f"{new_val:.0f}")
            else:  # ms
                self._calib_samples[idx] = (self._calib_samples[idx][0], new_val)
                self.calib_tree.set(item, "ms", f"{new_val:.0f}")

            entry.destroy()

        def _cancel(event=None):
            entry.destroy()

        entry.bind("<Return>", _commit)
        entry.bind("<Escape>", _cancel)
        entry.bind("<FocusOut>", _commit)

    def _calib_inline_edit(self, item, idx):
        """备用：弹窗编辑（从修改选中按钮调用）。"""
        old_px, old_ms = self._calib_samples[idx]

        edit_win = tk.Toplevel(self.root)
        edit_win.title("修改标定样本")
        edit_win.geometry("300x150")
        edit_win.configure(bg="#1e1e24")
        edit_win.transient(self.root)
        edit_win.grab_set()

        tk.Label(edit_win, text="距离(px):", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).grid(row=0, column=0, padx=10, pady=10)
        px_var = tk.StringVar(value=f"{old_px:.0f}")
        px_entry = tk.Entry(edit_win, textvariable=px_var, width=10, font=("Consolas", 12),
                            bg="#2a2b36", fg="#00ffcc", insertbackground="#00ffcc")
        px_entry.grid(row=0, column=1, padx=10, pady=10)

        tk.Label(edit_win, text="按压(ms):", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).grid(row=1, column=0, padx=10, pady=10)
        ms_var = tk.StringVar(value=f"{old_ms:.0f}")
        ms_entry = tk.Entry(edit_win, textvariable=ms_var, width=10, font=("Consolas", 12),
                            bg="#2a2b36", fg="#00ffcc", insertbackground="#00ffcc")
        ms_entry.grid(row=1, column=1, padx=10, pady=10)

        def confirm():
            try:
                new_px = float(px_var.get())
                new_ms = float(ms_var.get())
            except ValueError:
                return
            if new_px <= 0 or new_ms <= 0:
                return
            self._calib_samples[idx] = (new_px, new_ms)
            self.calib_tree.set(item, "px", f"{new_px:.0f}")
            self.calib_tree.set(item, "ms", f"{new_ms:.0f}")
            self._log(f"标定：修改样本 #{idx+1} → ({new_px:.0f}px, {new_ms:.0f}ms)")
            edit_win.destroy()

        tk.Button(edit_win, text="确认", bg="#00ffcc", fg="#1e1e24",
                  font=("Microsoft YaHei", 10, "bold"), command=confirm
                  ).grid(row=2, column=0, columnspan=2, pady=10)
        px_entry.focus_set()

    def _calib_compute(self):
        if len(self._calib_samples) < 2:
            self._log("标定：至少需要 2 组数据才能拟合")
            return

        # 过原点线性拟合：ms = k * px（无截距，纯正比关系）
        # 0px 距离 = 0ms 按压，这是物理常识
        x = np.array([s[0] for s in self._calib_samples])
        y = np.array([s[1] for s in self._calib_samples])

        # 过原点最小二乘：k = sum(x*y) / sum(x*x)
        k = float(np.sum(x * y) / np.sum(x * x))

        # R²
        y_pred = k * x
        ss_res = np.sum((y - y_pred) ** 2)
        ss_tot = np.sum((y - np.mean(y)) ** 2)
        r_squared = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0

        self._calib_k = k
        self._calib_b = 0.0  # 无截距

        # 显示结果
        text = (
            f"ms = {k:.4f} * px\n"
            f"R² = {r_squared:.4f}\n"
            f"\n"
            f"即：跳 100px 需按 {k * 100:.0f}ms\n"
            f"    跳 200px 需按 {k * 200:.0f}ms\n"
            f"    跳 300px 需按 {k * 300:.0f}ms\n"
            f"    跳 400px 需按 {k * 400:.0f}ms\n"
            f"    跳 500px 需按 {k * 500:.0f}ms"
        )
        self.calib_result_label.config(text=text)
        self._log(f"标定拟合完成: ms = {k:.4f} * px, R²={r_squared:.4f}")

    def _calib_save(self):
        if self._calib_k is None or self._calib_b is None:
            self._log("标定：请先计算拟合结果")
            return

        import yaml
        with self.config_path.open("r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)

        cfg.setdefault("calibration", {})
        cfg["calibration"]["k"] = round(self._calib_k, 6)
        cfg["calibration"]["b"] = round(self._calib_b, 2)

        with self.config_path.open("w", encoding="utf-8") as f:
            yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False, sort_keys=False)

        self._log(f"标定参数已保存: k={self._calib_k:.6f}, b={self._calib_b:.2f}")

    def _build_vision_tab(self, parent: tk.Frame):
        """构建视觉调试 Tab：所有平台检测参数可实时调整。"""
        # 使用 Canvas + Scrollbar 实现滚动
        canvas_outer = tk.Canvas(parent, bg="#1e1e24", highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas_outer.yview)
        scroll_frame = tk.Frame(canvas_outer, bg="#1e1e24")

        scroll_frame.bind("<Configure>", lambda e: canvas_outer.configure(scrollregion=canvas_outer.bbox("all")))
        canvas_outer.create_window((0, 0), window=scroll_frame, anchor="nw")
        canvas_outer.configure(yscrollcommand=scrollbar.set)

        canvas_outer.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # 鼠标滚轮绑定
        def _on_mousewheel(event):
            canvas_outer.yview_scroll(int(-1 * (event.delta / 120)), "units")
        canvas_outer.bind_all("<MouseWheel>", _on_mousewheel)

        # --- ROI 遮蔽区域 ---
        roi_frame = tk.LabelFrame(scroll_frame, text=" ROI 遮蔽区域（排除 UI）", bg="#1e1e24", fg="#00ffcc",
                                  font=("Microsoft YaHei", 10, "bold"), bd=2)
        roi_frame.pack(fill="x", padx=5, pady=5)

        self._v_ui_top = self._make_slider(roi_frame, "矩形顶部", 0.0, 0.3, 0.08, "ui_top_ratio")
        self._v_ui_left_w = self._make_slider(roi_frame, "矩形宽度", 0.0, 0.4, 0.15, "ui_left_w_ratio")
        self._v_ui_left_h = self._make_slider(roi_frame, "矩形底部", 0.0, 0.6, 0.35, "ui_left_h_ratio")

        # --- 草地 HSV 范围 ---
        grass_frame = tk.LabelFrame(scroll_frame, text=" 草地背景 HSV 范围", bg="#1e1e24", fg="#00ffcc",
                                    font=("Microsoft YaHei", 10, "bold"), bd=2)
        grass_frame.pack(fill="x", padx=5, pady=5)

        self._v_grass_h_lo = self._make_slider(grass_frame, "H 下限", 0, 90, 30, "grass_h_lower", is_int=True)
        self._v_grass_h_hi = self._make_slider(grass_frame, "H 上限", 0, 90, 65, "grass_h_upper", is_int=True)
        self._v_grass_s_lo = self._make_slider(grass_frame, "S 下限", 0, 255, 30, "grass_s_lower", is_int=True)
        self._v_grass_s_hi = self._make_slider(grass_frame, "S 上限", 0, 255, 180, "grass_s_upper", is_int=True)
        self._v_grass_v_lo = self._make_slider(grass_frame, "V 下限", 0, 255, 80, "grass_v_lower", is_int=True)
        self._v_grass_v_hi = self._make_slider(grass_frame, "V 上限", 0, 255, 255, "grass_v_upper", is_int=True)

        # 颜色预览条：显示当前 HSV 范围对应的颜色
        preview_row = tk.Frame(grass_frame, bg="#1e1e24")
        preview_row.pack(fill="x", padx=10, pady=(5, 8))
        tk.Label(preview_row, text="颜色范围预览:", bg="#1e1e24", fg="#8a8b9c",
                 font=("Microsoft YaHei", 9)).pack(side="left", padx=(0, 10))
        self._grass_color_canvas = tk.Canvas(preview_row, height=24, bg="#0d0e15", highlightthickness=0)
        self._grass_color_canvas.pack(side="left", fill="x", expand=True)
        # 定时刷新颜色预览
        self._update_grass_color_preview()

        # --- 排除亮/暗 ---
        exclude_frame = tk.LabelFrame(scroll_frame, text=" 排除亮/暗像素", bg="#1e1e24", fg="#00ffcc",
                                      font=("Microsoft YaHei", 10, "bold"), bd=2)
        exclude_frame.pack(fill="x", padx=5, pady=5)

        self._v_bright_v = self._make_slider(exclude_frame, "亮度上限(排除>此值)", 150, 255, 230, "bright_v_threshold", is_int=True)
        self._v_bright_s = self._make_slider(exclude_frame, "亮区饱和度上限", 0, 100, 30, "bright_s_threshold", is_int=True)
        self._v_dark_v = self._make_slider(exclude_frame, "暗度下限(排除<此值)", 0, 100, 50, "dark_v_threshold", is_int=True)

        # --- 形态学参数 ---
        morph_frame = tk.LabelFrame(scroll_frame, text=" 形态学清理", bg="#1e1e24", fg="#00ffcc",
                                    font=("Microsoft YaHei", 10, "bold"), bd=2)
        morph_frame.pack(fill="x", padx=5, pady=5)

        self._v_open_k = self._make_slider(morph_frame, "开运算核大小", 1, 15, 7, "morph_open_k", is_int=True)
        self._v_close_k = self._make_slider(morph_frame, "闭运算核大小", 1, 15, 9, "morph_close_k", is_int=True)

        # --- 连通域过滤 ---
        blob_frame = tk.LabelFrame(scroll_frame, text=" 平台连通域过滤", bg="#1e1e24", fg="#00ffcc",
                                   font=("Microsoft YaHei", 10, "bold"), bd=2)
        blob_frame.pack(fill="x", padx=5, pady=5)

        self._v_min_area = self._make_slider(blob_frame, "最小面积(px²)", 500, 30000, 5000, "min_tile_area", is_int=True)
        self._v_max_area = self._make_slider(blob_frame, "最大面积(px²)", 20000, 200000, 80000, "max_tile_area", is_int=True)
        self._v_aspect_lo = self._make_slider(blob_frame, "宽高比下限", 0.1, 1.0, 0.4, "aspect_lo")
        self._v_aspect_hi = self._make_slider(blob_frame, "宽高比上限", 1.0, 5.0, 2.5, "aspect_hi")

        # --- 顶面提取 ---
        top_frame = tk.LabelFrame(scroll_frame, text=" 顶面提取", bg="#1e1e24", fg="#00ffcc",
                                  font=("Microsoft YaHei", 10, "bold"), bd=2)
        top_frame.pack(fill="x", padx=5, pady=5)

        self._v_top_ratio = self._make_slider(top_frame, "顶面高度比例", 0.3, 0.9, 0.55, "top_height_ratio")
        self._v_top_min_area = self._make_slider(top_frame, "顶面最小面积", 100, 5000, 1000, "top_min_area", is_int=True)

        # --- 显示模式 ---
        view_frame = tk.LabelFrame(scroll_frame, text=" 预览显示模式", bg="#1e1e24", fg="#00ffcc",
                                   font=("Microsoft YaHei", 10, "bold"), bd=2)
        view_frame.pack(fill="x", padx=5, pady=5)

        self._view_mode_var = tk.StringVar(value="annotated")
        modes = [("标注结果", "annotated"), ("前景Mask", "fg_mask"), ("草地Mask", "grass_mask"), ("原始画面", "raw")]
        for text, val in modes:
            ttk.Radiobutton(view_frame, text=text, variable=self._view_mode_var, value=val).pack(side="left", padx=10, pady=5)

        # 按钮行：还原默认 + 应用到配置
        btn_row = tk.Frame(scroll_frame, bg="#1e1e24")
        btn_row.pack(fill="x", padx=5, pady=10)

        tk.Button(btn_row, text="还原默认参数（ROI除外）", bg="#ff007f", fg="#ffffff",
                  font=("Microsoft YaHei", 10, "bold"), command=self._vision_reset_defaults
                  ).pack(side="left", padx=5)

        tk.Button(btn_row, text="应用参数到 config.yaml", bg="#00ffcc", fg="#1e1e24",
                  font=("Microsoft YaHei", 11, "bold"), command=self._vision_save_to_config
                  ).pack(side="right", padx=5)

    def _make_slider(self, parent, label: str, from_: float, to: float, default: float,
                     key: str, is_int: bool = False) -> tk.DoubleVar:
        """创建一个带标签的滑块，返回其变量。"""
        frame = tk.Frame(parent, bg="#1e1e24")
        frame.pack(fill="x", padx=10, pady=2)

        tk.Label(frame, text=label, bg="#1e1e24", fg="#f3f3f6", font=("Microsoft YaHei", 9),
                 width=18, anchor="w").pack(side="left")

        # 从存档或 config 恢复值
        saved_val = self._saved_data.get(f"vision_{key}", default)
        var = tk.DoubleVar(value=saved_val)

        resolution = 1 if is_int else 0.01
        slider = tk.Scale(frame, from_=from_, to=to, orient="horizontal", variable=var,
                          resolution=resolution, length=180, bg="#2a2b36", fg="#00ffcc",
                          troughcolor="#111216", highlightthickness=0, font=("Consolas", 8))
        slider.pack(side="left", padx=5, fill="x", expand=True)

        # 数值显示
        val_label = tk.Label(frame, textvariable=var, bg="#1e1e24", fg="#ffb300",
                             font=("Consolas", 9), width=8)
        val_label.pack(side="right")

        return var

    def _get_vision_params(self) -> dict:
        """从 GUI 滑块收集当前视觉参数。"""
        return {
            "ui_top_ratio": self._v_ui_top.get(),
            "ui_left_w_ratio": self._v_ui_left_w.get(),
            "ui_left_h_ratio": self._v_ui_left_h.get(),
            "grass_h_lower": int(self._v_grass_h_lo.get()),
            "grass_h_upper": int(self._v_grass_h_hi.get()),
            "grass_s_lower": int(self._v_grass_s_lo.get()),
            "grass_s_upper": int(self._v_grass_s_hi.get()),
            "grass_v_lower": int(self._v_grass_v_lo.get()),
            "grass_v_upper": int(self._v_grass_v_hi.get()),
            "bright_v_threshold": int(self._v_bright_v.get()),
            "bright_s_threshold": int(self._v_bright_s.get()),
            "dark_v_threshold": int(self._v_dark_v.get()),
            "morph_open_k": int(self._v_open_k.get()),
            "morph_close_k": int(self._v_close_k.get()),
            "min_tile_area": int(self._v_min_area.get()),
            "max_tile_area": int(self._v_max_area.get()),
            "aspect_lo": self._v_aspect_lo.get(),
            "aspect_hi": self._v_aspect_hi.get(),
            "top_height_ratio": self._v_top_ratio.get(),
            "top_min_area": int(self._v_top_min_area.get()),
        }

    def _vision_save_to_config(self):
        """将视觉调试参数保存到 config.yaml。"""
        import yaml
        params = self._get_vision_params()

        with self.config_path.open("r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)

        cfg.setdefault("vision", {})
        cfg["vision"].setdefault("tile_detect", {})
        cfg["vision"]["tile_detect"].update(params)

        with self.config_path.open("w", encoding="utf-8") as f:
            yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False, sort_keys=False)

        self._log("视觉参数已保存到 config.yaml")

    def _vision_reset_defaults(self):
        """还原视觉参数到默认值（ROI 除外）。"""
        defaults = {
            "grass_h_lower": 30, "grass_h_upper": 65,
            "grass_s_lower": 30, "grass_s_upper": 180,
            "grass_v_lower": 80, "grass_v_upper": 255,
            "bright_v_threshold": 230, "bright_s_threshold": 30,
            "dark_v_threshold": 50,
            "morph_open_k": 7, "morph_close_k": 9,
            "min_tile_area": 5000, "max_tile_area": 80000,
            "aspect_lo": 0.4, "aspect_hi": 2.5,
            "top_height_ratio": 0.55, "top_min_area": 1000,
        }
        self._v_grass_h_lo.set(defaults["grass_h_lower"])
        self._v_grass_h_hi.set(defaults["grass_h_upper"])
        self._v_grass_s_lo.set(defaults["grass_s_lower"])
        self._v_grass_s_hi.set(defaults["grass_s_upper"])
        self._v_grass_v_lo.set(defaults["grass_v_lower"])
        self._v_grass_v_hi.set(defaults["grass_v_upper"])
        self._v_bright_v.set(defaults["bright_v_threshold"])
        self._v_bright_s.set(defaults["bright_s_threshold"])
        self._v_dark_v.set(defaults["dark_v_threshold"])
        self._v_open_k.set(defaults["morph_open_k"])
        self._v_close_k.set(defaults["morph_close_k"])
        self._v_min_area.set(defaults["min_tile_area"])
        self._v_max_area.set(defaults["max_tile_area"])
        self._v_aspect_lo.set(defaults["aspect_lo"])
        self._v_aspect_hi.set(defaults["aspect_hi"])
        self._v_top_ratio.set(defaults["top_height_ratio"])
        self._v_top_min_area.set(defaults["top_min_area"])
        self._log("视觉参数已还原默认值（ROI 保持不变）")

    def _build_settings_tab(self, parent: tk.Frame):
        """构建设置 Tab 页面：再来一局按钮位置等。"""
        # 再来一局按钮位置设置
        restart_frame = tk.LabelFrame(parent, text=" '再来一局'按钮位置 ", bg="#1e1e24", fg="#00ffcc",
                                      font=("Microsoft YaHei", 11, "bold"), bd=2)
        restart_frame.pack(fill="x", padx=10, pady=10)

        tk.Label(restart_frame, text="设置游戏结束时'再来一局'按钮的归一化坐标 (0~1)",
                 bg="#1e1e24", fg="#8a8b9c", font=("Microsoft YaHei", 9)).pack(padx=10, pady=(5, 2))

        pos_frame = tk.Frame(restart_frame, bg="#1e1e24")
        pos_frame.pack(fill="x", padx=10, pady=5)

        tk.Label(pos_frame, text="X:", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).pack(side="left", padx=(0, 5))
        self._restart_x_var = tk.StringVar(value=str(self._saved_data.get("restart_x", 0.50)))
        tk.Entry(pos_frame, textvariable=self._restart_x_var, width=6,
                 font=("Consolas", 12), bg="#2a2b36", fg="#00ffcc",
                 insertbackground="#00ffcc").pack(side="left", padx=5)

        tk.Label(pos_frame, text="Y:", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).pack(side="left", padx=(20, 5))
        self._restart_y_var = tk.StringVar(value=str(self._saved_data.get("restart_y", 0.85)))
        tk.Entry(pos_frame, textvariable=self._restart_y_var, width=6,
                 font=("Consolas", 12), bg="#2a2b36", fg="#00ffcc",
                 insertbackground="#00ffcc").pack(side="left", padx=5)

        tk.Label(restart_frame,
                 text="提示：在预览画面中观察按钮位置，估算归一化坐标。\n"
                      "例如屏幕正中间=(0.50, 0.50)，底部中间=(0.50, 0.85)",
                 bg="#1e1e24", fg="#8a8b9c", font=("Microsoft YaHei", 9),
                 justify="left").pack(padx=10, pady=(2, 5))

        # 测试点击按钮
        tk.Button(restart_frame, text="测试点击此位置", bg="#2a2b36", fg="#f3f3f6",
                  font=("Microsoft YaHei", 10), command=self._test_restart_click
                  ).pack(padx=10, pady=(0, 10))

        # 点击预览画面选取位置
        tk.Label(restart_frame,
                 text="或者：在左侧预览画面上右键点击，自动填入该位置坐标",
                 bg="#1e1e24", fg="#ffb300", font=("Microsoft YaHei", 9)).pack(padx=10, pady=(0, 10))

        # 跳跃点触位置设置
        tap_frame = tk.LabelFrame(parent, text=" 跳跃点触位置 ", bg="#1e1e24", fg="#00ffcc",
                                  font=("Microsoft YaHei", 11, "bold"), bd=2)
        tap_frame.pack(fill="x", padx=10, pady=10)

        tap_pos_frame = tk.Frame(tap_frame, bg="#1e1e24")
        tap_pos_frame.pack(fill="x", padx=10, pady=5)

        tap_norm = self.cfg.get("input", {}).get("tap_point_norm", {"x": 0.5, "y": 0.62})
        tk.Label(tap_pos_frame, text="X:", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).pack(side="left", padx=(0, 5))
        self._tap_x_var = tk.StringVar(value=str(tap_norm.get("x", 0.5)))
        tk.Entry(tap_pos_frame, textvariable=self._tap_x_var, width=6,
                 font=("Consolas", 12), bg="#2a2b36", fg="#00ffcc",
                 insertbackground="#00ffcc").pack(side="left", padx=5)

        tk.Label(tap_pos_frame, text="Y:", bg="#1e1e24", fg="#f3f3f6",
                 font=("Microsoft YaHei", 10)).pack(side="left", padx=(20, 5))
        self._tap_y_var = tk.StringVar(value=str(tap_norm.get("y", 0.62)))
        tk.Entry(tap_pos_frame, textvariable=self._tap_y_var, width=6,
                 font=("Consolas", 12), bg="#2a2b36", fg="#00ffcc",
                 insertbackground="#00ffcc").pack(side="left", padx=5)

        tk.Label(tap_frame, text="跳跃时鼠标按下的位置（游戏中心偏下通常为 0.50, 0.62）",
                 bg="#1e1e24", fg="#8a8b9c", font=("Microsoft YaHei", 9)).pack(padx=10, pady=(2, 10))

        # 绑定预览画布右键点击
        self.canvas.bind("<Button-3>", self._on_canvas_right_click)

    def _test_restart_click(self):
        """测试点击'再来一局'按钮位置。"""
        if self.capturer is None or self.input_backend is None:
            self._log("请先选定窗口！")
            return
        try:
            btn_x = float(self._restart_x_var.get())
            btn_y = float(self._restart_y_var.get())
        except ValueError:
            self._log("坐标格式错误，请输入 0~1 之间的小数")
            return

        rect = self.capturer.rect()
        x = rect.left + int(btn_x * rect.width)
        y = rect.top + int(btn_y * rect.height)

        def do():
            self.input_backend.press(x, y, 50, hwnd=self.hwnd)
            self.root.after(0, lambda: self._log(f"测试点击 @ ({x},{y}) 归一化=({btn_x},{btn_y})"))

        threading.Thread(target=do, daemon=True).start()

    def _on_canvas_right_click(self, event):
        """右键点击预览画面：选定跳跃目标点，标出距离，自动填入按压时长（不自动跳）。"""
        if self.capturer is None or self.input_backend is None:
            return

        # 获取画布尺寸
        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        rect = self.capturer.rect()
        img_w, img_h = rect.width, rect.height

        # 考虑缩放和黑边
        scale = min(cw / img_w, ch / img_h, 1.0)
        rendered_w = int(img_w * scale)
        rendered_h = int(img_h * scale)
        offset_x = (cw - rendered_w) // 2
        offset_y = (ch - rendered_h) // 2

        # 转换为游戏画面像素坐标
        game_x = (event.x - offset_x) / max(scale, 0.001)
        game_y = (event.y - offset_y) / max(scale, 0.001)

        if game_x < 0 or game_x >= img_w or game_y < 0 or game_y >= img_h:
            return

        game_x, game_y = int(game_x), int(game_y)

        # 如果当前在设置Tab，只填入再来一局坐标
        try:
            current_tab = self.notebook.index(self.notebook.select())
            if current_tab == 3:  # 设置Tab
                nx = game_x / max(img_w, 1)
                ny = game_y / max(img_h, 1)
                self._restart_x_var.set(f"{nx:.2f}")
                self._restart_y_var.set(f"{ny:.2f}")
                self._log(f"设置'再来一局'位置: ({nx:.2f}, {ny:.2f})")
                return
        except Exception:
            pass

        # 设置为手动跳跃目标点
        self._manual_target = (game_x, game_y)
        self._waiting_manual_target = False  # 解除自动模式等待

        # 检测玩家位置，计算距离，自动填入ms
        k = self._calib_k
        if k is None:
            calib = self.cfg.get("calibration", {})
            k = calib.get("k")

        frame, _ = self.capturer.grab()
        player = self._detect_player_template(frame)

        if player and k and k > 0:
            dist = math.hypot(game_x - player[0], game_y - player[1])
            press_ms = max(1, int(k * dist))
            # 自动填入按压时长输入框
            self.ms_var.set(str(press_ms))
            self._log(f"目标({game_x},{game_y}) 距离={dist:.0f}px → 自动填入{press_ms}ms（点击'确认跳跃'执行）")
            # 记录目标点用于预览标注
            self._right_click_target = (game_x, game_y, dist, press_ms)
        elif player:
            dist = math.hypot(game_x - player[0], game_y - player[1])
            self._log(f"目标({game_x},{game_y}) 距离={dist:.0f}px（无标定参数，请手动输入ms）")
            self._right_click_target = (game_x, game_y, dist, None)
        else:
            self._log(f"目标({game_x},{game_y})（未检测到玩家，无法计算距离）")
            self._right_click_target = (game_x, game_y, None, None)

    def _update_grass_color_preview(self):
        """定时刷新草地 HSV 颜色预览条。"""
        try:
            h_lo = int(self._v_grass_h_lo.get())
            h_hi = int(self._v_grass_h_hi.get())
            s_lo = int(self._v_grass_s_lo.get())
            s_hi = int(self._v_grass_s_hi.get())
            v_lo = int(self._v_grass_v_lo.get())
            v_hi = int(self._v_grass_v_hi.get())

            canvas = self._grass_color_canvas
            cw = canvas.winfo_width()
            if cw < 10:
                cw = 200
            ch = 24

            # 生成颜色渐变条：H 从 h_lo 到 h_hi，S/V 取中间值
            s_mid = (s_lo + s_hi) // 2
            v_mid = (v_lo + v_hi) // 2

            # 创建 1xN 的 HSV 图像，H 从 lo 到 hi 渐变
            n_steps = min(cw, 100)
            hsv_strip = np.zeros((1, n_steps, 3), dtype=np.uint8)
            for i in range(n_steps):
                h_val = h_lo + (h_hi - h_lo) * i // max(n_steps - 1, 1)
                hsv_strip[0, i] = [h_val, s_mid, v_mid]

            bgr_strip = cv2.cvtColor(hsv_strip, cv2.COLOR_HSV2BGR)
            rgb_strip = cv2.cvtColor(bgr_strip, cv2.COLOR_BGR2RGB)

            # 绘制到 canvas
            canvas.delete("all")
            for i in range(n_steps):
                r, g, b = int(rgb_strip[0, i, 0]), int(rgb_strip[0, i, 1]), int(rgb_strip[0, i, 2])
                color = f"#{r:02x}{g:02x}{b:02x}"
                x0 = int(i * cw / n_steps)
                x1 = int((i + 1) * cw / n_steps)
                canvas.create_rectangle(x0, 0, x1, ch, fill=color, outline="")

            # 在两端标注下限/上限颜色的 hex 值
            r0, g0, b0 = int(rgb_strip[0, 0, 0]), int(rgb_strip[0, 0, 1]), int(rgb_strip[0, 0, 2])
            r1, g1, b1 = int(rgb_strip[0, -1, 0]), int(rgb_strip[0, -1, 1]), int(rgb_strip[0, -1, 2])
            canvas.create_text(4, ch // 2, text=f"#{r0:02X}{g0:02X}{b0:02X}",
                               anchor="w", fill="#ffffff", font=("Consolas", 8))
            canvas.create_text(cw - 4, ch // 2, text=f"#{r1:02X}{g1:02X}{b1:02X}",
                               anchor="e", fill="#ffffff", font=("Consolas", 8))
        except Exception:
            pass

        # 每 500ms 刷新一次
        self.root.after(500, self._update_grass_color_preview)

    # ------------------------------------------------------------------
    # 持久化存档（自动保存/加载）
    # ------------------------------------------------------------------
    def _load_save(self) -> dict:
        """加载 gui_save.json 存档。"""
        import json
        if self._save_file.exists():
            try:
                with self._save_file.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _auto_save(self):
        """自动保存所有 GUI 状态到 gui_save.json。"""
        import json
        data = {
            "restart_x": float(self._restart_x_var.get()) if hasattr(self, '_restart_x_var') else 0.5,
            "restart_y": float(self._restart_y_var.get()) if hasattr(self, '_restart_y_var') else 0.85,
            "calib_samples": self._calib_samples,
            "calib_k": self._calib_k,
            "calib_b": self._calib_b,
            "auto_restart": self._auto_restart_enabled,
        }
        # 保存视觉调试参数
        if hasattr(self, '_v_ui_top'):
            params = self._get_vision_params()
            for k, v in params.items():
                data[f"vision_{k}"] = v
        try:
            with self._save_file.open("w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _restore_calib_from_save(self):
        """从存档恢复标定样本数据到表格。"""
        samples = self._saved_data.get("calib_samples", [])
        k = self._saved_data.get("calib_k")
        b = self._saved_data.get("calib_b")

        for px, ms in samples:
            self._calib_samples.append((px, ms))
            idx = len(self._calib_samples)
            self.calib_tree.insert("", tk.END, values=(idx, f"{px:.0f}", f"{ms:.0f}"))

        if k is not None and b is not None:
            self._calib_k = k
            self._calib_b = b
            self.calib_result_label.config(
                text=f"ms = {k:.4f} * px + {b:.1f}\n"
                     f"（从存档恢复）"
            )

        # 恢复自动重开状态
        auto_restart = self._saved_data.get("auto_restart", True)
        self._auto_restart_enabled = auto_restart
        if hasattr(self, 'auto_restart_var'):
            self.auto_restart_var.set(auto_restart)


def launch_gui(config_path: Path):
    """启动 GUI。"""
    root = tk.Tk()
    app = ControlPanel(root, config_path)
    root.mainloop()
