# 微信窗口截图与文本识别 - 实施计划

## 目标

截取微信窗口截图，进行 OCR 文本识别，将结果存入数据库，实现对话内容的自动采集与检索。

---

## 当前进度总览

| 阶段 | 状态 | 说明 |
|------|------|------|
| Phase 1: 截图 + 裁剪 | ✅ 已完成 | `wechat_crop.py` 自动截图 + 自适应裁剪聊天面板 |
| Phase 2: OCR | ✅ 已完成 | `ocr_vision.swift`（Swift Vision，中文精准） |
| Phase 2.5: OCR + 裁剪集成 | ✅ 已完成 | `wechat_crop.py` 裁剪后自动 OCR，结果存 `*_chat.json` |
| Phase 3: SQLite 存储 | ⬜ 待实现 | 表结构设计 + 存储截图路径 + OCR 结果 |
| Phase 4: 自动化流水线 | ⬜ 待实现 | 滚动 + 截图 + 裁剪 + OCR + 入库 全流程串联 |

---

## 文件清单

| 文件 | 状态 | 说明 |
|------|------|------|
| `wechat_crop.py` | ✅ 可用 (无参运行) | 主工具：截图 → 定位 → 裁剪 → OCR，按窗口尺寸缓存 |
| `ocr_vision.swift` | ✅ 可用 (100行) | Swift CLI OCR 工具，输出 JSON；被 `wechat_crop.py` 自动编译调用 |
| `log_util.py` | ✅ 可用 | 统一日志模块：各脚本 `get_logger(name)` → `logs/<name>.log`（1MB×4 轮转） |
| `build_plan.md` | 📄 本文件 | 实施计划与进度记录 |
| `README.md` | 空 | 待写 |
| `screenshots/` | 运行期目录 | 截图输出（`.gitignore` 忽略） |
| `logs/` | 运行期目录 | 各脚本运行日志（`.gitignore` 忽略） |


---

## 日志模块（`log_util.py`）

各脚本统一通过它写日志，互不干扰：

```python
import log_util
log = log_util.get_logger("wechat_crop")
log.info("...")     # 控制台只显示消息；文件带 时间/级别/脚本/行号
log.error("...")    # 出错也写入同一文件
```

- 输出：`logs/<脚本名>.log`，每脚本一个文件
- 轮转：单文件 1MB × 保留 3 份，不会无限增长
- 控制台：仅消息本身；文件：`时间 [级别] 脚本 (文件:行号): 消息`
- 已接入 `wechat_crop.py`（截图/定位/裁剪/异常全记录）

---

## Phase 1: 截图 + 裁剪（已完成）

### 已实现：`wechat_crop.py`

**一条命令，无任何参数**：

```
python wechat_crop.py            # 截图 → 定位 → 裁剪 → 缓存
```

内部流程：
- **截图**：自动查找微信窗口 ID → `screencapture -l` 截图（失败重试；文件大小校验）
- **定位**：首次遇到某窗口尺寸 → 检测两条边界；之后同尺寸 → 直接用缓存比例硬切（含"输入框仍存在"校验，公众号不会误命中）
- **裁剪**：输出到 `screenshots/wechat_<时间戳>_chat.png`
- **缓存**：`screenshots/.layout_cache.json`，按窗口尺寸（`WxH`）存储
- **窗口面积变化 → 缓存键变化 → 自动重新标定**
- **异常**：找不到微信 / 截图失败 / 定位失败 → 打印原因并退出（非零返回码）；公众号等非聊天页 → 提示跳过

设计原则：`less is more`，不设任何命令行开关。

**裁剪算法**：
- 几何检测靠 numpy 统计（梯度能量 + 相对亮度台阶），不依赖 OCR
- 左边界：检测侧边栏与聊天区域的分界竖线。判据 = 全高覆盖率（竖线贯穿全高）+ 相对亮度台阶（两侧均值差 / 联合噪声，浅/深色/任意配色通用）
- 下边界：检测输入框上沿（等宽横边 + 下方空白 + 上下相对亮度台阶）
- 右边界 = 窗口右边缘，上边界 = 窗口上边缘
- 边界坐标按窗口尺寸缓存复用（尺寸不变时硬切，尺寸变化自动重标定）

**实测结果**：
- 分隔线检测：X=641 (28.87%)
- 输入框检测：Y=1043 (66.18%)
- 裁剪输出：1578×1042px
- 非聊天页面正确跳过

**依赖**：`numpy`, `Pillow`, `pyobjc-framework-Quartz`, `pyobjc-framework-ApplicationServices`

### 窗口检测

- 使用 `CGWindowListCopyWindowInfo` 查找微信进程
- 过滤条件：`kCGWindowLayer == 0`（不要求 `kCGWindowIsOnscreen`，允许后台截图）
- 截图命令：`screencapture -l <windowID>`
- 需要「屏幕录制」权限

### 自动滚动（尚未实现）

微信不支持 Accessibility API 滚动（仅暴露 3 个 AXButton + 1 个 AXGroup），需模拟键鼠：
- AppleScript 将微信切到前台
- 模拟 Page Up / 方向键滚动
- 对比连续截图判断是否到顶
- 截完后切回用户之前的 App

---

## Phase 2: OCR（工具已就绪）

### 已实现：`ocr_vision.swift`

**功能**：
- 调用 macOS Vision `VNRecognizeTextRequest`
- 语言：`["zh-Hans", "en-US"]`
- 输出 JSON：`{ imageWidth, imageHeight, blockCount, blocks: [{ text, confidence, x, y, width, height, yPercent, xPercent }] }`
- 按 Y 坐标排序（从上到下）

**实测**：中文识别完美（`我妈`、`不用，我们中午有那个，炖鱼啊。`、`发送`）

**调用方式**：`swift ocr_vision.swift <图片路径>` → stdout 输出 JSON

### pyobjc 方案已废弃

pyobjc 调用同一 Vision API 时中文输出乱码（英文/数字正常），原因不明。Swift 直接调用无此问题。

---

## Phase 2.5: OCR + 裁剪集成（已完成）

`wechat_crop.py` 的 `main()` 流程：

```
截图 → prepare(去阴影) → 定位(缓存/检测) → 裁剪 → OCR → 存 JSON → 写日志
```

- `ensure_ocr_exe()`：把 `ocr_vision.swift` 用 `swiftc -O` 编译成 `ocr_vision` 二进制
  （首次或源文件更新才重编，之后直接运行，避免每次慢编译；二进制已在 `.gitignore`）
- `ocr_image(path)`：运行二进制、解析其 JSON 输出
- 结果写入 `<裁剪图>.json`（含 `blockCount`、每块的 `text/confidence/x/y/width/height/百分比`）
- 全部通过 `log_util` 记录到 `logs/wechat_crop.log`

实测：合成聊天图裁剪后 OCR 正确读出「我妈：中午吃炖鱼」「好的 hello 123」，坐标与文字块一致。

---

## Phase 3: SQLite 数据存储（待实现）

**目标**：将截图路径 + OCR 识别文本存入 SQLite

**表结构设计**：

```sql
-- 截图记录
CREATE TABLE screenshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    window_title TEXT,          -- 联系人名/群名（从 OCR 顶部提取）
    window_width INTEGER,
    window_height INTEGER
);

-- OCR 识别结果（每行一个文字块）
CREATE TABLE ocr_blocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    screenshot_id INTEGER NOT NULL REFERENCES screenshots(id),
    text TEXT NOT NULL,
    confidence REAL,
    x INTEGER, y INTEGER,
    width INTEGER, height INTEGER,
    y_percent REAL, x_percent REAL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 去重后的消息记录（可选，后期优化）
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    screenshot_id INTEGER REFERENCES screenshots(id),
    sender TEXT,           -- 发送方（左/右气泡推断）
    content TEXT,          -- 消息文本
    captured_at TIMESTAMP,
    UNIQUE(screenshot_id, content)  -- 同一截图内去重
);

CREATE INDEX idx_ocr_text ON ocr_blocks(text);
CREATE INDEX idx_messages_content ON messages(content);
CREATE INDEX idx_screenshots_time ON screenshots(captured_at);
```

---

## Phase 4: 自动化流水线（待实现）

**目标**：滚动 + 截图 + 裁剪 + OCR + 入库 全流程自动化

**流程**：
```
启动
  │
  ▼
将微信切到前台 (osascript)
  │
  ▼
循环：
  ├─ 截图 + 裁剪 (wechat_crop.py，自动标定/复用)
  ├─ OCR (swift ocr_vision.swift)
  ├─ 页面过滤（非聊天页面跳过）
  ├─ 入库 (SQLite)
  ├─ 对比上一张截图（是否变化）
  │   ├─ 无变化 → 已到顶，终止
  │   └─ 有变化 → 继续
  ├─ Page Up 滚动
  ├─ 等待 0.5-1s 渲染
  └─ 回到循环开头
  │
  ▼
切回用户之前的 App
  │
  ▼
输出采集摘要
```

**支持模式**：
- 手动触发：`python wechat_pipeline.py --once`
- 定时采集：`python wechat_pipeline.py --interval 60`（每 60 秒截一次）
- 滚动采集：`python wechat_pipeline.py --scroll`（从当前位翻到顶部）

**查询接口**（后期）：
- 按时间范围检索：`python wechat_query.py --from 2026-12-01 --to 2026-12-09`
- 按关键词检索：`python wechat_query.py --search "炖鱼"`
- 按联系人检索：`python wechat_query.py --contact "我妈"`

---

## 技术栈

| 组件 | 方案 | 状态 |
|------|------|------|
| 窗口截图 | `screencapture -l` + pyobjc CG | ✅ 可用 |
| 聊天面板裁剪 | numpy 梯度能量 + 相对亮度台阶（尺度无关） | ✅ 可用 |
| OCR | Vision framework via Swift CLI | ✅ 可用 |
| OCR + 裁剪集成 | swiftc 编译缓存 + subprocess 调用 | ✅ 可用 |
| 数据库 | SQLite (Python 内置) | ⬜ 待实现 |
| 自动滚动 | AppleScript + CGEvent 键盘模拟 | ⬜ 待实现 |
| 流水线编排 | Python 主脚本 | ⬜ 待实现 |

**Python 依赖**：`numpy`, `Pillow`, `pyobjc-core`, `pyobjc-framework-Quartz`, `pyobjc-framework-ApplicationServices`, `pyobjc-framework-Cocoa`

**系统权限**：屏幕录制（截图）、辅助功能（键盘模拟）

---

## 缺陷修复记录（wechat_crop.py 全量体检后）

对 `wechat_crop.py` 逐段审查后修复的问题（注：后续经"less is more"简化，已删除 CLI 开关，保留核心健壮性）：

| # | 问题 | 修复方式 |
|---|------|---------|
| 1 | 红绿灯锚点写死 @DPR2 像素偏移、换分辨率即失效 | 删除红绿灯检测（`screencapture -l` 本身就是窗口图，用不到锚点） |
| 2 | 截图失败无重试 | `screencapture` 失败重试（`SHOT_RETRIES=3`）+ 文件大小校验 |
| 3 | 分栏检测假设左栏一定存在，折叠侧栏会失败 | 无分栏时假设聊天区占满全宽，仍可正常裁剪 |
| 4 | 亮度台阶用绝对差（5/2.5），换配色/深色主题即失效 | 改为相对量 `_step_z`（均值差 / 联合噪声），浅/深色/任意配色通吃，删除 `_adaptive_params` 与深色分支 |
| 5 | `dx`/`dy` 梯度矩阵被重复计算 | `_diffs()` 一次性算好并复用 |
| 6 | 台阶测量被输入框/气泡污染 | 台阶只在"输入框以上的纯背景行"上量 |
| 7 | 多窗口不做验证，取到不确定窗口 | `get_wechat_window_id()` 收集全部候选，按面积选主窗口 |
| 8 | 死代码：`DIV_MIN_ENERGY_RATIO` 定义但未使用 | 删除 |
| 9 | 异常无清晰报错 | `main()` 统一捕获，打印中文原因并返回非零码 |
| — | 缓存对"同尺寸但不同类会话"误命中 | 缓存命中时校验"输入框仍存在"，公众号/服务号不会被误当成聊天 |

**验证**：合成图测试覆盖——正常聊天（检出分栏 x=300）、侧栏折叠、公众号（broadcast，且同尺寸不被缓存误判）、深色主题、**极低对比度（仅 2 级灰度差）**；缓存管线"首次检测→同尺寸复用→换尺寸重检测→换回旧尺寸复用"全部通过（8/8）。

---

## 探测记录

| 日期 | 内容 | 结果 |
|------|------|------|
| 2026-12-09 | 探测微信 Accessibility 属性 | 微信仅暴露 3 个 AXButton，无滚动区域，方案 A 不可行 |
| 2026-12-09 | 测试 pyobjc Vision OCR | 中文乱码，英文正常，废弃 |
| 2026-12-09 | Swift Vision OCR | 中文完美，确认采用 |
| 2026-12-09 | 实现 `wechat_crop.py` | 自动截图 + 自适应裁剪成功，分隔线 X=641, 输入框 Y=1043 |
| 2026-12-09 | 清理实验文件 | 删除 5 个探测/测试脚本，保留 2 个核心文件 |
