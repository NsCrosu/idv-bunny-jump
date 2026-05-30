"""画面捕获：定位目标窗口并用 mss 高速截取客户区。

为什么用前台 mss 而非 PrintWindow 后台抓图：
模拟器/游戏多走 DirectX/OpenGL 渲染，PrintWindow 在后台常返回黑屏，
前台 + mss 截屏幕区域最稳定。代价是窗口需在前台可见。

返回 BGR 的 numpy 数组（OpenCV 约定），并提供归一化坐标 -> 屏幕像素的换算，
配置里所有坐标都用 0~1 归一化，避免分辨率写死。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

try:
    import win32con
    import win32gui
except ImportError as e:  # 给出清晰的安装提示
    raise ImportError("需要 pywin32：pip install pywin32") from e

try:
    import mss
except ImportError as e:
    raise ImportError("需要 mss：pip install mss") from e


@dataclass
class WindowRect:
    """窗口客户区在屏幕上的绝对像素矩形。"""

    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def norm_to_screen(self, nx: float, ny: float) -> tuple[int, int]:
        """归一化客户区坐标 (0~1) -> 屏幕绝对像素。"""
        return (
            self.left + int(round(nx * self.width)),
            self.top + int(round(ny * self.height)),
        )


def find_window(title_keyword: str) -> int:
    """按标题子串（不区分大小写）查找顶层窗口句柄，返回 HWND。找不到抛错。"""
    keyword = title_keyword.lower()
    matches: list[tuple[int, str]] = []

    def _cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title and keyword in title.lower():
                matches.append((hwnd, title))
        return True

    win32gui.EnumWindows(_cb, None)
    if not matches:
        raise RuntimeError(f"未找到标题包含 '{title_keyword}' 的窗口，请确认游戏已打开。")
    # 取第一个匹配（通常唯一）
    return matches[0][0]


def get_client_rect(hwnd: int, margin: dict | None = None) -> WindowRect:
    """获取窗口客户区在屏幕上的绝对矩形，并扣除 margin（去模拟器边框）。"""
    # 客户区相对窗口的尺寸
    l, t, r, b = win32gui.GetClientRect(hwnd)
    # 客户区左上角转屏幕坐标
    sx, sy = win32gui.ClientToScreen(hwnd, (l, t))
    width, height = r - l, b - t

    m = margin or {}
    ml, mt = int(m.get("left", 0)), int(m.get("top", 0))
    mr, mb = int(m.get("right", 0)), int(m.get("bottom", 0))
    return WindowRect(
        left=sx + ml,
        top=sy + mt,
        width=max(1, width - ml - mr),
        height=max(1, height - mt - mb),
    )


def bring_to_front(hwnd: int) -> None:
    """把窗口还原并置于前台。"""
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        # SetForegroundWindow 在某些焦点策略下会失败，非致命
        pass


class ScreenCapturer:
    """对单个窗口的客户区进行重复截图。"""

    def __init__(self, title_keyword: str, margin: dict | None = None,
                 to_front: bool = True):
        self.hwnd = find_window(title_keyword)
        self.margin = margin
        self.to_front = to_front
        self._sct = mss.mss()
        if to_front:
            bring_to_front(self.hwnd)

    def rect(self) -> WindowRect:
        """每次重新读取，兼容窗口被移动/缩放。"""
        return get_client_rect(self.hwnd, self.margin)

    def grab(self) -> tuple[np.ndarray, WindowRect]:
        """截取当前客户区，返回 (BGR ndarray, WindowRect)。"""
        rc = self.rect()
        region = {
            "left": rc.left,
            "top": rc.top,
            "width": rc.width,
            "height": rc.height,
        }
        raw = self._sct.grab(region)
        # mss 返回 BGRA；转 BGR 供 OpenCV 使用
        img = np.asarray(raw)[:, :, :3]
        return np.ascontiguousarray(img), rc

    def grab_roi(self, roi_norm: dict) -> np.ndarray:
        """按归一化 ROI {x,y,w,h} 截取子区域（BGR）。"""
        img, rc = self.grab()
        h, w = img.shape[:2]
        x = int(roi_norm["x"] * w)
        y = int(roi_norm["y"] * h)
        rw = int(roi_norm["w"] * w)
        rh = int(roi_norm["h"] * h)
        x2 = min(w, x + rw)
        y2 = min(h, y + rh)
        return img[max(0, y):y2, max(0, x):x2].copy()
