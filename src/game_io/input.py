"""输入后端：模拟鼠标长按。

提供两种后端：
1. SendMsg-CursorPos (默认): SetCursorPos 移动真实光标 + SendInput 点击
2. SendMsg-WindowPos (备选): PostMessage 发送窗口坐标消息（不移动光标，后台可用）
"""

from __future__ import annotations

import abc
import ctypes
import random
import time
from ctypes import wintypes

import win32api
import win32con
import win32gui

_user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_MOUSE = 0
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004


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


def _send_mouse(flags: int) -> None:
    inp = _INPUT(
        type=INPUT_MOUSE,
        u=_INPUT._U(
            mi=_MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=None)
        ),
    )
    _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _precise_sleep(duration_s: float) -> None:
    """高精度等待：先粗睡省 CPU，最后 2ms 自旋逼近。"""
    if duration_s <= 0:
        return
    end = time.perf_counter() + duration_s
    coarse = duration_s - 0.002
    if coarse > 0:
        time.sleep(coarse)
    while time.perf_counter() < end:
        pass


class InputBackend(abc.ABC):
    """输入后端统一接口。"""

    @abc.abstractmethod
    def press(self, x: int, y: int, hold_ms: int, hwnd: int | None = None) -> float:
        """在 (x,y) 按下并保持 hold_ms 毫秒后抬起。返回实际按压时长(ms)。

        x, y: 屏幕绝对像素坐标
        hwnd: 目标窗口句柄（SendMsg-WindowPos 需要）
        """
        raise NotImplementedError


class CursorPosBackend(InputBackend):
    """SendMsg-CursorPos: SetCursorPos 移动真实光标 + SendInput 点击。

    优点：游戏兼容性最好，大多数游戏都能响应
    缺点：会移动鼠标光标，操作期间不能动鼠标
    """

    def press(self, x: int, y: int, hold_ms: int, hwnd: int | None = None) -> float:
        _user32.SetCursorPos(x, y)
        _precise_sleep(0.005)

        t0 = time.perf_counter()
        _send_mouse(MOUSEEVENTF_LEFTDOWN)
        _precise_sleep(hold_ms / 1000.0)
        _send_mouse(MOUSEEVENTF_LEFTUP)
        return (time.perf_counter() - t0) * 1000.0


class WindowPosBackend(InputBackend):
    """SendMsg-WindowPos: PostMessage 发送窗口客户区坐标消息。

    优点：不移动光标，可后台操作
    缺点：部分游戏不响应 PostMessage（使用 Raw Input 的游戏）
    """

    def press(self, x: int, y: int, hold_ms: int, hwnd: int | None = None) -> float:
        if hwnd is None:
            raise ValueError("WindowPosBackend 需要 hwnd 参数。")

        # 屏幕坐标转窗口客户区坐标
        client_x, client_y = win32gui.ScreenToClient(hwnd, (x, y))
        lparam = win32api.MAKELONG(client_x, client_y)

        t0 = time.perf_counter()
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        _precise_sleep(hold_ms / 1000.0)
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        return (time.perf_counter() - t0) * 1000.0


def make_input_backend(name: str) -> InputBackend:
    """创建输入后端。

    可选值：
    - "cursor_pos" (默认): SetCursorPos + SendInput
    - "window_pos": PostMessage 窗口坐标消息
    """
    name = (name or "cursor_pos").lower().replace("-", "_").replace(" ", "_")
    if name in ("cursor_pos", "sendmsg_cursorpos", "win32", "win32_cursor"):
        return CursorPosBackend()
    if name in ("window_pos", "sendmsg_windowpos", "postmessage"):
        return WindowPosBackend()
    raise ValueError(f"未知输入后端: {name}。可选: cursor_pos, window_pos")
