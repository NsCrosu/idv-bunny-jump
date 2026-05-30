"""画面捕获模块。

提供两种截图后端：
1. DXCam (WGC) - 默认，基于 Windows Graphics Capture，高性能，不受遮挡影响
2. PrintWindow - 备选，Win32 API 直接从窗口句柄抓取

同时提供窗口枚举和选择功能。
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass

import numpy as np

try:
    import win32con
    import win32gui
    import win32ui
except ImportError as e:
    raise ImportError("需要 pywin32：pip install pywin32") from e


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
        return (
            self.left + int(round(nx * self.width)),
            self.top + int(round(ny * self.height)),
        )


# ------------------------------------------------------------------
# 窗口枚举与选择
# ------------------------------------------------------------------
def list_windows() -> list[dict]:
    """列出所有可见窗口，返回 [{hwnd, title, class_name, width, height}]。"""
    results: list[dict] = []

    def _cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title.strip():
                try:
                    class_name = win32gui.GetClassName(hwnd)
                    l, t, r, b = win32gui.GetClientRect(hwnd)
                    w, h = r - l, b - t
                except Exception:
                    class_name = ""
                    w, h = 0, 0
                results.append({
                    "hwnd": hwnd,
                    "title": title,
                    "class_name": class_name,
                    "width": w,
                    "height": h,
                })
        return True

    win32gui.EnumWindows(_cb, None)
    results.sort(key=lambda x: x["width"] * x["height"], reverse=True)
    return results


def get_client_rect(hwnd: int, margin: dict | None = None) -> WindowRect:
    l, t, r, b = win32gui.GetClientRect(hwnd)
    sx, sy = win32gui.ClientToScreen(hwnd, (l, t))
    width, height = r - l, b - t

    m = margin or {}
    ml, mt = int(m.get("left", 0)), int(m.get("top", 0))
    mr, mb = int(m.get("right", 0)), int(m.get("bottom", 0))
    return WindowRect(sx + ml, sy + mt, max(1, width - ml - mr), max(1, height - mt - mb))


# ------------------------------------------------------------------
# 截图后端：DXCam (WGC)
# ------------------------------------------------------------------
class DXCamCapturer:
    """基于 DXCam (Windows Graphics Capture) 的截图后端。

    高性能，不受窗口遮挡影响（通过屏幕区域截取）。
    """

    def __init__(self, hwnd: int, margin: dict | None = None):
        import dxcam
        self.hwnd = hwnd
        self.margin = margin
        self._cam = dxcam.create(output_color="BGR")

    def rect(self) -> WindowRect:
        return get_client_rect(self.hwnd, self.margin)

    def grab(self) -> tuple[np.ndarray, WindowRect]:
        rc = self.rect()
        region = (rc.left, rc.top, rc.right, rc.bottom)
        frame = self._cam.grab(region=region)
        if frame is None:
            # DXCam 偶尔返回 None（帧未就绪），重试
            import time
            time.sleep(0.02)
            frame = self._cam.grab(region=region)
        if frame is None:
            raise RuntimeError("DXCam 截图失败：未获取到帧。")
        return np.ascontiguousarray(frame), rc

    def grab_roi(self, roi_norm: dict) -> np.ndarray:
        img, _ = self.grab()
        h, w = img.shape[:2]
        x = int(roi_norm["x"] * w)
        y = int(roi_norm["y"] * h)
        rw = int(roi_norm["w"] * w)
        rh = int(roi_norm["h"] * h)
        return img[max(0, y):min(h, y + rh), max(0, x):min(w, x + rw)].copy()


# ------------------------------------------------------------------
# 截图后端：PrintWindow
# ------------------------------------------------------------------
class PrintWindowCapturer:
    """基于 Win32 PrintWindow API 的截图后端。

    直接从窗口句柄抓取，不受遮挡影响。
    """

    def __init__(self, hwnd: int, margin: dict | None = None):
        self.hwnd = hwnd
        self.margin = margin

    def rect(self) -> WindowRect:
        return get_client_rect(self.hwnd, self.margin)

    def grab(self) -> tuple[np.ndarray, WindowRect]:
        rc = self.rect()
        w, h = rc.width, rc.height

        hwnd_dc = win32gui.GetWindowDC(self.hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()

        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bitmap)

        PW_CLIENTONLY = 0x1
        PW_RENDERFULLCONTENT = 0x2
        ctypes.windll.user32.PrintWindow(
            self.hwnd, save_dc.GetSafeHdc(), PW_CLIENTONLY | PW_RENDERFULLCONTENT
        )

        bmp_info = bitmap.GetInfo()
        bmp_bits = bitmap.GetBitmapBits(True)
        img = np.frombuffer(bmp_bits, dtype=np.uint8).reshape(
            bmp_info["bmHeight"], bmp_info["bmWidth"], 4
        )

        save_dc.DeleteDC()
        mfc_dc.DeleteDC()
        win32gui.ReleaseDC(self.hwnd, hwnd_dc)
        win32gui.DeleteObject(bitmap.GetHandle())

        return np.ascontiguousarray(img[:, :, :3]), rc

    def grab_roi(self, roi_norm: dict) -> np.ndarray:
        img, _ = self.grab()
        h, w = img.shape[:2]
        x = int(roi_norm["x"] * w)
        y = int(roi_norm["y"] * h)
        rw = int(roi_norm["w"] * w)
        rh = int(roi_norm["h"] * h)
        return img[max(0, y):min(h, y + rh), max(0, x):min(w, x + rw)].copy()


# ------------------------------------------------------------------
# 统一接口
# ------------------------------------------------------------------
# 兼容旧代码的类型别名
ScreenCapturer = DXCamCapturer


def make_capturer(hwnd: int, margin: dict | None = None, backend: str = "dxcam"):
    """创建截图后端。

    backend:
      - "dxcam" (默认): Windows Graphics Capture，高性能
      - "printwindow": Win32 PrintWindow API，兼容性好
    """
    backend = backend.lower()
    if backend == "dxcam":
        try:
            return DXCamCapturer(hwnd, margin)
        except Exception:
            # DXCam 不可用时回退到 PrintWindow
            return PrintWindowCapturer(hwnd, margin)
    elif backend == "printwindow":
        return PrintWindowCapturer(hwnd, margin)
    else:
        raise ValueError(f"未知截图后端: {backend}")
