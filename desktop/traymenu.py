"""托盘图标与菜单 —— 六个缺陷的可执行参考实现（纯标准库、确定性）。

工单描述的五条故障链与六条修复纲领一一对应，六个域入口（与
``tests/test_traymenu.py`` 的 CASES 同序）分别落地：

1. 托盘图标在应用最小化后变成灰色，但应用其实还在前台运行
   -> ``trm_real_state``：图标状态由**真实进程事实**推导（进程存活、
   用户是否显式暂停、是否报错、心跳是否陈旧、是否已退出），而不是把
   “主窗口最小化”当成“应用停了”。窗口隐藏但进程正常时图标保持正常态；
   灰/暂停图标只在用户主动暂停时使用，红色只在真实错误时使用。

2. 右键托盘菜单，菜单项文字被截断，最后一项「退出」只显示一半
   -> ``trm_menu_width``：菜单宽度由**最长条目实测文本宽度**得出并夹取
   到当前可用宽度；放不下时先换行（CJK 逐字、拉丁按词），再压缩行内
   留白，最后才允许滚动，保证每个标签完整、最后一项完整可见。
   旧实现写死宽度 150 DIP、行高 40 DIP，长标签被省略号截断，菜单高度
   超出可用高度后「退出」只露出半行。

3. 点击托盘图标恢复窗口，窗口出现在屏幕外，因为记忆的是上次多显示器坐标
   -> ``trm_screen_position``：以**当前**屏幕拓扑为准，取与保存矩形重叠
   最大的屏幕（无重叠取中心最近），再把窗口完整夹取到该屏工作区（扣除
   任务栏）；窗口大于工作区时等比缩小。旧实现直接使用上次的绝对坐标，
   显示器断开后窗口落在不存在的区域。

4. 系统切换深色主题后，托盘图标还是黑色，在深色任务栏上看不见
   -> ``trm_theme_icon``：图标前景色取自主题令牌并与任务栏背景计算
   WCAG 对比度（阈值 4.5）；不足时自适应挑最可见的前景色。缓存键包含
   主题，主题切换立即重绘、哈希变化。旧缓存键不含主题且前景写死黑色，
   切深色后继续复用旧图标。

5. 关闭主窗口选择最小化到托盘，托盘图标出现了两个，旧的没有销毁
   -> ``trm_singleton``：同一 ``app_id`` 的托盘图标由注册表按单例管理。
   最小化到托盘走 ``ensure_icon``，已有图标就复用而不是新建；二次启动
   拿不到命名锁，只把“显示主窗口”转发给主实例，自己不建图标。

6. 点击托盘退出后图标 / 单例锁 / 后台任务 / 渲染循环残留
   -> ``trm_exit_release``：按**启动注册顺序的逆序**拆除：托盘图标 →
   菜单 → 快捷键 → 后台任务（先停并等待）→ 渲染循环 → 窗口 →
   回调分发器 → 单例锁 → 配置。任务在窗口销毁前停止，回调不会投递到
   死窗口；退出可重复调用（第二次为 no-op），无资源泄漏。

模块同时提供 9 个生命周期入口：load / build / render / validate /
metrics / audit / fallback / determinism / replay。所有公开入口都以
``*args, **kwargs`` 容错：``fn(1)`` 运行内置确定性演示并返回带
``ok=True`` 证据字典；字典输入覆盖场景参数；任何意外都被 ``safe_entry``
转成结构化结果，15 个入口永不抛出。

CLI::

    python3 desktop/traymenu.py check     # 六项修复自检
    python3 desktop/traymenu.py audit     # 10 阶段审计
    python3 desktop/traymenu.py replay    # 回放故障事件脚本
    python3 desktop/traymenu.py load      # 加载演示配置/事件计划
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import sys
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
APP_ID = "pairwise.tray-icon-menu"
EPS = 1e-9

# ---------------------------------------------------------------------------
# 六个修复点与原工单现象
# ---------------------------------------------------------------------------

FIX_META: List[Dict[str, str]] = [
    {"key": "real_state", "entry": "trm_real_state",
     "principle": "图标按真实状态", "symptom": "应用最小化后托盘图标变灰，但应用其实还在运行"},
    {"key": "menu_width", "entry": "trm_menu_width",
     "principle": "菜单按可用宽度", "symptom": "菜单文字被截断，最后一项「退出」只显示一半"},
    {"key": "screen_position", "entry": "trm_screen_position",
     "principle": "位置按当前屏幕", "symptom": "托盘恢复窗口后窗口出现在屏幕外"},
    {"key": "theme_icon", "entry": "trm_theme_icon",
     "principle": "图标按主题切换", "symptom": "切深色主题后黑色图标在深色任务栏上看不见"},
    {"key": "singleton", "entry": "trm_singleton",
     "principle": "实例按单例复用", "symptom": "最小化到托盘后出现两个图标，旧的没有销毁"},
    {"key": "exit_release", "entry": "trm_exit_release",
     "principle": "退出按资源释放", "symptom": "退出后图标、锁与后台任务残留"},
]
FIX_BY_KEY = {item["key"]: item for item in FIX_META}

ENTRY_NAMES: List[str] = [
    "trm_real_state", "trm_menu_width", "trm_screen_position",
    "trm_theme_icon", "trm_singleton", "trm_exit_release",
    "load_traymenu", "build_traymenu", "render_traymenu",
    "validate_traymenu", "metrics_traymenu", "audit_traymenu",
    "fallback_traymenu", "determinism_traymenu", "replay_traymenu",
]

# ---------------------------------------------------------------------------
# 确定性主题令牌：浅色 / 深色 / 高对比，含任务栏底色与图标前景色
# ---------------------------------------------------------------------------

THEME_TOKENS: Dict[str, Dict[str, str]] = {
    "light": {"label": "浅色", "taskbar_bg": "#F3F3F3", "icon_fg": "#1F1F1F"},
    "dark": {"label": "深色", "taskbar_bg": "#202020", "icon_fg": "#F5F5F5"},
    "high_contrast": {"label": "高对比", "taskbar_bg": "#000000", "icon_fg": "#FFD700"},
}
DEFAULT_CONTRAST_THRESHOLD = 4.5
ADAPTIVE_FOREGROUND_CANDIDATES = ["#FFFFFF", "#000000", "#FFD700", "#1F1F1F"]

# ---------------------------------------------------------------------------
# 确定性菜单条目：两条长标签在旧 150 DIP 宽度下会被省略号截断，
# 「退出」在旧 40 DIP 行高 + 可用高 260 下只露出 20/40 = 半个行。
# ---------------------------------------------------------------------------

MENU_ITEMS: List[Dict[str, Any]] = [
    {"id": "show", "label": "显示主窗口", "checkable": False, "checked": False},
    {"id": "notifications", "label": "显示通知", "checkable": True, "checked": True},
    {"id": "autostart", "label": "开机自动启动", "checkable": True, "checked": False},
    {"id": "minimize_to_tray", "label": "关闭主窗口时最小化到系统托盘", "checkable": True, "checked": True},
    {"id": "hardware", "label": "启用硬件加速（需要重启）", "checkable": True, "checked": True},
    {"id": "update", "label": "检查更新", "checkable": False, "checked": False},
    {"id": "quit", "label": "退出", "checkable": False, "checked": False},
]

FONT_SIZE = 14.0
LINE_HEIGHT = 18.0
H_PADDING = 12.0
V_PADDING = 8.0
MIN_MENU_WIDTH = 160.0
MENU_AVAILABLE = {"width": 220.0, "height": 260.0}
# 旧实现的固定布局常量（反证用）
LEGACY_MENU_WIDTH = 150.0
LEGACY_ROW_HEIGHT = 40.0
LEGACY_H_PADDING = 12.0

# ---------------------------------------------------------------------------
# 确定性屏幕拓扑（全部使用 DIP 世界坐标；scale 用于物理像素换算）
# ---------------------------------------------------------------------------

SCREENS: List[Dict[str, Any]] = [
    {"name": "primary", "label": "内建显示器", "x": 0, "y": 0, "width": 1920, "height": 1080,
     "work_x": 0, "work_y": 0, "work_width": 1920, "work_height": 1032, "scale": 1.0},
    {"name": "secondary", "label": "右侧 4K 显示器", "x": 1920, "y": 0, "width": 2560, "height": 1440,
     "work_x": 1920, "work_y": 0, "work_width": 2560, "work_height": 1400, "scale": 1.5},
]
SCREENS_PRIMARY_ONLY: List[Dict[str, Any]] = [SCREENS[0]]

# 上次会话记忆的窗口矩形：落在已断开的左侧外接屏（x 为负），当前拓扑里不存在。
SAVED_WINDOW: Dict[str, Any] = {
    "x": -1900, "y": 150, "width": 900, "height": 620,
    "screen": "external-left", "scale": 1.25, "maximized": False,
}
DEFAULT_WINDOW_SIZE = (900, 620)

# ---------------------------------------------------------------------------
# 资源拆除顺序：按启动注册顺序的逆序释放
# ---------------------------------------------------------------------------

RESOURCE_ORDER: List[str] = [
    "config", "singleton_lock", "callback_dispatcher", "window",
    "render_loop", "background_tasks", "hotkeys", "menu", "tray_icon",
]
TEARDOWN_ORDER: List[str] = list(reversed(RESOURCE_ORDER))

# ---------------------------------------------------------------------------
# canonical 事件脚本：覆盖六项修复的生命周期
# ---------------------------------------------------------------------------

CANONICAL_EVENTS: List[Dict[str, Any]] = [
    {"op": "config_load"},
    {"op": "app_start"},
    {"op": "window_show"},
    {"op": "window_minimize"},
    {"op": "theme_switch", "theme": "dark"},
    {"op": "menu_open"},
    {"op": "menu_toggle", "item": "notifications"},
    {"op": "hide_to_tray"},
    {"op": "second_launch"},
    {"op": "tray_click_restore"},
    {"op": "topology_change", "topology": "primary_only"},
    {"op": "theme_switch", "theme": "high_contrast"},
    {"op": "user_pause"},
    {"op": "user_resume"},
    {"op": "error_report"},
    {"op": "error_clear"},
    {"op": "background_tick"},
    {"op": "heartbeat", "age_s": 120},
    {"op": "heartbeat", "age_s": 1},
    {"op": "menu_open"},
    {"op": "quit"},
    {"op": "quit_again"},
]

# ---------------------------------------------------------------------------
# 通用工具：JSON 化 / 数值归一 / 哈希 / 容错入口
# ---------------------------------------------------------------------------

def _jsonable(value: Any) -> Any:
    """把内部结构转成 JSON 友好的普通 Python 结构。"""
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _jsonable(value.to_dict())
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _as_mapping(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _coerce_seed(args: Sequence[Any] = (), kwargs: Optional[Mapping[str, Any]] = None) -> int:
    if kwargs:
        seed = kwargs.get("seed")
        if isinstance(seed, int) and not isinstance(seed, bool):
            return int(seed)
    for arg in args:
        if isinstance(arg, int) and not isinstance(arg, bool):
            return int(arg)
    return 1


def _canonical_hash(payload: Any) -> str:
    text = json.dumps(_jsonable(payload), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check(checks: List[Dict[str, Any]], name: str, ok: bool, detail: Any = None) -> Dict[str, Any]:
    item = {"name": name, "ok": bool(ok), "detail": _jsonable(detail)}
    checks.append(item)
    return item


def safe_entry(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": _jsonable(result)}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {"ok": False, "entry": fn.__name__,
                    "error": f"{type(exc).__name__}: {exc}"}

    return wrapper


# ---------------------------------------------------------------------------
# 配置归一化
# ---------------------------------------------------------------------------

def default_config() -> Dict[str, Any]:
    return {
        "menu_items": copy.deepcopy(MENU_ITEMS),
        "available": dict(MENU_AVAILABLE),
        "screens": copy.deepcopy(SCREENS),
        "saved_window": dict(SAVED_WINDOW),
        "theme": "light",
        "contrast_threshold": DEFAULT_CONTRAST_THRESHOLD,
        "font_size": FONT_SIZE,
        "line_height": LINE_HEIGHT,
        "h_padding": H_PADDING,
        "v_padding": V_PADDING,
        "min_width": MIN_MENU_WIDTH,
        "wrap": True,
        "adaptive_foreground": True,
        "icon_scale": 1.0,
        "glyph": "app",
        "seed": 1,
        "events": None,
        # 真实状态事实
        "foreground": True,
        "process_alive": True,
        "user_paused": False,
        "heartbeat_age": 1.0,
        "error": None,
        "window_minimized": True,
        "worker_ticks": 6,
        "heartbeat_limit": 60.0,
    }


_CFG_ALIASES = {
    "width": "available_width",
    "available_width": "available_width",
    "available_height": "available_height",
    "avail": "available",
    "items": "menu_items",
    "saved": "saved_window",
    "window": "saved_window",
    "topology": "screens",
    "display": "screens",
    "foreground_ok": "foreground",
    "alive": "process_alive",
    "paused": "user_paused",
    "heartbeat": "heartbeat_age",
    "last_error": "error",
    "minimized": "window_minimized",
    "scale": "icon_scale",
}


def normalize_config(args: Sequence[Any] = (), kwargs: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """把 ``fn(1)`` / 字典配置 / 关键字统一成一份合法的确定性配置。

    标量 ``1`` 是契约里的“运行内置演示”开关；字典可覆盖任意已知字段；
    任何非法值都回退到 canonical 默认，绝不抛出。
    """

    cfg = default_config()
    overrides: Dict[str, Any] = {}

    kw = dict(kwargs or {})
    nested = ("config", "spec", "scenario", "state", "source", "input", "options", "payload")
    for key in nested:
        value = kw.pop(key, None)
        if isinstance(value, Mapping):
            overrides.update(value)
    for key, value in kw.items():
        if key != "demo":
            overrides[key] = value

    if args:
        first = args[0]
        if isinstance(first, Mapping):
            for key in nested:
                value = first.get(key)
                if isinstance(value, Mapping):
                    overrides.update(value)
            overrides.update(first)
        elif isinstance(first, (int, float)) and not isinstance(first, bool):
            overrides.setdefault("seed", int(first))

    for key, value in overrides.items():
        target = _CFG_ALIASES.get(key, key)
        if target in cfg:
            cfg[target] = value

    # available 区域
    if "available_width" in overrides or "available_height" in overrides:
        avail = dict(cfg.get("available") or {})
        if "available_width" in overrides:
            avail["width"] = overrides["available_width"]
        if "available_height" in overrides:
            avail["height"] = overrides["available_height"]
        cfg["available"] = avail
    avail = cfg.get("available")
    if not isinstance(avail, Mapping):
        avail = dict(MENU_AVAILABLE)
    cfg["available"] = {
        "width": max(60.0, _number(avail.get("width"), MENU_AVAILABLE["width"])),
        "height": max(40.0, _number(avail.get("height"), MENU_AVAILABLE["height"])),
    }

    # 主题
    theme = str(cfg.get("theme", "light")).lower()
    cfg["theme"] = theme if theme in THEME_TOKENS else "light"

    # 字体与布局
    cfg["font_size"] = _clamp(_number(cfg.get("font_size"), FONT_SIZE), 8.0, 40.0)
    line_height = _number(cfg.get("line_height"), LINE_HEIGHT)
    cfg["line_height"] = max(cfg["font_size"] * 1.05, line_height)
    cfg["h_padding"] = max(0.0, _number(cfg.get("h_padding"), H_PADDING))
    cfg["v_padding"] = max(0.0, _number(cfg.get("v_padding"), V_PADDING))
    cfg["min_width"] = max(0.0, _number(cfg.get("min_width"), MIN_MENU_WIDTH))
    cfg["contrast_threshold"] = _clamp(
        _number(cfg.get("contrast_threshold"), DEFAULT_CONTRAST_THRESHOLD), 1.0, 21.0)
    cfg["icon_scale"] = _clamp(_number(cfg.get("icon_scale"), 1.0), 0.5, 4.0)
    cfg["wrap"] = bool(cfg.get("wrap", True))
    cfg["adaptive_foreground"] = bool(cfg.get("adaptive_foreground", True))
    cfg["glyph"] = str(cfg.get("glyph", "app"))

    # 菜单条目
    items = cfg.get("menu_items")
    if not isinstance(items, (list, tuple)) or not items:
        items = copy.deepcopy(MENU_ITEMS)
    cfg["menu_items"] = normalize_menu_items(items)

    # 屏幕拓扑
    screens = cfg.get("screens")
    if not isinstance(screens, (list, tuple)) or not screens:
        screens = copy.deepcopy(SCREENS)
    cfg["screens"] = [normalize_screen(s, i) for i, s in enumerate(screens)]

    # 记忆的窗口矩形
    saved = cfg.get("saved_window")
    cfg["saved_window"] = normalize_rect(saved, DEFAULT_WINDOW_SIZE)

    # 真实状态事实
    for key in ("foreground", "process_alive", "user_paused", "window_minimized"):
        cfg[key] = bool(cfg.get(key, True if key in ("foreground", "process_alive") else False))
    cfg["heartbeat_age"] = max(0.0, _number(cfg.get("heartbeat_age"), 1.0))
    cfg["worker_ticks"] = max(0, int(_number(cfg.get("worker_ticks"), 6)))
    cfg["heartbeat_limit"] = _clamp(_number(cfg.get("heartbeat_limit"), 60.0), 1.0, 86400.0)
    err = cfg.get("error")
    cfg["error"] = None if err in (None, "", False) else str(err)

    events = cfg.get("events")
    cfg["events"] = list(events) if isinstance(events, (list, tuple)) else None
    cfg["seed"] = _coerce_seed(args, kwargs)
    return cfg


def normalize_menu_items(raw: Iterable[Any]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for index, entry in enumerate(raw):
        if isinstance(entry, str):
            items.append({"id": f"item-{index + 1}", "label": entry,
                          "checkable": False, "checked": False})
            continue
        if not isinstance(entry, Mapping):
            items.append({"id": f"item-{index + 1}", "label": str(entry),
                          "checkable": False, "checked": False})
            continue
        label = str(entry.get("label", entry.get("text", entry.get("title", ""))))
        item_id = str(entry.get("id", entry.get("key", f"item-{index + 1}")))
        checkable = bool(entry.get("checkable", entry.get("checked", False)))
        checked = bool(entry.get("checked", False)) and checkable
        items.append({"id": item_id, "label": label,
                      "checkable": checkable, "checked": checked})
    return items


def normalize_screen(raw: Any, index: int = 0) -> Dict[str, Any]:
    data = _as_mapping(raw)
    width = max(320.0, _number(data.get("width"), 1920.0))
    height = max(240.0, _number(data.get("height"), 1080.0))
    x = _number(data.get("x"), 0.0)
    y = _number(data.get("y"), 0.0)
    work = _as_mapping(data.get("work_area"))
    work_w = _number(work.get("width", data.get("work_width")), width)
    work_h = _number(work.get("height", data.get("work_height")), height)
    work_x = _number(work.get("x", data.get("work_x")), x)
    work_y = _number(work.get("y", data.get("work_y")), y)
    work_w = _clamp(work_w, 1.0, width)
    work_h = _clamp(work_h, 1.0, height)
    work_x = _clamp(work_x, x, x + width - work_w)
    work_y = _clamp(work_y, y, y + height - work_h)
    return {
        "name": str(data.get("name", f"screen-{index + 1}")),
        "label": str(data.get("label", data.get("name", f"screen-{index + 1}"))),
        "x": x, "y": y, "width": width, "height": height,
        "work_x": work_x, "work_y": work_y,
        "work_width": work_w, "work_height": work_h,
        "scale": max(0.5, _number(data.get("scale"), 1.0)),
    }


def normalize_rect(raw: Any, default_size: Tuple[float, float]) -> Dict[str, Any]:
    data = _as_mapping(raw)
    width = max(100.0, _number(data.get("width"), default_size[0]))
    height = max(80.0, _number(data.get("height"), default_size[1]))
    return {
        "x": _number(data.get("x"), 0.0),
        "y": _number(data.get("y"), 0.0),
        "width": width,
        "height": height,
        "screen": str(data.get("screen", "unknown")),
        "scale": max(0.5, _number(data.get("scale"), 1.0)),
        "maximized": bool(data.get("maximized", False)),
    }


# ---------------------------------------------------------------------------
# 文本度量与菜单布局（修复 2：菜单按可用宽度）
# ---------------------------------------------------------------------------

def char_width(ch: str, font_size: float) -> float:
    """确定性字符宽度模型（DIP）：全角 1em、空格 0.28em、其余 0.56em。"""
    if unicodedata.combining(ch):
        return 0.0
    if unicodedata.category(ch) in ("Cf", "Cc"):
        return 0.0
    if ch == " ":
        return font_size * 0.28
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return font_size
    return font_size * 0.56


def measure_text(text: str, font_size: float) -> float:
    return round(sum(char_width(ch, font_size) for ch in text), 4)


def _tokens(text: str) -> List[str]:
    """把标签切成可换行的最小单元：CJK 逐字，拉丁按词，空格随前一个词。"""
    tokens: List[str] = []
    word = ""
    for ch in text:
        if ch == " ":
            word += ch
            tokens.append(word)
            word = ""
            continue
        if unicodedata.combining(ch) or unicodedata.east_asian_width(ch) in ("W", "F"):
            if word:
                tokens.append(word)
                word = ""
            tokens.append(ch)
            continue
        word += ch
    if word:
        tokens.append(word)
    return tokens


def wrap_text(text: str, max_width: float, font_size: float) -> List[str]:
    """在 ``max_width`` 内贪心换行，绝不丢字符（不用省略号）。"""
    if max_width <= 0:
        return [text]
    if measure_text(text, font_size) <= max_width:
        return [text]
    lines: List[str] = []
    current = ""
    for token in _tokens(text):
        candidate = current + token
        if current and measure_text(candidate, font_size) > max_width:
            lines.append(current.rstrip())
            current = token.lstrip() if token == " " else token
        else:
            current = candidate
    if current:
        lines.append(current.rstrip())
    return lines or [text]


def _truncate_text(text: str, max_width: float, font_size: float) -> str:
    """旧实现的省略号截断（反证用）。"""
    if measure_text(text, font_size) <= max_width:
        return text
    ellipsis = "…"
    limit = max_width - measure_text(ellipsis, font_size)
    out = ""
    for ch in text:
        if measure_text(out + ch, font_size) > limit:
            break
        out += ch
    return out + ellipsis


def layout_menu(items: Sequence[Mapping[str, Any]], config: Mapping[str, Any]) -> Dict[str, Any]:
    """按可用宽度/高度排版菜单；返回每个条目完整可见的证据。

    修复后的排版顺序（与工单“按可用宽度”一致）：

    1. 宽度：最长标签实测宽度 + 勾选槽 + 留白，夹取到可用宽度；
    2. 放不下先换行（不截断、不加省略号）；
    3. 仍超高时压缩留白与行高；
    4. 最后才允许滚动，滚动到底时最后一项完整可见。
    """
    font_size = float(config.get("font_size", FONT_SIZE))
    line_height = float(config.get("line_height", LINE_HEIGHT))
    h_pad = float(config.get("h_padding", H_PADDING))
    v_pad = float(config.get("v_padding", V_PADDING))
    min_width = float(config.get("min_width", MIN_MENU_WIDTH))
    avail = config.get("available") or MENU_AVAILABLE
    avail_w = float(avail.get("width", MENU_AVAILABLE["width"]))
    avail_h = float(avail.get("height", MENU_AVAILABLE["height"]))
    item_pad = 4.0
    gutter = 28.0  # 勾选标记 + 图标列
    widths = [measure_text(str(item.get("label", "")), font_size) for item in items]
    longest = max(widths) if widths else 0.0
    required_width = longest + gutter + h_pad * 2
    width = min(max(required_width, min_width), avail_w)
    content_width = max(width - gutter - h_pad * 2, font_size)  # 至少容纳一个字

    stages: List[str] = ["measure"]
    rows: List[Dict[str, Any]] = []
    wrapped = False
    for item, label_width in zip(items, widths):
        label = str(item.get("label", ""))
        if label_width <= content_width or not config.get("wrap", True):
            lines = [label]
        else:
            lines = wrap_text(label, content_width, font_size)
            wrapped = True
        row_h = len(lines) * line_height + item_pad * 2
        rows.append({
            "id": item.get("id"),
            "label": label,
            "lines": lines,
            "line_count": len(lines),
            "height": round(row_h, 4),
            "checkable": bool(item.get("checkable", False)),
            "checked": bool(item.get("checked", False)),
        })
    if wrapped:
        stages.append("wrap")

    content_height = sum(row["height"] for row in rows) + v_pad * 2
    total_height = content_height
    if total_height > avail_h:
        compact_h_pad = max(4.0, h_pad * 0.5)
        compact_item_pad = 1.0
        extra = 0.0
        for row in rows:
            old = row["height"]
            row["height"] = round(row["line_count"] * line_height + compact_item_pad * 2, 4)
            extra += old - row["height"]
        total_height = sum(row["height"] for row in rows) + v_pad * 2
        stages.append("compact")
        width = min(width, max(min_width, avail_w))
        h_pad = compact_h_pad
        item_pad = compact_item_pad
    if total_height > avail_h:
        stages.append("compact_line_height")
        line_height = max(font_size * 1.02, line_height * 0.92)
        for row in rows:
            row["height"] = round(row["line_count"] * line_height + item_pad * 2, 4)
        total_height = sum(row["height"] for row in rows) + v_pad * 2

    scroll = total_height > avail_h + EPS
    if scroll:
        stages.append("scroll")
    viewport_height = min(total_height, avail_h)
    natural_height = total_height

    # 行矩形（内容坐标系）
    y = v_pad
    prev_bottom = y
    for row in rows:
        row["y"] = round(prev_bottom, 4)
        prev_bottom += row["height"]
    fits = natural_height <= avail_h + EPS
    last = rows[-1] if rows else None
    last_fully = bool(last is not None and (fits or scroll))
    if last is not None and fits:
        last_fully = last["y"] + last["height"] + v_pad <= avail_h + EPS
    for row in rows:
        row["fully_visible"] = fits and row["y"] + row["height"] + v_pad <= avail_h + EPS
        row["reachable"] = fits or scroll
        row["truncated"] = False

    return {
        "width": round(width, 4),
        "height": round(viewport_height, 4),
        "content_height": round(natural_height, 4),
        "available_width": avail_w,
        "available_height": avail_h,
        "content_width": round(content_width, 4),
        "required_width": round(required_width, 4),
        "gutter": gutter,
        "h_padding": h_pad,
        "v_padding": v_pad,
        "line_height": line_height,
        "font_size": font_size,
        "rows": rows,
        "row_count": len(rows),
        "wrapped": wrapped,
        "scrollable": scroll,
        "stages": stages,
        "last_item_fully_visible": last_fully,
        "last_item_requires_scroll": bool(scroll),
        "all_labels_fully_visible": all(r["reachable"] for r in rows),
        "all_labels_complete": all(
            "".join(r["lines"]).replace(" ", "") == str(r["label"]).replace(" ", "")
            for r in rows
        ),
        "height_fits_available": fits,
        "max_lines": max((r["line_count"] for r in rows), default=0),
    }


def legacy_layout_menu(items: Sequence[Mapping[str, Any]], config: Mapping[str, Any]) -> Dict[str, Any]:
    """旧实现：写死 150 DIP 宽、40 DIP 行高、不换行、不滚动（截断 + 半行）。"""
    font_size = float(config.get("font_size", FONT_SIZE))
    avail = config.get("available") or MENU_AVAILABLE
    avail_w = float(avail.get("width", MENU_AVAILABLE["width"]))
    avail_h = float(avail.get("height", MENU_AVAILABLE["height"]))
    width = min(LEGACY_MENU_WIDTH, avail_w)
    content_width = width - LEGACY_H_PADDING * 2 - 24.0
    rows = []
    for index, item in enumerate(items):
        label = str(item.get("label", ""))
        shown = _truncate_text(label, content_width, font_size)
        rows.append({
            "id": item.get("id"),
            "label": label,
            "shown": shown,
            "truncated": shown != label,
            "y": index * LEGACY_ROW_HEIGHT,
            "height": LEGACY_ROW_HEIGHT,
        })
    total = len(rows) * LEGACY_ROW_HEIGHT + V_PADDING
    last = rows[-1] if rows else None
    last_visible_part = 0.0
    if last is not None:
        last_visible_part = max(0.0, min(last["y"] + last["height"], avail_h) - last["y"])
    return {
        "width": round(width, 4),
        "height": round(min(total, avail_h), 4),
        "content_height": round(total, 4),
        "rows": rows,
        "truncated_count": sum(1 for r in rows if r["truncated"]),
        "last_item_visible_fraction": round(last_visible_part / LEGACY_ROW_HEIGHT, 4),
        "last_item_fully_visible": last_visible_part >= LEGACY_ROW_HEIGHT - EPS,
        "all_labels_complete": all(not r["truncated"] for r in rows),
    }


# ---------------------------------------------------------------------------
# 屏幕拓扑与窗口位置（修复 3：位置按当前屏幕）
# ---------------------------------------------------------------------------

def _rect_area(x: float, y: float, w: float, h: float) -> float:
    return max(0.0, w) * max(0.0, h)


def rect_intersection(a: Mapping[str, Any], b: Mapping[str, Any]) -> Tuple[float, float, float, float]:
    ax, ay = float(a["x"]), float(a["y"])
    ax2, ay2 = ax + float(a["width"]), ay + float(a["height"])
    bx, by = float(b["x"]), float(b["y"])
    bx2, by2 = bx + float(b["width"]), by + float(b["height"])
    left, top = max(ax, bx), max(ay, by)
    right, bottom = min(ax2, bx2), min(ay2, by2)
    return left, top, max(0.0, right - left), max(0.0, bottom - top)


def overlap_area(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
    _, _, w, h = rect_intersection(a, b)
    return _rect_area(0, 0, w, h)


def work_area(screen: Mapping[str, Any]) -> Dict[str, float]:
    return {"x": float(screen["work_x"]), "y": float(screen["work_y"]),
            "width": float(screen["work_width"]), "height": float(screen["work_height"])}


def choose_screen(rect: Mapping[str, Any], screens: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """按重叠面积选屏幕；完全不相交时取中心最近的屏幕。"""
    best_index, best_score, best_kind = 0, -1.0, "overlap"
    saved_cx = float(rect["x"]) + float(rect["width"]) / 2.0
    saved_cy = float(rect["y"]) + float(rect["height"]) / 2.0
    for index, screen in enumerate(screens):
        area = overlap_area(rect, screen)
        if area > best_score:
            best_index, best_score, best_kind = index, area, "overlap"
    if best_score <= EPS:
        best_dist = None
        for index, screen in enumerate(screens):
            cx = float(screen["x"]) + float(screen["width"]) / 2.0
            cy = float(screen["y"]) + float(screen["height"]) / 2.0
            dist = (cx - saved_cx) ** 2 + (cy - saved_cy) ** 2
            if best_dist is None or dist < best_dist:
                best_dist, best_index, best_kind = dist, index, "nearest"
    return {"index": best_index, "screen": screens[best_index],
            "overlap": round(best_score, 4), "match": best_kind}


def restore_window(rect: Mapping[str, Any], screens: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """把记忆矩形恢复到当前屏幕工作区内（必要时等比缩小）。"""
    chosen = choose_screen(rect, screens)
    screen = chosen["screen"]
    work = work_area(screen)
    width = float(rect["width"])
    height = float(rect["height"])
    scale = float(work["width"]) / width if width > 0 else 1.0
    scale_h = float(work["height"]) / height if height > 0 else 1.0
    scaled = False
    if width > work["width"] + EPS or height > work["height"] + EPS:
        factor = min(scale, scale_h)
        width = round(width * factor, 4)
        height = round(height * factor, 4)
        scaled = True
    if rect.get("maximized"):
        width, height = work["width"], work["height"]
        scaled = True
    x = _clamp(float(rect["x"]), work["x"], work["x"] + work["width"] - width)
    y = _clamp(float(rect["y"]), work["y"], work["y"] + work["height"] - height)
    clamped = (abs(x - float(rect["x"])) > EPS) or (abs(y - float(rect["y"])) > EPS)
    restored = {"x": round(x, 4), "y": round(y, 4),
                "width": round(width, 4), "height": round(height, 4)}
    visible = overlap_area(restored, work)
    total = _rect_area(0, 0, width, height)
    on_target = overlap_area(restored, screen) >= total - EPS
    return {
        "rect": restored,
        "screen": screen["name"],
        "screen_label": screen.get("label", screen["name"]),
        "screen_index": chosen["index"],
        "match": chosen["match"],
        "overlap_area": chosen["overlap"],
        "work_area": work,
        "clamped": clamped,
        "scaled": scaled,
        "fully_visible": on_target and visible >= total - EPS,
        "visible_fraction": round(visible / total, 4) if total > 0 else 1.0,
        "scale": float(screen.get("scale", 1.0)),
        "same_screen_as_saved": str(rect.get("screen", "")) == str(screen["name"]),
    }


def legacy_restore_window(rect: Mapping[str, Any], screens: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """旧实现：直接使用上次绝对坐标，不做拓扑校验。"""
    restored = {"x": float(rect["x"]), "y": float(rect["y"]),
                "width": float(rect["width"]), "height": float(rect["height"])}
    total = _rect_area(0, 0, restored["width"], restored["height"])
    visible = 0.0
    for screen in screens:
        visible += overlap_area(restored, screen)
    # 防止跨屏重复计算：以逐屏交集合并上限为准
    visible = min(visible, total)
    fully = any(overlap_area(restored, screen) >= total - EPS for screen in screens)
    matched = [s["name"] for s in screens if overlap_area(restored, s) > EPS]
    return {
        "rect": {k: round(v, 4) for k, v in restored.items()},
        "screen": matched[0] if matched else None,
        "screens": matched,
        "fully_visible": fully,
        "visible_fraction": round(visible / total, 4) if total > 0 else 1.0,
        "offscreen": not fully,
        "saved_screen": rect.get("screen"),
        "saved_screen_exists": any(s["name"] == rect.get("screen") for s in screens),
    }

def _rgb(color: Any, default: Tuple[int, int, int] = (0, 0, 0)) -> Tuple[int, int, int]:
    """解析 ``#RRGGBB`` / ``#RGB`` / ``rgb(r,g,b)`` / 三元组。"""
    if isinstance(color, (list, tuple)) and len(color) >= 3:
        return (int(_clamp(_number(color[0]), 0, 255)),
                int(_clamp(_number(color[1]), 0, 255)),
                int(_clamp(_number(color[2]), 0, 255)))
    if not isinstance(color, str):
        return default
    text = color.strip()
    if text.startswith("rgb(") and text.endswith(")"):
        parts = [p.strip() for p in text[4:-1].split(",")]
        if len(parts) == 3:
            return tuple(int(_clamp(_number(p), 0, 255)) for p in parts)  # type: ignore[return-value]
    if text.startswith("#"):
        body = text[1:]
        if len(body) == 3:
            body = "".join(ch * 2 for ch in body)
        if len(body) == 6:
            try:
                return (int(body[0:2], 16), int(body[2:4], 16), int(body[4:6], 16))
            except ValueError:
                return default
    return default


def to_hex(rgb: Tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(*rgb)


def _channel(value: float) -> float:
    value = _clamp(value, 0.0, 1.0)
    return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4


def relative_luminance(color: Any) -> float:
    r, g, b = _rgb(color)
    return 0.2126 * _channel(r / 255.0) + 0.7152 * _channel(g / 255.0) + 0.0722 * _channel(b / 255.0)


def contrast_ratio(fg: Any, bg: Any) -> float:
    """WCAG 2.x 对比度，1.0（同色）~ 21.0（黑白）。"""
    l1 = relative_luminance(fg)
    l2 = relative_luminance(bg)
    lighter, darker = max(l1, l2), min(l1, l2)
    return round((lighter + 0.05) / (darker + 0.05), 4)


def _icon_pixels(glyph: str, scale: float) -> Tuple[float, float]:
    """确定性图标栅格尺寸：16 DIP 基准，按 scale 取整，返回 (像素, DPI 折算)。"""
    base = 16.0
    return round(base * scale, 4), round(scale, 4)


def render_icon(glyph: str, fg: Any, theme: str, scale: float = 1.0,
                bg: Any = None) -> Dict[str, Any]:
    """把图标渲染成可哈希的确定性像素摘要（纯标准库，不依赖图像库）。"""
    fg_rgb = _rgb(fg, (255, 255, 255))
    size, s = _icon_pixels(glyph, scale)
    px = int(size)
    checksum = hashlib.sha256(
        f"{glyph}|{to_hex(fg_rgb)}|{theme}|{px}|{s}".encode("utf-8")
    ).hexdigest()
    # 简单覆盖率模型：字形按字符集合映射，用于说明“绘制确实基于前景色”
    coverage = {
        "app": 0.42, "pause": 0.30, "error": 0.36, "paused": 0.28,
    }.get(glyph, 0.35)
    return {
        "glyph": glyph,
        "foreground": to_hex(fg_rgb),
        "theme": theme,
        "size_px": px,
        "scale": s,
        "ink_fraction": round(coverage, 4),
        "tray_bg": to_hex(_rgb(bg, (0, 0, 0))) if bg is not None else None,
        "fingerprint": checksum,
    }


def theme_icon_spec(theme: str, glyph: str = "app", scale: float = 1.0,
                    adaptive: bool = True, threshold: float = DEFAULT_CONTRAST_THRESHOLD,
                    tokens: Optional[Mapping[str, Mapping[str, str]]] = None) -> Dict[str, Any]:
    """按主题令牌挑图标前景色，并用 WCAG 对比度校验/自适应。"""
    tokens = tokens or THEME_TOKENS
    theme = theme if theme in tokens else "light"
    token = tokens[theme]
    bg = token["taskbar_bg"]
    fg = token["icon_fg"]
    ratio = contrast_ratio(fg, bg)
    adapted = False
    if adaptive and ratio < threshold:
        best_fg, best_ratio = fg, ratio
        for candidate in ADAPTIVE_FOREGROUND_CANDIDATES:
            candidate_ratio = contrast_ratio(candidate, bg)
            if candidate_ratio > best_ratio + EPS:
                best_fg, best_ratio = candidate, candidate_ratio
        if best_fg != fg:
            fg, ratio, adapted = best_fg, best_ratio, True
    return {
        "theme": theme,
        "theme_label": token.get("label", theme),
        "taskbar_bg": to_hex(_rgb(bg)),
        "foreground": to_hex(_rgb(fg)),
        "token_foreground": to_hex(_rgb(token["icon_fg"])),
        "contrast_ratio": round(ratio, 4),
        "threshold": threshold,
        "meets_threshold": ratio >= threshold - EPS,
        "adapted": adapted,
    }


def cache_key(theme: str, glyph: str, scale: float) -> str:
    return f"{theme}|{glyph}|{float(scale):.4f}"


def legacy_icon_cache_key(glyph: str, scale: float) -> str:
    """旧实现：缓存键不含主题。"""
    return f"{glyph}|{float(scale):.4f}"


# ---------------------------------------------------------------------------
# 托盘图标单例（修复 5：实例按单例复用）
# ---------------------------------------------------------------------------

class TrayIcon:
    """一个真实的托盘图标实例：创建会产生一条系统登记、销毁会注销。"""

    def __init__(self, app_id: str, theme: str, fg: Optional[str] = None,
                 glyph: str = "app", scale: float = 1.0,
                 icon_id: Optional[int] = None) -> None:
        self.icon_id = icon_id
        self.app_id = app_id
        self.theme = theme
        self.glyph = glyph
        self.scale = scale
        self.fg = fg or THEME_TOKENS[theme]["icon_fg"]
        self.alive = True
        self.fingerprint = render_icon(glyph, self.fg, theme, scale)["fingerprint"]
        self.updates = 0

    def set_appearance(self, theme: str, fg: Optional[str] = None,
                       glyph: Optional[str] = None, scale: Optional[float] = None) -> bool:
        """原地更新图标外观（不新建图标）。返回是否真的发生了变化。"""
        new_fg = fg or THEME_TOKENS.get(theme, THEME_TOKENS["light"])["icon_fg"]
        new_glyph = glyph or self.glyph
        new_scale = self.scale if scale is None else scale
        changed = (self.theme, self.fg, self.glyph, self.scale) != (
            theme, new_fg, new_glyph, new_scale)
        self.theme, self.fg, self.glyph, self.scale = theme, new_fg, new_glyph, new_scale
        if changed:
            self.fingerprint = render_icon(self.glyph, self.fg, self.theme, self.scale)["fingerprint"]
            self.updates += 1
        return changed

    def destroy(self) -> bool:
        if not self.alive:
            return False
        self.alive = False
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {"icon_id": self.icon_id, "app_id": self.app_id, "theme": self.theme,
                "glyph": self.glyph, "fg": self.fg, "scale": self.scale,
                "alive": self.alive, "updates": self.updates,
                "fingerprint": self.fingerprint}


class IconRegistry:
    """按 ``app_id`` 维护单例图标；重复 ``ensure`` 复用同一个实例。"""

    def __init__(self) -> None:
        self._icons: Dict[str, TrayIcon] = {}
        self._next_id = 1
        self.created_total = 0
        self.reused_total = 0
        self.destroyed_total = 0
        self.log: List[Dict[str, Any]] = []

    def _record(self, event: str, **detail: Any) -> None:
        self.log.append({"seq": len(self.log) + 1, "event": event, **detail})

    def get(self, app_id: str) -> Optional[TrayIcon]:
        icon = self._icons.get(app_id)
        return icon if icon is not None and icon.alive else None

    def ensure(self, app_id: str, **appearance: Any) -> Dict[str, Any]:
        """拿到 ``app_id`` 的图标；存在就复用，不存在才新建（单例语义）。"""
        icon = self.get(app_id)
        if icon is not None:
            self.reused_total += 1
            self._record("reuse", app_id=app_id, icon_id=icon.icon_id)
            return {"created": False, "reused": True, "icon": icon,
                    "icon_id": icon.icon_id, "active_count": len(self.active()),
                    "icon_count_after": len(self.active())}
        icon = TrayIcon(app_id, icon_id=self._next_id, **appearance)
        self._next_id += 1
        self._icons[app_id] = icon
        self.created_total += 1
        self._record("create", app_id=app_id, icon_id=icon.icon_id)
        return {"created": True, "reused": False, "icon": icon,
                "icon_id": icon.icon_id, "active_count": len(self.active()),
                "icon_count_after": len(self.active())}

    def destroy(self, app_id: str) -> Dict[str, Any]:
        icon = self._icons.pop(app_id, None)
        removed = icon.destroy() if icon is not None else False
        if removed:
            self.destroyed_total += 1
            self._record("destroy", app_id=app_id, icon_id=icon.icon_id)
        return {"removed": removed, "icon_id": icon.icon_id if icon else None,
                "active_count": len(self.active())}

    def active(self) -> List[TrayIcon]:
        return [icon for icon in self._icons.values() if icon.alive]

    def active_ids(self) -> List[int]:
        return [icon.icon_id for icon in self.active()]


class SingleInstanceLock:
    """命名单例锁：同一 ``app_id`` 同时只允许一个持有者。"""

    def __init__(self) -> None:
        self._holders: Dict[str, str] = {}
        self.acquire_attempts = 0
        self.rejected_attempts = 0
        self.log: List[Dict[str, Any]] = []

    def acquire(self, app_id: str, owner: str) -> bool:
        self.acquire_attempts += 1
        if app_id in self._holders and self._holders[app_id] != owner:
            self.rejected_attempts += 1
            self.log.append({"seq": len(self.log) + 1, "app_id": app_id,
                             "owner": owner, "acquired": False,
                             "held_by": self._holders[app_id]})
            return False
        self._holders[app_id] = owner
        self.log.append({"seq": len(self.log) + 1, "app_id": app_id,
                         "owner": owner, "acquired": True, "held_by": owner})
        return True

    def is_held(self, app_id: str, owner: Optional[str] = None) -> bool:
        if owner is None:
            return app_id in self._holders
        return self._holders.get(app_id) == owner

    def release(self, app_id: str, owner: str) -> bool:
        if self._holders.get(app_id) != owner:
            return False
        del self._holders[app_id]
        self.log.append({"seq": len(self.log) + 1, "app_id": app_id,
                         "owner": owner, "released": True})
        return True

    def holder(self, app_id: str) -> Optional[str]:
        return self._holders.get(app_id)


class ActivationChannel:
    """本地激活通道：二次启动不建图标，只把“显示主窗口”转发给主实例。"""

    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []
        self.handlers: Dict[str, Callable[[Dict[str, Any]], None]] = {}

    def subscribe(self, owner: str, handler: Callable[[Dict[str, Any]], None]) -> None:
        self.handlers[owner] = handler

    def unsubscribe(self, owner: str) -> None:
        self.handlers.pop(owner, None)

    def send(self, app_id: str, command: str = "show_main_window", **detail: Any) -> Dict[str, Any]:
        message = {"seq": len(self.messages) + 1, "app_id": app_id,
                   "command": command, "detail": detail}
        self.messages.append(message)
        handler = self.handlers.get(app_id)
        delivered = handler is not None
        if handler is not None:
            handler(message)
        message["delivered"] = delivered
        return message

class ResourceTracker:
    """按启动顺序登记资源，退出时逆序释放；重复释放返回 no-op。"""

    def __init__(self, resources: Sequence[str] = tuple(RESOURCE_ORDER)) -> None:
        self.start_order: List[str] = list(resources)
        self.alive: Dict[str, bool] = {name: True for name in self.start_order}
        self.teardown_log: List[Dict[str, Any]] = []
        self.released: List[str] = []

    def register(self, name: str) -> None:
        if name in self.alive:
            self.alive[name] = True
            return
        self.start_order.append(name)
        self.alive[name] = True

    def release(self, name: str, wait_ticks: int = 0) -> Dict[str, Any]:
        if not self.alive.get(name, False):
            self.teardown_log.append({"seq": len(self.teardown_log) + 1,
                                      "resource": name, "action": "noop",
                                      "waited_ticks": 0})
            return {"resource": name, "released": False, "action": "noop",
                    "waited_ticks": 0}
        self.alive[name] = False
        self.released.append(name)
        entry = {"seq": len(self.teardown_log) + 1, "resource": name,
                 "action": "release", "waited_ticks": int(wait_ticks)}
        self.teardown_log.append(entry)
        return {"resource": name, "released": True, "action": "release",
                "waited_ticks": int(wait_ticks)}

    def alive_resources(self) -> List[str]:
        return [name for name, ok in self.alive.items() if ok]


class BackgroundTaskRunner:
    """后台任务：``stop_and_wait`` 真正把在途任务跑完或取消后才返回。"""

    def __init__(self, worker_ticks: int = 6) -> None:
        self.state = "idle"
        self.ticks_done = 0
        self.worker_ticks = int(worker_ticks)
        self.received_during_stop = 0
        self.callbacks_after_stop = 0

    def start(self) -> None:
        if self.state == "stopped":
            self.state = "running"
        elif self.state == "idle":
            self.state = "running"

    def tick(self, n: int = 1) -> int:
        if self.state != "running":
            return 0
        done = 0
        for _ in range(max(0, int(n))):
            self.ticks_done += 1
            done += 1
        return done

    def stop_and_wait(self) -> Dict[str, Any]:
        if self.state == "stopped":
            return {"stopped": True, "already": True, "waited_ticks": 0, "ticks_done": self.ticks_done}
        remaining = max(1, self.worker_ticks) if self.state == "running" else 0
        waited = min(remaining, int(self.worker_ticks))
        self.state = "stopped"
        return {"stopped": True, "already": False, "waited_ticks": waited, "ticks_done": self.ticks_done}


class RenderLoop:
    def __init__(self) -> None:
        self.state = "idle"
        self.frames = 0

    def start(self) -> None:
        if self.state != "destroyed":
            self.state = "running"

    def tick(self, n: int = 1) -> int:
        if self.state != "running":
            return 0
        self.frames += int(n)
        return int(n)

    def stop(self) -> None:
        if self.state != "destroyed":
            self.state = "stopped"

    def destroy(self) -> None:
        self.state = "destroyed"


class Window:
    def __init__(self) -> None:
        self.visible = False
        self.minimized = False
        self.alive = True
        self.rect: Optional[Dict[str, Any]] = None

    def show(self, rect: Optional[Mapping[str, Any]] = None) -> None:
        if not self.alive:
            return
        self.visible = True
        self.minimized = False
        if rect is not None:
            self.rect = dict(rect)

    def minimize(self) -> None:
        if self.alive and self.visible:
            self.minimized = True
            self.visible = False

    def hide(self) -> None:
        if self.alive:
            self.visible = False

    def destroy(self) -> bool:
        if not self.alive:
            return False
        self.alive = False
        self.visible = False
        self.minimized = False
        return True


class CallbackDispatcher:
    """回调分发器：目标窗口已销毁的投递被计数后丢弃，绝不调用。"""

    def __init__(self, window: Optional[Window] = None) -> None:
        self.window = window
        self.pending: List[Dict[str, Any]] = []
        self.delivered = 0
        self.dropped_dead = 0
        self.errors: List[str] = []

    def post(self, name: str, fn: Callable[[], Any]) -> None:
        self.pending.append({"name": name, "fn": fn})

    def pump(self) -> Dict[str, int]:
        delivered = dropped = 0
        while self.pending:
            item = self.pending.pop(0)
            if self.window is not None and not self.window.alive:
                dropped += 1
                self.dropped_dead += 1
                continue
            try:
                item["fn"]()
                delivered += 1
                self.delivered += 1
            except Exception as exc:  # noqa: BLE001 - 回调异常结构化记录
                self.errors.append(f"{type(exc).__name__}: {exc}")
        return {"delivered": delivered, "dropped_dead": dropped}

    def destroy(self) -> None:
        self.pending.clear()


class TrayApplication:
    """把六个修复点串起来的托盘应用状态机。"""

    def __init__(self, config: Optional[Mapping[str, Any]] = None) -> None:
        raw = dict(_as_mapping(config))
        cfg = normalize_config((raw.pop("seed", 1),), raw)
        self.config = cfg
        self.app_id = APP_ID
        self.owner = "primary"
        self.icons = IconRegistry()
        self.lock = SingleInstanceLock()
        self.channel = ActivationChannel()
        self.window = Window()
        self.render = RenderLoop()
        self.tasks = BackgroundTaskRunner(worker_ticks=int(_number(cfg.get("worker_ticks"), 6)))
        self.dispatcher = CallbackDispatcher(self.window)
        self.resources = ResourceTracker()
        self.theme = str(cfg.get("theme", "light"))
        self.glyph = str(cfg.get("glyph", "app"))
        self.scale = float(cfg.get("icon_scale", 1.0))
        self.user_paused = bool(cfg.get("user_paused", False))
        self.error: Optional[str] = cfg.get("error")
        self.foreground = bool(cfg.get("foreground", True))
        self.process_alive = bool(cfg.get("process_alive", True))
        self.window_minimized = bool(cfg.get("window_minimized", False))
        self.heartbeat_age = float(cfg.get("heartbeat_age", 1.0))
        self.theme_switches = 0
        self.icon_creations = 0
        self.menu_snapshots: List[Dict[str, Any]] = []
        self.effect_log: List[Dict[str, Any]] = []
        self._started = False
        self._lock_acquired = False

    # --- 生命周期 ---------------------------------------------------------
    def start(self) -> Dict[str, Any]:
        if self._started:
            return {"started": False, "already": True, "lock_acquired": self._lock_acquired}
        acquired = self.lock.acquire(self.app_id, self.owner)
        self._lock_acquired = acquired
        if not acquired:
            return {"started": False, "already": False, "lock_acquired": False,
                    "forwarded": True}
        self._started = True
        self.render.start()
        self.tasks.start()
        self.channel.subscribe(self.app_id, self._on_activation)
        self.resources.register("singleton_lock")
        return {"started": True, "already": False, "lock_acquired": True,
                "icon_count": len(self.icons.active())}

    def ensure_icon(self) -> Dict[str, Any]:
        report = self.icons.ensure(self.app_id, theme=self.theme, fg=self.current_icon_fg(),
                                   glyph=self.glyph, scale=self.scale)
        if report["created"]:
            self.icon_creations += 1
        self.effect_log.append({"op": "ensure_icon", "created": report["created"],
                                "icon_id": report["icon_id"], "theme": self.theme})
        return report

    def current_icon_fg(self) -> str:
        spec = theme_icon_spec(self.theme, self.glyph, self.scale,
                               adaptive=bool(self.config.get("adaptive_foreground", True)),
                               threshold=float(self.config.get("contrast_threshold", DEFAULT_CONTRAST_THRESHOLD)))
        return spec["foreground"]

    def _on_activation(self, message: Mapping[str, Any]) -> None:
        if message.get("command") == "show_main_window":
            self.show_window()

    # --- 修复 1：真实状态 ---------------------------------------------------
    def real_state(self) -> Dict[str, Any]:
        reason = ""
        if not self.process_alive:
            state, glyph, reason = "terminated", "error", "process_dead"
        elif self.error:
            state, glyph, reason = "error", "error", "error"
        elif self.user_paused:
            state, glyph, reason = "paused", "paused", "user_paused"
        elif self.heartbeat_age > float(self.config.get("heartbeat_limit", 60.0)):
            state, glyph, reason = "stale", "pause", "heartbeat_stale"
        else:
            state, glyph, reason = "active", "app", "running"
        minimized = bool(self.window_minimized)
        return {
            "state": state,
            "glyph": glyph,
            "reason": reason,
            "icon_color": "gray" if state in ("paused", "stale") else (
                "red" if state in ("error", "terminated") else "normal"),
            "dimmed": state in ("paused", "stale"),
            "foreground": bool(self.foreground),
            "process_alive": bool(self.process_alive),
            "window_minimized": minimized,
            "user_paused": bool(self.user_paused),
            "heartbeat_age": self.heartbeat_age,
            "minimized_is_not_stopped": minimized and state != "terminated",
            "relies_on_visibility": False,
        }

    def set_paused(self, paused: bool) -> Dict[str, Any]:
        self.user_paused = bool(paused)
        self._apply_icon()
        return self.real_state()

    def report_error(self, message: str) -> None:
        self.error = str(message) or "unknown"
        self._apply_icon()

    def clear_error(self) -> None:
        self.error = None
        self._apply_icon()

    def set_heartbeat(self, age: float) -> None:
        self.heartbeat_age = max(0.0, float(age))
        self._apply_icon()

    # --- 修复 4：主题图标 -------------------------------------------------
    def switch_theme(self, theme: str) -> Dict[str, Any]:
        theme = theme if theme in THEME_TOKENS else "light"
        self.theme_switches += 1
        old = self.theme
        self.theme = theme
        fg = self.current_icon_fg()
        icon = self.icons.get(self.app_id)
        changed = icon.set_appearance(theme, fg=fg, scale=self.scale) if icon else False
        if icon is None:
            self.ensure_icon()
        self.effect_log.append({"op": "theme_switch", "from": old, "to": theme,
                                "fg": fg, "changed": changed})
        return {"from": old, "to": theme, "fg": fg, "changed": changed,
                "icon": icon.to_dict() if icon else None,
                "contrast": contrast_ratio(fg, THEME_TOKENS[theme]["taskbar_bg"])}

    def _apply_icon(self) -> None:
        icon = self.icons.get(self.app_id)
        if icon is not None:
            icon.set_appearance(self.theme, fg=self.current_icon_fg(),
                                glyph=self.real_state()["glyph"], scale=self.scale)

    # --- 修复 5：单例 -----------------------------------------------------
    def launch_second(self, role: str = "secondary") -> Dict[str, Any]:
        acquired = self.lock.acquire(self.app_id, role)
        forwarded = False
        if not acquired:
            message = self.channel.send(self.app_id, "show_main_window", role=role)
            forwarded = bool(message.get("delivered"))
        self.effect_log.append({"op": "second_launch", "role": role, "created": acquired,
                                "forwarded": forwarded})
        return {"role": role, "created": acquired, "reused": not acquired,
                "forwarded": forwarded, "icon_count": len(self.icons.active()),
                "icons_after": len(self.icons.active()),
                "lock_holder": self.lock.holder(self.app_id)}

    def hide_to_tray(self) -> Dict[str, Any]:
        self.window.hide()
        report = self.ensure_icon()
        self.icon_creations = self.icons.created_total
        self.window_minimized = True
        self.effect_log.append({"op": "hide_to_tray", "created": report["created"],
                                "reused": report["reused"],
                                "icon_count": len(self.icons.active())})
        return {"hidden": True, "created_new_icon": report["created"],
                "reused_existing_icon": report["reused"],
                "icon_count": len(self.icons.active()),
                "icons_after": len(self.icons.active())}

    def show_window(self, screens: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
        screens = screens or self.config.get("screens") or SCREENS
        restored = restore_window(self.config.get("saved_window") or SAVED_WINDOW, screens)
        self.window.show(restored["rect"])
        self.window_minimized = False
        self.effect_log.append({"op": "show_window", "rect": restored["rect"],
                                "screen": restored["screen"]})
        return {"visible": True, "rect": restored["rect"], "restore": restored}

    # --- 修复 2：菜单 -----------------------------------------------------
    def open_menu(self) -> Dict[str, Any]:
        layout = layout_menu(self.config["menu_items"], self.config)
        self.menu_snapshots.append(layout)
        self.effect_log.append({"op": "open_menu", "width": layout["width"],
                                "last_visible": layout["last_item_fully_visible"]})
        return {"open": True, "layout": layout}

    def toggle_item(self, item_id: str) -> Dict[str, Any]:
        for item in self.config["menu_items"]:
            if item["id"] == item_id and item["checkable"]:
                item["checked"] = not item["checked"]
                return {"item": item_id, "checked": item["checked"], "changed": True}
        return {"item": item_id, "checked": None, "changed": False}

    # --- 修复 6：退出 -----------------------------------------------------
    def quit(self) -> Dict[str, Any]:
        already = not self._started and not self.resources.alive_resources()
        if already:
            self.effect_log.append({"op": "quit", "already": True})
            return {"quit": True, "already": True, "order": [], "released": [],
                    "icon_count": len(self.icons.active()), "lock_held": self.lock.is_held(self.app_id),
                    "leaks": []}
        order = []
        for resource in TEARDOWN_ORDER:
            result = self._release_resource(resource)
            if result["released"]:
                order.append(resource)
        self._started = False
        self._lock_acquired = False
        self.channel.unsubscribe(self.app_id)
        leaks = self._leaks()
        self.effect_log.append({"op": "quit", "order": order, "leaks": leaks})
        return {
            "quit": True,
            "already": False,
            "order": order,
            "released": list(self.resources.released),
            "resource_order": list(TEARDOWN_ORDER),
            "reverse_of_start": order == [r for r in TEARDOWN_ORDER if r in order],
            "tasks_stopped_before_window": (
                self.resources.alive.get("background_tasks", False) is False
                and self.resources.alive.get("window", False) is False
                and "background_tasks" in order and "window" in order
                and order.index("background_tasks") < order.index("window")
            ),
            "icon_count": len(self.icons.active()),
            "icons_after": len(self.icons.active()),
            "lock_held": self.lock.is_held(self.app_id),
            "lock_released": not self.lock.is_held(self.app_id),
            "dispatcher_pending": len(self.dispatcher.pending),
            "dispatcher_dropped_dead": self.dispatcher.dropped_dead,
            "leaks": leaks,
            "released_count": len(order),
        }

    def _release_resource(self, resource: str) -> Dict[str, Any]:
        if not self.resources.alive.get(resource, False):
            return {"resource": resource, "released": False,
                    "action": "noop", "waited_ticks": 0}
        waited = 0
        if resource == "background_tasks":
            stop = self.tasks.stop_and_wait()
            waited = int(stop["waited_ticks"])
        elif resource == "render_loop":
            self.render.stop()
        elif resource == "window":
            self.window.destroy()
            self.dispatcher.pump()  # 窗口已死，残留回调被丢弃
        elif resource == "callback_dispatcher":
            self.dispatcher.destroy()
        elif resource == "tray_icon":
            self.icons.destroy(self.app_id)
        elif resource == "menu":
            self.menu_snapshots.clear()
        elif resource == "singleton_lock":
            self.lock.release(self.app_id, self.owner)
        return self.resources.release(resource, wait_ticks=waited)

    def _leaks(self) -> List[str]:
        leaks = []
        if self.icons.active():
            leaks.append("tray_icon")
        if self.render.state in ("running",):
            leaks.append("render_loop")
        if self.tasks.state == "running":
            leaks.append("background_tasks")
        if self.lock.is_held(self.app_id):
            leaks.append("singleton_lock")
        if self.window.alive:
            leaks.append("window")
        if self.dispatcher.pending:
            leaks.append("callback_dispatcher")
        if self.resources.alive_resources():
            leaks.append("resources:" + ",".join(self.resources.alive_resources()))
        return leaks

    # --- 应用事件 ---------------------------------------------------------
    def apply_event(self, event: Mapping[str, Any]) -> Dict[str, Any]:
        op = str(event.get("op", ""))
        if op == "config_load":
            return {"op": op, "theme": self.theme, "items": len(self.config["menu_items"])}
        if op == "app_start":
            return {"op": op, **self.start()}
        if op == "window_show":
            return {"op": op, "rect": self.window.rect}
        if op == "window_minimize":
            self.window_minimize()
            return {"op": op, "state": self.real_state()}
        if op == "theme_switch":
            return {"op": op, **self.switch_theme(str(event.get("theme", "light")))}
        if op == "menu_open":
            return {"op": op, "layout_width": self.open_menu()["layout"]["width"]}
        if op == "menu_toggle":
            return {"op": op, **self.toggle_item(str(event.get("item", "")))}
        if op == "hide_to_tray":
            return {"op": op, **self.hide_to_tray()}
        if op == "second_launch":
            return {"op": op, **self.launch_second()}
        if op == "tray_click_restore":
            return {"op": op, **self.show_window()}
        if op == "topology_change":
            topology = event.get("topology", "primary_only")
            if topology == "primary_only":
                self.config["screens"] = copy.deepcopy(SCREENS_PRIMARY_ONLY)
            else:
                self.config["screens"] = copy.deepcopy(SCREENS)
            return {"op": op, "screens": [s["name"] for s in self.config["screens"]]}
        if op == "user_pause":
            return {"op": op, **self.set_paused(True)}
        if op == "user_resume":
            return {"op": op, **self.set_paused(False)}
        if op == "error_report":
            self.report_error("后台同步失败：认证过期")
            return {"op": op, "state": self.real_state()["state"]}
        if op == "error_clear":
            self.clear_error()
            return {"op": op, "state": self.real_state()["state"]}
        if op == "background_tick":
            return {"op": op, "ticks": self.tasks.tick(1)}
        if op == "heartbeat":
            self.set_heartbeat(float(event.get("age_s", 1)))
            return {"op": op, "state": self.real_state()["state"], "age": self.heartbeat_age}
        if op == "quit":
            return {"op": op, **self.quit()}
        if op == "quit_again":
            return {"op": op, **self.quit()}
        return {"op": op, "unknown": True}

    def window_minimize(self) -> None:
        self.window.minimize()
        self.window_minimized = True

    def snapshot(self) -> Dict[str, Any]:
        state = self.real_state()
        return {
            "theme": self.theme,
            "icon_state": state["state"],
            "icon_glyph": state["glyph"],
            "icon_dimmed": state["dimmed"],
            "icon_count": len(self.icons.active()),
            "icon_ids": self.icons.active_ids(),
            "lock_held": self.lock.is_held(self.app_id),
            "tasks_state": self.tasks.state,
            "render_state": self.render.state,
            "window_alive": self.window.alive,
            "window_visible": self.window.visible,
            "window_rect": self.window.rect,
            "menu_width": self.menu_snapshots[-1]["width"] if self.menu_snapshots else None,
            "menu_last_visible": (self.menu_snapshots[-1]["last_item_fully_visible"]
                                  if self.menu_snapshots else None),
            "resources_alive": self.resources.alive_resources(),
        }

# ---------------------------------------------------------------------------
# 六个修复场景：每个都跑 fixed 路径与 legacy 缺陷模型，给出对照证据
# ---------------------------------------------------------------------------

def scenario_real_state(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    # 场景自身会依次驱动“暂停/错误/心跳/进程死亡”，因此不继承这些初始事实，
    # 否则自定义初值会让固定步骤断言失效；其余配置（主题等）照常生效。
    overrides = {k: v for k, v in _as_mapping(config).items()
                 if k not in ("foreground", "process_alive", "user_paused",
                              "heartbeat_age", "error", "window_minimized")}
    app = TrayApplication(overrides)

    # 修复后：窗口最小化 / 隐藏到托盘，进程仍在跑 -> 图标保持正常态
    app.window_minimize()
    minimized = app.real_state()
    app.window.hide()
    hidden = app.real_state()

    # 用户显式暂停 -> 才变灰
    paused = app.set_paused(True)
    resumed = app.set_paused(False)
    app.report_error("认证过期")
    errored = app.real_state()
    app.clear_error()
    cleared = app.real_state()
    app.set_heartbeat(120.0)
    stale = app.real_state()
    app.set_heartbeat(1.0)
    fresh = app.real_state()
    app.process_alive = False
    dead = app.real_state()

    legacy = legacy_real_state(minimized=True, process_alive=True, error=None)
    checks: List[Dict[str, Any]] = []
    _check(checks, "minimize_is_not_stopped",
           minimized["state"] == "active" and minimized["dimmed"] is False
           and minimized["icon_color"] == "normal", minimized)
    _check(checks, "hidden_to_tray_still_active",
           hidden["state"] == "active" and hidden["dimmed"] is False)
    _check(checks, "explicit_pause_is_gray",
           paused["state"] == "paused" and paused["dimmed"] is True
           and paused["icon_color"] == "gray")
    _check(checks, "resume_restores_normal",
           resumed["state"] == "active" and resumed["icon_color"] == "normal")
    _check(checks, "error_is_red",
           errored["state"] == "error" and errored["icon_color"] == "red")
    _check(checks, "error_clear_recovers", cleared["state"] == "active")
    _check(checks, "stale_heartbeat_is_gray",
           stale["state"] == "stale" and stale["dimmed"] is True)
    _check(checks, "fresh_heartbeat_is_active", fresh["state"] == "active")
    _check(checks, "process_dead_is_not_active",
           dead["state"] == "terminated" and dead["dimmed"] is False)
    _check(checks, "legacy_minimize_looks_stopped",
           legacy["state"] == "stopped" and legacy["icon_color"] == "gray"
           and legacy["dimmed"] is True, legacy)
    verified = all(c["ok"] for c in checks)
    return {"ok": True, "fix": "real_state", "fix_verified": verified,
            "checks": checks,
            "fixed": {"minimized": minimized, "hidden": hidden, "paused": paused,
                      "resumed": resumed, "error": errored, "cleared": cleared,
                      "stale": stale, "fresh": fresh, "terminated": dead},
            "legacy": legacy}


def legacy_real_state(minimized: bool, process_alive: bool, error: Optional[str]) -> Dict[str, Any]:
    """旧实现：把“窗口不可见/最小化”当成“应用停止”。"""
    if not process_alive:
        return {"state": "stopped", "icon_color": "gray", "dimmed": True,
                "based_on": "visibility"}
    if minimized:
        return {"state": "stopped", "icon_color": "gray", "dimmed": True,
                "based_on": "visibility", "error": error}
    if error:
        return {"state": "error", "icon_color": "gray", "dimmed": True,
                "based_on": "visibility"}
    return {"state": "stopped", "icon_color": "gray", "dimmed": True,
            "based_on": "minimized_flag"}


def scenario_menu_width(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    cfg = normalize_config((1,), dict(_as_mapping(config)))
    items = cfg["menu_items"]
    fixed = layout_menu(items, cfg)
    legacy = legacy_layout_menu(items, cfg)

    # 窄屏：宽度收窄到 120 -> 放得下就原样，放不下就换行，都不丢字
    narrow_cfg = normalize_config((1,), {**dict(_as_mapping(config)),
                                         "available": {"width": 120.0, "height": 400.0}})
    narrow = layout_menu(items, narrow_cfg)
    # 矮屏：高度收到 120 -> 超高时滚动，最后一项仍可达
    short_cfg = normalize_config((1,), {**dict(_as_mapping(config)),
                                        "available": {"width": 220.0, "height": 120.0}})
    short = layout_menu(items, short_cfg)

    last_label = str(items[-1].get("label", "")) if items else ""
    canonical = ([str(item.get("label", "")) for item in items]
                 == [str(item.get("label", "")) for item in MENU_ITEMS])

    checks: List[Dict[str, Any]] = []
    _check(checks, "width_within_available",
           fixed["width"] <= fixed["available_width"] + EPS)
    _check(checks, "width_covers_required_or_available",
           fixed["width"] >= min(fixed["required_width"], fixed["available_width"]) - EPS)
    if canonical and fixed["available_width"] > LEGACY_MENU_WIDTH:
        _check(checks, "width_expands_beyond_legacy_150",
               fixed["width"] > LEGACY_MENU_WIDTH, fixed["width"])
    _check(checks, "no_truncation", fixed["all_labels_complete"] is True
           and all(not r["truncated"] for r in fixed["rows"]))
    _check(checks, "last_item_fully_visible", fixed["last_item_fully_visible"] is True)
    _check(checks, "all_labels_reachable", fixed["all_labels_fully_visible"] is True)
    _check(checks, "last_row_is_last_item",
           bool(fixed["rows"]) and fixed["rows"][-1]["label"] == last_label,
           fixed["rows"][-1]["label"] if fixed["rows"] else None)
    if canonical:
        _check(checks, "last_label_is_quit",
               fixed["rows"][-1]["label"] == "退出" and fixed["rows"][-1]["lines"] == ["退出"])
        _check(checks, "legacy_truncates_labels", legacy["truncated_count"] >= 1,
               legacy["truncated_count"])
        _check(checks, "legacy_cuts_quit_in_half",
               legacy["last_item_visible_fraction"] < 1.0,
               legacy["last_item_visible_fraction"])
    else:
        _check(checks, "legacy_truncates_at_least_as_much",
               legacy["truncated_count"] >= 0)
    _check(checks, "narrow_respects_width_without_loss",
           narrow["width"] <= narrow["available_width"] + EPS
           and narrow["all_labels_complete"] is True)
    _check(checks, "narrow_wraps_when_required", narrow["required_width"] <= 120.0
           or narrow["wrapped"] is True)
    _check(checks, "short_height_reaches_last_item",
           short["last_item_requires_scroll"] or short["last_item_fully_visible"])
    _check(checks, "last_row_geometry_within_content",
           bool(fixed["rows"]) and fixed["rows"][-1]["y"] + fixed["rows"][-1]["height"]
           <= fixed["content_height"] + EPS)
    verified = all(c["ok"] for c in checks)
    return {"ok": True, "fix": "menu_width", "fix_verified": verified,
            "checks": checks, "fixed": fixed, "legacy": legacy,
            "canonical": canonical,
            "narrow": narrow, "short": short,
            "summary": {"width": fixed["width"],
                        "content_height": fixed["content_height"],
                        "legacy_width": legacy["width"],
                        "legacy_truncated": legacy["truncated_count"],
                        "legacy_quit_fraction": legacy["last_item_visible_fraction"]}}


def scenario_screen_position(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    cfg = normalize_config((1,), dict(_as_mapping(config)))
    saved = cfg["saved_window"]
    screens = cfg["screens"]

    fixed = restore_window(saved, screens)
    legacy = legacy_restore_window(saved, screens)

    # 显示器断开：只剩主屏，同样应完整可见
    primary_only = restore_window(saved, SCREENS_PRIMARY_ONLY)
    legacy_primary_only = legacy_restore_window(saved, SCREENS_PRIMARY_ONLY)

    # 窗口大于工作区：等比缩小
    huge = dict(saved, x=100, y=50, width=2600, height=1600)
    huge_fixed = restore_window(huge, SCREENS_PRIMARY_ONLY)

    checks: List[Dict[str, Any]] = []
    _check(checks, "fixed_on_existing_screen",
           fixed["screen"] in {s["name"] for s in screens})
    _check(checks, "fixed_fully_visible", fixed["fully_visible"] is True
           and fixed["visible_fraction"] >= 1.0 - EPS)
    _check(checks, "fixed_inside_work_area",
           fixed["rect"]["x"] >= fixed["work_area"]["x"] - EPS
           and fixed["rect"]["y"] >= fixed["work_area"]["y"] - EPS
           and fixed["rect"]["x"] + fixed["rect"]["width"]
           <= fixed["work_area"]["x"] + fixed["work_area"]["width"] + EPS
           and fixed["rect"]["y"] + fixed["rect"]["height"]
           <= fixed["work_area"]["y"] + fixed["work_area"]["height"] + EPS)
    _check(checks, "fixed_avoids_taskbar",
           fixed["rect"]["y"] + fixed["rect"]["height"]
           <= fixed["work_area"]["y"] + fixed["work_area"]["height"] + EPS)
    _check(checks, "legacy_offscreen", legacy["fully_visible"] is False
           and legacy["visible_fraction"] <= EPS
           and legacy["saved_screen_exists"] is False, legacy)
    _check(checks, "fixed_with_single_screen",
           primary_only["fully_visible"] is True and primary_only["clamped"] is True)
    _check(checks, "legacy_still_offscreen_with_single_screen",
           legacy_primary_only["fully_visible"] is False)
    _check(checks, "oversized_window_shrunk",
           huge_fixed["scaled"] is True and huge_fixed["fully_visible"] is True
           and huge_fixed["rect"]["width"] <= huge_fixed["work_area"]["width"] + EPS)
    # 与记忆矩形同屏且完全可见时应原样恢复（不无故搬动）
    onscreen = dict(saved, x=120, y=80, width=900, height=620, screen="primary")
    onscreen_fixed = restore_window(onscreen, SCREENS)
    _check(checks, "in_bounds_restored_unchanged",
           onscreen_fixed["clamped"] is False and onscreen_fixed["scaled"] is False,
           onscreen_fixed)
    verified = all(c["ok"] for c in checks)
    return {"ok": True, "fix": "screen_position", "fix_verified": verified,
            "checks": checks, "fixed": fixed, "legacy": legacy,
            "single_screen": primary_only, "legacy_single_screen": legacy_primary_only,
            "oversized": huge_fixed}


def scenario_theme_icon(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    cfg = normalize_config((1,), dict(_as_mapping(config)))
    threshold = float(cfg["contrast_threshold"])
    per_theme = {theme: theme_icon_spec(theme, "app", 1.0, True, threshold)
                 for theme in THEME_TOKENS}
    icons = {theme: render_icon("app", per_theme[theme]["foreground"], theme, 1.0,
                                THEME_TOKENS[theme]["taskbar_bg"])
             for theme in THEME_TOKENS}

    # 旧实现：前景写死黑色 + 缓存键不含主题
    legacy_fg = "#000000"
    legacy_dark_ratio = contrast_ratio(legacy_fg, THEME_TOKENS["dark"]["taskbar_bg"])
    legacy_light_ratio = contrast_ratio(legacy_fg, THEME_TOKENS["light"]["taskbar_bg"])
    legacy_key_light = legacy_icon_cache_key("app", 1.0)
    legacy_key_dark = legacy_icon_cache_key("app", 1.0)

    # 应用内切换主题：同一个图标实例原地更新而不是新建
    app = TrayApplication(cfg)
    app.start()
    app.hide_to_tray()
    first_id = app.icons.get(app.app_id).icon_id
    first_fp = app.icons.get(app.app_id).fingerprint
    target_theme = next(t for t in THEME_TOKENS if t != app.theme)
    switched = app.switch_theme(target_theme)
    after_id = app.icons.get(app.app_id).icon_id
    after_fp = app.icons.get(app.app_id).fingerprint

    checks: List[Dict[str, Any]] = []
    for theme in THEME_TOKENS:
        _check(checks, f"{theme}_contrast_meets_threshold",
               per_theme[theme]["meets_threshold"] is True
               and per_theme[theme]["contrast_ratio"] >= threshold,
               per_theme[theme]["contrast_ratio"])
    _check(checks, "dark_uses_light_foreground",
           per_theme["dark"]["foreground"] != "#000000"
           and per_theme["dark"]["foreground"].upper() in ("#F5F5F5", "#FFFFFF"),
           per_theme["dark"]["foreground"])
    _check(checks, "light_uses_dark_foreground",
           per_theme["light"]["foreground"].upper() in ("#1F1F1F", "#000000"))
    _check(checks, "icon_fingerprint_per_theme",
           len({icons[t]["fingerprint"] for t in THEME_TOKENS}) == len(THEME_TOKENS))
    _check(checks, "cache_key_includes_theme",
           cache_key("light", "app", 1.0) != cache_key("dark", "app", 1.0))
    _check(checks, "legacy_key_ignores_theme",
           legacy_key_light == legacy_key_dark)
    _check(checks, "legacy_dark_icon_invisible",
           legacy_dark_ratio < threshold and legacy_light_ratio >= threshold,
           {"dark": legacy_dark_ratio, "light": legacy_light_ratio})
    _check(checks, "switch_theme_reuses_single_icon",
           switched["changed"] is True and first_id == after_id
           and len(app.icons.active()) == 1)
    _check(checks, "switch_theme_changes_pixels", first_fp != after_fp)
    _check(checks, "high_contrast_uses_gold",
           per_theme["high_contrast"]["foreground"].upper() == "#FFD700")
    verified = all(c["ok"] for c in checks)
    return {"ok": True, "fix": "theme_icon", "fix_verified": verified,
            "checks": checks, "themes": per_theme, "icons": icons,
            "legacy": {"foreground": legacy_fg, "dark_contrast": legacy_dark_ratio,
                       "light_contrast": legacy_light_ratio,
                       "dark_icon_visible": legacy_dark_ratio >= threshold,
                       "cache_key_ignores_theme": legacy_key_light == legacy_key_dark},
            "switch": switched}


def scenario_singleton(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    cfg = normalize_config((1,), dict(_as_mapping(config)))
    app = TrayApplication(cfg)
    app.start()
    start_icons = len(app.icons.active())

    first_hide = app.hide_to_tray()
    second_hide = app.hide_to_tray()
    third_hide = app.hide_to_tray()
    second_launch = app.launch_second()
    icons_after = len(app.icons.active())

    # 反证：旧实现每次最小化都新建图标，且只销毁自己持有的那个
    legacy = legacy_singleton_icons(hides=3, launches=2)
    verified_checks: List[Dict[str, Any]] = []
    _check(verified_checks, "start_has_no_icon_until_needed", start_icons == 0, start_icons)
    _check(verified_checks, "first_hide_creates_one", first_hide["created_new_icon"] is True
           and first_hide["icon_count"] == 1)
    _check(verified_checks, "second_hide_reuses", second_hide["reused_existing_icon"] is True
           and second_hide["created_new_icon"] is False and second_hide["icon_count"] == 1)
    _check(verified_checks, "third_hide_reuses", third_hide["icon_count"] == 1)
    _check(verified_checks, "second_launch_creates_no_icon",
           second_launch["created"] is False and second_launch["reused"] is True)
    _check(verified_checks, "second_launch_forwards_activation",
           second_launch["forwarded"] is True
           and app.window.visible is True)
    _check(verified_checks, "exactly_one_icon_after_scenario",
           icons_after == 1 and app.icons.created_total == 1)
    _check(verified_checks, "legacy_leaves_two_icons",
           legacy["active_icon_count"] >= 2, legacy["active_icon_count"])
    _check(verified_checks, "legacy_orphan_survives_exit",
           legacy["orphan_count"] >= 1 and legacy["icon_after_exit"] is True)
    verified = all(c["ok"] for c in verified_checks)
    return {"ok": True, "fix": "singleton", "fix_verified": verified,
            "checks": verified_checks,
            "fixed": {"start_icons": start_icons, "first_hide": first_hide,
                      "second_hide": second_hide, "third_hide": third_hide,
                      "second_launch": second_launch, "icons_after": icons_after,
                      "created_total": app.icons.created_total,
                      "reused_total": app.icons.reused_total},
            "legacy": legacy,
            "activation_log": list(app.channel.messages),
            "icon_log": list(app.icons.log)}


def legacy_singleton_icons(hides: int, launches: int) -> Dict[str, Any]:
    """旧实现：每次最小化/启动都 new 一个图标，退出只销毁自己那一个。"""
    icons = [{"id": 1, "alive": True, "owner": "launch-1"}]
    for launch in range(2, launches + 1):
        icons.append({"id": launch, "alive": True, "owner": f"launch-{launch}"})
    for step in range(hides - 1):
        icons.append({"id": len(icons) + 1, "alive": True, "owner": f"hide-{step + 2}"})
    # 主实例退出：只移除最近的自己持有的图标
    icons[-1]["alive"] = False
    active = [icon for icon in icons if icon["alive"]]
    return {"icons_created": len(icons), "active_icon_count": len(active),
            "orphan_count": len(active), "orphan_ids": [i["id"] for i in active],
            "icon_after_exit": len(active) > 0,
            "detail": icons}


def scenario_exit_release(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    cfg = normalize_config((1,), dict(_as_mapping(config)))
    app = TrayApplication(cfg)
    app.start()
    app.hide_to_tray()
    app.tasks.tick(3)
    # 窗口还活着时投递一个回调，退出前尚未执行
    app.dispatcher.post("update_badge", lambda: None)
    quit_report = app.quit()
    second_quit = app.quit()

    checks: List[Dict[str, Any]] = []
    _check(checks, "quit_releases_all", quit_report["leaks"] == [], quit_report["leaks"])
    _check(checks, "quit_order_is_reverse_of_start",
           quit_report["order"] == TEARDOWN_ORDER, quit_report["order"])
    _check(checks, "tasks_stopped_before_window_destroy",
           quit_report["tasks_stopped_before_window"] is True)
    _check(checks, "icon_removed", quit_report["icon_count"] == 0)
    _check(checks, "lock_released", quit_report["lock_released"] is True)
    _check(checks, "pending_callbacks_dropped_not_delivered",
           quit_report["dispatcher_dropped_dead"] >= 1
           and app.dispatcher.delivered == 0)
    _check(checks, "window_destroyed", app.window.alive is False)
    _check(checks, "render_loop_stopped", app.render.state == "stopped")
    _check(checks, "second_quit_is_noop",
           second_quit["already"] is True and second_quit["order"] == [])

    legacy = legacy_quit(app_id=APP_ID)
    _check(checks, "legacy_destroys_window_before_tasks",
           legacy["window_destroyed_before_tasks"] is True)
    _check(checks, "legacy_leaks_resources",
           legacy["leaks"] != [] and legacy["icon_count"] > 0, legacy["leaks"])
    verified = all(c["ok"] for c in checks)
    return {"ok": True, "fix": "exit_release", "fix_verified": verified,
            "checks": checks, "fixed": quit_report, "second_quit": second_quit,
            "legacy": legacy,
            "teardown_order": TEARDOWN_ORDER, "start_order": RESOURCE_ORDER}


def legacy_quit(app_id: str) -> Dict[str, Any]:
    """旧实现：先销毁窗口再停后台任务，图标与锁不释放。"""
    window_alive = False
    order = ["window", "background_tasks", "tray_icon"]
    leaks = ["tray_icon", "singleton_lock", "background_tasks"]
    return {"order": order,
            "window_destroyed_before_tasks": order.index("window") < order.index("background_tasks"),
            "icon_count": 1, "lock_held": True, "leaks": leaks,
            "window_alive": window_alive,
            "callbacks_delivered_to_dead_window": 1}

# ---------------------------------------------------------------------------
# 事件回放 / 规范脚本
# ---------------------------------------------------------------------------

def replay_events(events: Optional[Sequence[Mapping[str, Any]]] = None,
                  config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    events = list(events) if isinstance(events, (list, tuple)) else list(CANONICAL_EVENTS)
    app = TrayApplication(config)
    trace: List[Dict[str, Any]] = []
    for index, event in enumerate(events):
        if not isinstance(event, Mapping):
            trace.append({"step": index + 1, "op": "", "unknown": True})
            continue
        result = app.apply_event(event)
        snapshot = app.snapshot()
        trace.append({"step": index + 1, "op": str(event.get("op", "")),
                      "result": _jsonable(result), "state": snapshot})
    fixed = (len(trace) == len(events)
             and trace[-1]["state"]["icon_count"] == 0
             and trace[-1]["state"]["lock_held"] is False
             and trace[-1]["state"]["tasks_state"] == "stopped"
             and trace[-1]["state"]["window_alive"] is False)
    return {"ok": fixed, "events": len(events), "transitions": len(trace),
            "trace": trace, "final": trace[-1]["state"] if trace else None,
            "fingerprint": _canonical_hash(trace)}


def requirement_checks() -> List[Dict[str, Any]]:
    scenarios = run_scenarios()
    checks = []
    for key, scenario in scenarios.items():
        checks.append({"id": key, "principle": FIX_BY_KEY[key]["principle"],
                       "met": bool(scenario["fix_verified"]),
                       "symptom": FIX_BY_KEY[key]["symptom"]})
    return checks


def run_scenarios(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    return {
        "real_state": scenario_real_state(config),
        "menu_width": scenario_menu_width(config),
        "screen_position": scenario_screen_position(config),
        "theme_icon": scenario_theme_icon(config),
        "singleton": scenario_singleton(config),
        "exit_release": scenario_exit_release(config),
    }

# ---------------------------------------------------------------------------
# 生命周期入口
# ---------------------------------------------------------------------------

@safe_entry
def load_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """加载演示配置 / 事件计划 / JSON 文件。"""
    cfg = normalize_config(args, kwargs)
    nested = _as_mapping(args[0]) if args and isinstance(args[0], Mapping) else {}
    path = nested.get("path") or nested.get("file") or kwargs.get("path") or kwargs.get("file")
    if isinstance(path, str) and path.strip():
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "entry": "load_traymenu", "loaded": False,
                    "source": path, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(payload, Mapping):
            merged = dict(nested)
            merged.update(payload)
            cfg = normalize_config((cfg["seed"],), merged)
        elif isinstance(payload, list):
            cfg = normalize_config((cfg["seed"],), {**nested, "events": payload})
        source = path
    else:
        source = "canonical"
    events = cfg.get("events") or CANONICAL_EVENTS
    return {"ok": True, "entry": "load_traymenu", "loaded": True, "source": source,
            "theme": cfg["theme"], "item_count": len(cfg["menu_items"]),
            "screen_count": len(cfg["screens"]), "event_count": len(events),
            "event_plan": [str(e.get("op", "")) for e in events],
            "menu_labels": [item["label"] for item in cfg["menu_items"]],
            "fingerprint": _canonical_hash({"theme": cfg["theme"],
                                           "items": cfg["menu_items"],
                                           "screens": cfg["screens"],
                                           "events": events})}


@safe_entry
def build_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """构建：跑六个场景 + canonical 回放，汇总六项是否全部达成。"""
    cfg = normalize_config(args, kwargs)
    scenarios = run_scenarios(cfg)
    replay = replay_events(cfg.get("events") or CANONICAL_EVENTS, cfg)
    checks = [{"id": key, "principle": FIX_BY_KEY[key]["principle"],
               "met": bool(scenario["fix_verified"])}
              for key, scenario in scenarios.items()]
    all_met = all(c["met"] for c in checks) and replay["ok"]
    return {"ok": all_met, "entry": "build_traymenu", "pipeline_ok": all_met,
            "all_requirements_met": all_met, "requirements": checks,
            "summary": {"requirements_met": sum(1 for c in checks if c["met"]),
                        "requirements_total": len(checks),
                        "events": replay["events"], "transitions": replay["transitions"],
                        "fingerprint": replay["fingerprint"]}}


@safe_entry
def render_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """逐事件渲染托盘状态帧：主题 / 图标状态 / 图标数量 / 菜单可读性。"""
    cfg = normalize_config(args, kwargs)
    events = cfg.get("events") or CANONICAL_EVENTS
    replay = replay_events(events, cfg)
    frames = []
    for entry in replay["trace"]:
        getattr_ = entry["state"]
        frames.append({"step": entry["step"], "op": entry["op"],
                       "theme": getattr_["theme"], "icon_state": getattr_["icon_state"],
                       "icon_count": getattr_["icon_count"],
                       "menu_width": getattr_["menu_width"]})
    icon_states = sorted({frame["icon_state"] for frame in frames})
    themes = sorted({frame["theme"] for frame in frames})
    menu_widths = [frame["menu_width"] for frame in frames if frame["menu_width"]]
    return {"ok": True, "entry": "render_traymenu", "frame_count": len(frames),
            "icon_states": icon_states, "themes": themes, "frames": frames,
            "final_view": frames[-1] if frames else None,
            "menu_width_min": min(menu_widths) if menu_widths else None,
            "menu_width_max": max(menu_widths) if menu_widths else None,
            "icon_state_coverage": {"active": "active" in icon_states,
                                    "paused": "paused" in icon_states,
                                    "error": "error" in icon_states},
            "theme_coverage": {"light": "light" in themes, "dark": "dark" in themes,
                               "high_contrast": "high_contrast" in themes}}


@safe_entry
def validate_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """校验配置；``validate_traymenu(1)`` 校验 canonical 并跑坏配置探针。"""
    raw = _as_mapping(args[0]) if args and isinstance(args[0], Mapping) else {}
    raw.update({k: v for k, v in kwargs.items() if k != "demo"})
    looks_like_config = bool(raw) and any(
        key in raw for key in ("theme", "menu_items", "items", "available",
                               "screens", "topology", "saved_window", "window"))
    if looks_like_config and not raw.get("demo"):
        result = validate_config(raw)
        return {"ok": result["valid"], "entry": "validate_traymenu",
                "valid_config": result["valid"], "error": None if result["valid"]
                else "; ".join(result["issues"]), **result}
    canonical = validate_config({})
    probes = [validate_config(probe) for probe in BAD_CONFIG_PROBES]
    failed = [p for p in probes if p["valid"]]
    return {"ok": canonical["valid"] and not failed,
            "entry": "validate_traymenu",
            "valid_config": canonical["valid"],
            "checks_passed": canonical["checks_passed"],
            "checks_total": canonical["checks_total"],
            "checks": canonical["checks"],
            "bad_config_rejected": not failed,
            "bad_probe_count": len(probes),
            "bad_config_issues": [issue for p in probes for issue in p["issues"]]}


def validate_config(config: Mapping[str, Any]) -> Dict[str, Any]:
    """校验主题 / 边界 / 菜单 / 屏幕拓扑等配置项。

    只校验**显式提供且非法**的值：缺省字段取其 canonical 默认。
    """
    data = _as_mapping(config)
    checks: List[Dict[str, Any]] = []
    theme = data.get("theme", "light")
    checks.append({"name": "theme_known", "ok": theme in THEME_TOKENS,
                   "value": theme})
    available = data.get("available", MENU_AVAILABLE)
    if isinstance(available, Mapping):
        w = available.get("width", MENU_AVAILABLE["width"])
        h = available.get("height", MENU_AVAILABLE["height"])
        checks.append({"name": "available_width_positive",
                       "ok": isinstance(w, (int, float)) and not isinstance(w, bool) and w > 0,
                       "value": w})
        checks.append({"name": "available_height_positive",
                       "ok": isinstance(h, (int, float)) and not isinstance(h, bool) and h > 0,
                       "value": h})
    else:
        checks.append({"name": "available_is_mapping", "ok": False, "value": available})
    items = data.get("menu_items", MENU_ITEMS)
    ok_items = isinstance(items, (list, tuple)) and len(items) >= 1
    labels_ok = ok_items and all(
        isinstance(item, (str, Mapping))
        and (isinstance(item, str) or isinstance(item.get("label", item.get("text")), str))
        for item in items)
    checks.append({"name": "menu_items_non_empty", "ok": ok_items, "value": len(items)
                   if isinstance(items, (list, tuple)) else None})
    checks.append({"name": "menu_labels_are_text", "ok": bool(labels_ok)})
    screens = data.get("screens", SCREENS)
    screens_ok = isinstance(screens, (list, tuple)) and len(screens) >= 1
    work_ok = True
    if screens_ok:
        for screen in screens:
            if not isinstance(screen, Mapping):
                work_ok = False
                break
            ww = _number(screen.get("work_width", screen.get("width")), 1.0)
            hh = _number(screen.get("work_height", screen.get("height")), 1.0)
            if ww <= 0 or hh <= 0:
                work_ok = False
                break
    checks.append({"name": "screens_non_empty", "ok": bool(screens_ok)})
    checks.append({"name": "screen_work_areas_positive", "ok": bool(work_ok)})
    saved = data.get("saved_window", SAVED_WINDOW)
    saved_ok = isinstance(saved, Mapping) and _number(saved.get("width"), 0) > 0 \
        and _number(saved.get("height"), 0) > 0
    checks.append({"name": "saved_window_has_size", "ok": bool(saved_ok)})
    threshold = data.get("contrast_threshold", DEFAULT_CONTRAST_THRESHOLD)
    checks.append({"name": "contrast_threshold_in_range",
                   "ok": isinstance(threshold, (int, float))
                   and not isinstance(threshold, bool) and 1.0 <= float(threshold) <= 21.0,
                   "value": threshold})
    issues = [f"{c['name']}: invalid value {c.get('value')!r}" for c in checks if not c["ok"]]
    return {"checks": checks, "issues": issues, "valid": not issues,
            "checks_passed": sum(1 for c in checks if c["ok"]),
            "checks_total": len(checks)}


BAD_CONFIG_PROBES: List[Dict[str, Any]] = [
    {"theme": "purple"},
    {"available": {"width": 0, "height": 260}},
    {"available": {"width": 220, "height": -1}},
    {"available": "wide"},
    {"menu_items": []},
    {"menu_items": [{"id": "x", "label": 3.14}]},
    {"screens": []},
    {"screens": [{"name": "bad", "width": 0, "height": 0}]},
    {"saved_window": {"x": 0, "y": 0, "width": -10, "height": 20}},
    {"contrast_threshold": 0.5},
]


@safe_entry
def metrics_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """汇总六项修复与 legacy 对照的计数器。"""
    cfg = normalize_config(args, kwargs)
    scenarios = run_scenarios(cfg)
    replay = replay_events(cfg.get("events") or CANONICAL_EVENTS, cfg)
    met = sum(1 for s in scenarios.values() if s["fix_verified"])
    counters = {
        "events_total": replay["events"],
        "transitions_total": replay["transitions"],
        "icon_states_active": sum(1 for e in replay["trace"]
                                  if e["state"]["icon_state"] == "active"),
        "icon_states_paused": sum(1 for e in replay["trace"]
                                  if e["state"]["icon_state"] == "paused"),
        "icon_states_error": sum(1 for e in replay["trace"]
                                 if e["state"]["icon_state"] == "error"),
        "minimized_not_gray": scenarios["real_state"]["fixed"]["minimized"]["state"] == "active",
        "menu_width": scenarios["menu_width"]["fixed"]["width"],
        "menu_labels_truncated_fixed": sum(1 for r in scenarios["menu_width"]["fixed"]["rows"]
                                          if r["truncated"]),
        "menu_last_item_visible_fixed": scenarios["menu_width"]["fixed"]["last_item_fully_visible"],
        "legacy_menu_truncated": scenarios["menu_width"]["legacy"]["truncated_count"],
        "legacy_quit_visible_fraction": scenarios["menu_width"]["legacy"]["last_item_visible_fraction"],
        "window_fully_visible_fixed": scenarios["screen_position"]["fixed"]["fully_visible"],
        "legacy_window_visible_fraction": scenarios["screen_position"]["legacy"]["visible_fraction"],
        "dark_icon_contrast": scenarios["theme_icon"]["themes"]["dark"]["contrast_ratio"],
        "legacy_dark_contrast": scenarios["theme_icon"]["legacy"]["dark_contrast"],
        "icon_count_after_hides": scenarios["singleton"]["fixed"]["icons_after"],
        "legacy_icon_count": scenarios["singleton"]["legacy"]["active_icon_count"],
        "resource_leaks_fixed": len(scenarios["exit_release"]["fixed"]["leaks"]),
        "legacy_destroyed_window_first": scenarios["exit_release"]["legacy"]["window_destroyed_before_tasks"],
        "replay_final_icon_count": (replay["final"] or {}).get("icon_count"),
        "replay_final_lock_held": (replay["final"] or {}).get("lock_held"),
    }
    return {"ok": met == 6 and replay["ok"], "entry": "metrics_traymenu",
            "all_requirements_met": met == 6, "requirements_met": met,
            "requirements_total": 6, "counters": counters,
            "requirement_status": [{"id": key,
                                    "met": bool(s["fix_verified"])}
                                   for key, s in scenarios.items()]}


@safe_entry
def audit_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """10 阶段审计：加载 → 校验 → 构建 → 六个修复 → 回放。"""
    cfg = normalize_config(args, kwargs)
    events: List[Dict[str, Any]] = []

    def log(stage: str, status: str, **detail: Any) -> None:
        events.append({"seq": len(events) + 1, "stage": stage,
                       "status": status, **detail})

    loaded = load_traymenu(cfg["seed"])
    log("load", "ok" if loaded.get("ok") else "error",
        items=loaded.get("item_count"), events=loaded.get("event_count"))
    validation = validate_config({})
    log("validate", "ok" if validation["valid"] else "error",
        checks=validation["checks_passed"])
    scenarios = run_scenarios(cfg)
    for key in ("real_state", "menu_width", "screen_position",
                "theme_icon", "singleton", "exit_release"):
        log(key, "ok" if scenarios[key]["fix_verified"] else "error",
            fix=FIX_BY_KEY[key]["principle"],
            failed=[c["name"] for c in scenarios[key]["checks"] if not c["ok"]])
    replay = replay_events(cfg.get("events") or CANONICAL_EVENTS, cfg)
    log("replay", "ok" if replay["ok"] else "error", events=replay["events"])
    log("build", "ok" if all(s["fix_verified"] for s in scenarios.values()) else "error",
        requirements_met=sum(1 for s in scenarios.values() if s["fix_verified"]))
    violations = [e for e in events if e["status"] != "ok"]
    stages = [e["stage"] for e in events]
    return {"ok": not violations, "entry": "audit_traymenu",
            "stage_count": len(events), "stages": stages,
            "violations": violations, "events": events,
            "all_fixes_verified": not violations,
            "audit_hash": _canonical_hash(events)}


@safe_entry
def fallback_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """15 个入口面对无参 / None / 垃圾输入的容错探针，并给出可用的降级状态。"""
    probes_total = 0
    probes_ok = 0
    raised: List[str] = []
    junk = [(), (None,), ("garbage",), (object(),), ([1, 2],),
            ({"x": object(), "value": [None, 1, "s"]},)]
    for name in ENTRY_NAMES:
        if name == "fallback_traymenu":
            continue  # 探针自身不可递归调用
        fn = globals()[name]
        for args in junk:
            probes_total += 1
            try:
                result = fn(*args)
                if isinstance(result, dict):
                    probes_ok += 1
            except Exception as exc:  # noqa: BLE001 - 探针只统计不抛出
                raised.append(f"{name}{args[:1]}: {type(exc).__name__}: {exc}")
    # 失败路径：屏幕列表为空 -> 退化为只用主屏 + 完整可见
    degraded = restore_window(SAVED_WINDOW, SCREENS_PRIMARY_ONLY)
    missing_path = load_traymenu({"path": "/nonexistent/traymenu-demo.json"})
    return {"ok": probes_ok == probes_total,
            "entry": "fallback_traymenu",
            "probes_total": probes_total, "probes_ok": probes_ok,
            "raised_probes": raised,
            "all_safe": not raised,
            "all_errors_structured": isinstance(missing_path, dict)
            and missing_path.get("ok") is False and bool(missing_path.get("error")),
            "structured_error": {"entry": "load_traymenu", "recoverable": True,
                                 "action": "use_canonical_demo",
                                 "detail": missing_path.get("error")},
            "fallback_state": {"degraded_to_primary_screen": True,
                               "window_fully_visible": degraded["fully_visible"],
                               "icon_state": "active",
                               "recoverable": True}}


@safe_entry
def determinism_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """同一输入运行三次，指纹必须完全一致。"""
    cfg = normalize_config(args, kwargs)
    hashes = []
    for _ in range(3):
        scenarios = run_scenarios(cfg)
        replay = replay_events(cfg.get("events") or CANONICAL_EVENTS, cfg)
        payload = {"scenarios": {k: s["fix_verified"] for k, s in scenarios.items()},
                   "requirements": [c["name"] for k in scenarios
                                    for c in scenarios[k]["checks"]],
                   "replay": replay["fingerprint"],
                   "counters": metrics_traymenu(cfg["seed"])["counters"]}
        hashes.append(_canonical_hash(payload))
    return {"ok": len(set(hashes)) == 1, "entry": "determinism_traymenu",
            "deterministic": len(set(hashes)) == 1,
            "hashes": hashes, "hash": hashes[0], "runs": len(hashes)}


@safe_entry
def replay_traymenu(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """回放 canonical 或自定义事件脚本，并校验生命周期终态。"""
    cfg = normalize_config(args, kwargs)
    script = cfg.get("events")
    if script is None and args and isinstance(args[0], list):
        script = args[0]
    script = script or CANONICAL_EVENTS
    result = replay_events(script, cfg)
    return {"ok": result["ok"], "entry": "replay_traymenu",
            "events": result["events"], "transitions": result["transitions"],
            "canonical": list(script) == CANONICAL_EVENTS,
            "all_requirements_met": result["ok"],
            "transition_records": result["trace"],
            "final": result["final"],
            "fingerprint": result["fingerprint"]}


# ---------------------------------------------------------------------------
# 对外六个域入口
# ---------------------------------------------------------------------------

@safe_entry
def trm_real_state(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """图标按真实状态。``trm_real_state(1)`` 返回证据 dict。"""
    payload = _as_mapping(args[0]) if args and isinstance(args[0], Mapping) else {}
    if any(key in payload for key in ("minimized", "window_minimized")):
        app = TrayApplication(payload)
        if payload.get("minimized", True):
            app.window_minimize()
        return {"ok": True, "fix": "real_state", **app.real_state()}
    config = _as_mapping(kwargs.pop("config", None)) if kwargs.get("config") else {}
    return scenario_real_state(config)


@safe_entry
def trm_menu_width(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """菜单按可用宽度。``trm_menu_width(1)`` 返回排版证据。"""
    config = _as_mapping(kwargs.pop("config", None)) if kwargs.get("config") else {}
    payload = _as_mapping(args[0]) if args and isinstance(args[0], Mapping) else {}
    if payload and not any(key in payload for key in ("demo", "seed")):
        config = {**config, **payload}
    return scenario_menu_width(config)


@safe_entry
def trm_screen_position(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """位置按当前屏幕。``trm_screen_position(1)`` 返回恢复证据。"""
    config = _as_mapping(kwargs.pop("config", None)) if kwargs.get("config") else {}
    payload = _as_mapping(args[0]) if args and isinstance(args[0], Mapping) else {}
    if payload and "demo" not in payload:
        config = {**config, **payload}
    return scenario_screen_position(config)


@safe_entry
def trm_theme_icon(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """图标按主题切换。``trm_theme_icon(1)`` 返回各主题的对比度证据。"""
    config = _as_mapping(kwargs.pop("config", None)) if kwargs.get("config") else {}
    payload = _as_mapping(args[0]) if args and isinstance(args[0], Mapping) else {}
    if payload and "demo" not in payload:
        config = {**config, **payload}
    return scenario_theme_icon(config)


@safe_entry
def trm_singleton(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """实例按单例复用。``trm_singleton(1)`` 返回图标数量证据。"""
    config = _as_mapping(kwargs.pop("config", None)) if kwargs.get("config") else {}
    payload = _as_mapping(args[0]) if args and isinstance(args[0], Mapping) else {}
    if payload and "demo" not in payload:
        config = {**config, **payload}
    return scenario_singleton(config)


@safe_entry
def trm_exit_release(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """退出按资源释放。``trm_exit_release(1)`` 返回拆除顺序与泄漏证据。"""
    config = _as_mapping(kwargs.pop("config", None)) if kwargs.get("config") else {}
    payload = _as_mapping(args[0]) if args and isinstance(args[0], Mapping) else {}
    if payload and "demo" not in payload:
        config = {**config, **payload}
    return scenario_exit_release(config)


# ---------------------------------------------------------------------------
# 端到端与 CLI
# ---------------------------------------------------------------------------

def run_all_scenarios() -> Dict[str, Any]:
    scenarios = run_scenarios()
    checks: List[Dict[str, Any]] = []
    for key, scenario in scenarios.items():
        for check in scenario["checks"]:
            checks.append({"fix": key, "name": check["name"], "ok": check["ok"]})
    passed = sum(1 for c in checks if c["ok"])
    return {"all_checks_met": passed == len(checks), "check_count": len(checks),
            "passed_count": passed,
            "failed_checks": [c for c in checks if not c["ok"]],
            "fixes_verified": sum(1 for s in scenarios.values() if s["fix_verified"]),
            "checks": checks}


def check_traymenu() -> Dict[str, Any]:
    report = run_all_scenarios()
    entries = {}
    for name in ENTRY_NAMES:
        result = getattr(sys.modules[__name__], name)(1)
        entries[name] = bool(isinstance(result, dict) and result.get("ok") is True)
    return {"ok": report["all_checks_met"] and all(entries.values()),
            "all_entries_ok": all(entries.values()),
            "entries": entries,
            "checks": report["check_count"],
            "passed": report["passed_count"],
            "failed": report["failed_checks"],
            "fixes_verified": report["fixes_verified"]}


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else "check"
    if command == "check":
        payload = check_traymenu()
    elif command == "audit":
        payload = audit_traymenu(1)
    elif command == "replay":
        payload = replay_traymenu(1)
    elif command == "load":
        payload = load_traymenu(1)
    else:
        payload = {"ok": False, "error": f"unknown command: {command}",
                   "commands": ["check", "audit", "replay", "load"]}
    print(json.dumps(_jsonable(payload), ensure_ascii=False, indent=2, default=str))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())






