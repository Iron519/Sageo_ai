#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wechat_crop.py —— 截取微信（macOS）当前聊天面板。

用法：
    python wechat_crop.py

执行流程：截图 → 定位聊天面板边界 → 裁剪 → 缓存边界。
  * 首次遇到某窗口尺寸：检测两条边界，写入缓存
  * 之后同尺寸：直接用缓存比例硬切，几乎零开销
  * 窗口大小改变：缓存键变化，自动重新检测
  * 任何异常（找不到微信、截图失败、定位失败等）都会打印原因并退出

依赖：numpy、Pillow、pyobjc-framework-Quartz
权限：系统设置 → 隐私与安全性 → 屏幕录制
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess # 调用外部命令行工具
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, Tuple, List

import numpy as np
from PIL import Image

try:
    import cv2
except Exception:
    cv2 = None

import log_util

log = log_util.get_logger("wechat_crop")

# ============================================================
# 参数
# ============================================================

# 聊天面板的边界检测
# 左边界 —— 聊天面板与侧边栏（聊天列表）的分界线
DIV_SEARCH_LO, DIV_SEARCH_HI = 0.10, 0.45    # 左边界搜索区间，介于微信窗口宽度的[0.1, 0.45]之间
DIV_MIN_COVERAGE = 0.90                      # 搜索区间内，某一列如果从上到下有 >=0.95 的点都为边缘像素（相邻像素亮度差 > 1），才算候选分界线

# 下边界 —— 与输入框的分界线，即输入框的上沿
INPUT_SEARCH_LO, INPUT_SEARCH_HI = 0.45, 0.90  # 下边界搜索区间，介于微信窗口宽度的[0.45, 0.90]之间
INPUT_PREFILTER_RATIO = 0.50                 # 粗筛：某一行的边缘像素之和，占聊天区的宽度 >= 0.5 才进入精筛
INPUT_MIN_WIDTH_RATIO = 0.85                 # 精筛：某一行的连续边缘像素之和 >= 聊天区宽 85% 计为候选
INPUT_EDGE_RATIO = 3.0                       # 该行与邻行的像素差均值需 >= 聊天页背景的像素差 3 倍
INPUT_EDGE_MIN = 2.0                         # 如果是极暗背景，背景像素差可能极低（0.01），即便3倍也容易被噪声掩盖，所以设绝对值，该行的像素差必须 >= 2.0， 取两者中大者
INPUT_CLUSTER_GAP = 4                        # 由于抗锯齿，边线可能占2～3像素，故将间距4以内的相邻候选行视为同一条边框

# 上边界 —— 标题栏与消息区的分界线
TITLE_SEARCH_LO, TITLE_SEARCH_HI = 0.05, 0.15  # 标题栏搜索区间，介于聊天区高度的[5%, 15%]之间（排除最顶部的页面边界线）
TITLE_MIN_COVERAGE = 0.85                       # 搜索区间内，某一行的连续横边覆盖 >= 聊天区宽度 85% 才算候选分界线

# 截图重试次数&间隔
SHOT_RETRIES = 3
SHOT_RETRY_DELAY = 0.6

# 截图输出目录
SCREENSHOTS_DIR = "screenshots"
CACHE_PATH = os.path.join(SCREENSHOTS_DIR, ".layout_cache.json")    # 以微信窗口的比例为键，缓存该比例对应的布局数据，如果窗口内部布局调整，校验机制会判定缓存失效，重新计算并更新，不会机械复用

# OCR（Swift Vision）
HERE = os.path.dirname(os.path.abspath(__file__))

# SQLite 数据库
DB_PATH = os.path.join(HERE, "data", "wechat.db")

# OCR（Swift Vision）
OCR_SOURCE = os.path.join(HERE, "ocr_vision.swift")
OCR_EXE = os.path.join(HERE, "ocr_vision")      # 编译产物（.gitignore 忽略）
OCR_BUILD_TIMEOUT = 120
OCR_RUN_TIMEOUT = 60

# 气泡检测（在裁剪图里按气泡底色分割，只取气泡内文字）
BUBBLE_BG_THR = 8         # 像素的RGB与背景色进行对比，存在大于8的颜色通道，即将该像素计为"非背景"，由相邻非背景像素构成的面积即为连通域
BUBBLE_MIN_W_RATIO = 0.05 # 连通域的最小宽度需占聊天区宽度5%（排除文字笔画、图标）
BUBBLE_MIN_ASPECT = 1.25  # 连通域的宽/高（气泡是宽扁的），排除近似正方形的头像
BUBBLE_MIN_H_RATIO = 0.02 # 连通域的最小高度需占聊天区高度2%（排除系统提示条、分隔线）
BUBBLE_MAX_H_RATIO = 0.75  # 连通域最高不超过聊天区的75%（排除图片），但可能会误筛小作文
BUBBLE_MIN_FILL = 0.4     # 连通域的最低填充度：非背景像素/连通域像素总数（气泡与其中的文字会被计为同一个连通域，但文字可能与背景颜色相近，导致计为背景像素，所以取值没有特别激进）

# 高频内容白名单：这些简短日常口语不参与时间兜底更新（datetime 保持兜底值，不会被同 conversation 的带时间消息更新）
# 去重逻辑与其他消息一致，仍按 (sender, text, datetime) 正常去重
MSG_HIGH_FREQ_WHITELIST = {
    "好", "好的", "好哒", "好的呀", "好嘞", "行", "行吧", "可以",
    "嗯", "嗯嗯", "恩", "恩恩", "对", "对的", "是的", "收到",
    "明白", "了解", "没问题", "OK", "ok", "Ok",
    "哈哈", "哈哈哈", "哈哈哈哈", "呵呵", "嘿", "嘿嘿",
    "额", "呃", "晚安", "早", "早安", "666",
    "。", "..", "？", "！", "嗯好", "嗯行",
}

# 语音气泡：文字只有"时长"（含数字 + 引号/秒标，且无字母/汉字）→ 丢弃
_VOICE_MARKS = '″"”\'′'


def _is_voice(text: str) -> bool:
    t = text.strip()
    if not any(c.isdigit() for c in t):
        return False
    if not any(c in _VOICE_MARKS for c in t):
        return False
    rest = re.sub(r'[\d\s•·）)（(\[\]″"”\'′.,，:：\-]', '', t)
    return rest == ""      # 去掉数字/符号后什么都不剩 = 只有时长


# ============================================================
# 数据结构
# ============================================================

@dataclass
class WindowInfo:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


@dataclass
class Layout:
    window: WindowInfo
    divider_x: int
    input_top_y: int
    method: str = "detect"

    @property
    def ratios(self) -> dict:
        w, h = self.window.width, self.window.height
        return {
            "divider_ratio": round((self.divider_x - self.window.left) / w, 6),
            "input_ratio":   round((self.input_top_y - self.window.top) / h, 6),
        }

    def crop_box(self, pad_left: int = 1, pad_bottom: int = 1) -> Tuple[int, int, int, int]:
        return (
            self.divider_x + pad_left,
            self.window.top,
            self.window.right,
            self.input_top_y - pad_bottom,
        )


# ============================================================
# 图像与像素差
# ============================================================

def load_gray(img) -> Tuple[np.ndarray, Tuple[int, int]]:
    img = img if isinstance(img, Image.Image) else Image.open(img)
    a = np.asarray(img.convert("RGB"), dtype=np.float32)
    return a.mean(axis=2), (img.size[0], img.size[1])


def alpha_bbox(img, thr: int = 250):
    """不透明区域的包围盒（像素坐标，右下开区间）。

    `screencapture -l` 默认**带窗口阴影**，输出是 RGBA：
    窗口本体 alpha=255，阴影是 alpha 渐变的黑色。PIL 的 convert("RGB")
    会把 alpha 直接丢掉 —— 阴影就变成纯黑，于是：
      * find_input_top 的 chat 切片里混进右侧那条黑边，
        方差被抬高，z 分数塌掉 → 输入框检测失败 → 误判成 broadcast。
    所以必须先用 alpha 把窗口本体切出来，再算几何。
    """
    try:
        if img.mode not in ("RGBA", "LA"):
            return None
        a = np.asarray(img.convert("RGBA"))[:, :, 3]
        if a.min() == 255:          # 没有透明区，本来就是窗口本体
            return None
        ys, xs = np.nonzero(a >= thr)
        if xs.size == 0:
            return None
        return (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
    except Exception:
        return None


def prepare(img):
    """把截图规整成"窗口本体的 RGB 图"。

    返回 (rgb_img, window)。去掉透明阴影后坐标系归零。
    """
    rgb = img.convert("RGB")
    bb = alpha_bbox(img)
    if bb:
        rgb = img.crop(bb).convert("RGB")
    return rgb, WindowInfo(0, 0, rgb.size[0], rgb.size[1])


def _diffs(g: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    return np.abs(np.diff(g, axis=1)), np.abs(np.diff(g, axis=0))


def _col_energy(g: np.ndarray, dx: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    return dx.mean(axis=0), (dx > 1.0).mean(axis=0)


# ============================================================
# 两条边界
# ============================================================

def _longest_run(row: np.ndarray) -> int:
    if not row.any():
        return 0
    r = row.astype(np.int8)
    d = np.diff(np.concatenate(([0], r, [0])))
    starts = np.flatnonzero(d == 1)
    ends = np.flatnonzero(d == -1)
    return int((ends - starts).max())


def find_divider(g, win: WindowInfo, dx) -> int:
    """找左栏与聊天区的分界竖线。

    判据：满高覆盖率 >= DIV_MIN_COVERAGE（竖线贯穿全高，排除头像/气泡/文字的局部边缘），
    在多条满高边里取**能量最强**的一条。

    为什么不再用"左右亮度台阶"：浅色主题下侧栏与聊天区背景几乎同色（都是近白），
    中间只有一条细线，左右均值差≈0 → 台阶判据会把真实分栏误杀。
    而"满高覆盖率 + 强列能量"在浅色/深色下都成立（细线在浅色里同样是满高强边缘）。
    """
    E, cov = _col_energy(g, dx)
    lo = win.left + int(win.width * DIV_SEARCH_LO)
    hi = min(win.left + int(win.width * DIV_SEARCH_HI), E.shape[0] - 3)
    cols = [c for c in range(lo, hi) if cov[c] >= DIV_MIN_COVERAGE]
    if not cols:
        raise RuntimeError("聊天列表栏宽度异常，请拖动至窗口左侧。")
    return max(cols, key=lambda c: E[c])


def find_input_top(g, win: WindowInfo, divider_x: int, dy) -> int:
    """找输入框上沿。

      1) 该行有一条 >= 聊天区宽 85% 的连续横边
      2) 下方是空白带（排除宽图片消息）
      3) 该行平均梯度 >= 背景中位数 × INPUT_EDGE_RATIO
    并且先把相邻候选行（同一条边框的上下沿）聚成一簇，取簇内梯度最强的一行，避免落在边框下面那一行（那里只剩抗锯齿残影）。
    """
    chat_l, chat_r = divider_x + 2, win.right - 2
    chat_w = chat_r - chat_l
    if chat_w <= 50:
        raise RuntimeError("聊天列表栏宽度异常，请拖动至窗口左侧。")

    y_lo = win.top + int(win.height * INPUT_SEARCH_LO)
    y_hi = min(win.top + int(win.height * INPUT_SEARCH_HI), dy.shape[0] - 1)
    band = dy[:, chat_l:chat_r]
    R = band.mean(axis=1)
    bg_med = float(np.median(R[y_lo:y_hi])) or 0.01

    rowsum = (band > 1.0).sum(axis=1)
    cand = [y for y in range(y_hi, y_lo, -1) if rowsum[y] > INPUT_PREFILTER_RATIO * chat_w]
    if not cand:
        raise RuntimeError("未找到输入框，请切换到聊天页面。")

    # 相邻候选行 = 同一条边框，聚成一簇（cand 从下往上，天然降序）
    clusters, cur = [], [cand[0]]
    for y in cand[1:]:
        if cur[-1] - y <= INPUT_CLUSTER_GAP:
            cur.append(y)
        else:
            clusters.append(cur)
            cur = [y]
    clusters.append(cur)

    for cl in clusters:                      # 从下往上：输入框一定位于下方
        lo, hi = min(cl), max(cl)
        y = lo + int(np.argmax(R[lo:hi + 1]))   # 该边框上梯度最强的一行
        if _longest_run(band[y] > 1.0) < INPUT_MIN_WIDTH_RATIO * chat_w:
            continue
        if R[y] < max(INPUT_EDGE_RATIO * bg_med, INPUT_EDGE_MIN):
            continue
        return y
    raise RuntimeError("未找到输入框，请切换到聊天页面。")


def safe_detect(img, window: Optional[WindowInfo] = None, g=None):
    """返回 (layout|None, kind, reason)。kind = chat | broadcast | error。"""
    if g is None:
        g, _ = load_gray(img)
    dx, dy = _diffs(g)
    win = window

    div = find_divider(g, win, dx)

    try:
        inp = find_input_top(g, win, div, dy)
    except RuntimeError as e:
        return None, "broadcast", str(e)
    return Layout(win, div, inp, method="detect"), "chat", "ok"


def layout_from_profile(img, profile: dict, window: WindowInfo) -> Layout:
    div = window.left + round(profile["divider_ratio"] * window.width)
    inp = window.top + round(profile["input_ratio"] * window.height)
    return Layout(window, div, inp, method="profile")


def validate(layout: Layout, g) -> bool:
    """校验缓存布局是否仍适用于当前画面。"""
    win = layout.window
    if (win.right - layout.divider_x) < 0.35 * win.width:
        return False
    if (layout.input_top_y - win.top) < 0.30 * win.height:
        return False
    if layout.divider_x <= win.left or layout.input_top_y >= win.bottom:
        return False
    x = layout.divider_x
    if x + 1 >= g.shape[1]:
        return False
    # 分栏竖线仍在：该列仍是满高强边缘（浅/深主题通用，不用亮度台阶）
    dcol = np.abs(g[:, x + 1] - g[:, x])
    if (dcol > 1.0).mean() < DIV_MIN_COVERAGE:
        return False
    # 输入框上沿是否仍在（缓存只对"确实是聊天会话"的页面成立）
    y = layout.input_top_y
    if y <= win.top or y + 1 >= g.shape[0]:
        return False
    chat_l, chat_r = x + 2, win.right - 2
    if chat_r - chat_l <= 50:
        return False
    # 缓存里的 y 可能差 1~2px（边框上下沿），在 ±4 行内取最强边再判宽度
    band = np.abs(np.diff(g, axis=0))[:, chat_l:chat_r]
    lo2, hi2 = max(0, y - 4), min(band.shape[0], y + 5)
    if hi2 <= lo2:
        return False
    R = band[lo2:hi2].mean(axis=1)
    best = lo2 + int(np.argmax(R))
    return _longest_run(band[best] > 1.0) >= INPUT_MIN_WIDTH_RATIO * (chat_r - chat_l)


# ============================================================
# 缓存（窗口尺寸）
# ============================================================

def cache_key(win: WindowInfo) -> str:
    return f"{win.width}x{win.height}"


def load_cache(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_cache(path: str, cache: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, ensure_ascii=False)


# ============================================================
# SQLite 持久化
# ============================================================

_DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    contact  TEXT,
    seq      INTEGER,
    sender   TEXT,
    text     TEXT,
    datetime TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_contact ON messages(contact);
CREATE INDEX IF NOT EXISTS idx_messages_order ON messages(contact, seq);
CREATE INDEX IF NOT EXISTS idx_messages_dedup ON messages(contact, sender, text, datetime);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def normalize_text(s: Optional[str]) -> Optional[str]:
    """NFKC 归一化（全角转半角）。用于 sender/text，保留空格。"""
    if s is None:
        return None
    return unicodedata.normalize("NFKC", s)


def normalize_contact(s: Optional[str]) -> Optional[str]:
    """昵称归一化：NFKC + 去除所有空格（含全角空格）。
    昵称中的空格无语义意义，OCR 常导致空格差异。"""
    if s is None:
        return None
    return unicodedata.normalize("NFKC", s).replace(" ", "").replace("\u3000", "")


def _normalize_for_compare(s: Optional[str]) -> str:
    """用于文本比对的归一化：NFKC + 去除所有空格（含全角空格）。
    OCR 常导致空格差异，比对时去除空格可消除这类噪声。"""
    if s is None:
        return ""
    return unicodedata.normalize("NFKC", s).replace(" ", "").replace("\u3000", "")


def _edit_distance(s1: str, s2: str) -> int:
    """Levenshtein 编辑距离（O(n×m) 动态规划）。"""
    if len(s1) < len(s2):
        s1, s2 = s2, s1
    if not s2:
        return len(s1)
    prev = list(range(len(s2) + 1))
    for i, c1 in enumerate(s1):
        cur = [i + 1]
        for j, c2 in enumerate(s2):
            cur.append(min(prev[j + 1] + 1, cur[j] + 1, prev[j] + (c1 != c2)))
        prev = cur
    return prev[-1]


def _text_match(t1: Optional[str], t2: Optional[str]) -> bool:
    """文本匹配：归一化后完全一致，或编辑距离 / max(len) < 0.1。

    差异占比 < 10% 即视为同一句话（OCR 微小误差）。
    短消息自然不受影响："好"(1字) vs "好的"(2字) 差异 50% >> 10%。
    """
    n1 = _normalize_for_compare(t1)
    n2 = _normalize_for_compare(t2)
    if n1 == n2:
        return True
    max_len = max(len(n1), len(n2))
    if max_len == 0:
        return True
    return _edit_distance(n1, n2) / max_len < 0.1


def _parse_dt(s: Optional[str]) -> Optional[datetime]:
    """解析 datetime 字符串为 datetime 对象。
    支持精确格式 "yyyy/mm/dd hh:mm"、同页兜底 "yyyy/mm/dd hh"、截图兜底 "yyyy/mm/dd hh~"。
    """
    if not s:
        return None
    s = s.rstrip("~")
    for fmt in ("%Y/%m/%d %H:%M", "%Y/%m/%d %H"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _time_priority(s: Optional[str]) -> int:
    """时间优先级：精确(3) > 同页兜底(2) > 截图兜底(1) > 无(0)。
    精确含 ":"，截图兜底末尾有 "~"，同页兜底无 ":" 无 "~"。
    """
    if not s:
        return 0
    if ":" in s:
        return 3
    if s.endswith("~"):
        return 1
    return 2


def _within_2h(dt1: datetime, dt2: datetime) -> bool:
    """两个时间差值 ≤ 2 小时（7200 秒）。
    解决跨小时、跨天问题：消息 14:59 与截图兜底 15 只差 1 分钟。
    """
    return abs((dt1 - dt2).total_seconds()) <= 7200


def db_connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(_DB_SCHEMA)
    conn.commit()
    return conn


def db_save_messages(contact: Optional[str],
                     messages: list):
    """消息级去重写入。返回 (contact, new_count, upgraded_count)。

    时间优先级：精确(3) > 同页兜底(2) > 截图兜底(1)。
    格式判别：含 ":" = 精确，末尾 "~" = 截图兜底，其余 = 同页兜底。

    去重规则：
    1. 文本匹配（归一化后完全一致，或改字比例 < 0.1）+ datetime 完全一致 → 跳过
    2. 文本匹配 + 差值 ≤ 2h：
       - 新优先级 > 旧优先级 → 升级旧记录为新时间
       - 新优先级 ≤ 旧优先级 → 跳过（保留旧的高优先级时间）
    3. 文本匹配 + 差值 > 2h → 作为新消息插入
    4. 文本不匹配 → 作为新消息插入

    新消息的 seq = 该 contact 当前最大 seq + 1（按插入顺序递增）。

    同 contact 联动更新：某条消息被升级后，同 contact 下所有非白名单的
    低优先级消息（与升级时间差值 ≤ 2h）也一并升级。
    """
    conn = db_connect()
    contact = normalize_contact(contact)

    # 加载该 contact 已有消息，建立 sender -> [(id, text, datetime)] 索引
    # 不再用 (sender, text) 精确键，改为按 sender 分组后逐条文本匹配
    existing = {}
    if contact:
        for mid, sender, text, dt in conn.execute(
            "SELECT id, sender, text, datetime FROM messages WHERE contact = ?",
            (contact,)
        ):
            ns = normalize_text(sender)
            existing.setdefault(ns, []).append((mid, text, dt))

    new_messages = []
    updated_records = []  # (id, new_datetime)

    for m in messages:
        ns = normalize_text(m.get("sender"))
        mt = m.get("text")
        mdt = m.get("datetime")
        matched = False

        if ns in existing:
            for eid, etext, edt in existing[ns]:
                if not _text_match(mt, etext):
                    continue

                # datetime 完全一致 → 跳过
                if edt == mdt:
                    matched = True
                    break

                # 解析时间，用 ±2h 窗口判断
                old_dt = _parse_dt(edt)
                new_dt = _parse_dt(mdt)

                if old_dt is None or new_dt is None:
                    matched = True  # 有一方无法解析，保守跳过
                    break

                if not _within_2h(old_dt, new_dt):
                    continue  # 差值 > 2h，视为不同消息，继续找

                # 按优先级单向升级：新 > 旧 → 升级；否则跳过
                if _time_priority(mdt) > _time_priority(edt):
                    updated_records.append((eid, mdt))
                matched = True
                break

        if not matched:
            new_messages.append(m)

    # 时间升级
    for eid, new_dt in updated_records:
        conn.execute("UPDATE messages SET datetime = ? WHERE id = ?", (new_dt, eid))

    # 联动更新：同 contact 下与升级时间差值 ≤ 2h 的低优先级消息也升级
    if updated_records and contact:
        upgrade_dt = _parse_dt(updated_records[0][1])
        upgrade_pri = _time_priority(updated_records[0][1])
        if upgrade_dt:
            for mid, mtext, mdt in conn.execute(
                "SELECT id, text, datetime FROM messages WHERE contact = ?", (contact,)
            ):
                if mtext in MSG_HIGH_FREQ_WHITELIST:
                    continue
                if mdt and _time_priority(mdt) < upgrade_pri:
                    msg_dt = _parse_dt(mdt)
                    if msg_dt and _within_2h(msg_dt, upgrade_dt):
                        conn.execute("UPDATE messages SET datetime = ? WHERE id = ?",
                                     (updated_records[0][1], mid))

    # 插入新消息：seq 接续该 contact 当前最大值
    if new_messages and contact:
        max_seq = conn.execute(
            "SELECT COALESCE(MAX(seq), -1) FROM messages WHERE contact = ?", (contact,)
        ).fetchone()[0]
        for i, m in enumerate(new_messages):
            conn.execute(
                "INSERT INTO messages (contact, seq, sender, text, datetime) "
                "VALUES (?, ?, ?, ?, ?)",
                (contact, max_seq + 1 + i,
                 normalize_text(m.get("sender")), normalize_text(m.get("text")),
                 m.get("datetime")),
            )

    conn.commit()
    conn.close()
    return contact, len(new_messages), len(updated_records)


def analyze(img, window: Optional[WindowInfo] = None):
    """定位聊天面板。返回 (layout|None, kind, reason, method)。"""
    g, _ = load_gray(img)
    win = window
    key = cache_key(win)
    cache = load_cache(CACHE_PATH)

    # 缓存命中 → 硬切 + 校验（校验含输入框存在性，公众号不会误命中）
    if key in cache:
        lay = layout_from_profile(img, cache[key], win)
        if validate(lay, g):
            return lay, "chat", "ok", "profile"

    # 未命中 / 校验失败 → 全量检测，成功则写缓存
    lay, kind, reason = safe_detect(img, window=win, g=g)
    if lay is not None:
        cache[key] = lay.ratios
        save_cache(CACHE_PATH, cache)
        return lay, "chat", "ok", "detect"
    return None, kind, reason, "detect"


# ============================================================
# 截图
# ============================================================

def get_wechat_window_id() -> Optional[List[Tuple[int, dict]]]:
    try:
        from Quartz import (CGWindowListCopyWindowInfo, kCGWindowListOptionAll,
                            kCGNullWindowID)
    except ImportError:
        raise RuntimeError("缺少 pyobjc-framework-Quartz，请先安装")

    wins = CGWindowListCopyWindowInfo(kCGWindowListOptionAll, kCGNullWindowID)
    cands = []
    for w in wins:
        owner = w.get("kCGWindowOwnerName", "")
        if "微信" not in owner and "WeChat" not in owner:
            continue
        wid, layer = w.get("kCGWindowNumber"), w.get("kCGWindowLayer", 0)
        bounds = w.get("kCGWindowBounds", {})
        if wid is None or layer != 0:
            continue
        area = float(bounds.get("Width", 0)) * float(bounds.get("Height", 0))
        if area < 10000:
            continue
        title = w.get("kCGWindowName", "") or ""
        onscreen = w.get("kCGWindowIsOnscreen", False)
        cands.append((onscreen, area, wid, bounds, title))
    if not cands:
        return None
    primary = [c for c in cands if c[4] == "微信"]
    if primary:
        primary.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [(c[2], c[3]) for c in primary]
    cands.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [(c[2], c[3]) for c in cands]


def screenshot_wechat(output_path: str) -> None:
    result = get_wechat_window_id()
    if result is None:
        raise RuntimeError("未找到微信窗口，请确保微信已打开。")
    for wid, _ in result:
        cmd = ["screencapture", "-l", str(wid), "-o", "-x", output_path]
        for attempt in range(1, SHOT_RETRIES + 1):
            try:
                subprocess.run(cmd, capture_output=True, timeout=10)
            except Exception:
                pass
            if os.path.exists(output_path) and os.path.getsize(output_path) >= 1000:
                _arr = np.asarray(Image.open(output_path).convert("RGB"))
                if _arr.max(axis=2).max() - _arr.min(axis=2).min() > 10:
                    return
                break
            if attempt < SHOT_RETRIES:
                time.sleep(SHOT_RETRY_DELAY * attempt)
    raise RuntimeError("截图失败（可能需要在'系统设置→屏幕录制'中授权，或微信窗口未正常显示）")

# ============================================================
# OCR（调用 Swift Vision 工具）
# ============================================================

def ensure_ocr_exe() -> str:
    """确保 ocr_vision.swift 已编译为可执行文件（源文件更新才重编）。"""
    if not os.path.exists(OCR_SOURCE):
        raise RuntimeError(f"找不到 OCR 源码: {OCR_SOURCE}")
    stale = (not os.path.exists(OCR_EXE)) or \
            (os.path.getmtime(OCR_SOURCE) > os.path.getmtime(OCR_EXE))
    if stale:
        log.info("编译 OCR 工具 …")
        r = subprocess.run(["swiftc", "-O", OCR_SOURCE, "-o", OCR_EXE],
                           capture_output=True, text=True, timeout=OCR_BUILD_TIMEOUT)
        if r.returncode != 0:
            raise RuntimeError(f"编译 ocr_vision.swift 失败: {r.stderr.strip()[:400]}")
    return OCR_EXE


def ocr_image(image_path: str) -> dict:
    """对图片做 OCR，返回 {imageWidth, imageHeight, blockCount, blocks:[...]}。
    Swift 端已对文本做字符级过滤（去除表情icon误识别的乱码字符）。"""
    exe = ensure_ocr_exe()
    r = subprocess.run([exe, image_path],
                       capture_output=True, text=True, timeout=OCR_RUN_TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError(f"OCR 执行失败: {r.stderr.strip()[:400] or r.returncode}")
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"OCR 输出解析失败: {e}")


def find_title_bottom(img) -> int:
    """在裁剪图中检测标题栏与消息区的横向分界线，返回该线 y 坐标。

    标题栏底部有一条横贯聊天区的细线（与输入框上沿同理），
    在裁剪图顶部 1%~15% 范围内搜索覆盖率 >= 85% 的强横边。
    找不到时返回 int(H*0.07)（保守估算，确保标题栏不被纳入消息区）。
    """
    g, (W, H) = load_gray(img)
    dy = np.abs(np.diff(g, axis=0, append=g[-1:]))
    lo = int(H * TITLE_SEARCH_LO)
    hi = int(H * TITLE_SEARCH_HI)
    for y in range(lo, hi):
        if _longest_run(dy[y] > 1.0) >= TITLE_MIN_COVERAGE * W:
            return y
    return int(H * 0.07)


def extract_bubbles(img, ocr: dict) -> Tuple[list, int]:
    """只提取"对话气泡内"的文字，同一气泡内无论几行都合并成一句。

    做法：从像素里按"与背景色的差异"分割出气泡连通域（宽扁矩形），
    再把每个 OCR 文字块归到它所在的气泡里；落在背景上的文字（标题、
    时间戳、群昵称、系统提示、引用卡片）没有气泡连通域 → 自动排除。

    残缺气泡过滤：被页面上下边缘（标题栏下沿、输入框上沿）切断的气泡，
    其顶边或底边紧贴边缘 → 直接丢弃。无需跨截图累积中位高度。

    返回 (messages, title_y)。messages 按 y 排序；title_y 为标题栏底部 y 坐标。
    """
    if cv2 is None or not ocr.get("blocks"):
        _, (iw, ih) = load_gray(img)
        return [], int(ih * 0.07)
    a = np.asarray(img.convert("RGB")).astype(np.int16)
    H, W = a.shape[:2]

    # 估背景色：量化到 8 级取主色桶，再取该桶像素均值（聊天背景是纯色大片）
    q = (a // 8) * 8
    cols, cnts = np.unique(q.reshape(-1, 3), axis=0, return_counts=True)
    dom = cols[cnts.argmax()]
    bg = a[np.all(np.abs(a - dom) <= 8, axis=2)].mean(axis=0)

    # 非背景掩码 + 连通域
    mask = (np.abs(a - bg).max(axis=2) > BUBBLE_BG_THR).astype(np.uint8)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)

    min_w = int(W * BUBBLE_MIN_W_RATIO)
    min_h = int(H * BUBBLE_MIN_H_RATIO)
    title_y = find_title_bottom(img)
    edge_clipped = 0
    bubbles = {}
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if w < min_w:                                continue
        if w < BUBBLE_MIN_ASPECT * h:                 continue   # 排除近方形头像
        if h < min_h or h > BUBBLE_MAX_H_RATIO * H: continue
        if area < BUBBLE_MIN_FILL * w * h:            continue   # 排除稀疏散点
        if y - title_y <= 5 or y + h >= H - 1:         # 紧贴上下边缘 → 被切断
            edge_clipped += 1
            continue
        bubbles[i] = (int(x), int(y), int(w), int(h))

    if edge_clipped:
        log.warning("消息贴近边缘，可能不完整，未加统计。共 %d 条。", edge_clipped)

    # 把每个文字块归到覆盖它最多的气泡
    groups = {}
    for b in ocr["blocks"]:
        bx, by, bw, bh = b["x"], b["y"], b["width"], b["height"]
        reg = lab[max(0, by):by + bh, max(0, bx):bx + bw]
        ids = reg[reg > 0]
        if ids.size == 0:
            continue
        vals, ct = np.unique(ids, return_counts=True)
        cand = [(v, c) for v, c in zip(vals, ct) if v in bubbles]
        if not cand:
            continue
        lid = max(cand, key=lambda t: t[1])[0]
        groups.setdefault(lid, []).append((b["y"], b["x"], b["text"]))

    # 排除没有文字块的连通域（图片/卡片/语音等非文字气泡）
    bubbles = {i: b for i, b in bubbles.items() if i in groups}

    msgs = []
    for lid, (x, y, w, h) in bubbles.items():
        items = sorted(groups.get(lid, []))
        if not items:
            continue
        text = "".join(t for _, _, t in items)        # 同气泡多行合并成一句
        if _is_voice(text):                           # 语音气泡（只有时长）→ 丢弃
            continue
        side = "right" if (x + w / 2) > W / 2 else "left"
        msgs.append({"side": side, "text": text,
                     "x": x, "y": y, "width": w, "height": h})
    msgs.sort(key=lambda m: m["y"])
    return msgs, title_y


# ============================================================
# 会话装配：标题→昵称，居中时间戳→下方消息的发送时间
# ============================================================

_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def _mk(date, hh, mm) -> datetime:
    return datetime(date.year, date.month, date.day, int(hh), int(mm), 0)


def parse_wechat_time(text: str, today) -> Optional[datetime]:
    """把微信的时间戳文字解析成 datetime（以 today 为准换算相对日期）。

    支持：今天/昨天/前天 HH:MM、星期X/周X HH:MM、YYYY年M月D日 HH:MM、
    M月D日 HH:MM、YYYY/M/D HH:MM、M-D HH:MM、纯 HH:MM（=今天）。
    星期几取"今天之前最近的那一天"（同星期则算上周）。
    """
    t = text.strip().replace("　", " ")

    m = re.search(r'(今天|昨天|前天)\s*(\d{1,2}):(\d{2})', t)
    if m:
        base = today
        if m.group(1) == "昨天":
            base = today - timedelta(days=1)
        elif m.group(1) == "前天":
            base = today - timedelta(days=2)
        return _mk(base, m.group(2), m.group(3))

    m = re.search(r'(?:星期|周)\s*([一二三四五六日天])\s*(\d{1,2}):(\d{2})', t)
    if m:
        target = _WEEKDAY[m.group(1)]
        delta = (today.weekday() - target) % 7
        if delta == 0:
            delta = 7                      # 同星期 → 上周
        return _mk(today - timedelta(days=delta), m.group(2), m.group(3))

    m = re.search(r'(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2}):(\d{2})', t)
    if m:
        return _mk(datetime(int(m[1]), int(m[2]), int(m[3])).date(), m[4], m[5])

    m = re.search(r'(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2}):(\d{2})', t)
    if m:
        d = datetime(today.year, int(m[1]), int(m[2])).date()
        if d > today:
            d = datetime(today.year - 1, int(m[1]), int(m[2])).date()
        return _mk(d, m[3], m[4])

    m = re.search(r'(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s+(\d{1,2}):(\d{2})', t)
    if m:
        return _mk(datetime(int(m[1]), int(m[2]), int(m[3])).date(), m[4], m[5])

    m = re.search(r'(?<!\d)(\d{1,2})[/-](\d{1,2})\s+(\d{1,2}):(\d{2})', t)
    if m:
        d = datetime(today.year, int(m[1]), int(m[2])).date()
        if d > today:
            d = datetime(today.year - 1, int(m[1]), int(m[2])).date()
        return _mk(d, m[3], m[4])

    m = re.fullmatch(r'(\d{1,2}):(\d{2})', t)
    if m:
        return _mk(today, m[1], m[2])

    return None


def find_title(ocr: dict, W: int, H: int, title_y: int = 0) -> Optional[str]:
    """标题栏文字（裁剪图分界线以上的最上方文字块）。

    title_y 为标题栏底部 y 坐标（由 find_title_bottom 检测，兜底 H*0.07）；
    title_y=0 仅在无 OCR 数据时出现，此时退回 H*0.07 估算。
    """
    band = title_y if title_y > 0 else int(H * 0.07)
    cands = [b for b in ocr.get("blocks", []) if b["y"] < band and b["x"] < W * 0.45]
    if not cands:
        return None
    cands.sort(key=lambda b: (b["y"], -b["width"]))
    return cands[0]["text"].strip()


def extract_conversation(img, ocr: dict, today=None) -> Tuple[dict]:
    """在气泡消息基础上，补上：联系人(标题) 与 每条消息的发送时间。

    时间取"该消息上方最近的一个居中时间戳"（微信里时间戳在其下方消息之前）。
    返回 {"contact": str|None, "messages": [{..., "datetime": "yyyy/mm/dd hh:mm:ss"|None}]}
    """
    if today is None:
        today = datetime.now().date()
    W = ocr.get("imageWidth") or img.size[0]
    H = ocr.get("imageHeight") or img.size[1]

    messages, title_y = extract_bubbles(img, ocr)
    contact = find_title(ocr, W, H, title_y=title_y)

    center = W / 2
    stamps = []
    for b in ocr.get("blocks", []):
        mid = b["x"] + b["width"] / 2
        if abs(mid - center) > W * 0.12:          # 只看居中的（时间戳居中）
            continue
        dt = parse_wechat_time(b["text"], today)
        if dt is not None:
            stamps.append((b["y"], dt))
    stamps.sort()

    for m in messages:
        chosen = None
        for sy, dt in stamps:
            if sy < m["y"]:                        # 该消息上方的最近时间戳
                chosen = dt
            else:
                break
        m["datetime"] = chosen.strftime("%Y/%m/%d %H:%M") if chosen else None
        # 发送方：我 = "我"；对方 = 标题昵称（无标题则退回“对方”）
        m["sender"] = "我" if m["side"] == "right" else (contact or "对方")

    return {"contact": contact, "messages": messages}


def apply_time_fallback(messages: list, screenshot_ts: str) -> None:
    """对消息列表就地补充兜底时间。

    规则：
    1. 如果消息已有精确时间（datetime 含 ":"），保持不变
    2. 如果消息 datetime 为 None：
       - 截图中有任意消息带精确时间 → 取其 "yyyy/mm/dd hh" 作为同页兜底
       - 截图中无任何精确时间 → 用截图时间 screenshot_ts 的 "yyyy/mm/dd hh~" 作为截图兜底
    3. 时间格式区分：
       - 精确时间 "yyyy/mm/dd hh:mm"（含 :）
       - 同页兜底 "yyyy/mm/dd hh"（无 : 无 ~）
       - 截图兜底 "yyyy/mm/dd hh~"（末尾 ~）
    4. 白名单消息同样填入兜底时间（去重需要），但不参与后续联动更新
    """
    # 找到第一个有精确时间的消息，提取 yyyy/mm/dd hh
    fallback_prefix = None
    for m in messages:
        dt = m.get("datetime")
        if dt and ":" in dt:
            fallback_prefix = dt[:13]  # "yyyy/mm/dd hh"
            break

    # 截图中无任何精确时间 → 用截图时间兜底（加 ~ 标记）
    if fallback_prefix is None:
        # screenshot_ts 格式: "yyyyMMdd_HHMMSS"
        dt_obj = datetime.strptime(screenshot_ts, "%Y%m%d_%H%M%S")
        fallback_prefix = dt_obj.strftime("%Y/%m/%d %H") + "~"

    # 给所有 None 的消息填入兜底时间
    for m in messages:
        if m.get("datetime") is None:
            m["datetime"] = fallback_prefix


# ============================================================
# 主流程
# ============================================================

def main() -> int:
    os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_path = os.path.join(SCREENSHOTS_DIR, f"wechat_{ts}.png")
    out_path = os.path.join(SCREENSHOTS_DIR, f"wechat_{ts}_chat.png")

    try:
        try:
            # 1) 截图
            log.info("截图微信窗口 …")
            screenshot_wechat(raw_path)
            img = Image.open(raw_path)
            img.load()
            img, win_hint = prepare(img)   # 去掉透明阴影，坐标系归零
            # 2) 定位
            lay, kind, reason, method = analyze(img, window=win_hint)
        except RuntimeError as e:
            log.error("%s", e)
            return 1
        except Exception as e:
            log.exception("未预期错误: %s", e)
            return 1

        if lay is None:
            if kind == "broadcast":
                log.warning("当前不是聊天页面，请切换。")
            else:
                log.error("定位失败：%s", reason)
                return 1
            return 0

        # 3) 裁剪
        try:
            cropped = img.convert("RGB").crop(lay.crop_box())
            cropped.save(out_path)
        except Exception as e:
            log.error("裁剪保存失败: %s", e)
            return 1

        # 4) OCR + 气泡消息提取
        try:
            ocr = ocr_image(out_path)
            conv = extract_conversation(cropped, ocr)

            # 时间兜底：无时间的消息填入兜底时间
            apply_time_fallback(conv["messages"], ts)

            # 5) 写入 SQLite（消息级去重）
            conv_contact, new_cnt, upgraded_cnt = db_save_messages(
                contact=conv["contact"],
                messages=conv["messages"],
            )

            # 6) 结果
            action = "复用缓存" if method == "profile" else "已检测并缓存"
            log.info("完成 窗口 %d×%dpx  %s  分栏 x=%d  输入框 y=%d",
                     lay.window.width, lay.window.height, action, lay.divider_x, lay.input_top_y)
            dup_cnt = len(conv["messages"]) - new_cnt
            log.info("会话「%s」　气泡消息 %d 条（新增 %d / 去重 %d / 时间升级 %d，原始文字块 %d）→ %s",
                     conv["contact"] or "?", len(conv["messages"]),
                     new_cnt, dup_cnt, upgraded_cnt, len(ocr.get("blocks", [])), DB_PATH)
            for m in conv["messages"]:
                when = m.get("datetime") or "时间未知"
                log.info("  [%s] %s  (%s)", m.get("sender", "对方"), m["text"], when)
        except Exception as e:
            log.error("OCR/气泡提取失败: %s", e)
            return 1
        return 0
    finally:
        for p in (raw_path, out_path):
            try:
                os.remove(p)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
