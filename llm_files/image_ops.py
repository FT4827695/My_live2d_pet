# -*- coding: utf-8 -*-
"""image_ops.py — 受信图片编辑执行器（主进程，无沙箱/IPC）。
"""
import os
import re
import time
import uuid
import threading
import math
from PIL import Image, ImageDraw, ImageFont, ImageOps

Image.MAX_IMAGE_PIXELS = 200_000_000
MAX_PIXELS = 64_000_000

WORK_DIR = os.path.join(os.path.abspath(os.path.dirname(__file__)), "_img_workspace")
import tempfile
if os.environ.get("XLLAMA_IMG_WORKSPACE_TEMP", "1").strip().lower() in ("1", "true", "yes", "on"):
    WORK_DIR = os.path.join(tempfile.gettempdir(), "xllama_images")

_LOCK = threading.RLock()
_FILES = set()
_FONT_CACHE = {}
_FONT_PATH = None
_FONT_RESOLVED = False
_CJK_RE = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
_ANCHORS = {"tl": "lt", "tm": "mt", "tr": "rt",
            "ml": "lm", "mm": "mm", "mr": "rm",
            "bl": "lb", "bm": "mb", "br": "rb"}

NORM_MAX_TOL = 1020.0
NORM_MIN_TOL = -20.0


def _check_norm(nums, op, field):
    if max(nums) > NORM_MAX_TOL or min(nums) < NORM_MIN_TOL:
        raise ValueError(
            f"{op} 的 {field} 超出 0-1000 归一化范围: {nums}；"
            f"必须相对当前画布使用 0-1000 刻度，禁止填像素值"
        )

# ---------- 工作区文件生命周期 ----------
def new_path(prefix="img", ext=".png"):
    with _LOCK:
        os.makedirs(WORK_DIR, exist_ok=True)
        p = os.path.join(WORK_DIR, f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:8]}{ext}")
        _FILES.add(p)
        return p


def prune(keep):
    keep = set(keep or [])
    with _LOCK:
        stale = [p for p in _FILES if p not in keep]
    for p in stale:
        _remove(p)


def clear_all():
    with _LOCK:
        paths = list(_FILES)
    for p in paths:
        _remove(p)


def _remove(path):
    with _LOCK:
        _FILES.discard(path)
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def ensure_normalized(path):
    try:
        with Image.open(path) as im:
            try:
                orient = int(im.getexif().get(274, 1) or 1)
            except Exception:
                orient = 1
            ext = os.path.splitext(path)[1].lower()
            if orient == 1 and ext in (".png", ".jpg", ".jpeg", ".bmp", ".gif"):
                return path            
            fixed = ImageOps.exif_transpose(im)
            if fixed is None:
                return path
            if fixed.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                fixed = fixed.convert("RGB")            
            out = new_path("norm", ".png")
            fixed.save(out, format="PNG")
            if fixed is not im:
                fixed.close()
            return out
    except Exception as e:
        print(f"[image_ops] 规范化失败，沿用原图: {e}")
        return path

# ---------- 字体 ----------
def _font_candidates():
    here = os.path.dirname(os.path.abspath(__file__))
    return [os.path.join(here, "assets", "fonts", "NotoSansSC-Regular.otf"),
            "msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc"]


def _resolve_font_path():
    global _FONT_PATH, _FONT_RESOLVED
    if _FONT_RESOLVED:
        return _FONT_PATH
    _FONT_RESOLVED = True
    for fp in _font_candidates():
        try:
            ImageFont.truetype(fp, 12)
            _FONT_PATH = fp
            return fp
        except Exception:
            continue
    return None


def get_font(size):
    size = max(8, int(size))
    with _LOCK:
        if size in _FONT_CACHE:
            return _FONT_CACHE[size]
    fp = _resolve_font_path()
    if fp is None:
        return None
    try:
        f = ImageFont.truetype(fp, size)
    except Exception:
        return None
    with _LOCK:
        _FONT_CACHE[size] = f
    return f


# ---------- 坐标换算 ----------
def _nums(value, n, op, field):
    if not isinstance(value, (list, tuple)) or len(value) != n:
        raise ValueError(f"{op} 的 {field} 必须是 {n} 元数组，当前: {value!r}")
    out = []
    for v in value:
        if isinstance(v, bool):
            raise ValueError(f"{op} 的 {field} 元素必须是数字: {value!r}")
        try:
            fv = float(v)
        except Exception:
            raise ValueError(f"{op} 的 {field} 元素必须是数字: {value!r}")
        if not math.isfinite(fv):
            raise ValueError(f"{op} 的 {field} 元素必须是有限数字: {value!r}")
        out.append(fv)        
    return out


def _space(item, op):
    raw = item.get("coord_space")
    if raw is None:
        return "norm1000"
    sp = str(raw).strip().lower()
    if sp in ("", "norm1000"):
        return "norm1000"
    if sp == "pixel" and os.environ.get(
        "XLLAMA_IMG_ALLOW_PIXEL", "0"
    ).strip().lower() in ("1", "true", "yes", "on"):
        return "pixel"
    print(f"[image_ops] 忽略 {op} 的 coord_space={raw!r}，按 norm1000 解释")
    return "norm1000"

def to_pixel_box(box, w, h, op, sp, notes):
    nums = _nums(box, 4, op, "box")
    if sp == "norm1000":
        _check_norm(nums, op, "box")
        nums = [nums[0] * w / 1000.0, nums[1] * h / 1000.0,
                nums[2] * w / 1000.0, nums[3] * h / 1000.0]
    x1, y1, x2, y2 = (int(round(v)) for v in nums)
    nx1, nx2 = sorted((x1, x2))
    ny1, ny2 = sorted((y1, y2))
    cx1, cx2 = max(0, min(w, nx1)), max(0, min(w, nx2))
    cy1, cy2 = max(0, min(h, ny1)), max(0, min(h, ny2))
    if (cx1, cy1, cx2, cy2) != (nx1, ny1, nx2, ny2):
        notes.append(f"{op} box 越界已夹取 [{cx1},{cy1},{cx2},{cy2}]"
                     f"（原 [{nx1},{ny1},{nx2},{ny2}]，画布 {w}x{h}）")
    if cx2 - cx1 < 1 or cy2 - cy1 < 1:
        raise ValueError(f"{op} box 在画布 {w}x{h} 上面积为零: [{cx1},{cy1},{cx2},{cy2}]")
    return [cx1, cy1, cx2, cy2]


def to_pixel_xy(xy, w, h, op, sp, notes):
    nums = _nums(xy, 2, op, "xy")
    if sp == "norm1000":
        _check_norm(nums, op, "xy")
        nums = [nums[0] * w / 1000.0, nums[1] * h / 1000.0]
    x, y = int(round(nums[0])), int(round(nums[1]))
    cx, cy = max(0, min(w - 1, x)), max(0, min(h - 1, y))
    if (cx, cy) != (x, y):
        notes.append(f"{op} xy 越界已夹取 ({cx},{cy})（原 ({x},{y})）")
    return [cx, cy]


def _replace(old, new):
    if old is not None and old is not new:
        try:
            old.close()
        except Exception:
            pass
    return new

# ---------- 主入口 ----------
def execute_image_ops(src_path, ops):
    notes = []
    img = None
    try:
        if not src_path or not os.path.exists(src_path):
            return {"ok": False, "error": f"图片路径不存在: {src_path}"}
        if not isinstance(ops, list) or not ops:
            return {"ok": False, "error": "ops 必须是非空操作数组"}
        with Image.open(src_path) as src:
            sw, sh = src.size
            if sw * sh > MAX_PIXELS:
                return {"ok": False, "error": f"图片像素过大 {sw}x{sh}，超出处理上限"}
            img = ImageOps.exif_transpose(src)
            if img is src:
                img = src.copy()
        img = _replace(img, img.convert("RGB"))
        w, h = img.size
        if w * h > MAX_PIXELS:
            return {"ok": False, "error": f"图片像素过大 {w}x{h}，超出处理上限"}
        origin = (w, h)

        for item in ops:
            if not isinstance(item, dict):
                return {"ok": False, "error": f"ops 元素必须是对象: {item!r}"}
            op = str(item.get("op") or "").strip()
            if op == "rotate":
                angle = float(item.get("angle", 0))
                expand = bool(item.get("expand", True))
                # 约定正数=顺时针；PIL 正数=逆时针，取反
                img = _replace(img, img.rotate(-angle, expand=expand,
                                               resample=Image.Resampling.BICUBIC))
                w, h = img.size
                if w * h > MAX_PIXELS:
                    return {"ok": False, "error": f"旋转后画布过大 {w}x{h}，超出处理上限"}                
                notes.append(f"rotate 顺时针{angle}°(expand={expand})，当前画布 {w}x{h}")
            elif op in ("crop", "draw_rect", "draw_ellipse"):
                sp = _space(item, op)
                box = to_pixel_box(item.get("box"), w, h, op, sp, notes)
                if op == "crop":
                    img = _replace(img, img.crop(box))
                    w, h = img.size
                    notes.append(f"crop → 当前画布 {w}x{h}（后续坐标相对新画布）")
                elif op == "draw_ellipse":
                    outline = item.get("outline", "red")
                    width = max(1, int(item.get("width", 3)))
                    ImageDraw.Draw(img).ellipse(box, outline=outline, width=width)
                    nb = [round(box[0] * 1000 / w), round(box[1] * 1000 / h),
                          round(box[2] * 1000 / w), round(box[3] * 1000 / h)]
                    notes.append(f"draw_ellipse 落画 刻度{nb} / 像素{box}")
                else:
                    outline = item.get("outline", "red")
                    width = max(1, int(item.get("width", 3)))
                    ImageDraw.Draw(img).rectangle(box, outline=outline, width=width)
                    nb = [round(box[0] * 1000 / w), round(box[1] * 1000 / h),
                          round(box[2] * 1000 / w), round(box[3] * 1000 / h)]
                    notes.append(f"draw_rect 落画 刻度{nb} / 像素{box}")
            elif op == "draw_polygon":
                sp = _space(item, op)
                raw = item.get("points") or []
                if not raw or len(raw) < 6 or len(raw) % 2:
                    return {"ok": False,
                            "error": "draw_polygon 的 points 必须是偶数长度、至少 6 个数字"}
                nums = _nums(raw, len(raw), op, "points")
                _check_norm(nums, op, "points")
                pts = []
                for k in range(0, len(nums), 2):
                    px = int(round(nums[k] * w / 1000.0))
                    py = int(round(nums[k + 1] * h / 1000.0))
                    pts.append((max(0, min(w - 1, px)), max(0, min(h - 1, py))))
                outline = item.get("outline", "red")
                width = max(1, int(item.get("width", 3)))
                d = ImageDraw.Draw(img)
                try:
                    d.polygon(pts, outline=outline, width=width)
                except TypeError:
                    d.line(pts + [pts[0]], fill=outline, width=width)
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                if max(xs) - min(xs) < 1 or max(ys) - min(ys) < 1:
                    notes.append("draw_polygon 顶点退化，可能无可见输出")                
                nb = [round(min(xs) * 1000 / w), round(min(ys) * 1000 / h),
                      round(max(xs) * 1000 / w), round(max(ys) * 1000 / h)]
                notes.append(f"draw_polygon 落画 {len(pts)} 顶点 外bbox刻度{nb}")
            
            elif op == "draw_text":
                sp = _space(item, op)
                xy = to_pixel_xy(item.get("xy"), w, h, op, sp, notes)
                text = str(item.get("text", ""))
                if not text:
                    return {"ok": False, "error": "draw_text 的 text 不能为空"}
                fill = item.get("fill", "red")
                size = max(8, int(item.get("size", 24)))
                anchor_key = str(item.get("anchor", "tl")).lower()
                anchor = _ANCHORS.get(anchor_key)
                if anchor is None:
                    return {"ok": False,
                            "error": f"draw_text anchor 只支持 {'/'.join(_ANCHORS)}，当前 {anchor_key!r}"}
                font = get_font(size)
                if font is None:
                    if _CJK_RE.search(text):
                        return {"ok": False,
                                "error": "未找到可用中文字体，无法渲染中文；请安装字体或在 assets/fonts 放置 NotoSansSC-Regular.otf"}
                    font = ImageFont.load_default()
                d = ImageDraw.Draw(img)
                if get_font(size) is not None:
                    while size > 8:
                        bb = d.textbbox(xy, text, font=font, anchor=anchor)
                        if bb[0] >= 0 and bb[1] >= 0 and bb[2] <= w and bb[3] <= h:
                            break
                        size -= 2
                        font = get_font(size) or font
                bb = d.textbbox(xy, text, font=font, anchor=anchor)
                dx = max(0, -bb[0]) + min(0, w - bb[2])
                dy = max(0, -bb[1]) + min(0, h - bb[3])
                if dx or dy:
                    xy = [xy[0] + dx, xy[1] + dy]
                    notes.append(f"draw_text 位置平移 ({dx},{dy})")
                d.text(xy, text, fill=fill, font=font, anchor=anchor)
                bb = d.textbbox(xy, text, font=font, anchor=anchor)
                notes.append(f"draw_text 字号{getattr(font, 'size', size)} 锚点{anchor_key} 渲染bbox {list(bb)}")
                if bb[0] < 0 or bb[1] < 0 or bb[2] > w or bb[3] > h:
                    notes.append("draw_text 文本超出画布，可能被裁切")
            else:
                return {"ok": False, "error": f"不支持的图片操作: {op!r}"}

        out = new_path("edit", ".png")
        img.save(out, format="PNG")
        return {"ok": True, "result_path": out, "width": w, "height": h,
                "origin_size": origin, "log": "；".join(notes) or "无警告"}
    except ValueError as e:
        return {"ok": False, "error": f"图片操作参数错误: {e}"}
    except Exception as e:
        import traceback
        print(f"[image_ops] 操作异常: {traceback.format_exc()}")
        return {"ok": False, "error": f"图片操作异常: {e}"}
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass
