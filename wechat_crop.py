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
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple

import numpy as np
from PIL import Image

import log_util

log = log_util.get_logger("wechat_crop")

# ============================================================
# 参数
# ============================================================

# 窗口矩形检测
EDGE_MIN_STRENGTH = 8.0

# 分栏检测
DIV_SEARCH_LO, DIV_SEARCH_HI = 0.15, 0.45   # 分栏只可能落在窗口宽度的这个区间
DIV_MIN_COVERAGE = 0.90                      # 竖线要 >=90% 的行都有边（排除局部边缘）
DIV_MIN_STEP_Z = 1.5                         # 两侧亮度差 / 联合噪声（尺度无关）

# 输入框上沿检测
INPUT_SEARCH_LO, INPUT_SEARCH_HI = 0.45, 0.92
INPUT_MIN_WIDTH_RATIO = 0.85                 # 横边 >= 聊天区宽 85%
INPUT_PREFILTER_RATIO = 0.30                 # 预筛：横边像素占比超过该值的行才细判
INPUT_EMPTY_BAND = (6, 30)                   # 判"边下方是空白"的取样带
INPUT_EMPTY_MAX = 0.55                       # 该带平均梯度低于此值视为空白
INPUT_EDGE_RATIO = 3.0                       # 该行平均梯度 >= 背景中位数的倍数
INPUT_EDGE_MIN = 2.0                         # 绝对下界，防极暗背景 0/0
INPUT_CLUSTER_GAP = 4                        # 相邻候选行视为同一条边框

# 截图重试
SHOT_RETRIES = 3
SHOT_RETRY_DELAY = 0.6

# 输出
SCREENSHOTS_DIR = "screenshots"
CACHE_PATH = os.path.join(SCREENSHOTS_DIR, ".layout_cache.json")

# OCR（Swift Vision）
HERE = os.path.dirname(os.path.abspath(__file__))
OCR_SOURCE = os.path.join(HERE, "ocr_vision.swift")
OCR_EXE = os.path.join(HERE, "ocr_vision")      # 编译产物（.gitignore 忽略）
OCR_BUILD_TIMEOUT = 120
OCR_RUN_TIMEOUT = 60


# ============================================================
# 数据结构
# ============================================================

@dataclass
class WindowInfo:
    left: int
    top: int
    right: int
    bottom: int
    source: str = "image"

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
# 图像与梯度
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
      * detect_window 在图像最外圈找到的"边框"全是黑的（梯度 0），
        误判成 source="full"，把整张画布（含阴影）当成窗口；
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

    返回 (rgb_img, window)。window 已知时直接用，省掉再次边缘检测 ——
    圆角处的残余透明像素会被压成黑点，让 detect_window 把 top 判成 7 而不是 0。
    """
    bb = alpha_bbox(img)
    if bb:
        img = img.crop(bb)
        rgb = img.convert("RGB")
        return rgb, WindowInfo(0, 0, rgb.size[0], rgb.size[1], source="alpha")
    return img.convert("RGB"), None


def _diffs(g: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    return np.abs(np.diff(g, axis=1)), np.abs(np.diff(g, axis=0))


def _col_energy(g: np.ndarray, dx: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    return dx.mean(axis=0), (dx > 1.0).mean(axis=0)


def _step_z(a: np.ndarray, b: np.ndarray, floor: float = 1.0) -> float:
    """两块区域的平均亮度差 / 联合噪声（z 分数）。

    尺度无关：浅色 (240 vs 250)、深色 (30 vs 45)、任意配色下判据一致。
    floor 只是噪声下界，防止纯色区域 0/0；它限制的是"噪声估计"，不是"台阶大小"。
    """
    diff = abs(float(a.mean()) - float(b.mean()))
    sigma = max(float(np.sqrt((a.var() + b.var()) / 2.0)), floor)
    return diff / sigma


# ============================================================
# 窗口矩形
# ============================================================

def detect_window(img, g=None) -> WindowInfo:
    """窗口截图的矩形。截图本身即窗口时（screencapture -l）返回整幅图。"""
    if g is None:
        g, _ = load_gray(img)
    H, W = g.shape
    dx, dy = _diffs(g)
    E = dx.mean(axis=0)
    R = dy.mean(axis=1)

    m, m2 = max(2, int(W * 0.02)), max(2, int(H * 0.02))
    left = int(np.argmax(E[:m]))
    right = int(W - 1 - np.argmax(E[::-1][:m]))
    top = int(np.argmax(R[:m2]))
    bottom = int(H - 1 - np.argmax(R[::-1][:m2]))

    # 边框太弱 → 不是带边框的整屏图，直接当整幅窗口
    if E[left] < EDGE_MIN_STRENGTH or R[top] < EDGE_MIN_STRENGTH:
        return WindowInfo(0, 0, W, H, source="full")

    # 真窗框一定贴边缘；最强边离边缘太远说明抓到的是内容（如输入框底边），退回图像边缘
    tol_x, tol_y = max(3, int(W * 0.008)), max(3, int(H * 0.008))
    if left > tol_x:
        left = 0
    if W - 1 - right > tol_x:
        right = W
    if top > tol_y:
        top = 0
    if H - 1 - bottom > tol_y:
        bottom = H
    return WindowInfo(left, top, right, bottom, source="edges")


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
    E, cov = _col_energy(g, dx)
    lo = win.left + int(win.width * DIV_SEARCH_LO)
    hi = min(win.left + int(win.width * DIV_SEARCH_HI), E.shape[0] - 3)
    seg = E[lo:hi]
    # 台阶只在"输入框以上的纯背景"行上量，避免下沿输入区/气泡污染
    top_rows = max(1, win.top + int(win.height * INPUT_SEARCH_LO))

    for x in np.argsort(seg)[::-1][:60]:
        col = lo + int(x)
        if cov[col] < DIV_MIN_COVERAGE:
            continue
        left = g[:top_rows, max(0, col - 6): col - 1]
        right = g[:top_rows, col + 2: col + 7]
        if left.size == 0 or right.size == 0:
            continue
        if _step_z(left, right) < DIV_MIN_STEP_Z:
            continue
        return col
    raise RuntimeError("未找到分栏边界（截图不含左栏 / 窗口被裁剪 / 非微信界面）")


def find_input_top(g, win: WindowInfo, divider_x: int, dy) -> int:
    """找输入框上沿。

    关键教训：微信的输入框**边框是一条 1~2px 的亮线，不是一道台阶**。
    实测（2128×1484）：边框行均值 50.6/52.6，而它上下两侧都是 30.3 ——
    也就是说 up/dn 两块的均值差 ≈ 0，任何"台阶"判据（绝对差或 z 分数）都会失守。
    真正的信号是**该行的横向梯度特别强**（R=20.3，背景中位数 0.47，43 倍）。

    所以判据改成：
      1) 该行有一条 >= 聊天区宽 85% 的连续横边
      2) 下方是空白带（排除宽图片消息）
      3) 该行平均梯度 >= 背景中位数 × INPUT_EDGE_RATIO
    并且先把相邻候选行（同一条边框的上下沿）聚成一簇，取簇内梯度最强的一行，
    避免落在边框下面那一行（那里只剩抗锯齿残影）。
    """
    chat_l, chat_r = divider_x + 2, win.right - 2
    chat_w = chat_r - chat_l
    if chat_w <= 50:
        raise RuntimeError("聊天区宽度异常")

    y_lo = win.top + int(win.height * INPUT_SEARCH_LO)
    y_hi = min(win.top + int(win.height * INPUT_SEARCH_HI), dy.shape[0] - 1)
    band = dy[:, chat_l:chat_r]
    R = band.mean(axis=1)
    bg_med = float(np.median(R[y_lo:y_hi])) or 0.01

    rowsum = (band > 1.0).sum(axis=1)
    cand = [y for y in range(y_hi, y_lo, -1) if rowsum[y] > INPUT_PREFILTER_RATIO * chat_w]
    if not cand:
        raise RuntimeError("未找到输入框上沿（输入框不在视野 / 公众号类无输入框界面）")

    # 相邻候选行 = 同一条边框，聚成一簇（cand 从下往上，天然降序）
    clusters, cur = [], [cand[0]]
    for y in cand[1:]:
        if cur[-1] - y <= INPUT_CLUSTER_GAP:
            cur.append(y)
        else:
            clusters.append(cur)
            cur = [y]
    clusters.append(cur)

    for cl in clusters:                      # 从下往上：输入框一定最靠下
        lo, hi = min(cl), max(cl)
        y = lo + int(np.argmax(R[lo:hi + 1]))   # 该边框上梯度最强的一行
        if _longest_run(band[y] > 1.0) < INPUT_MIN_WIDTH_RATIO * chat_w:
            continue
        a0, a1 = INPUT_EMPTY_BAND
        y0, y1 = y + a0, min(y + a1, dy.shape[0])
        if y1 <= y0 or float(band[y0:y1].mean()) > INPUT_EMPTY_MAX:
            continue
        if R[y] < max(INPUT_EDGE_RATIO * bg_med, INPUT_EDGE_MIN):
            continue
        return y
    raise RuntimeError("未找到输入框上沿（输入框不在视野 / 公众号类无输入框界面）")


def safe_detect(img, window: Optional[WindowInfo] = None, g=None):
    """返回 (layout|None, kind, reason)。kind = chat | broadcast | error。"""
    if g is None:
        g, _ = load_gray(img)
    dx, dy = _diffs(g)
    win = window or detect_window(img)

    sidebar = True
    try:
        div = find_divider(g, win, dx)
    except RuntimeError:
        div, sidebar = win.left, False          # 侧边栏折叠：聊天区占满全宽

    try:
        inp = find_input_top(g, win, div, dy)
    except RuntimeError as e:
        return None, ("broadcast" if sidebar else "error"), str(e)
    return Layout(win, div, inp, method="detect"), "chat", "ok"


def layout_from_profile(img, profile: dict, window: WindowInfo) -> Layout:
    div = window.left + round(profile["divider_ratio"] * window.width)
    inp = window.top + round(profile["input_ratio"] * window.height)
    return Layout(window, div, inp, method="profile")


def validate(layout: Layout, g) -> bool:
    """校验缓存布局是否仍适用于当前画面（含"输入框仍存在"检查，
    防止把公众号等无输入框页面误当成聊天）。"""
    win = layout.window
    if (win.right - layout.divider_x) < 0.35 * win.width:
        return False
    if (layout.input_top_y - win.top) < 0.30 * win.height:
        return False
    if layout.divider_x <= win.left or layout.input_top_y >= win.bottom:
        return False
    x = layout.divider_x
    if x - 6 < 0 or x + 7 > g.shape[1]:
        return False
    top_rows = max(1, win.top + int(win.height * INPUT_SEARCH_LO))
    if _step_z(g[:top_rows, x - 6:x - 1], g[:top_rows, x + 2:x + 7]) < DIV_MIN_STEP_Z:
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


def analyze(img, window: Optional[WindowInfo] = None):
    """定位聊天面板。返回 (layout|None, kind, reason, method)。"""
    g, _ = load_gray(img)
    win = window or detect_window(img, g=g)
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

def get_wechat_window_id() -> Optional[Tuple[int, dict]]:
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
        cands.append((area, wid, bounds))
    if not cands:
        return None
    cands.sort(key=lambda t: t[0], reverse=True)
    _, wid, bounds = cands[0]
    return wid, bounds


def screenshot_wechat(output_path: str) -> None:
    result = get_wechat_window_id()
    if result is None:
        raise RuntimeError("未找到微信窗口，请确保微信已打开且未最小化")
    wid, _ = result

    cmd = ["screencapture", "-l", str(wid), "-o", "-x", output_path]
    for attempt in range(1, SHOT_RETRIES + 1):
        try:
            subprocess.run(cmd, capture_output=True, timeout=10)
        except Exception:
            pass
        if os.path.exists(output_path) and os.path.getsize(output_path) >= 1000:
            return
        if attempt < SHOT_RETRIES:
            time.sleep(SHOT_RETRY_DELAY * attempt)
    raise RuntimeError("截图失败（可能需要在‘系统设置→屏幕录制’中授权）")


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
    """对图片做 OCR，返回 {imageWidth, imageHeight, blockCount, blocks:[...]}。"""
    exe = ensure_ocr_exe()
    r = subprocess.run([exe, image_path],
                       capture_output=True, text=True, timeout=OCR_RUN_TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError(f"OCR 执行失败: {r.stderr.strip()[:400] or r.returncode}")
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"OCR 输出解析失败: {e}")


# ============================================================
# 主流程
# ============================================================

def main() -> int:
    os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_path = os.path.join(SCREENSHOTS_DIR, f"wechat_{ts}.png")
    out_path = os.path.join(SCREENSHOTS_DIR, f"wechat_{ts}_chat.png")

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
            log.warning("当前不是普通聊天会话（公众号/服务号等），未裁剪")
        else:
            log.error("定位失败：%s", reason)
            return 1
        return 0

    # 3) 裁剪
    try:
        img.convert("RGB").crop(lay.crop_box()).save(out_path)
    except Exception as e:
        log.error("裁剪保存失败: %s", e)
        return 1

    # 4) OCR
    try:
        ocr = ocr_image(out_path)
        json_path = os.path.splitext(out_path)[0] + ".json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(ocr, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.error("OCR 失败: %s", e)
        return 1

    # 5) 结果
    w = lay.window
    action = "复用缓存" if method == "profile" else "已检测并缓存"
    blocks = ocr.get("blocks", [])
    log.info("完成 窗口 %d×%dpx  %s  分栏 x=%d  输入框 y=%d",
             w.width, w.height, action, lay.divider_x, lay.input_top_y)
    log.info("裁剪 → %s", out_path)
    log.info("OCR %d 块 → %s", len(blocks), json_path)
    if blocks:
        preview = " ｜ ".join(b.get("text", "") for b in blocks[:6])
        log.info("文本预览：%s", preview)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
