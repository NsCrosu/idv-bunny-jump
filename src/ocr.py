"""OCR 后端接口：识别顶部文字（“织梦兔出现啦 / 步数剩余：X”）。

适配 PaddleOCR（推荐）或 pytesseract（轻量）。两者择一安装即可，
通过 make_ocr_backend 自动选用已安装者。
"""

from __future__ import annotations

import abc
import re

import numpy as np


class OCRBackend(abc.ABC):
    @abc.abstractmethod
    def read_text(self, bgr_image: np.ndarray) -> str:
        """对图像做 OCR，返回拼接后的全部文本（去空格）。"""
        raise NotImplementedError


class PaddleOCRBackend(OCRBackend):
    def __init__(self) -> None:
        import os
        import sys
        import logging as _logging
        from paddleocr import PaddleOCR  # 延迟导入

        # 抑制所有日志
        os.environ["FLAGS_log_level"] = "3"
        os.environ["GLOG_minloglevel"] = "3"
        os.environ["FLAGS_logtostderr"] = "0"
        _logging.disable(_logging.CRITICAL)

        # 重定向 fd 2 (C层 stderr)
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        old_fd = os.dup(2)
        os.dup2(devnull_fd, 2)

        _old_stderr = sys.stderr
        sys.stderr = open(os.devnull, "w")
        try:
            self._ocr = PaddleOCR(lang="ch", show_log=False, use_angle_cls=False)
        except TypeError:
            self._ocr = PaddleOCR(lang="ch", show_log=False)
        finally:
            sys.stderr.close()
            sys.stderr = _old_stderr
            os.dup2(old_fd, 2)
            os.close(old_fd)
            os.close(devnull_fd)

        _logging.disable(_logging.NOTSET)

        # 永久禁用 ppocr logger 的所有 handler
        ppocr_logger = _logging.getLogger("ppocr")
        ppocr_logger.handlers = [_logging.NullHandler()]
        ppocr_logger.propagate = False
        ppocr_logger.setLevel(_logging.CRITICAL)

    def read_text(self, bgr_image: np.ndarray) -> str:
        import os, logging as _logging
        # 每次调用抑制 fd 2 + logging
        _logging.disable(_logging.CRITICAL)
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        old_fd = os.dup(2)
        os.dup2(devnull_fd, 2)
        try:
            result = self._ocr.ocr(bgr_image)
        finally:
            os.dup2(old_fd, 2)
            os.close(old_fd)
            os.close(devnull_fd)
            _logging.disable(_logging.NOTSET)
        if not result or not result[0]:
            return ""
        parts = [line[1][0] for line in result[0]]
        return "".join(parts).replace(" ", "")


class TesseractBackend(OCRBackend):
    def __init__(self) -> None:
        import pytesseract  # 延迟导入

        self._pt = pytesseract

    def read_text(self, bgr_image: np.ndarray) -> str:
        import cv2

        gray = cv2.cvtColor(bgr_image, cv2.COLOR_BGR2GRAY)
        # 简单二值化提升中文识别
        _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        text = self._pt.image_to_string(th, lang="chi_sim")
        return text.replace(" ", "").replace("\n", "")


def make_ocr_backend() -> OCRBackend:
    """优先 PaddleOCR，回退 pytesseract，都没有则抛出清晰提示。"""
    try:
        return PaddleOCRBackend()
    except Exception:
        pass
    try:
        return TesseractBackend()
    except Exception as e:
        raise RuntimeError(
            "未检测到可用 OCR。请安装其一：\n"
            "  pip install paddlepaddle paddleocr   （推荐）\n"
            "  或安装 Tesseract 程序 + pip install pytesseract"
        ) from e


def parse_steps_remaining(text: str, keyword: str = "步数剩余") -> int | None:
    """从 OCR 文本里抽取“步数剩余：X”的 X。找不到返回 None。"""
    if keyword not in text:
        return None
    # 匹配关键字后面的第一个整数（容忍中英文冒号/全角数字暂不处理）
    m = re.search(rf"{re.escape(keyword)}\D*(\d+)", text)
    if m:
        return int(m.group(1))
    return None
