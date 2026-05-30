"""输入后端：模拟鼠标长按。

跳跃距离由“按下保持的毫秒数”决定，因此长按计时精度是核心。
本模块用 Win32 SendInput（绝对坐标）+ time.perf_counter 自旋等待，
把计时误差控制在毫秒级（远优于 time.sleep 的系统调度抖动）。

抽象出 InputBackend 接口，便于后续切换到 ADB（纯模拟器/真机）。
"""

from __future__ import annotations

import abc
import ctypes
import random
import time
from ctypes import wintypes

# ------------------------------------------------------------------
# Win32 SendInput 结构体定义
# ------------------------------------------------------------------
_user32 = ctypes.WinDLL("user32", use_last_error=True)

# 绝对坐标基于 65535 的虚拟桌面坐标系
_ABS = 0xFFFF

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000
SM_CXSCREEN = 0
SM_CYSCREEN = 1


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def _send_mouse(flags: int, x_abs: int = 0, y_abs: int = 0) -> None:
    inp = _INPUT(
        type=INPUT_MOUSE,
        u=_INPUT._U(
            mi=_MOUSEINPUT(
                dx=x_abs,
                dy=y_abs,
                mouseData=0,
                dwFlags=flags,
                time=0,
                dwExtraInfo=None,
            )
        ),
    )
    n = _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
    if n != 1:
        raise ctypes.WinError(ctypes.get_last_error())


def _to_absolute(screen_x: int, screen_y: int) -> tuple[int, int]:
    """屏幕像素坐标 -> SendInput 绝对坐标 (0..65535)。"""
    sw = _user32.GetSystemMetrics(SM_CXSCREEN)
    sh = _user32.GetSystemMetrics(SM_CYSCREEN)
    ax = int(screen_x * _ABS / max(sw - 1, 1))
    ay = int(screen_y * _ABS / max(sh - 1, 1))
    return ax, ay


def _precise_sleep(duration_s: float) -> None:
    """高精度等待：先粗睡省 CPU，最后 2ms 自旋逼近，误差通常 <1ms。"""
    if duration_s <= 0:
        return
    end = time.perf_counter() + duration_s
    coarse = duration_s - 0.002
    if coarse > 0:
        time.sleep(coarse)
    while time.perf_counter() < end:
        pass


# ------------------------------------------------------------------
# 抽象接口
# ------------------------------------------------------------------
class InputBackend(abc.ABC):
    """所有输入后端的统一接口。坐标均为“屏幕绝对像素”。"""

    @abc.abstractmethod
    def press(self, x: int, y: int, hold_ms: int, jitter_px: int = 0) -> float:
        """在 (x,y) 按下并保持 hold_ms 毫秒后抬起。

        返回：实际按住的毫秒数（用于标定误差核对）。
        """
        raise NotImplementedError


class Win32MouseBackend(InputBackend):
    """Win32 SendInput 鼠标后端。"""

    def press(self, x: int, y: int, hold_ms: int, jitter_px: int = 0) -> float:
        ax, ay = _to_absolute(x, y)
        # 先移动到目标点
        _send_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, ax, ay)
        _precise_sleep(0.004)  # 让窗口接收 move

        t0 = time.perf_counter()
        _send_mouse(MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_ABSOLUTE, ax, ay)

        # 长按期间可选抖动（反检测）；保持总时长不变
        if jitter_px > 0:
            steps = max(1, hold_ms // 16)  # 约每帧抖一次
            per = (hold_ms / 1000.0) / steps
            for _ in range(steps):
                jx = x + random.randint(-jitter_px, jitter_px)
                jy = y + random.randint(-jitter_px, jitter_px)
                jax, jay = _to_absolute(jx, jy)
                _send_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, jax, jay)
                _precise_sleep(per)
        else:
            _precise_sleep(hold_ms / 1000.0)

        _send_mouse(MOUSEEVENTF_LEFTUP | MOUSEEVENTF_ABSOLUTE, ax, ay)
        actual_ms = (time.perf_counter() - t0) * 1000.0
        return actual_ms


def make_input_backend(name: str) -> InputBackend:
    name = (name or "win32").lower()
    if name == "win32":
        return Win32MouseBackend()
    if name == "adb":
        raise NotImplementedError(
            "ADB 后端尚未实现。当前选定 PC 客户端，使用 win32。"
            "若改用纯模拟器/真机，可在此补充 AdbBackend（adb shell input swipe）。"
        )
    raise ValueError(f"未知输入后端: {name}")
