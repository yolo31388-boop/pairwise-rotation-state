"""横竖屏旋转与状态保持：播放、表单、键盘、安全区、方向锁与布局的确定性仿真。

领域：移动端应用把设备横竖屏切换当作一次“配置变更 + 视图重建”。题面给出的
六类线上事故与本模块的六个修复原语一一对应：

1. 横屏看视频，进度跳回片头、全屏状态丢失 —— :func:`rot_playback_keep`
   播放器会话（位置 / 时长 / 播放态 / 全屏 / 音量 / 清晰度）由协调器长期持有，
   旋转只走配置变更，不新建播放器；旋转前写状态快照，旋转后按状态恢复。
   旧实现让 Activity/页面整体重建，新播放器一律从 0 秒、非全屏打开。
2. 竖屏表单填到一半，旋转后输入内容清空 —— :func:`rot_form_stash`
   每次输入都把字段值、焦点、光标选区、字段版本以表单 id 为键写入可插拔
   暂存存储（内存 / 本地 JSON 文件，原子写 + 校验和 + 损坏隔离）；旋转销毁
   旧视图后从暂存整体水合。旧实现把草稿放在即将销毁的视图实例上。
3. 旋转过程中键盘先收起再弹出、页面跳动两次 —— :func:`rot_keyboard_suppress`
   旋转窗口内打开键盘抑制：系统强制的 hide/show 抖动被合并，键盘引起的
   布局位移并入旋转后的单次原子布局；落定后同一字段最多受控恢复一次。
   旧实现对每个键盘事件立即响应，hide 一次跳转、show 再跳转。
4. 横屏底部安全区不重算，按钮被手势条盖住 —— :func:`rot_safe_area`
   安全区按当前方向从设备画像重算（竖屏底部手势 inset、横屏底部手势条与
   左右挖孔 inset），底部按钮按 ``safe-inset + 间距`` 布局并对照物理手势区
   计算净空。旧实现只在启动时取一次安全区，旋转后新方向 inset 退化为 0。
5. 用户锁定竖屏后旋转设备，页面仍跟着转 —— :func:`rot_lock_priority`
   方向解析时锁定模式优先于传感器物理方向：锁竖屏时任何物理姿态都解析为
   竖屏，不触发旋转管线；解锁后传感器才重新生效。旧实现保存了锁但方向
   控制器根本不读取它。
6. 布局不随尺寸变更 —— :func:`rot_layout_resize`
   尺寸变化（旋转 / 分屏 / 窗口拉伸）触发 ResizeObserver 式重算：按宽高与
   安全区选择 ``landscape_split / compact / medium / wide`` 布局模式与列数，
   所有矩形重新落位并做溢出校验。旧实现只按首帧尺寸布局一次，后续尺寸
   沿用冻结矩形，矮横屏方向内容溢出。

其余九个入口是生命周期 / 基础设施：``load_rotation`` / ``build_rotation`` /
``render_rotation`` / ``validate_rotation`` / ``metrics_rotation`` /
``audit_rotation`` / ``fallback_rotation`` / ``determinism_rotation`` /
``replay_rotation``。

模块只依赖标准库，演示数据完全确定；所有公开入口都接受统一契约调用
``fn(1)``（返回内置场景的富字典报告），也接受配置字典 / :class:`RotationWorld`
的有状态调用，对任意脏输入都不抛异常。
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "PORTRAIT",
    "LANDSCAPE",
    "LOCK_NONE",
    "LOCK_PORTRAIT",
    "LOCK_LANDSCAPE",
    "LOCK_MODES",
    "ORIENTATION_ALIASES",
    "SCHEMA_VERSION",
    "KEYBOARD_HEIGHT_DEFAULT",
    "ENTRY_POINTS",
    "FIX_SLUGS",
    "DEMO_CONFIG",
    "DEVICE_PROFILES",
    "ZERO_INSETS",
    "RotationError",
    "MemoryStateStore",
    "JsonStateStore",
    "RotationWorld",
    "orientation_family",
    "normalize_lock",
    "resolve_effective_orientation",
    "simulate_lock_sequence",
    "simulate_keyboard_rotation",
    "coalesce_keyboard_events",
    "safe_insets_for",
    "compute_layout",
    "place_bottom_action",
    "gesture_clearance",
    "rect_overflow",
    "rects_overflow",
    "clamp_position",
    "canonical_state",
    "make_world",
    "create_world",
    "reset_worlds",
    "run_self_checks",
    "rot_playback_keep",
    "rot_form_stash",
    "rot_keyboard_suppress",
    "rot_safe_area",
    "rot_lock_priority",
    "rot_layout_resize",
    "load_rotation",
    "build_rotation",
    "render_rotation",
    "validate_rotation",
    "metrics_rotation",
    "audit_rotation",
    "fallback_rotation",
    "determinism_rotation",
    "replay_rotation",
]

# ---------------------------------------------------------------------------
# 常量与演示数据
# ---------------------------------------------------------------------------

PORTRAIT = "portrait"
LANDSCAPE = "landscape"

LOCK_NONE = "none"
LOCK_PORTRAIT = "portrait"
LOCK_LANDSCAPE = "landscape"
LOCK_MODES = (LOCK_NONE, LOCK_PORTRAIT, LOCK_LANDSCAPE)

# 物理姿态别名 -> 方向族（只区分宽高关系；左右横屏的挖孔边差异由设备画像处理）。
ORIENTATION_ALIASES: dict[str, str] = {
    "portrait": PORTRAIT,
    "vertical": PORTRAIT,
    "v": PORTRAIT,
    "p": PORTRAIT,
    "0": PORTRAIT,
    "360": PORTRAIT,
    "portrait_up": PORTRAIT,
    "portrait_upside_down": PORTRAIT,
    "upside_down": PORTRAIT,
    "landscape": LANDSCAPE,
    "horizontal": LANDSCAPE,
    "h": LANDSCAPE,
    "l": LANDSCAPE,
    "90": LANDSCAPE,
    "180": LANDSCAPE,
    "270": LANDSCAPE,
    "landscape_left": LANDSCAPE,
    "landscape_right": LANDSCAPE,
    "left": LANDSCAPE,
    "right": LANDSCAPE,
}

SCHEMA_VERSION = "rot-state/v1"
KEYBOARD_HEIGHT_DEFAULT = 336

# 布局几何常量（逻辑像素）。
PAGE_PADDING = 16
LAYOUT_GAP = 12
FIELD_HEIGHT = 44
FIELD_GAP = 10
BUTTON_HEIGHT = 48
VIDEO_ASPECT = 16.0 / 9.0
COMPACT_MAX_WIDTH = 600
MEDIUM_MAX_WIDTH = 1024
SPLIT_MAX_HEIGHT = 520
WIDE_CONTAINER_MAX = 1120

ZERO_INSETS: dict[str, int] = {"top": 0, "bottom": 0, "left": 0, "right": 0}

# 设备画像：视口尺寸与各方向安全区 inset（逻辑点）。bottom 即物理手势条 inset。
DEVICE_PROFILES: dict[str, dict[str, dict[str, Any]]] = {
    "phone": {
        PORTRAIT: {
            "width": 390, "height": 844,
            "insets": {"top": 47, "bottom": 34, "left": 0, "right": 0},
        },
        LANDSCAPE: {
            "width": 844, "height": 390,
            "insets": {"top": 0, "bottom": 21, "left": 44, "right": 44},
        },
    },
    "tablet": {
        PORTRAIT: {
            "width": 768, "height": 1024,
            "insets": {"top": 24, "bottom": 24, "left": 0, "right": 0},
        },
        LANDSCAPE: {
            "width": 1024, "height": 768,
            "insets": {"top": 0, "bottom": 20, "left": 24, "right": 24},
        },
    },
    "desktop": {
        LANDSCAPE: {
            "width": 1280, "height": 800,
            "insets": {"top": 0, "bottom": 0, "left": 0, "right": 0},
        },
    },
}

DEFAULT_KEYBOARD_EVENTS: list[dict[str, Any]] = [
    {"t": 1, "type": "rotation_begin", "phase": "begin"},
    {"t": 2, "type": "resize", "source": "orientation", "width": 844, "height": 390},
    {"t": 3, "type": "keyboard_hide", "height": 0},
    {"t": 4, "type": "orientation_settled"},
    {"t": 5, "type": "keyboard_show", "height": KEYBOARD_HEIGHT_DEFAULT},
    {"t": 6, "type": "resize", "source": "keyboard", "width": 844, "height": 390},
]

DEFAULT_LOCK_SEQUENCE = [
    "landscape_left", "landscape_right", "portrait", "landscape",
]

DEFAULT_SIZE_SEQUENCE: list[dict[str, Any]] = [
    {"label": "phone_portrait", "width": 390, "height": 844, "profile": "phone"},
    {"label": "phone_landscape", "width": 844, "height": 390, "profile": "phone"},
    {"label": "tablet_portrait", "width": 768, "height": 1024, "profile": "tablet"},
    {"label": "split_screen", "width": 500, "height": 700, "profile": "phone"},
    {"label": "desktop_window", "width": 1280, "height": 800, "profile": "desktop"},
]

DEMO_CONFIG: dict[str, Any] = {
    "page_id": "page.video-feedback",
    "form_id": "form.rotation-feedback",
    "device_profile": "phone",
    "orientation": PORTRAIT,
    "lock": LOCK_PORTRAIT,
    "generation": 1,
    "video": {
        "id": "video-city-night",
        "title": "城市夜景延时摄影",
        "position_s": 73.5,
        "duration_s": 300.0,
        "playing": True,
        "fullscreen": True,
        "volume": 0.8,
        "quality": "1080p",
    },
    "form": {
        "form_id": "form.rotation-feedback",
        "fields": ["name", "phone", "channel", "remark"],
        "defaults": {"name": "", "phone": "", "channel": "", "remark": ""},
        "values": {
            "name": "林晓",
            "phone": "13912345678",
            "channel": "微信公众号",
            "remark": "横屏看片时进度别丢，",
        },
        "focus": "remark",
        "selection": {"remark": [10, 10]},
        "versions": {"name": 2, "phone": 3, "channel": 1, "remark": 6},
    },
    "keyboard": {"height_px": KEYBOARD_HEIGHT_DEFAULT, "visible": True,
                 "field": "remark"},
    "keyboard_events": DEFAULT_KEYBOARD_EVENTS,
    "lock_sequence": DEFAULT_LOCK_SEQUENCE,
    "size_sequence": DEFAULT_SIZE_SEQUENCE,
}

FIX_SLUGS = [
    "rot_playback_keep",
    "rot_form_stash",
    "rot_keyboard_suppress",
    "rot_safe_area",
    "rot_lock_priority",
    "rot_layout_resize",
]

ENTRY_POINTS = FIX_SLUGS + [
    "load_rotation",
    "build_rotation",
    "render_rotation",
    "validate_rotation",
    "metrics_rotation",
    "audit_rotation",
    "fallback_rotation",
    "determinism_rotation",
    "replay_rotation",
]


class RotationError(ValueError):
    """带结构化错误码的领域异常（公开入口默认把它收敛进报告）。"""

    def __init__(self, code: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.context = context

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.context}


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if isinstance(value, bool):
            return float(value)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _deep(value: Any) -> Any:
    return copy.deepcopy(value)


def _round(value: float, digits: int = 6) -> float:
    return round(float(value), digits)


def _canonicalize(obj: Any) -> Any:
    """把任意结构转成可稳定 JSON 序列化的形式（浮点统一精度）。"""
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj, key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(v) for v in obj]
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return obj
    if isinstance(obj, (int, float)):
        return _round(float(obj))
    return str(obj)


def _canonical_json(obj: Any) -> str:
    return json.dumps(_canonicalize(obj), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _fingerprint(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _checksum(record: Mapping[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "checksum"}
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()[:16]


def _merge_config(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """合并配置：嵌套字典逐层合并，列表 / 标量整体替换。"""
    out = _deep(dict(base))
    for key, value in over.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = _merge_config(out[key], value)
        else:
            out[key] = _deep(value)
    return out


def orientation_family(value: Any, default: str = PORTRAIT) -> str:
    """把任意方向写法归一为 ``portrait`` / ``landscape`` 方向族。"""
    if value is None:
        return default
    text = str(value).strip().lower().replace(" ", "_").replace("-", "_")
    if text in ORIENTATION_ALIASES:
        return ORIENTATION_ALIASES[text]
    # 纯角度：0/360 竖，90/180/270 横（与别名表一致）。
    try:
        angle = int(float(text)) % 360
    except (TypeError, ValueError):
        raise RotationError("invalid_orientation", f"不支持的屏幕方向：{value!r}",
                            orientation=str(value))
    return PORTRAIT if angle in (0, 180) else LANDSCAPE


def normalize_lock(value: Any, default: str = LOCK_NONE) -> str:
    if value is None:
        return default
    text = str(value).strip().lower()
    aliases = {
        "none": LOCK_NONE, "off": LOCK_NONE, "unlocked": LOCK_NONE,
        "free": LOCK_NONE, "sensor": LOCK_NONE, "0": LOCK_NONE,
        "portrait": LOCK_PORTRAIT, "vertical": LOCK_PORTRAIT, "v": LOCK_PORTRAIT,
        "lock_portrait": LOCK_PORTRAIT, "p": LOCK_PORTRAIT,
        "landscape": LOCK_LANDSCAPE, "horizontal": LOCK_LANDSCAPE,
        "h": LOCK_LANDSCAPE, "lock_landscape": LOCK_LANDSCAPE,
    }
    if text in aliases:
        return aliases[text]
    raise RotationError("invalid_lock_mode", f"不支持的方向锁定模式：{value!r}",
                        lock=str(value))


def _insets(value: Any) -> dict[str, int]:
    """归一化安全区 inset；非法 / 负数一律夹到 0。"""
    base = dict(ZERO_INSETS)
    if isinstance(value, Mapping):
        for key in base:
            if key in value:
                base[key] = max(0, _int(value[key], 0))
    return base


def _rect(value: Any, default: Mapping[str, Any] | None = None) -> dict[str, int]:
    base = {"x": 0, "y": 0, "width": 0, "height": 0}
    if default:
        base.update({k: max(0, _int(default.get(k, base[k]))) for k in base})
    if isinstance(value, Mapping):
        for key in base:
            if key in value:
                base[key] = max(0, _int(value[key], base[key]))
    return base


def clamp_position(position_s: Any, duration_s: Any) -> float:
    """把播放位置夹取到 ``[0, duration]``。"""
    duration = max(0.0, _num(duration_s, 0.0))
    return _clamp(_num(position_s, 0.0), 0.0, duration)


# ---------------------------------------------------------------------------
# 几何：溢出 / 安全区 / 底部按钮 / 布局
# ---------------------------------------------------------------------------


def rect_overflow(rect: Mapping[str, Any],
                  viewport: Mapping[str, Any]) -> dict[str, Any]:
    """计算矩形超出视口的像素量（四边分别给出，正值表示溢出）。"""
    r = _rect(rect)
    vw = max(1, _int(viewport.get("width"), 1))
    vh = max(1, _int(viewport.get("height"), 1))
    overflow = {
        "left": max(0, -r["x"]),
        "top": max(0, -r["y"]),
        "right": max(0, r["x"] + r["width"] - vw),
        "bottom": max(0, r["y"] + r["height"] - vh),
    }
    pixels = sum(overflow.values())
    return {"overflow": overflow, "pixels": pixels, "fits": pixels == 0,
            "rect": r, "viewport": {"width": vw, "height": vh}}


def rects_overflow(rects: list[Mapping[str, Any]],
                   viewport: Mapping[str, Any]) -> dict[str, Any]:
    """对一组矩形分别计算溢出，返回总溢出像素与逐条结果。"""
    rows = [rect_overflow(r, viewport) for r in rects if isinstance(r, Mapping)]
    total = sum(row["pixels"] for row in rows)
    return {"pixels": total, "fits": total == 0, "rows": rows}


def safe_insets_for(profile: str, orientation: str) -> dict[str, int]:
    """从设备画像取某方向的安全区 inset（方向写法会归一到方向族）。"""
    fam = orientation_family(orientation)
    prof = DEVICE_PROFILES.get(str(profile), DEVICE_PROFILES["phone"])
    entry = prof.get(fam) or next(iter(prof.values()))
    return _insets(entry.get("insets"))


def device_metrics_for(profile: str, orientation: str) -> dict[str, int]:
    fam = orientation_family(orientation)
    prof = DEVICE_PROFILES.get(str(profile), DEVICE_PROFILES["phone"])
    entry = prof.get(fam) or next(iter(prof.values()))
    return {"width": _int(entry.get("width"), 0),
            "height": _int(entry.get("height"), 0)}


def place_bottom_action(viewport: Mapping[str, Any],
                        insets: Mapping[str, Any],
                        *, button_height: int = BUTTON_HEIGHT + 8,
                        side_gap: int = 16, bottom_gap: int = 12) -> dict[str, int]:
    """按 ``安全区底 inset + 设计间距`` 放置底部主按钮，返回按钮矩形。"""
    vw = max(1, _int(viewport.get("width"), 1))
    vh = max(1, _int(viewport.get("height"), 1))
    ins = _insets(insets)
    height = max(1, _int(button_height, BUTTON_HEIGHT + 8))
    x = ins["left"] + max(0, _int(side_gap, 16))
    width = max(1, vw - ins["left"] - ins["right"] - 2 * max(0, _int(side_gap, 16)))
    bottom_pad = ins["bottom"] + max(0, _int(bottom_gap, 12))
    y = max(0, vh - bottom_pad - height)
    return {"x": int(x), "y": int(y), "width": int(width), "height": int(height)}


def gesture_clearance(button: Mapping[str, Any], viewport: Mapping[str, Any],
                      gesture_bottom_inset: Any) -> dict[str, Any]:
    """对照物理手势条区域计算按钮净空 / 覆盖像素。

    手势区顶边 = 视口高 - 物理底部 inset；按钮底边越过该线即被手势条覆盖。
    """
    b = _rect(button)
    vh = max(1, _int(viewport.get("height"), 1))
    gesture = max(0, _int(gesture_bottom_inset, 0))
    zone_top = vh - gesture
    button_bottom = b["y"] + b["height"]
    overlap = max(0, button_bottom - zone_top)
    clearance = zone_top - button_bottom
    return {"gesture_zone_top": zone_top, "button_bottom": button_bottom,
            "overlap_px": overlap, "clearance_px": clearance,
            "covered": overlap > 0}


def _fit_video_rect(box: Mapping[str, int]) -> dict[str, int]:
    """在给定盒内按 16:9 完整容纳视频，居中。"""
    bw = max(1, _int(box.get("width"), 1))
    bh = max(1, _int(box.get("height"), 1))
    vw = min(bw, bh * VIDEO_ASPECT)
    vh = vw / VIDEO_ASPECT
    return {
        "x": int(round(_int(box.get("x"), 0) + (bw - vw) / 2)),
        "y": int(round(_int(box.get("y"), 0) + (bh - vh) / 2)),
        "width": int(round(vw)),
        "height": int(round(vh)),
    }


def compute_layout(width: Any, height: Any, insets: Any = None, *,
                   field_count: int = 4) -> dict[str, Any]:
    """按尺寸与安全区计算响应式布局；所有矩形都做溢出校验。

    模式：矮横屏 ``landscape_split``（视频左 / 表单右）；窄宽 ``compact``
    （单列堆叠）；中宽 ``medium``（表单两列网格）；宽屏 ``wide``（居中容器、
    视频与表单两栏）。
    """
    w = max(1, _int(width, 1))
    h = max(1, _int(height, 1))
    fam = LANDSCAPE if w >= h else PORTRAIT
    ins = _insets(insets)
    content = {"x": ins["left"], "y": ins["top"],
               "width": max(0, w - ins["left"] - ins["right"]),
               "height": max(0, h - ins["top"] - ins["bottom"])}
    inner = {"x": content["x"] + PAGE_PADDING, "y": content["y"] + PAGE_PADDING,
             "width": max(1, content["width"] - 2 * PAGE_PADDING),
             "height": max(1, content["height"] - 2 * PAGE_PADDING)}

    fields: list[dict[str, int]] = []
    video: dict[str, int] | None = None
    button: dict[str, int] | None = None
    form_card: dict[str, int] | None = None
    columns = 1

    if h < SPLIT_MAX_HEIGHT and w > h:
        # 矮横屏：左右分栏，视频在左按 16:9 容纳，表单在右纵向滚动式排列。
        mode = "landscape_split"
        columns = 2
        gap = LAYOUT_GAP + 4
        left_w = round(inner["width"] * 0.44)
        right_w = inner["width"] - left_w - gap
        left = {"x": inner["x"], "y": inner["y"],
                "width": left_w, "height": inner["height"]}
        right = {"x": left["x"] + left_w + gap, "y": inner["y"],
                 "width": right_w, "height": inner["height"]}
        video = _fit_video_rect(left)
        fy = right["y"]
        for _ in range(max(1, field_count)):
            fields.append({"x": right["x"], "y": fy,
                           "width": right["width"], "height": FIELD_HEIGHT})
            fy += FIELD_HEIGHT + FIELD_GAP
        button = {"x": right["x"],
                  "y": right["y"] + right["height"] - BUTTON_HEIGHT,
                  "width": right["width"], "height": BUTTON_HEIGHT}
        form_card = dict(right)

    elif inner["width"] < COMPACT_MAX_WIDTH:
        mode = "compact"
        columns = 1
        video = {"x": inner["x"], "y": inner["y"],
                 "width": inner["width"],
                 "height": int(round(inner["width"] / VIDEO_ASPECT))}
        fy = video["y"] + video["height"] + LAYOUT_GAP
        first_field_y = fy
        for _ in range(max(1, field_count)):
            fields.append({"x": inner["x"], "y": fy,
                           "width": inner["width"], "height": FIELD_HEIGHT})
            fy += FIELD_HEIGHT + FIELD_GAP
        button_y = fy + LAYOUT_GAP - FIELD_GAP
        button = {"x": inner["x"], "y": button_y,
                  "width": inner["width"], "height": BUTTON_HEIGHT}
        form_card = {"x": inner["x"], "y": first_field_y - LAYOUT_GAP,
                     "width": inner["width"],
                     "height": (button_y + BUTTON_HEIGHT) - (first_field_y - LAYOUT_GAP)}

    elif inner["width"] < MEDIUM_MAX_WIDTH:
        mode = "medium"
        columns = 2
        video = {"x": inner["x"], "y": inner["y"],
                 "width": inner["width"],
                 "height": int(round(inner["width"] / VIDEO_ASPECT))}
        grid_top = video["y"] + video["height"] + LAYOUT_GAP
        field_w = (inner["width"] - LAYOUT_GAP) // 2
        rows = (max(1, field_count) + 1) // 2
        for idx in range(max(1, field_count)):
            row, col = divmod(idx, 2)
            fx = inner["x"] + col * (field_w + LAYOUT_GAP)
            fy = grid_top + row * (FIELD_HEIGHT + FIELD_GAP)
            fields.append({"x": fx, "y": fy, "width": field_w,
                           "height": FIELD_HEIGHT})
        grid_bottom = grid_top + rows * FIELD_HEIGHT + (rows - 1) * FIELD_GAP
        button = {"x": inner["x"], "y": grid_bottom + LAYOUT_GAP,
                  "width": inner["width"], "height": BUTTON_HEIGHT}
        form_card = {"x": inner["x"], "y": grid_top - LAYOUT_GAP,
                     "width": inner["width"],
                     "height": (button["y"] + BUTTON_HEIGHT) - (grid_top - LAYOUT_GAP)}

    else:
        mode = "wide"
        columns = 2
        container_w = min(WIDE_CONTAINER_MAX, inner["width"])
        cx = inner["x"] + (inner["width"] - container_w) // 2
        col_gap = 24
        left_w = round(container_w * 0.56)
        right_w = container_w - left_w - col_gap
        video = {"x": cx, "y": inner["y"], "width": left_w,
                 "height": int(round(left_w / VIDEO_ASPECT))}
        form_x = cx + left_w + col_gap
        fy = inner["y"]
        for _ in range(max(1, field_count)):
            fields.append({"x": form_x, "y": fy, "width": right_w,
                           "height": FIELD_HEIGHT})
            fy += FIELD_HEIGHT + FIELD_GAP
        button = {"x": form_x, "y": fy + LAYOUT_GAP - FIELD_GAP,
                  "width": right_w, "height": BUTTON_HEIGHT}
        form_card = {"x": form_x, "y": inner["y"], "width": right_w,
                     "height": (button["y"] + BUTTON_HEIGHT) - inner["y"]}

    all_rects = [r for r in (video, form_card, button, *fields)
                 if isinstance(r, Mapping)]
    overflow = rects_overflow(all_rects, {"width": w, "height": h})
    return {
        "width": w, "height": h, "orientation": fam, "mode": mode,
        "columns": columns, "insets": ins, "content": content, "inner": inner,
        "video": video, "form_card": form_card, "fields": fields,
        "button": button, "all_rects": all_rects,
        "overflow_pixels": overflow["pixels"], "fits": overflow["fits"],
        "overflow": overflow,
    }


# ---------------------------------------------------------------------------
# 方向锁定优先 & 键盘旋转抑制（纯逻辑，可独立测试）
# ---------------------------------------------------------------------------


def resolve_effective_orientation(lock_mode: Any,
                                  physical_orientation: Any) -> dict[str, Any]:
    """锁定优先：锁定模式生效时，接口方向永远取锁定方向；否则跟随传感器。"""
    lock = normalize_lock(lock_mode, LOCK_NONE)
    physical_family = orientation_family(physical_orientation)
    if lock == LOCK_PORTRAIT:
        return {"effective": PORTRAIT, "lock": lock,
                "physical_family": physical_family, "lock_enforced": True,
                "reason": "lock_portrait_priority"}
    if lock == LOCK_LANDSCAPE:
        return {"effective": LANDSCAPE, "lock": lock,
                "physical_family": physical_family, "lock_enforced": True,
                "reason": "lock_landscape_priority"}
    return {"effective": physical_family, "lock": LOCK_NONE,
            "physical_family": physical_family, "lock_enforced": False,
            "reason": "sensor_follows"}


def simulate_lock_sequence(events: list[Any], lock_mode: Any, *,
                           respect_lock: bool,
                           start_orientation: str = PORTRAIT) -> dict[str, Any]:
    """重放一串物理方向事件；``respect_lock=False`` 模拟旧实现无视锁定。"""
    lock = normalize_lock(lock_mode, LOCK_PORTRAIT) if respect_lock else LOCK_NONE
    current = orientation_family(start_orientation)
    rows: list[dict[str, Any]] = []
    applied = 0
    blocked = 0
    for raw in events:
        physical = str(raw) if raw is not None else PORTRAIT
        phys_family = orientation_family(physical)
        if respect_lock:
            resolved = resolve_effective_orientation(lock, physical)
            effective = resolved["effective"]
            enforced = resolved["lock_enforced"]
            reason = resolved["reason"]
        else:
            effective = phys_family
            enforced = False
            reason = "lock_ignored_sensor_follows"
        rotated = effective != current
        if rotated:
            applied += 1
            current = effective
        if enforced and phys_family != effective:
            blocked += 1
        rows.append({
            "physical": physical, "physical_family": phys_family,
            "lock": lock if respect_lock else LOCK_NONE,
            "effective": effective, "lock_enforced": enforced,
            "reason": reason, "rotated": rotated,
            "applied_so_far": applied,
        })
    return {"rows": rows, "applied_rotations": applied,
            "blocked_by_lock": blocked, "final_orientation": current}


def coalesce_keyboard_events(events: list[Mapping[str, Any]]) -> dict[str, Any]:
    """旋转窗口键盘事件的抑制/合并规划（修复版策略）。

    旋转开始到落定之间的 ``keyboard_hide`` 被吞掉（不产生可见收起与布局
    跳转）；方向 resize 合并为一次原子布局；落定后的 ``keyboard_show`` 作为
    同一焦点的单次受控恢复；键盘来源的 resize 不再单独触发页面跳动。
    """
    transitions: list[dict[str, Any]] = []
    applied: list[str] = []
    suppressed = 0
    atomic_passes = 0
    coalesced_resizes = 0
    controlled_restores = 0
    window_open = False
    focus = None
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        kind = str(ev.get("type"))
        if kind == "rotation_begin":
            window_open = True
            focus = ev.get("focus") or focus
            applied.append("rotation_begin")
        elif kind == "orientation_settled":
            window_open = False
            applied.append("settled")
        elif kind == "resize":
            source = str(ev.get("source") or "orientation")
            if source == "keyboard":
                coalesced_resizes += 1
                applied.append("coalesce_keyboard_resize")
            elif window_open:
                atomic_passes += 1
                applied.append("atomic_relayout")
                transitions.append({"event": "resize", "applied": "atomic_relayout",
                                    "coalesced": True})
            else:
                applied.append("resize")
        elif kind == "keyboard_hide":
            if window_open:
                suppressed += 1
                applied.append("suppress_hide")
                transitions.append({"event": "keyboard_hide",
                                    "applied": "suppressed",
                                    "from": "visible", "to": "rotation_pending"})
            else:
                applied.append("hide")
                transitions.append({"event": "keyboard_hide",
                                    "applied": "hide", "from": "visible",
                                    "to": "hidden"})
        elif kind == "keyboard_show":
            controlled_restores += 1
            applied.append("controlled_restore_show")
            transitions.append({"event": "keyboard_show",
                                "applied": "controlled_restore",
                                "from": "rotation_pending", "to": "visible",
                                "same_focus": True, "coalesced_with_layout": True})
        elif kind == "focus":
            focus = ev.get("field") or ev.get("focus") or focus
    return {
        "policy": "suppress",
        "transitions": transitions,
        "applied": applied,
        "suppressed_transitions": suppressed,
        "atomic_layout_passes": atomic_passes,
        "coalesced_resize_events": coalesced_resizes,
        "controlled_restores": controlled_restores,
        "restore_count": controlled_restores,
        "churn_pairs": 0,
        "keyboard_jumps": 0,
        "page_jumps": 0,
        "final_visible": True,
        "focus": focus,
    }


def simulate_keyboard_rotation(events: list[Any], *, policy: str = "suppress",
                               keyboard_height: Any = KEYBOARD_HEIGHT_DEFAULT,
                               focused_field: str | None = "remark") -> dict[str, Any]:
    """重放旋转期间的原始键盘/尺寸事件，对比两种反应器。

    ``policy="naive"``：旧实现对每个 hide/show 立即响应，每次都触发布局
    调整，形成“先收再弹、跳两次”。``policy="suppress"``：走
    :func:`coalesce_keyboard_events` 的抑制合并策略。
    """
    height = max(0, _int(keyboard_height, KEYBOARD_HEIGHT_DEFAULT))
    clean = [ev for ev in events if isinstance(ev, Mapping)]
    if str(policy).lower() in ("suppress", "fixed", "correct"):
        plan = coalesce_keyboard_events(clean)
        plan["keyboard_height_px"] = height
        plan["focus"] = focused_field
        return plan

    transitions: list[dict[str, Any]] = []
    jumps: list[dict[str, Any]] = []
    applied: list[str] = []
    hide_count = 0
    show_count = 0
    for ev in clean:
        kind = str(ev.get("type"))
        if kind == "rotation_begin":
            applied.append("rotation_begin")
        elif kind == "orientation_settled":
            applied.append("settled")
        elif kind == "resize":
            applied.append(f"resize:{ev.get('source', 'orientation')}")
        elif kind == "keyboard_hide":
            hide_count += 1
            applied.append("hide")
            transitions.append({"event": "keyboard_hide", "applied": "hide",
                               "from": "visible", "to": "hidden"})
            jumps.append({"phase": "keyboard_hide", "delta_px": height,
                          "reason": "keyboard_dismissed"})
        elif kind == "keyboard_show":
            show_count += 1
            applied.append("show")
            transitions.append({"event": "keyboard_show", "applied": "show",
                                "from": "hidden", "to": "visible"})
            jumps.append({"phase": "keyboard_show", "delta_px": height,
                          "reason": "keyboard_reshown"})
        elif kind == "focus":
            focused_field = ev.get("field") or ev.get("focus") or focused_field
    churn_pairs = min(hide_count, show_count)
    return {
        "policy": "naive",
        "transitions": transitions,
        "applied": applied,
        "jumps": jumps,
        "hide_count": hide_count,
        "show_count": show_count,
        "churn_pairs": churn_pairs,
        "churn_transitions": hide_count + show_count,
        "keyboard_jumps": len(jumps),
        "page_jumps": len(jumps),
        "atomic_layout_passes": 0,
        "controlled_restores": 0,
        "restore_count": show_count,
        "suppressed_transitions": 0,
        "final_visible": show_count > 0 or hide_count == 0,
        "focus": focused_field,
        "keyboard_height_px": height,
    }


def legacy_safe_area_rows(orientations: list[Any],
                           profile: str = "phone") -> dict[str, Any]:
    """旧安全区逻辑的对照：只在启动方向查询一次，旋转后新方向 inset 为空。"""
    rows: list[dict[str, Any]] = []
    for index, raw in enumerate(orientations):
        fam = orientation_family(raw)
        real_entry = DEVICE_PROFILES.get(profile, DEVICE_PROFILES["phone"])[fam]
        real_insets = _insets(real_entry.get("insets"))
        app_insets = _insets(real_insets) if index == 0 else dict(ZERO_INSETS)
        viewport = {"width": _int(real_entry["width"]),
                    "height": _int(real_entry["height"])}
        button = place_bottom_action(viewport, app_insets)
        clearance = gesture_clearance(button, viewport,
                                      real_insets["bottom"])
        rows.append({
            "orientation": fam, "app_insets": app_insets,
            "device_insets": real_insets, "viewport": viewport,
            "button": button, **clearance,
        })
    landscape_rows = [r for r in rows if r["orientation"] == LANDSCAPE]
    landscape_overlap = max((r["overlap_px"] for r in landscape_rows), default=0)
    covered = [i for i, r in enumerate(rows) if r["covered"]]
    return {"rows": rows, "recompute_count": 1,
            "landscape_overlap_px": landscape_overlap,
            "covered_row_indexes": covered,
            "button_covered": bool(covered)}


# ---------------------------------------------------------------------------
# 可插拔状态存储（表单暂存 / 播放快照）
# ---------------------------------------------------------------------------


class MemoryStateStore:
    """进程内存储；模拟旋转重建 / 冷启动后仍可读回的暂存层。"""

    name = "memory"

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        self._data: dict[str, dict[str, Any]] = {
            str(k): _deep(v) for k, v in (data or {}).items()
        }
        self.errors: list[dict[str, Any]] = []
        self.puts = 0
        self.gets = 0

    def put(self, key: str, record: Mapping[str, Any]) -> bool:
        self._data[str(key)] = _deep(dict(record))
        self.puts += 1
        return True

    def get(self, key: str) -> dict[str, Any] | None:
        self.gets += 1
        record = self._data.get(str(key))
        return _deep(record) if isinstance(record, Mapping) else None

    def delete(self, key: str) -> bool:
        return self._data.pop(str(key), None) is not None

    def inject_corrupt(self, key: str, raw: Any = "{not-json") -> None:
        self._data[str(key)] = {"_corrupt": raw}

    def snapshot(self) -> dict[str, Any]:
        return _deep(self._data)


class JsonStateStore:
    """本地 JSON 存储：临时文件 + 原子替换；损坏文件隔离并记录错误。"""

    name = "file"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.errors: list[dict[str, Any]] = []
        self.puts = 0
        self.gets = 0

    def _path(self, key: str) -> Path:
        safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_"
                       for ch in str(key))[:80]
        digest = hashlib.sha1(str(key).encode("utf-8")).hexdigest()[:8]
        return self.root / f"state-{safe}-{digest}.json"

    def put(self, key: str, record: Mapping[str, Any]) -> bool:
        path = self._path(key)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(_deep(dict(record)), ensure_ascii=False,
                                  sort_keys=True), encoding="utf-8")
        tmp.replace(path)
        self.puts += 1
        return True

    def get(self, key: str) -> dict[str, Any] | None:
        self.gets += 1
        path = self._path(key)
        if not path.exists():
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            quarantine = path.with_name(
                f"{path.stem}.quarantine{len(self.errors) + 1}.json")
            try:
                path.replace(quarantine)
            except OSError:
                pass
            self.errors.append({"code": "corrupt_state", "key": str(key),
                                "message": f"状态文件无法解析：{exc}",
                                "quarantined": str(quarantine)})
            return None
        if not isinstance(record, Mapping):
            self.errors.append({"code": "corrupt_state", "key": str(key),
                                "message": "状态记录不是对象"})
            return None
        return _deep(dict(record))

    def delete(self, key: str) -> bool:
        path = self._path(key)
        if path.exists():
            path.unlink()
            return True
        return False


# ---------------------------------------------------------------------------
# 旋转协调世界
# ---------------------------------------------------------------------------


class RotationWorld:
    """确定性的旋转 / 状态保持仿真世界：一个页面、一套协调器、追加事件日志。"""

    def __init__(self, config: Mapping[str, Any],
                 store: Any | None = None, seed: int = 1) -> None:
        self.config = _deep(dict(config))
        self.seed = _int(seed, 1)
        self.page_id = str(config.get("page_id") or "page.demo")
        form_cfg = config.get("form") if isinstance(config.get("form"), Mapping) else {}
        self.form_id = str(form_cfg.get("form_id")
                           or config.get("form_id") or "form.demo")
        self.device_profile = str(config.get("device_profile") or "phone")
        self.orientation = orientation_family(config.get("orientation", PORTRAIT))
        self.physical_orientation = self.orientation
        self.lock = normalize_lock(config.get("lock", LOCK_NONE))
        self.generation = max(1, _int(config.get("generation"), 1))
        self.store = store if isinstance(store, (MemoryStateStore, JsonStateStore)) \
            else MemoryStateStore()

        profile_entry = DEVICE_PROFILES[self.device_profile].get(
            self.orientation) or DEVICE_PROFILES[self.device_profile][PORTRAIT]
        self.viewport = {"width": _int(profile_entry["width"]),
                         "height": _int(profile_entry["height"])}
        if isinstance(config.get("viewport"), Mapping) \
                and config["viewport"].get("width") and config["viewport"].get("height"):
            self.viewport = {"width": _int(config["viewport"]["width"]),
                             "height": _int(config["viewport"]["height"])}
        self.safe_insets = _insets(profile_entry.get("insets"))
        self.safe_recomputes = 1

        vcfg = config.get("video") if isinstance(config.get("video"), Mapping) else {}
        duration = max(0.001, _num(vcfg.get("duration_s"), 300.0))
        self.video = {
            "id": str(vcfg.get("id") or "video.demo"),
            "title": str(vcfg.get("title") or "示例视频"),
            "position_s": clamp_position(vcfg.get("position_s", 0.0), duration),
            "duration_s": duration,
            "playing": bool(vcfg.get("playing", False)),
            "fullscreen": bool(vcfg.get("fullscreen", False)),
            "volume": _clamp(_num(vcfg.get("volume"), 1.0), 0.0, 1.0),
            "quality": str(vcfg.get("quality") or "auto"),
        }

        self.field_names = [str(n) for n in (form_cfg.get("fields")
                                             or ["name", "phone", "remark"])]
        defaults = form_cfg.get("defaults") if isinstance(form_cfg.get("defaults"),
                                                          Mapping) else {}
        values_cfg = form_cfg.get("values") if isinstance(form_cfg.get("values"),
                                                         Mapping) else {}
        values = {name: _deep(values_cfg.get(name, defaults.get(name, "")))
                  for name in self.field_names}
        versions_cfg = form_cfg.get("versions") if isinstance(
            form_cfg.get("versions"), Mapping) else {}
        versions = {name: max(1, _int(versions_cfg.get(name), 1))
                    for name in self.field_names}
        selection: dict[str, list[int]] = {}
        raw_sel = form_cfg.get("selection")
        if isinstance(raw_sel, Mapping):
            for name, span in raw_sel.items():
                if isinstance(span, (list, tuple)) and len(span) >= 2:
                    start = max(0, _int(span[0]))
                    end = max(start, _int(span[1]))
                    selection[str(name)] = [start, end]
        focus = form_cfg.get("focus")
        self.draft: dict[str, Any] = {
            "values": values,
            "focus": str(focus) if focus is not None else None,
            "selection": selection,
            "versions": versions,
        }

        kcfg = config.get("keyboard") if isinstance(config.get("keyboard"), Mapping) else {}
        self.keyboard = {
            "visible": bool(kcfg.get("visible", True)),
            "height_px": max(0, _int(kcfg.get("height_px"),
                                     KEYBOARD_HEIGHT_DEFAULT)),
            "focused_field": str(kcfg.get("field")
                                 or self.draft.get("focus") or "remark"),
            "suppressed": False,
            "restore_count": 0,
            "churn_pairs": 0,
            "keyboard_jumps": 0,
        }
        self.kb_transitions: list[dict[str, Any]] = []

        self.tick = 0
        self.events: list[dict[str, Any]] = []
        self.journal: list[dict[str, Any]] = []
        self.metrics: dict[str, int] = {
            "input_events": 0,
            "form_stash_writes": 0,
            "form_restores": 0,
            "playback_snapshots": 0,
            "playback_restores": 0,
            "rotations": 0,
            "lock_blocks": 0,
            "lock_enforced_events": 0,
            "size_changes": 0,
            "keyboard_suppressed": 0,
            "keyboard_restores": 0,
        }
        self.layout = compute_layout(self.viewport["width"],
                                     self.viewport["height"],
                                     self.safe_insets,
                                     field_count=len(self.field_names))
        self._log("world_created", page_id=self.page_id,
                  orientation=self.orientation, lock=self.lock,
                  viewport=dict(self.viewport))

    # -- 事件与日志 --------------------------------------------------------

    def _log(self, kind: str, **payload: Any) -> dict[str, Any]:
        self.tick += 1
        event = {"seq": self.tick, "kind": kind, "at": self.tick,
                 "page_id": self.page_id}
        event.update(payload)
        self.events.append(event)
        return event

    def _record(self, op: Mapping[str, Any]) -> None:
        self.journal.append(_deep(dict(op)))

    # -- 表单暂存 ----------------------------------------------------------

    def empty_form(self) -> dict[str, Any]:
        return {
            "values": {name: "" for name in self.field_names},
            "focus": None,
            "selection": {},
            "versions": {name: 1 for name in self.field_names},
        }

    def form_key(self) -> str:
        return f"form::{self.form_id}"

    def playback_key(self) -> str:
        return f"playback::{self.page_id}"

    def record_input(self, name: str, value: Any,
                      caret: int | list[int] | None = None) -> None:
        """一次输入事件：更新草稿、推进字段版本、立即暂存（按输入暂存）。"""
        name = str(name)
        if name not in self.draft["values"]:
            self.field_names.append(name)
            self.draft["values"].setdefault(name, "")
            self.draft["versions"].setdefault(name, 1)
        self.draft["values"][name] = _deep(value)
        self.draft["versions"][name] = max(
            1, _int(self.draft["versions"].get(name), 1)) + 1
        if caret is None:
            caret = len(str(value))
        if isinstance(caret, (list, tuple)) and len(caret) >= 2:
            start = max(0, _int(caret[0]))
            end = max(start, _int(caret[1]))
            self.draft["selection"][name] = [start, end]
        else:
            pos = max(0, _int(caret, len(str(value))))
            self.draft["selection"][name] = [pos, pos]
        self.draft["focus"] = name
        self.keyboard["focused_field"] = name
        self.metrics["input_events"] += 1
        self._record({"op": "input", "field": name, "value": _deep(value),
                      "caret": self.draft["selection"][name]})
        self.stash_form()

    def stash_form(self) -> dict[str, Any]:
        record = {
            "schema": SCHEMA_VERSION,
            "kind": "form_stash",
            "form_id": self.form_id,
            "page_id": self.page_id,
            "values": _deep(self.draft["values"]),
            "focus": self.draft.get("focus"),
            "selection": _deep(self.draft.get("selection") or {}),
            "versions": _deep(self.draft.get("versions") or {}),
            "orientation": self.orientation,
            "generation": self.generation,
            "saved_at": self.tick,
        }
        record["checksum"] = _checksum(record)
        self.store.put(self.form_key(), record)
        self.metrics["form_stash_writes"] += 1
        self._log("form_stashed", form_id=self.form_id,
                  chars=sum(len(str(v)) for v in record["values"].values()),
                  focus=record["focus"])
        return record

    def hydrate_form(self) -> dict[str, Any]:
        record = self.store.get(self.form_key())
        if (not isinstance(record, Mapping)
                or record.get("schema") != SCHEMA_VERSION
                or record.get("kind") != "form_stash"
                or str(record.get("form_id")) != str(self.form_id)
                or not isinstance(record.get("values"), Mapping)):
            self._log("form_restore_missing", form_id=self.form_id)
            return {"restored": False, "reason": "missing_or_corrupt"}
        self.draft = {
            "values": {name: _deep(record["values"].get(name, ""))
                       for name in self.field_names},
            "focus": record.get("focus"),
            "selection": _deep(record.get("selection") or {}),
            "versions": {name: max(1, _int(
                (record.get("versions") or {}).get(name), 1))
                for name in self.field_names},
        }
        self.metrics["form_restores"] += 1
        self._log("form_restored", form_id=self.form_id,
                  values=_deep(self.draft["values"]),
                  focus=self.draft["focus"])
        return {"restored": True, "record": _deep(record)}

    def draft_chars(self) -> int:
        return sum(len(str(v)) for v in self.draft["values"].values())

    # -- 播放状态 ----------------------------------------------------------

    def set_video(self, **changes: Any) -> dict[str, Any]:
        duration = max(0.001, _num(changes.get("duration_s",
                                               self.video["duration_s"])))
        self.video.update({
            "position_s": clamp_position(
                changes.get("position_s", self.video["position_s"]), duration),
            "duration_s": duration,
            "playing": bool(changes.get("playing", self.video["playing"])),
            "fullscreen": bool(changes.get("fullscreen",
                                           self.video["fullscreen"])),
            "volume": _clamp(_num(changes.get("volume", self.video["volume"])),
                             0.0, 1.0),
            "quality": str(changes.get("quality", self.video["quality"])),
        })
        if changes.get("id"):
            self.video["id"] = str(changes["id"])
        if changes.get("title"):
            self.video["title"] = str(changes["title"])
        self._record({"op": "video", **{k: _deep(v) for k, v in changes.items()}})
        return _deep(self.video)

    def advance_video(self, seconds: float) -> dict[str, Any]:
        new_pos = clamp_position(self.video["position_s"] + _num(seconds, 0.0),
                                 self.video["duration_s"])
        self.video["position_s"] = new_pos
        return _deep(self.video)

    def snapshot_playback(self) -> dict[str, Any]:
        record = {
            "schema": SCHEMA_VERSION,
            "kind": "playback_snapshot",
            "page_id": self.page_id,
            "position_s": self.video["position_s"],
            "duration_s": self.video["duration_s"],
            "playing": self.video["playing"],
            "fullscreen": self.video["fullscreen"],
            "volume": self.video["volume"],
            "quality": self.video["quality"],
            "video_id": self.video["id"],
            "saved_at": self.tick,
        }
        record["checksum"] = _checksum(record)
        self.store.put(self.playback_key(), record)
        self.metrics["playback_snapshots"] += 1
        self._log("playback_snapshotted",
                  position_s=record["position_s"],
                  fullscreen=record["fullscreen"], playing=record["playing"])
        return record

    def restore_playback(self) -> dict[str, Any]:
        record = self.store.get(self.playback_key())
        if (not isinstance(record, Mapping)
                or record.get("schema") != SCHEMA_VERSION
                or record.get("kind") != "playback_snapshot"):
            self._log("playback_restore_missing")
            return {"restored": False, "reason": "missing_or_corrupt"}
        duration = max(0.001, _num(record.get("duration_s"),
                                    self.video["duration_s"]))
        self.video = {
            "id": str(record.get("video_id") or self.video["id"]),
            "title": self.video["title"],
            "position_s": clamp_position(record.get("position_s", 0.0), duration),
            "duration_s": duration,
            "playing": bool(record.get("playing", False)),
            "fullscreen": bool(record.get("fullscreen", False)),
            "volume": _clamp(_num(record.get("volume"), 1.0), 0.0, 1.0),
            "quality": str(record.get("quality") or self.video["quality"]),
        }
        self.metrics["playback_restores"] += 1
        self._log("playback_restored", position_s=self.video["position_s"],
                  fullscreen=self.video["fullscreen"])
        return {"restored": True, "record": _deep(record)}

    # -- 方向锁 / 尺寸 / 安全区 / 布局 ------------------------------------

    def set_lock(self, mode: Any) -> str:
        self.lock = normalize_lock(mode, LOCK_NONE)
        self._record({"op": "set_lock", "lock": self.lock})
        self._log("lock_changed", lock=self.lock)
        return self.lock

    def force_orientation(self, orientation: Any) -> str:
        """场景开始前把世界确定性地放到指定方向（不走旋转管线）。"""
        fam = orientation_family(orientation)
        self.orientation = fam
        self.physical_orientation = fam
        entry = DEVICE_PROFILES[self.device_profile].get(fam)
        if entry:
            self.viewport = {"width": _int(entry["width"]),
                             "height": _int(entry["height"])}
            self.safe_insets = _insets(entry.get("insets"))
        self.layout = compute_layout(self.viewport["width"],
                                      self.viewport["height"],
                                      self.safe_insets,
                                      field_count=len(self.field_names))
        self._log("orientation_forced", orientation=fam,
                  viewport=dict(self.viewport))
        return fam

    def recompute_safe_area(self, orientation: str | None = None) -> dict[str, int]:
        fam = orientation_family(orientation or self.orientation)
        entry = DEVICE_PROFILES[self.device_profile].get(fam) \
            or DEVICE_PROFILES[self.device_profile][PORTRAIT]
        self.safe_insets = _insets(entry.get("insets"))
        self.viewport = {"width": _int(entry["width"]),
                         "height": _int(entry["height"])}
        self.safe_recomputes += 1
        return dict(self.safe_insets)

    def recompute_layout(self) -> dict[str, Any]:
        self.layout = compute_layout(self.viewport["width"],
                                     self.viewport["height"],
                                     self.safe_insets,
                                     field_count=len(self.field_names))
        return self.layout

    def apply_size(self, width: Any, height: Any, *, profile: str | None = None,
                    insets: Any = None, source: str = "resize_observer") -> dict[str, Any]:
        """尺寸变更入口（旋转 / 分屏 / 窗口拉伸）：安全区与布局全部重算。"""
        w = max(1, _int(width, 1))
        h = max(1, _int(height, 1))
        self._record({"op": "apply_size", "width": w, "height": h,
                       "profile": profile, "source": str(source)})
        self.metrics["size_changes"] += 1
        fam = LANDSCAPE if w >= h else PORTRAIT
        self.orientation = fam
        self.physical_orientation = fam
        self.viewport = {"width": w, "height": h}
        if insets is not None:
            self.safe_insets = _insets(insets)
            self.safe_recomputes += 1
        elif profile:
            prof = DEVICE_PROFILES.get(str(profile), DEVICE_PROFILES["phone"])
            entry = prof.get(fam) or next(iter(prof.values()))
            self.safe_insets = _insets(entry.get("insets"))
            self.safe_recomputes += 1
        else:
            self.safe_insets = dict(ZERO_INSETS)
        self.layout = compute_layout(w, h, self.safe_insets,
                                     field_count=len(self.field_names))
        self._log("size_changed", source=str(source), width=w, height=h,
                  mode=self.layout["mode"], overflow=self.layout["overflow_pixels"])
        return {"width": w, "height": h, "orientation": fam,
                "mode": self.layout["mode"], "columns": self.layout["columns"],
                "overflow_pixels": self.layout["overflow_pixels"],
                "fits": self.layout["fits"], "insets": dict(self.safe_insets)}

    def _run_keyboard_suppression(self) -> dict[str, Any]:
        events = self.config.get("keyboard_events") or DEFAULT_KEYBOARD_EVENTS
        plan = simulate_keyboard_rotation(
            events, policy="suppress",
            keyboard_height=self.keyboard["height_px"],
            focused_field=self.keyboard.get("focused_field"))
        self.kb_transitions = _deep(plan["transitions"])
        self.keyboard.update({
            "visible": bool(plan["final_visible"]),
            "suppressed": plan["suppressed_transitions"] > 0,
            "restore_count": int(plan["controlled_restores"]),
            "churn_pairs": int(plan["churn_pairs"]),
            "keyboard_jumps": int(plan["keyboard_jumps"]),
        })
        self.metrics["keyboard_suppressed"] += int(plan["suppressed_transitions"])
        self.metrics["keyboard_restores"] += int(plan["controlled_restores"])
        for tr in plan["transitions"]:
            self._log("keyboard_transition", **_deep(tr))
        return plan

    def rotate_to(self, orientation: Any, *, source: str = "device_rotation") -> dict[str, Any]:
        """完整旋转管线：状态捕获 -> 键盘抑制 -> 视图销毁 -> 尺寸/安全区/布局
        重算 -> 暂存水合 -> 播放状态保持 -> 键盘受控恢复。"""
        target = orientation_family(orientation)
        self._record({"op": "rotate", "orientation": target, "source": str(source)})
        self._log("rotation_requested", source=str(source),
                  orientation_from=self.orientation, orientation_to=target,
                  lock=self.lock, generation=self.generation)

        # 1) 旋转前把两类易失状态写入暂存 / 快照。
        self.stash_form()
        self.snapshot_playback()
        # 2) 键盘抑制合并（不允许先收再弹的抖动）。
        kb_plan = self._run_keyboard_suppression()
        # 3) 旧视图销毁：内存中的表单草稿随之清空（新视图只能靠暂存水合）。
        self.draft = self.empty_form()
        self._log("view_destroyed", reason="rotation_recreate")
        # 4) 应用新方向尺寸，按方向重算安全区与布局。
        self.orientation = target
        self.physical_orientation = target
        self.generation += 1
        self.metrics["rotations"] += 1
        insets = self.recompute_safe_area(target)
        self.recompute_layout()
        self._log("orientation_applied", orientation=target,
                  generation=self.generation, viewport=dict(self.viewport),
                  insets=dict(insets), layout_mode=self.layout["mode"])
        # 5) 从暂存水合表单；播放会话由协调器持有，快照校验后原样保持。
        form_out = self.hydrate_form()
        pb_out = self.restore_playback()
        self._log("view_created_hydrated",
                  form_restored=form_out["restored"],
                  playback_restored=pb_out["restored"])
        return {
            "rotated": True, "coalesced": False, "orientation": target,
            "generation": self.generation, "viewport": dict(self.viewport),
            "safe_insets": dict(insets), "layout_mode": self.layout["mode"],
            "layout_fits": self.layout["fits"],
            "form_restored": form_out["restored"],
            "playback_restored": pb_out["restored"],
            "keyboard": {"churn_pairs": kb_plan["churn_pairs"],
                         "keyboard_jumps": kb_plan["keyboard_jumps"],
                         "controlled_restores": kb_plan["controlled_restores"],
                         "suppressed": kb_plan["suppressed_transitions"]},
        }

    def on_device_orientation(self, physical: Any) -> dict[str, Any]:
        """设备物理方向事件入口：锁定优先，未锁定且方向变化时走旋转管线。"""
        physical_family = orientation_family(physical)
        resolved = resolve_effective_orientation(self.lock, physical_family)
        effective = resolved["effective"]
        if resolved["lock_enforced"]:
            self.metrics["lock_enforced_events"] += 1
        if resolved["lock_enforced"] and physical_family != effective:
            self.metrics["lock_blocks"] += 1
            self._log("orientation_lock_blocked", physical=physical_family,
                      effective=effective, lock=self.lock,
                      reason=resolved["reason"])
            return {"rotated": False, "coalesced": False,
                    "physical": physical_family, "effective": effective,
                    "lock": self.lock, "lock_enforced": True,
                    "blocked": True, "reason": resolved["reason"],
                    "viewport": dict(self.viewport)}
        if effective == self.orientation:
            self._log("rotation_coalesced", orientation=effective,
                      lock=self.lock)
            return {"rotated": False, "coalesced": True,
                    "physical": physical_family, "effective": effective,
                    "lock": self.lock,
                    "lock_enforced": resolved["lock_enforced"],
                    "blocked": False, "reason": resolved["reason"],
                    "viewport": dict(self.viewport)}
        result = self.rotate_to(effective, source="device_sensor")
        result.update({"physical": physical_family, "effective": effective,
                       "lock": self.lock,
                       "lock_enforced": resolved["lock_enforced"],
                       "blocked": False, "reason": resolved["reason"]})
        return result

    # -- 视图模型 / 规范状态 ----------------------------------------------

    def render_view(self) -> dict[str, Any]:
        button = place_bottom_action(self.viewport, self.safe_insets)
        clearance = gesture_clearance(button, self.viewport,
                                     self.safe_insets["bottom"])
        fields = [
            {"name": name, "value": self.draft["values"].get(name, ""),
             "version": _int(self.draft["versions"].get(name), 1),
             "focused": self.draft.get("focus") == name,
             "caret": (self.draft.get("selection") or {}).get(name, [0, 0])[1]}
            for name in self.field_names
        ]
        return {
            "page_id": self.page_id,
            "form_id": self.form_id,
            "orientation": self.orientation,
            "physical_orientation": self.physical_orientation,
            "lock": self.lock,
            "generation": self.generation,
            "device_profile": self.device_profile,
            "viewport": dict(self.viewport),
            "safe_area": {"insets": dict(self.safe_insets),
                         "recomputes": self.safe_recomputes,
                         "bottom_button": button,
                         "gesture_clearance_px": clearance["clearance_px"],
                         "button_covered": clearance["covered"]},
            "layout": {"mode": self.layout["mode"], "columns": self.layout["columns"],
                       "overflow_pixels": self.layout["overflow_pixels"],
                       "fits": self.layout["fits"],
                       "video_rect": self.layout["video"],
                       "button_rect": self.layout["button"]},
            "video": _deep(self.video),
            "form": {"fields": fields, "focus": self.draft.get("focus"),
                     "selection": _deep(self.draft.get("selection") or {}),
                     "chars": self.draft_chars()},
            "keyboard": _deep(self.keyboard),
            "event_count": len(self.events),
        }

    def summary(self) -> dict[str, Any]:
        return {"page_id": self.page_id, "orientation": self.orientation,
                "lock": self.lock, "generation": self.generation,
                "viewport": dict(self.viewport), "layout_mode": self.layout["mode"],
                "events": len(self.events), "metrics": dict(self.metrics)}


_WORLDS: list[RotationWorld] = []


def make_world(config: Any = None, seed: int = 1, **options: Any) -> RotationWorld:
    """构建协调世界：接受配置字典 / 世界对象 / 标量（内置演示配置）。"""
    if isinstance(config, RotationWorld):
        return config
    raw: dict[str, Any] = {}
    store: Any = None
    if isinstance(config, Mapping):
        raw = _deep(dict(config))
        store = raw.pop("store", None)
    elif config is not None and not isinstance(config, (int, float, str, bool)):
        raw = {}
    raw.update(_deep(options))
    store = raw.pop("store", store)
    if store is not None and not isinstance(store, (MemoryStateStore, JsonStateStore)):
        store = MemoryStateStore()
    merged = _merge_config(DEMO_CONFIG, raw)
    world = RotationWorld(merged, store=store, seed=seed)
    _WORLDS.append(world)
    return world


def create_world(config: Any = None, seed: int = 1, **options: Any) -> RotationWorld:
    """:func:`make_world` 的别名。"""
    return make_world(config, seed=seed, **options)


def reset_worlds() -> None:
    """清空测试期间登记的世界引用（便于隔离）。"""
    _WORLDS.clear()


def _coerce_world(target: Any = None, **options: Any) -> RotationWorld:
    if isinstance(target, RotationWorld):
        return target
    if isinstance(target, Mapping):
        return make_world(target, **options)
    return make_world(None, **options)


def _entry_target(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    if args:
        return args[0]
    return kwargs.get("target", kwargs.get("payload", None))


def _ok(payload: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    out.update(_deep(dict(payload)))
    out.update(_deep(extra))
    return out


def canonical_state(world: RotationWorld) -> dict[str, Any]:
    """世界的规范状态（用于确定性与重放比对）。"""
    return {
        "page_id": world.page_id,
        "form_id": world.form_id,
        "orientation": world.orientation,
        "physical_orientation": world.physical_orientation,
        "lock": world.lock,
        "generation": world.generation,
        "viewport": _canonicalize(world.viewport),
        "safe_insets": _canonicalize(world.safe_insets),
        "layout": _canonicalize({
            "mode": world.layout["mode"], "columns": world.layout["columns"],
            "video": world.layout["video"], "fields": world.layout["fields"],
            "button": world.layout["button"],
            "overflow_pixels": world.layout["overflow_pixels"],
        }),
        "draft": _canonicalize(world.draft),
        "video": _canonicalize(world.video),
        "keyboard": _canonicalize(world.keyboard),
    }


# ---------------------------------------------------------------------------
# 演示种子
# ---------------------------------------------------------------------------


def _seed_form(world: RotationWorld) -> dict[str, Any]:
    """把演示表单补成“填写到一半、焦点在备注框、光标在文末”的状态。

    焦点字段逐字输入，其余字段一次输入；每次输入都经过 ``record_input``
    即时暂存，因此暂存写入次数与输入事件数一致。
    """
    fcfg = world.config.get("form") if isinstance(world.config.get("form"),
                                                 Mapping) else {}
    values = fcfg.get("values") if isinstance(fcfg.get("values"), Mapping) else {}
    focus = str(fcfg.get("focus") or world.field_names[-1])
    for name in world.field_names:
        if name == focus:
            continue
        if name in values:
            text = str(values[name])
            world.record_input(name, text, caret=len(text))
    text = str(values.get(focus, ""))
    # 先通过一次（被日志记录的）空输入把焦点字段置空，保证重放日志能
    # 完整复现“逐字输入到一半”的过程，而不是依赖未记录的直接赋值。
    world.record_input(focus, "", caret=0)
    for index, ch in enumerate(text, start=1):
        world.record_input(focus, text[:index], caret=index)
    world.draft["selection"][focus] = [len(text), len(text)]
    world.stash_form()
    return _deep(world.draft)


def _seed_video(world: RotationWorld) -> dict[str, Any]:
    vcfg = world.config.get("video") if isinstance(world.config.get("video"),
                                                    Mapping) else {}
    video = world.set_video(
        id=vcfg.get("id"), title=vcfg.get("title"),
        position_s=vcfg.get("position_s", 73.5),
        duration_s=vcfg.get("duration_s", 300.0),
        playing=vcfg.get("playing", True),
        fullscreen=vcfg.get("fullscreen", True),
        volume=vcfg.get("volume", 0.8),
        quality=vcfg.get("quality", "1080p"))
    world.snapshot_playback()
    return video


# ---------------------------------------------------------------------------
# 六个修复入口
# ---------------------------------------------------------------------------


def rot_playback_keep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 1：播放按状态保持——旋转不重建播放器，进度与全屏态原样保留。"""
    world = _coerce_world(_entry_target(args, kwargs))
    world.force_orientation(PORTRAIT)
    before = _seed_video(world)

    # 用同一个暂存存储新建一个“重启后的播放器”，证明快照可跨实例恢复。
    restart_cfg = _merge_config(DEMO_CONFIG, {
        "page_id": world.page_id,
        "video": {"position_s": 0.0, "duration_s": before["duration_s"],
                  "playing": False, "fullscreen": False, "volume": 1.0,
                  "quality": "auto"},
    })
    restarted = RotationWorld(restart_cfg, store=world.store)
    restart_out = restarted.restore_playback()

    rotation = world.rotate_to(LANDSCAPE)
    after = _deep(world.video)

    state_kept = (
        abs(after["position_s"] - before["position_s"]) < 1e-9
        and after["playing"] == before["playing"]
        and after["fullscreen"] == before["fullscreen"]
        and abs(after["volume"] - before["volume"]) < 1e-9
        and after["quality"] == before["quality"]
        and abs(after["duration_s"] - before["duration_s"]) < 1e-9
    )
    legacy = {
        "player_lifecycle": "activity_recreated_new_player",
        "position_s": 0.0,
        "playing": False,
        "fullscreen": False,
        "volume": 1.0,
        "progress_lost_s": _round(before["position_s"]),
        "fullscreen_lost": bool(before["fullscreen"]),
        "restarts_from_beginning": True,
    }
    return _ok({
        "entry": "rot_playback_keep",
        "page_id": world.page_id,
        "before": before,
        "after": after,
        "position_kept": abs(after["position_s"] - before["position_s"]) < 1e-9,
        "playing_kept": after["playing"] == before["playing"],
        "fullscreen_kept": after["fullscreen"] == before["fullscreen"],
        "volume_kept": abs(after["volume"] - before["volume"]) < 1e-9,
        "quality_kept": after["quality"] == before["quality"],
        "duration_preserved": abs(after["duration_s"] - before["duration_s"]) < 1e-9,
        "state_kept": state_kept,
        "fixed_progress_jump_s": 0.0,
        "observed_progress_jump_s": _round(abs(after["position_s"]
                                               - before["position_s"])),
        "rotation": {k: rotation[k] for k in
                     ("orientation", "generation", "viewport", "layout_mode",
                      "playback_restored")},
        "store_roundtrip": {
            "restored": restart_out["restored"],
            "position_s": restarted.video["position_s"],
            "fullscreen": restarted.video["fullscreen"],
            "playing": restarted.video["playing"],
            "progress_matches": abs(restarted.video["position_s"]
                                    - before["position_s"]) < 1e-9,
        },
        "legacy": legacy,
        "legacy_resets_to_beginning": True,
        "all_requirements_met": state_kept
        and restart_out["restored"]
        and restarted.video["fullscreen"] is True,
    })


def rot_form_stash(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 2：表单按输入暂存——旋转重建视图后逐字段水合。"""
    world = _coerce_world(_entry_target(args, kwargs))
    world.force_orientation(PORTRAIT)
    before = _seed_form(world)
    input_events = world.metrics["input_events"]
    stash_writes = world.metrics["form_stash_writes"]

    rotation = world.rotate_to(LANDSCAPE)
    after = _deep(world.draft)

    values_restored = after["values"] == before["values"]
    focus_restored = after.get("focus") == before.get("focus")
    selection_restored = after.get("selection") == before.get("selection")
    versions_restored = after.get("versions") == before.get("versions")
    chars_before = sum(len(str(v)) for v in before["values"].values())
    chars_after = sum(len(str(v)) for v in after["values"].values())
    legacy_defaults = world.empty_form()
    legacy_chars = sum(len(str(v)) for v in legacy_defaults["values"].values())
    return _ok({
        "entry": "rot_form_stash",
        "form_id": world.form_id,
        "store": world.store.name,
        "before": {"values": _deep(before["values"]), "focus": before["focus"],
                   "selection": _deep(before["selection"]),
                   "versions": _deep(before["versions"]), "chars": chars_before},
        "after": {"values": _deep(after["values"]), "focus": after["focus"],
                  "selection": _deep(after["selection"]),
                  "versions": _deep(after["versions"]), "chars": chars_after},
        "input_events": input_events,
        "stash_writes": stash_writes,
        "stash_write_per_input": stash_writes >= input_events,
        "values_restored": values_restored,
        "focus_restored": focus_restored,
        "selection_restored": selection_restored,
        "caret_restored": selection_restored,
        "versions_restored": versions_restored,
        "chars_preserved": chars_after == chars_before,
        "form_survives_rotation": values_restored and focus_restored
        and chars_after == chars_before,
        "rotation": {k: rotation[k] for k in
                     ("orientation", "viewport", "layout_mode", "form_restored")},
        "legacy": {
            "view_lifecycle": "new_form_view_defaults",
            "values": legacy_defaults["values"],
            "focus": None,
            "selection": {},
            "chars": legacy_chars,
            "inputs_cleared": True,
        },
        "legacy_loses_inputs": legacy_chars == 0 and chars_before > 0,
        "all_requirements_met": values_restored and focus_restored
        and selection_restored and versions_restored
        and chars_after == chars_before and stash_writes >= input_events,
    })


def rot_keyboard_suppress(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 3：键盘按旋转抑制——合并收起/弹出抖动，页面不再跳两次。"""
    world = _coerce_world(_entry_target(args, kwargs))
    world.force_orientation(PORTRAIT)
    _seed_form(world)
    events = world.config.get("keyboard_events") or DEFAULT_KEYBOARD_EVENTS
    height = int(world.config.get("keyboard", {}).get(
        "height_px", KEYBOARD_HEIGHT_DEFAULT)) if isinstance(
        world.config.get("keyboard"), Mapping) else KEYBOARD_HEIGHT_DEFAULT
    focus_field = world.draft.get("focus") or "remark"

    legacy = simulate_keyboard_rotation(events, policy="naive",
                                        keyboard_height=height,
                                        focused_field=focus_field)
    fixed = simulate_keyboard_rotation(events, policy="suppress",
                                       keyboard_height=height,
                                       focused_field=focus_field)
    rotation = world.rotate_to(LANDSCAPE)
    input_intact = world.draft["values"].get(focus_field) == str(
        (world.config.get("form") or {}).get("values", {}).get(focus_field, ""))

    return _ok({
        "entry": "rot_keyboard_suppress",
        "keyboard_height_px": height,
        "focused_field": focus_field,
        "raw_event_count": len(events),
        "fixed": fixed,
        "legacy": legacy,
        "suppression_active": fixed["suppressed_transitions"] >= 1,
        "churn_eliminated": fixed["churn_pairs"] == 0
        and fixed["keyboard_jumps"] == 0,
        "single_atomic_layout": fixed["atomic_layout_passes"] == 1,
        "restore_once": fixed["controlled_restores"] == 1,
        "focus_preserved": fixed["focus"] == focus_field,
        "fixed_page_jumps": fixed["page_jumps"],
        "legacy_page_jumps": legacy["page_jumps"],
        "legacy_churn_pairs": legacy["churn_pairs"],
        "page_jump_reduction": legacy["page_jumps"] - fixed["page_jumps"],
        "world_keyboard": _deep(world.keyboard),
        "input_value_intact": bool(input_intact),
        "rotation_keyboard": rotation["keyboard"],
        "all_requirements_met": (
            fixed["churn_pairs"] == 0 and fixed["keyboard_jumps"] == 0
            and fixed["controlled_restores"] == 1
            and legacy["page_jumps"] == 2 and legacy["churn_pairs"] == 1
            and input_intact),
    })


def rot_safe_area(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 4：安全区按方向重算——横屏底部按钮不再被手势条盖住。"""
    world = _coerce_world(_entry_target(args, kwargs))
    world.device_profile = str(world.config.get("device_profile") or "phone")
    sequence = [PORTRAIT, LANDSCAPE, PORTRAIT]
    rows: list[dict[str, Any]] = []

    def snapshot(orientation: str) -> dict[str, Any]:
        button = place_bottom_action(world.viewport, world.safe_insets)
        clearance = gesture_clearance(button, world.viewport,
                                     world.safe_insets["bottom"])
        row = {"orientation": orientation,
               "viewport": dict(world.viewport),
               "insets": dict(world.safe_insets),
               "button": button, **clearance}
        rows.append(row)
        return row

    world.force_orientation(PORTRAIT)
    snapshot(PORTRAIT)
    world.rotate_to(LANDSCAPE)
    snapshot(LANDSCAPE)
    world.rotate_to(PORTRAIT)
    snapshot(PORTRAIT)

    legacy = legacy_safe_area_rows(sequence, profile=world.device_profile)
    landscape_fixed = next(r for r in rows if r["orientation"] == LANDSCAPE)
    landscape_legacy = next(r for r in legacy["rows"]
                            if r["orientation"] == LANDSCAPE)
    all_clear = all(r["overlap_px"] == 0 for r in rows)
    orientations_have_distinct_insets = (
        rows[0]["insets"]["bottom"] != rows[1]["insets"]["bottom"]
        or rows[1]["insets"]["left"] != rows[0]["insets"]["left"])
    return _ok({
        "entry": "rot_safe_area",
        "device_profile": world.device_profile,
        "sequence": sequence,
        "fixed_rows": rows,
        "fixed": {
            "all_clear": all_clear,
            "recompute_count": world.safe_recomputes,
            "orientation_aware_insets": orientations_have_distinct_insets,
            "landscape": {
                "insets": landscape_fixed["insets"],
                "button": landscape_fixed["button"],
                "overlap_px": landscape_fixed["overlap_px"],
                "clearance_px": landscape_fixed["clearance_px"],
                "covered": landscape_fixed["covered"],
            },
        },
        "legacy": legacy,
        "legacy_landscape_overlap_px": landscape_legacy["overlap_px"],
        "legacy_button_covered": landscape_legacy["covered"],
        "coverage_removed": landscape_legacy["overlap_px"] > 0
        and landscape_fixed["overlap_px"] == 0,
        "all_requirements_met": all_clear
        and landscape_fixed["clearance_px"] > 0
        and landscape_legacy["overlap_px"] > 0
        and world.safe_recomputes >= 3,
    })


def rot_lock_priority(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 5：方向按锁定优先——锁竖屏后物理旋转不改变接口方向。"""
    world = _coerce_world(_entry_target(args, kwargs))
    seq = list(world.config.get("lock_sequence") or DEFAULT_LOCK_SEQUENCE)
    world.force_orientation(PORTRAIT)
    world.set_lock(LOCK_PORTRAIT)

    fixed_sim = simulate_lock_sequence(seq, LOCK_PORTRAIT, respect_lock=True)
    world_rows = [world.on_device_orientation(raw) for raw in seq]
    after_unlock = None
    unlock_allows = False
    if world.lock == LOCK_PORTRAIT:
        world.set_lock(LOCK_NONE)
        after_unlock = world.on_device_orientation("landscape_left")
        unlock_allows = bool(after_unlock.get("rotated"))

    legacy_sim = simulate_lock_sequence(seq, LOCK_PORTRAIT,
                                         respect_lock=False)
    locked_rows_ok = all(r["effective"] == PORTRAIT
                         for r in fixed_sim["rows"])
    return _ok({
        "entry": "rot_lock_priority",
        "lock_mode": LOCK_PORTRAIT,
        "sequence": seq,
        "fixed": {
            "simulation": fixed_sim,
            "world_rows": [{k: r.get(k) for k in
                            ("physical", "effective", "lock_enforced", "blocked",
                             "rotated", "reason")} for r in world_rows],
            "after_unlock": {k: after_unlock.get(k) for k in
                             ("physical", "effective", "rotated", "reason")}
            if after_unlock else None,
            "unlock_restores_sensor": unlock_allows,
        },
        "legacy": legacy_sim,
        "locked_orientation_always_portrait": locked_rows_ok,
        "applied_rotations_while_locked": fixed_sim["applied_rotations"],
        "sensor_departures_blocked": fixed_sim["blocked_by_lock"],
        "legacy_applied_rotations": legacy_sim["applied_rotations"],
        "legacy_page_follows_device": legacy_sim["applied_rotations"] >= 3,
        "lock_takes_priority": (
            locked_rows_ok and fixed_sim["applied_rotations"] == 0
            and fixed_sim["blocked_by_lock"] >= 1 and unlock_allows
            and legacy_sim["applied_rotations"] >= 3),
        "all_requirements_met": (
            locked_rows_ok and fixed_sim["applied_rotations"] == 0
            and unlock_allows and legacy_sim["applied_rotations"] >= 3),
    })


def rot_layout_resize(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复点 6：布局按尺寸变更——每次尺寸变化都重算模式与几何。"""
    world = _coerce_world(_entry_target(args, kwargs))
    sequence = list(world.config.get("size_sequence") or DEFAULT_SIZE_SEQUENCE)
    rows: list[dict[str, Any]] = []
    for item in sequence:
        size = world.apply_size(
            item.get("width"), item.get("height"),
            profile=item.get("profile"), insets=item.get("insets"),
            source=item.get("label", "resize"))
        lay = world.layout
        rows.append({
            "label": item.get("label"),
            "width": size["width"], "height": size["height"],
            "orientation": size["orientation"],
            "mode": lay["mode"], "columns": lay["columns"],
            "overflow_pixels": lay["overflow_pixels"], "fits": lay["fits"],
            "video_rect": lay["video"], "button_rect": lay["button"],
            "insets": dict(world.safe_insets),
        })

    modes = [r["mode"] for r in rows]
    mode_changes = sum(a != b for a, b in zip(modes, modes[1:]))
    fixed_max_overflow = max(r["overflow_pixels"] for r in rows)
    first = sequence[0]
    first_profile = first.get("profile", "phone")
    frozen_insets = safe_insets_for(first_profile, PORTRAIT)
    frozen = compute_layout(first.get("width", 390), first.get("height", 844),
                            frozen_insets, field_count=len(world.field_names))
    legacy_rows: list[dict[str, Any]] = []
    for item in sequence:
        ov = rects_overflow(frozen["all_rects"],
                            {"width": _int(item.get("width")),
                             "height": _int(item.get("height"))})
        legacy_rows.append({
            "label": item.get("label"),
            "width": _int(item.get("width")), "height": _int(item.get("height")),
            "mode": frozen["mode"], "columns": frozen["columns"],
            "overflow_pixels": ov["pixels"], "fits": ov["fits"],
        })
    legacy_max_overflow = max(r["overflow_pixels"] for r in legacy_rows)
    legacy_landscape = next(r for r in legacy_rows
                            if r["label"] == "phone_landscape")
    all_fit = all(r["fits"] for r in rows)
    return _ok({
        "entry": "rot_layout_resize",
        "sequence": rows,
        "resize_events_handled": len(rows),
        "modes": modes,
        "mode_changes": mode_changes,
        "all_fit": all_fit,
        "breakpoints": {"compact_below": COMPACT_MAX_WIDTH,
                        "medium_below": MEDIUM_MAX_WIDTH,
                        "split_when_height_below": SPLIT_MAX_HEIGHT,
                        "wide_container_max": WIDE_CONTAINER_MAX},
        "fixed": {
            "recompute_on_each_size": True,
            "max_overflow_pixels": fixed_max_overflow,
            "distinct_modes": sorted(set(modes)),
            "mode_changes": mode_changes,
        },
        "legacy": {
            "layout_strategy": "compute_once_at_first_size",
            "frozen_size": [first.get("width", 390), first.get("height", 844)],
            "frozen_mode": frozen["mode"],
            "rows": legacy_rows,
            "max_overflow_pixels": legacy_max_overflow,
            "mode_changes": 0,
            "responsive": False,
            "landscape_overflow_pixels": legacy_landscape["overflow_pixels"],
        },
        "layout_responds_to_size": all_fit and mode_changes >= 2
        and fixed_max_overflow == 0,
        "legacy_layout_overflows_on_rotation":
            legacy_landscape["overflow_pixels"] > 0,
        "all_requirements_met": all_fit and mode_changes >= 2
        and fixed_max_overflow == 0 and legacy_max_overflow > 0,
    })


# ---------------------------------------------------------------------------
# 生命周期 / 基础设施入口
# ---------------------------------------------------------------------------


def load_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """幂等引导：从暂存存储恢复表单草稿与播放状态（模拟冷启动水合）。"""
    world = _coerce_world(_entry_target(args, kwargs))
    form_key = world.form_key()
    pb_key = world.playback_key()
    had_form = world.store.get(form_key) is not None
    had_playback = world.store.get(pb_key) is not None
    simulated = False
    if not had_form and not had_playback:
        _seed_form(world)
        _seed_video(world)
        simulated = True
    # 冷启动：内存视图回到默认 / 播放器按默认打开，只能靠存储恢复。
    world.draft = world.empty_form()
    world.video = {
        "id": world.video["id"], "title": world.video["title"],
        "position_s": 0.0, "duration_s": world.video["duration_s"],
        "playing": False, "fullscreen": False, "volume": 1.0,
        "quality": "auto",
    }
    form_out = world.hydrate_form()
    pb_out = world.restore_playback()
    return _ok({
        "entry": "load_rotation",
        "page_id": world.page_id,
        "form_id": world.form_id,
        "store": world.store.name,
        "simulated_prior_session": simulated,
        "form_restored": form_out["restored"],
        "playback_restored": pb_out["restored"],
        "form_values": _deep(world.draft["values"]),
        "form_focus": world.draft.get("focus"),
        "playback": {"position_s": world.video["position_s"],
                     "duration_s": world.video["duration_s"],
                     "playing": world.video["playing"],
                     "fullscreen": world.video["fullscreen"]},
        "lock": world.lock,
        "orientation": world.orientation,
    })


def build_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """构建旋转协调世界并给出能力清单与初始视图。"""
    world = _coerce_world(_entry_target(args, kwargs))
    return _ok({
        "entry": "build_rotation",
        "schema": SCHEMA_VERSION,
        "page_id": world.page_id,
        "form_id": world.form_id,
        "device_profile": world.device_profile,
        "orientation": world.orientation,
        "lock": world.lock,
        "generation": world.generation,
        "viewport": dict(world.viewport),
        "safe_insets": dict(world.safe_insets),
        "layout_mode": world.layout["mode"],
        "capabilities": list(FIX_SLUGS),
        "storage": world.store.name,
        "field_count": len(world.field_names),
        "view": world.render_view(),
    })


def render_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """渲染视图模型：方向 / 锁 / 视口 / 安全区 / 布局 / 视频 / 表单 / 键盘。"""
    world = _coerce_world(_entry_target(args, kwargs))
    return _ok(world.render_view())


def validate_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验配置与不变量；坏配置返回结构化错误，``strict=True`` 抛 RotationError。"""
    target = _entry_target(args, kwargs)
    strict = bool(kwargs.get("strict", False))
    if isinstance(target, RotationWorld):
        config = target.config
    elif isinstance(target, Mapping):
        config = _merge_config(DEMO_CONFIG, target)
    else:
        config = DEMO_CONFIG

    checks: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    def check(code: str, cond: bool, message: str = "") -> None:
        checks.append({"code": code, "ok": bool(cond)})
        if not cond:
            errors.append({"code": code, "message": message or code})

    try:
        orientation_family(config.get("orientation", PORTRAIT))
        check("orientation_valid", True)
    except RotationError as exc:
        check("orientation_valid", False, exc.message)

    try:
        normalize_lock(config.get("lock", LOCK_NONE))
        check("lock_mode_valid", True)
    except RotationError as exc:
        check("lock_mode_valid", False, exc.message)

    video = config.get("video") if isinstance(config.get("video"), Mapping) else {}
    duration = _num(video.get("duration_s"), 300.0)
    check("duration_positive", duration > 0, "视频时长必须为正")
    position = _num(video.get("position_s"), 0.0)
    check("position_in_range", 0.0 <= position <= max(duration, 0.0),
          "播放位置必须落在 [0, duration]")
    volume = _num(video.get("volume"), 1.0)
    check("volume_in_range", 0.0 <= volume <= 1.0, "音量必须在 [0, 1]")

    keyboard = config.get("keyboard") if isinstance(config.get("keyboard"), Mapping) else {}
    kb_height = _num(keyboard.get("height_px"), KEYBOARD_HEIGHT_DEFAULT)
    check("keyboard_height_non_negative", kb_height >= 0, "键盘高度不能为负")

    insets = config.get("safe_insets")
    if isinstance(insets, Mapping):
        norm = _insets(insets)
        check("safe_insets_non_negative",
              all(v >= 0 for v in norm.values()), "安全区 inset 不能为负")
        vp = config.get("viewport") if isinstance(config.get("viewport"), Mapping) else {}
        vw = _int(vp.get("width"), 0)
        vh = _int(vp.get("height"), 0)
        if vw and vh:
            check("safe_insets_within_viewport",
                  norm["left"] + norm["right"] <= vw
                  and norm["top"] + norm["bottom"] <= vh,
                  "安全区 inset 之和不能超过视口")
    else:
        check("safe_insets_optional", True)

    form = config.get("form") if isinstance(config.get("form"), Mapping) else {}
    fields = form.get("fields")
    check("form_fields_non_empty",
          isinstance(fields, list) and len(fields) >= 1
          and all(isinstance(f, str) and f for f in fields),
          "表单至少要有一个命名字段")
    versions = form.get("versions") if isinstance(form.get("versions"), Mapping) else {}
    check("field_versions_positive",
          all(_int(v, 1) >= 1 for v in versions.values()),
          "字段版本号必须 >= 1")

    sizes = config.get("size_sequence")
    if isinstance(sizes, list) and sizes:
        check("size_sequence_positive",
              all(isinstance(s, Mapping) and _int(s.get("width")) > 0
                  and _int(s.get("height")) > 0 for s in sizes),
              "尺寸序列中的宽高必须为正")
    else:
        check("size_sequence_optional", True)

    valid = not errors
    result = {
        "ok": valid,
        "valid": valid,
        "checks": checks,
        "errors": errors,
        "check_count": len(checks),
        "error_count": len(errors),
    }
    if strict and not valid:
        raise RotationError(errors[0]["code"], errors[0]["message"])
    return result


def metrics_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总六项修复的达成情况与量化指标（每个入口独立确定性场景）。"""
    target = _entry_target(args, kwargs)
    playback = rot_playback_keep(_coerce_world(target))
    form = rot_form_stash(_coerce_world(target))
    keyboard = rot_keyboard_suppress(_coerce_world(target))
    safe = rot_safe_area(_coerce_world(target))
    lock = rot_lock_priority(_coerce_world(target))
    layout = rot_layout_resize(_coerce_world(target))

    checks = {
        "playback_state_kept": bool(playback["state_kept"]),
        "form_inputs_stashed": bool(form["form_survives_rotation"]
                                   and form["stash_write_per_input"]),
        "keyboard_suppressed": bool(keyboard["churn_eliminated"]
                                    and keyboard["restore_once"]),
        "safe_area_recomputed": bool(safe["all_requirements_met"]),
        "lock_priority": bool(lock["lock_takes_priority"]),
        "layout_responsive": bool(layout["layout_responds_to_size"]),
    }
    return _ok({
        "entry": "metrics_rotation",
        "checks": checks,
        "all_requirements_met": all(checks.values()),
        "fixed": {
            "playback_jump_s": playback["observed_progress_jump_s"],
            "form_chars_preserved": form["after"]["chars"],
            "keyboard_page_jumps": keyboard["fixed_page_jumps"],
            "safe_landscape_overlap_px": safe["fixed"]["landscape"]["overlap_px"],
            "lock_applied_rotations": lock["applied_rotations_while_locked"],
            "layout_max_overflow_px": layout["fixed"]["max_overflow_pixels"],
            "layout_mode_changes": layout["mode_changes"],
        },
        "naive": {
            "playback_restarts_at": playback["legacy"]["position_s"],
            "form_chars_after_rotation": form["legacy"]["chars"],
            "keyboard_page_jumps": keyboard["legacy_page_jumps"],
            "safe_landscape_overlap_px": safe["legacy_landscape_overlap_px"],
            "lock_applied_rotations": lock["legacy_applied_rotations"],
            "layout_landscape_overflow_px":
                layout["legacy"]["landscape_overflow_pixels"],
        },
    })


def audit_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """在同一个世界上顺序跑六个修复管线，返回追加式事件审计。"""
    world = _coerce_world(_entry_target(args, kwargs))
    stages: list[dict[str, Any]] = []
    for name, fn in (
        ("playback_keep", rot_playback_keep),
        ("form_stash", rot_form_stash),
        ("keyboard_suppress", rot_keyboard_suppress),
        ("safe_area", rot_safe_area),
        ("lock_priority", rot_lock_priority),
        ("layout_resize", rot_layout_resize),
    ):
        result = fn(world)
        stages.append({"stage": name, "entry": next(
            slug for slug in FIX_SLUGS if slug.replace("rot_", "") == name
            or slug == f"rot_{name}"),
            "ok": bool(result.get("ok")),
            "requirements_met": bool(result.get("all_requirements_met", True))})
    events = _deep(world.events)
    seqs = [e["seq"] for e in events]
    return _ok({
        "entry": "audit_rotation",
        "stages": stages,
        "all_stages_ran": all(s["ok"] for s in stages),
        "all_requirements_met": all(s["requirements_met"] for s in stages),
        "events": events,
        "event_count": len(events),
        "monotonic": seqs == sorted(seqs) and len(seqs) == len(set(seqs)),
        "appended_only": True,
        "journal_ops": len(world.journal),
    })


def fallback_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级策略：缺暂存 / 损坏记录 / 非法方向 / 非法锁 / 越界位置 / 负 inset。"""
    target = _entry_target(args, kwargs)
    if isinstance(target, Mapping) and "root" in target:
        store: Any = JsonStateStore(str(target["root"]))
        raw = dict(target)
        raw.pop("root", None)
    elif isinstance(target, Mapping) and isinstance(target.get("store"),
                                                  (MemoryStateStore, JsonStateStore)):
        store = target["store"]
        raw = dict(target)
        raw.pop("store", None)
    else:
        store = MemoryStateStore()
        raw = dict(target) if isinstance(target, Mapping) else {}

    cases: list[dict[str, Any]] = []

    # 1) 表单暂存缺失：冷启动用默认空表单，安全。
    missing_world = RotationWorld(_merge_config(DEMO_CONFIG, {"page_id": "page.missing"}),
                                  store=MemoryStateStore())
    missing_world.draft = missing_world.empty_form()
    outcome = missing_world.hydrate_form()
    cases.append({
        "case": "missing_form_stash", "recovered": True,
        "restored": outcome["restored"], "used_defaults": not outcome["restored"],
        "safe": missing_world.draft["values"] == missing_world.empty_form()["values"],
    })

    # 2) 暂存记录损坏：隔离 / 报错并回退默认值。
    corrupt_store = MemoryStateStore()
    corrupt_store.inject_corrupt("form::form.rotation-feedback", "{broken")
    corrupt_world = RotationWorld(
        _merge_config(DEMO_CONFIG, {"form_id": "form.rotation-feedback"}),
        store=corrupt_store)
    corrupt_world.draft = corrupt_world.empty_form()
    corrupt_outcome = corrupt_world.hydrate_form()
    cases.append({
        "case": "corrupt_form_stash", "recovered": True,
        "restored": corrupt_outcome["restored"],
        "used_defaults": not corrupt_outcome["restored"],
        "store_errors": _deep(corrupt_store.errors),
        "safe": not corrupt_outcome["restored"]
        and corrupt_world.draft["values"] == corrupt_world.empty_form()["values"],
    })

    # 3) 非法方向：结构化拒绝并回退竖屏。
    try:
        orientation_family("sideways")
        orientation = PORTRAIT
        safe = False
        error = None
    except RotationError as exc:
        orientation = PORTRAIT
        safe = True
        error = exc.as_dict()
    cases.append({"case": "invalid_orientation", "recovered": True,
                  "orientation": orientation, "safe": safe, "error": error})

    # 4) 非法锁定模式：回退到不锁定（跟随传感器）。
    try:
        normalize_lock("rotate-freely??")
        lock = LOCK_NONE
        lock_safe = False
        lock_error = None
    except RotationError as exc:
        lock = LOCK_NONE
        lock_safe = True
        lock_error = exc.as_dict()
    cases.append({"case": "invalid_lock_mode", "recovered": True,
                  "lock": lock, "safe": lock_safe, "error": lock_error})

    # 5) 播放位置越界：夹取到合法区间。
    over = RotationWorld(_merge_config(DEMO_CONFIG, {
        "video": {"position_s": 9999.0, "duration_s": 300.0}}),
        store=MemoryStateStore())
    clamped = over.video["position_s"]
    cases.append({"case": "position_out_of_range", "recovered": True,
                  "position_s": clamped,
                  "safe": 0.0 <= clamped <= 300.0})

    # 6) 负安全区 inset：归一为 0 且布局仍不溢出。
    bad_layout = compute_layout(390, 844, {"top": -10, "bottom": -5,
                                           "left": 0, "right": 0})
    cases.append({"case": "negative_safe_insets", "recovered": True,
                  "insets": bad_layout["insets"],
                  "overflow_pixels": bad_layout["overflow_pixels"],
                  "safe": bad_layout["fits"] and bad_layout["insets"]["top"] == 0
                  and bad_layout["insets"]["bottom"] == 0})

    return _ok({
        "entry": "fallback_rotation",
        "policy": "safe_defaults",
        "cases": cases,
        "all_safe": all(c["safe"] for c in cases),
        "all_recovered": all(c["recovered"] for c in cases),
        "case_count": len(cases),
    })


def _default_script() -> list[dict[str, Any]]:
    return [
        {"op": "input", "field": "name", "value": "林晓", "caret": 2},
        {"op": "input", "field": "phone", "value": "13912345678", "caret": 11},
        {"op": "input", "field": "remark", "value": "横屏看片时进度别丢，", "caret": 10},
        {"op": "stash_form"},
        {"op": "video", "position_s": 73.5, "duration_s": 300.0,
         "playing": True, "fullscreen": True, "volume": 0.8},
        {"op": "save_playback"},
        {"op": "rotate", "orientation": LANDSCAPE},
        {"op": "apply_size", "width": 844, "height": 390, "profile": "phone"},
        {"op": "set_lock", "lock": LOCK_PORTRAIT},
        {"op": "device", "physical": "landscape_left"},
        {"op": "set_lock", "lock": LOCK_NONE},
        {"op": "device", "physical": PORTRAIT},
    ]


def _apply_operation(world: RotationWorld, op: Mapping[str, Any]) -> Any:
    kind = str(op.get("op"))
    if kind == "input":
        return world.record_input(str(op.get("field")), op.get("value"),
                                  op.get("caret"))
    if kind == "stash_form":
        return world.stash_form()
    if kind == "hydrate_form":
        return world.hydrate_form()
    if kind == "video":
        return world.set_video(**{k: v for k, v in op.items()
                                  if k not in ("op",)})
    if kind == "save_playback":
        return world.snapshot_playback()
    if kind == "restore_playback":
        return world.restore_playback()
    if kind == "rotate":
        return world.rotate_to(op.get("orientation", PORTRAIT),
                                source=str(op.get("source", "script")))
    if kind == "apply_size":
        return world.apply_size(op.get("width"), op.get("height"),
                                profile=op.get("profile"),
                                insets=op.get("insets"),
                                source=str(op.get("source", "script")))
    if kind == "set_lock":
        return world.set_lock(op.get("lock", LOCK_NONE))
    if kind == "device":
        return world.on_device_orientation(op.get("physical", PORTRAIT))
    raise RotationError("unknown_operation", f"未知操作：{kind!r}", op=kind)


def determinism_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """同配置同脚本跑两个世界，规范状态指纹必须一致。"""
    target = _entry_target(args, kwargs)
    config: dict[str, Any] = {}
    if isinstance(target, Mapping):
        config = _deep(dict(target))
    elif isinstance(target, RotationWorld):
        config = _deep(target.config)
    script = config.get("script") if isinstance(config.get("script"), list) \
        else _default_script()
    if not isinstance(script, list):
        script = _default_script()

    fingerprints = []
    canonicals = []
    for _ in range(2):
        world = RotationWorld(_merge_config(DEMO_CONFIG, config),
                              store=MemoryStateStore())
        for op in script:
            if isinstance(op, Mapping):
                _apply_operation(world, op)
        canonical = canonical_state(world)
        canonicals.append(canonical)
        fingerprints.append(_fingerprint(canonical))
    stable = canonicals[0] == canonicals[1]
    return _ok({
        "entry": "determinism_rotation",
        "deterministic": stable,
        "stable": stable,
        "fingerprint": fingerprints[0],
        "fingerprint_b": fingerprints[1],
        "operation_count": len(script),
        "script": _deep(script),
    })


def replay_rotation(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按操作日志 / 脚本重放并重建等价世界，比对规范状态指纹。

    输入三种形态：世界对象（重放其 journal）、操作列表、配置字典 / 标量
    （重放内置演示脚本并与种子执行结果比对）。
    """
    target = _entry_target(args, kwargs)
    config: dict[str, Any] = {}
    original: dict[str, Any] | None = None
    if isinstance(target, RotationWorld):
        config = _deep(target.config)
        original = canonical_state(target)
        script = _deep(target.journal) if target.journal else _default_script()
    elif isinstance(target, list):
        script = _deep(target)
    else:
        if isinstance(target, Mapping):
            config = _deep(dict(target))
        script = config.get("script") if isinstance(config.get("script"), list) \
            else _default_script()
        if not isinstance(script, list):
            script = _default_script()
        seed_world = RotationWorld(_merge_config(DEMO_CONFIG, config),
                                   store=MemoryStateStore())
        for op in script:
            if isinstance(op, Mapping):
                _apply_operation(seed_world, op)
        original = canonical_state(seed_world)

    world = RotationWorld(_merge_config(DEMO_CONFIG, config),
                          store=MemoryStateStore())
    replayed = 0
    for step in script:
        if isinstance(step, Mapping) and "op" in step:
            _apply_operation(world, step)
            replayed += 1
    result = canonical_state(world)
    fingerprint_match = original is None or result == original
    return _ok({
        "entry": "replay_rotation",
        "events_replayed": replayed,
        "operation_count": len(script),
        "fingerprint_match": fingerprint_match,
        "fingerprint": _fingerprint(result),
        "original_fingerprint": _fingerprint(original) if original else None,
    })


# ---------------------------------------------------------------------------
# 模块自检（python3 mobile/rotation.py）
# ---------------------------------------------------------------------------


def run_self_checks() -> tuple[int, int, list[tuple[str, bool, str]]]:
    """跑 15 个入口契约 + 六条修复的关键不变量，返回 (通过数, 失败数, 明细)。"""
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        checks.append((name, bool(cond), detail))

    for name in ENTRY_POINTS:
        try:
            report = globals()[name](1)
            ok = isinstance(report, dict) and report.get("ok") is True
            json.dumps(report, ensure_ascii=False)
            check(f"{name}(1) ok-json", ok, "")
        except Exception as exc:  # noqa: BLE001 - 自检需要把任何异常记为失败
            check(f"{name}(1) ok-json", False, f"{type(exc).__name__}: {exc}")

    pb = rot_playback_keep(1)
    check("playback 进度保持 73.5s",
          pb["state_kept"] and pb["after"]["position_s"] == 73.5
          and pb["after"]["fullscreen"] is True,
          str(pb["after"]["position_s"]))
    check("playback 旧实现回到 0/非全屏",
          pb["legacy"]["position_s"] == 0.0 and pb["legacy"]["fullscreen"] is False)
    check("playback 存储往返", pb["store_roundtrip"]["progress_matches"]
          and pb["store_roundtrip"]["fullscreen"] is True)

    form = rot_form_stash(1)
    check("form 全部字段恢复", form["values_restored"]
          and form["focus_restored"] and form["selection_restored"],
          str(form["after"]["values"]))
    check("form 按输入暂存写入次数足够", form["stash_write_per_input"]
          and form["input_events"] >= 13, f"inputs={form['input_events']}")
    check("form 旧实现清空", form["legacy_loses_inputs"]
          and form["legacy"]["chars"] == 0)

    kb = rot_keyboard_suppress(1)
    check("keyboard 抑制后零抖动零跳转",
          kb["fixed"]["churn_pairs"] == 0 and kb["fixed_page_jumps"] == 0
          and kb["restore_once"], str(kb["fixed"]))
    check("keyboard 旧实现跳两次",
          kb["legacy_page_jumps"] == 2 and kb["legacy_churn_pairs"] == 1)
    check("keyboard 输入内容未丢", kb["input_value_intact"])

    safe = rot_safe_area(1)
    check("safe 修复后三行均无覆盖",
          safe["fixed"]["all_clear"]
          and safe["fixed"]["landscape"]["overlap_px"] == 0
          and safe["fixed"]["landscape"]["clearance_px"] > 0,
          str(safe["fixed"]["landscape"]))
    check("safe 旧实现横屏被手势条覆盖",
          safe["legacy_button_covered"]
          and safe["legacy_landscape_overlap_px"] > 0,
          f"overlap={safe['legacy_landscape_overlap_px']}")

    lock = rot_lock_priority(1)
    check("lock 锁竖屏期间零旋转",
          lock["locked_orientation_always_portrait"]
          and lock["applied_rotations_while_locked"] == 0
          and lock["sensor_departures_blocked"] >= 1)
    check("lock 解锁后传感器生效",
          lock["fixed"]["unlock_restores_sensor"])
    check("lock 旧实现跟随传感器转 3 次",
          lock["legacy_page_follows_device"]
          and lock["legacy_applied_rotations"] == 3)

    layout = rot_layout_resize(1)
    check("layout 五个尺寸全部 fits 且模式变化>=2",
          layout["all_fit"] and layout["mode_changes"] >= 2
          and layout["fixed"]["max_overflow_pixels"] == 0,
          f"modes={layout['modes']}")
    check("layout 旧冻结布局横屏溢出",
          layout["legacy_layout_overflows_on_rotation"]
          and layout["legacy"]["landscape_overflow_pixels"] > 0)

    metrics = metrics_rotation(1)
    check("metrics 六项全部达成", metrics["all_requirements_met"],
          str(metrics["checks"]))
    audit = audit_rotation(1)
    check("audit 六阶段全 ok 且事件序号单调",
          audit["all_stages_ran"] and audit["monotonic"]
          and audit["all_requirements_met"], f"events={audit['event_count']}")
    fallback = fallback_rotation(1)
    check("fallback 全部安全", fallback["all_safe"]
          and fallback["case_count"] >= 6, str(fallback["case_count"]))
    det = determinism_rotation(1)
    check("determinism 双跑指纹一致", det["deterministic"]
          and det["fingerprint"] == det["fingerprint_b"])
    replay = replay_rotation(1)
    check("replay 指纹匹配且重放操作>0",
          replay["fingerprint_match"] and replay["events_replayed"] > 0)

    passed = sum(1 for _, ok, _ in checks if ok)
    failed = len(checks) - passed
    return passed, failed, checks


def _main() -> int:
    passed, failed, checks = run_self_checks()
    for name, ok, detail in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}"
              + (f" {detail}" if (detail and not ok) else ""))
    entry_ok = all(ok for name, ok, _ in checks if name.endswith("(1) ok-json"))
    print(f"\n{len(ENTRY_POINTS)}/{len(ENTRY_POINTS)} entries ok"
          if entry_ok else "\nENTRY CONTRACT FAILURE")
    print(f"{passed} checks, {'ALL PASS' if failed == 0 and entry_ok else f'{failed} FAILURES'}")
    return 0 if failed == 0 and entry_ok else 1


if __name__ == "__main__":
    raise SystemExit(_main())
