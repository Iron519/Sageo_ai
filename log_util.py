#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
log_util.py —— 统一日志模块

各脚本调用 `get_logger("脚本名")` 即可：
  * 每个脚本一个文件：logs/<脚本名>.log
  * 按大小轮转（1MB × 4 份），不会无限增长
  * 控制台只打印消息本身（干净），文件里带时间/级别/位置

用法：
    import log_util
    log = log_util.get_logger("wechat_crop")
    log.info("开始")
    log.error("出错了: %s", err)
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler

LOG_DIR = "logs"
MAX_BYTES = 1_000_000        # 单文件 1MB
BACKUP_COUNT = 3             # 保留 3 份历史

_FILE_FMT = logging.Formatter(
    "%(asctime)s [%(levelname)s] %(name)s (%(filename)s:%(lineno)d): %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
_CONSOLE_FMT = logging.Formatter("%(message)s")


def get_logger(name: str, console_level: int = logging.INFO) -> logging.Logger:
    """取得（并首次配置）名为 name 的日志器。幂等：重复调用不会重复加 handler。"""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    # 文件：logs/<name>.log，轮转
    os.makedirs(LOG_DIR, exist_ok=True)
    fh = RotatingFileHandler(
        os.path.join(LOG_DIR, f"{name}.log"),
        maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8",
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(_FILE_FMT)

    # 控制台：只显示消息，错误走 stderr
    ch = logging.StreamHandler()
    ch.setLevel(console_level)
    ch.setFormatter(_CONSOLE_FMT)

    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger
