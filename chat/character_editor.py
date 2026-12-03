"""
chat/character_editor.py
模型人设编辑弹窗。
"""

import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from settings_store import BASE_DIR
except Exception:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:
    import glfw
except Exception:
    glfw = None

from PIL import Image, ImageDraw

from .input_box import InputBox
from .character_store import (
    CharacterStore,
    CharacterStoreError,
    DEFAULT_NAME,
    DEFAULT_DESCRIPTION,
)
from services import ClipboardService

try:
    import prompt
except Exception:
    prompt = None


# ============================================================
# 路径和缓存工具
# ============================================================
def _get_character_file_path() -> str:
    try:
        if prompt is not None:
            if hasattr(prompt, "get_character_file_path"):
                return prompt.get_character_file_path()
            if hasattr(prompt, "_CHARACTER_FILE"):
                return prompt._CHARACTER_FILE
    except Exception:
        pass
    return os.path.join(BASE_DIR, "config", "character.json")


def _clear_character_cache() -> None:
    try:
        if prompt is None:
            return
        if hasattr(prompt, "clear_model_character"):
            try:
                prompt.clear_model_character()
            except Exception:
                pass
        if hasattr(prompt, "clear_character_cache"):
            prompt.clear_character_cache()
        elif hasattr(prompt, "_load_character_data"):
            prompt._load_character_data.cache_clear()
    except Exception:
        pass


# ============================================================
# 配色
# ============================================================
C_TEXT = (40, 40, 30, 255)
C_LABEL = (235, 235, 235, 235)
C_MUTED = (240, 240, 240, 255)
C_ACTIVE = (0, 235, 90, 255)
C_OK = (150, 235, 165, 255)
C_WARN = (255, 200, 110, 255)
C_ERR = (255, 120, 120, 255)
C_INPUT_BG = (248, 244, 232, 245)
C_ACCENT = (70, 110, 190, 235)
C_ACCENT_HI = (92, 138, 224, 245)
C_DANGER = (176, 62, 62, 240)
C_DANGER_HI = (206, 78, 78, 250)


class CharacterEditor:
    DD_MAX_VISIBLE = 8
    DELETE_ARM_SECONDS = 3.0

    def __init__(
        self,
        get_font: Callable[[int], Any],
        scale: float,
        width: int,
        height: int,
        font_sizes: Optional[Dict[str, int]] = None,
        request_update: Optional[Callable[..., None]] = None,
        mark_dirty: Optional[Callable[[], None]] = None,
        add_message: Optional[Callable[[str, str], None]] = None,
        refresh_ui: Optional[Callable[[], None]] = None,
    ):
        self.get_font = get_font
        self.scale = scale
        self.width = width
        self.height = height
        self.font_sizes = font_sizes or {}
        self.request_update_callback = request_update
        self.mark_dirty_callback = mark_dirty
        self.add_message = add_message
        self.refresh_ui = refresh_ui

        self.visible = False
        self.focus = "name"                 # name | desc | list
        self._prev_focus = "name"
        self.message = ""
        self.error = ""

        self.name_box: Optional[InputBox] = None
        self.desc_box: Optional[InputBox] = None

        # ---- 模板状态 ----
        self.store = CharacterStore(_get_character_file_path)
        self._current_id = self.store.active_id
        self._snapshot: Tuple[str, str] = ("", "")
        self._dropdown_open = False
        self._dd_scroll = 0
        self._dd_hover = -1
        self._dd_cursor = 0
        self._dd_visible = 1
        self._dd_item_h = 32
        self._confirm: Optional[Dict[str, str]] = None
        self._delete_armed = 0.0
        self._hover_area = ""

        # ---- 布局矩形 ----
        self._panel_rect = None
        self._title_rect = None
        self._name_label_rect = None
        self._name_rect = None
        self._desc_label_rect = None
        self._desc_rect = None
        self._save_rect = None
        self._cancel_rect = None
        self._buttons_y = 0
        self._arrow_rect = None
        self._status_rect = None
        self._name_inner_w = 0

        self._dd_rect = None
        self._dd_list_rect = None
        self._dd_actions_rect = None
        self._dd_item_rects: List[Tuple[int, int, int, int]] = []
        self._dd_new_rect = None
        self._dd_dup_rect = None
        self._dd_del_rect = None
        self._dd_track_rect = None
        self._dd_thumb_rect = None

        self._cf_keep_rect = None
        self._cf_discard_rect = None
        self._cf_back_rect = None

        # ---- 输入框度量 ----
        self._input_font_size = 20
        self._input_pad = 8
        self._ascent = 16
        self._descent = 5
        self._line_h = 24

        self._layout_key: Optional[Tuple] = None
        self._bg_img: Optional[Image.Image] = None
        self._bg_key: Optional[Tuple] = None
        self._bg_path_cache: Optional[str] = None
        self._text_cache: Dict[Tuple, str] = {}

    # ============================================================
    # 基础工具
    # ============================================================
    def _request(self, urgent: bool = True) -> None:
        try:
            if self.request_update_callback is not None:
                try:
                    self.request_update_callback(urgent=urgent)
                except TypeError:
                    self.request_update_callback()
        except Exception:
            pass
        try:
            if self.mark_dirty_callback is not None:
                self.mark_dirty_callback()
        except Exception:
            pass

    def _focused_box(self) -> Optional[InputBox]:
        if self.focus == "name":
            return self.name_box
        if self.focus == "desc":
            return self.desc_box
        return None

    def _reset_cursor_blink(self) -> None:
        if self.name_box is not None:
            self.name_box.reset_cursor_blink()
        if self.desc_box is not None:
            self.desc_box.reset_cursor_blink()

    @staticmethod
    def _rect_contains(rect, x: int, y: int) -> bool:
        if not rect:
            return False
        rx, ry, rw, rh = rect
        return rx <= x <= rx + rw and ry <= y <= ry + rh

    @staticmethod
    def _rect_xyxy(rect):
        x, y, w, h = rect
        return x, y, x + w, y + h

    def _text_width(self, font: Any, text: str) -> float:
        if not text:
            return 0.0
        try:
            if hasattr(font, "getlength"):
                return font.getlength(text)
            return font.getsize(text)[0]
        except Exception:
            return 0.0

    def _measure_font(self, font: Any) -> Tuple[int, int]:
        try:
            bbox = font.getbbox("中Ag")
            ascent = max(0, -bbox[1])
            descent = max(0, bbox[3] - bbox[1] - ascent)
            if ascent + descent > 0:
                return ascent, descent
        except Exception:
            pass
        return int(16 * self.scale), int(5 * self.scale)

    def _fit(self, font, text: str, max_w: float, ellipsis: bool) -> str:
        if not text or max_w <= 0:
            return "" if max_w <= 0 else text
        key = (id(font), text, int(max_w), ellipsis)
        hit = self._text_cache.get(key)
        if hit is not None:
            return hit
        if self._text_width(font, text) <= max_w:
            res = text
        else:
            tail = "…" if ellipsis else ""
            tail_w = self._text_width(font, tail)
            lo, hi = 0, len(text)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if self._text_width(font, text[:mid]) + tail_w <= max_w:
                    lo = mid
                else:
                    hi = mid - 1
            res = text[:lo] + tail if lo > 0 else tail
        if len(self._text_cache) > 800:
            self._text_cache.clear()
        self._text_cache[key] = res
        return res

    # ============================================================
    # 脏状态 / 模板装载
    # ============================================================
    def _box_text(self, box) -> str:
        return box.get_text().strip() if box is not None else ""

    def _is_dirty(self) -> bool:
        return (self._box_text(self.name_box), self._box_text(self.desc_box)) != self._snapshot

    def _write_back_current(self) -> None:
        name = self._box_text(self.name_box) or DEFAULT_NAME
        desc = self._box_text(self.desc_box) or DEFAULT_DESCRIPTION
        self.store.update(self._current_id, name, desc)

    def _load_template(self, tid: str, keep_dropdown: bool = False,
                       focus: Optional[str] = None) -> None:
        tpl = self.store.get(tid)
        if tpl is None:
            return
        self._current_id = tid
        if self.name_box is not None:
            self.name_box.set_text(tpl["name"])
        if self.desc_box is not None:
            self.desc_box.set_text(tpl["character_description"])
        self._snapshot = (tpl["name"], tpl["character_description"])
        self._confirm = None
        self._delete_armed = 0.0
        self.error = ""
        if not keep_dropdown:
            self._dropdown_open = False
            self._dd_hover = -1
        self.focus = focus or ("list" if keep_dropdown else "name")
        self._prev_focus = self.focus if self.focus != "list" else "name"
        idx = self.store.index_of(tid)
        if idx >= 0:
            self._dd_cursor = idx
        self._reset_cursor_blink()
        self._sync_dropdown_layout()
        self._request(True)

    # ============================================================
    # 打开 / 关闭 / 保存
    # ============================================================
    def open(self) -> None:
        if self.visible:
            return
        self._bg_path_cache = None
        self._bg_img = None
        self._bg_key = None
        self._text_cache.clear()

        self.store.reload()
        self._current_id = self.store.active_id

        self._sync_layout(self.width, self.height, self.scale)
        self._load_template(self._current_id)

        self.focus = "name"
        self._prev_focus = "name"
        self.message = ""
        self.error = self.store.load_error
        self._dropdown_open = False
        self._confirm = None
        self._dd_scroll = 0
        self._dd_hover = -1
        self._hover_area = ""
        self.visible = True
        self._reset_cursor_blink()
        self._request(True)

    def close(self) -> None:
        if not self.visible:
            return
        self.visible = False
        self._dropdown_open = False
        self._confirm = None
        self._delete_armed = 0.0
        self._dd_hover = -1
        self._hover_area = ""
        self._request(True)

    def save(self) -> None:
        if not self.visible:
            return
        try:
            self._write_back_current()
            self.store.set_active(self._current_id)
            self.store.commit()

            _clear_character_cache()

            if self.refresh_ui is not None:
                try:
                    self.refresh_ui()
                except Exception as e:
                    print(f"[CharacterEditor] refresh_ui 失败: {e}")

            active = self.store.active()
            self.visible = False
            self._dropdown_open = False
            self._confirm = None
            self.error = ""
            self.message = "人设已保存"

            if self.add_message is not None:
                try:
                    from prompt import get_character_name
                    speaker = get_character_name()
                except Exception:
                    speaker = active["name"]
                try:
                    self.add_message(
                        speaker,
                        f"人设已保存（{active['name']}），重新加载模型后生效。"
                    )
                except Exception:
                    pass
            self._request(True)
        except CharacterStoreError as e:
            self.error = f"保存失败：{e}"
            self._request(True)
        except Exception as e:
            self.error = f"保存失败：{e}"
            self._request(True)

    # ---- 兼容旧私有接口 ----
    def _load_data(self) -> Dict[str, str]:
        tpl = self.store.get(self._current_id) or self.store.active()
        return {"name": tpl["name"], "description": tpl["character_description"]}

    # ============================================================
    # 下拉：开合 / 选择 / 增删
    # ============================================================
    def _open_dropdown(self) -> None:
        if self._dropdown_open:
            return
        self._prev_focus = self.focus if self.focus != "list" else "name"
        self._dropdown_open = True
        self.focus = "list"
        self._dd_hover = -1
        self._delete_armed = 0.0
        self._dd_cursor = max(0, self.store.index_of(self._current_id))
        self._sync_dropdown_layout()
        self._ensure_cursor_visible()
        self._request(True)

    def _close_dropdown(self) -> None:
        if not self._dropdown_open:
            return
        self._dropdown_open = False
        self._dd_hover = -1
        self._delete_armed = 0.0
        self.focus = self._prev_focus if self._prev_focus in ("name", "desc") else "name"
        self._reset_cursor_blink()
        self._request(True)

    def _ensure_cursor_visible(self) -> None:
        self._sync_dropdown_layout()
        if self._dd_cursor < self._dd_scroll:
            self._dd_scroll = self._dd_cursor
        elif self._dd_cursor >= self._dd_scroll + self._dd_visible:
            self._dd_scroll = self._dd_cursor - self._dd_visible + 1
        self._sync_dropdown_layout()

    def _on_pick(self, index: int) -> None:
        tpl = self.store.at(index)
        if tpl is None:
            return
        self._dd_cursor = index
        if tpl["id"] == self._current_id:
            self._close_dropdown()
            self.message = "已是当前编辑的人格"
            self._request(True)
            return
        if self._is_dirty():
            self._dropdown_open = False
            self._dd_hover = -1
            self.focus = self._prev_focus if self._prev_focus in ("name", "desc") else "name"
            self._confirm = {"target": tpl["id"]}
            self._request(True)
            return
        self.message = ""
        self._load_template(tpl["id"])

    def _confirm_keep(self) -> None:
        if self._confirm is None:
            return
        target = self._confirm["target"]
        self._write_back_current()
        self._confirm = None
        self._load_template(target)
        self.message = "修改已保留，点击「保存」写入文件"
        self._request(True)

    def _confirm_discard(self) -> None:
        if self._confirm is None:
            return
        target = self._confirm["target"]
        self._confirm = None
        self._load_template(target)
        self.message = "已放弃未保存的修改"
        self._request(True)

    def _action_new(self) -> None:
        if self._confirm is not None:
            return
        tpl = self.store.create()
        self.message = f"已新建「{tpl['name']}」，保存后生效"
        self._load_template(tpl["id"])
        if self.name_box is not None:
            self.name_box.select_all()
        self._request(True)

    def _action_duplicate(self) -> None:
        if self._confirm is not None:
            return
        base = self._box_text(self.name_box) or DEFAULT_NAME
        desc = self._box_text(self.desc_box) or DEFAULT_DESCRIPTION
        tpl = self.store.duplicate(
            self._current_id,
            name=self.store.unique_name(base + " 副本"),
            desc=desc,
        )
        if tpl is None:
            return
        self.message = f"已复制为「{tpl['name']}」"
        self._load_template(tpl["id"])
        if self.name_box is not None:
            self.name_box.select_all()
        self._request(True)

    def _action_delete(self) -> None:
        if self._confirm is not None:
            return
        if self.store.count() <= 1:
            self.error = "至少需要保留一个人格模板"
            self.message = ""
            self._request(True)
            return
        now = time.time()
        if now - self._delete_armed > self.DELETE_ARM_SECONDS:
            self._delete_armed = now
            self.error = ""
            self.message = ""
            self._request(True)
            return
        self._delete_armed = 0.0
        idx = max(0, self.store.index_of(self._current_id))
        removed = self.store.get(self._current_id)
        if not self.store.delete(self._current_id):
            return
        nxt = self.store.at(min(idx, self.store.count() - 1))
        if nxt is not None:
            self._load_template(nxt["id"], keep_dropdown=True, focus="list")
        self.message = f"已删除「{removed['name'] if removed else ''}」，保存后生效"
        self._ensure_cursor_visible()
        self._request(True)

    # ============================================================
    # 布局
    # ============================================================
    def _sync_layout(self, width: int, height: int, scale: float) -> None:
        self.width = width
        self.height = height
        self.scale = scale
        s = scale

        panel_w = int(min(width * 0.90, max(360, 860 * s)))
        panel_w = max(panel_w, int(320 * s))
        panel_w = min(panel_w, max(280, width - int(24 * s)))
        panel_h = int(min(height * 0.90, max(320, 720 * s)))
        panel_h = max(panel_h, int(280 * s))
        panel_h = min(panel_h, max(240, height - int(24 * s)))

        pad = max(8, int(18 * s))
        title_h = max(24, int(36 * s))
        label_h = max(16, int(24 * s))
        name_h = max(28, int(44 * s))
        btn_h = max(28, int(40 * s))
        status_h = max(20, int(24 * s))
        arrow_w = max(26, int(32 * s))

        input_font_size = int(self.font_sizes.get("message", max(16, int(20 * s))))
        input_pad = max(4, int(8 * s))
        font = self.get_font(input_font_size)
        ascent, descent = self._measure_font(font)
        line_spacing = max(2, int(4 * s))
        line_h = ascent + descent + line_spacing

        self._input_font_size = input_font_size
        self._input_pad = input_pad
        self._ascent = ascent
        self._descent = descent
        self._line_h = line_h

        fixed = (pad + title_h + int(8 * s) + label_h + int(4 * s) + name_h
                 + int(12 * s) + label_h + int(4 * s) + int(6 * s)
                 + status_h + int(4 * s) + btn_h + pad)
        min_desc_h = input_pad * 2 + line_h * 3
        max_panel_h = max(240, height - int(24 * s))
        if panel_h < fixed + min_desc_h:
            panel_h = min(fixed + min_desc_h, max_panel_h)

        panel_x = (width - panel_w) // 2
        panel_y = (height - panel_h) // 2
        x = panel_x + pad
        w = max(50, panel_w - pad * 2)
        y = panel_y + pad

        self._panel_rect = (panel_x, panel_y, panel_w, panel_h)
        self._title_rect = (panel_x, y, panel_w, title_h)
        y += title_h + int(8 * s)
        self._name_label_rect = (x, y, w, label_h)
        y += label_h + int(4 * s)
        self._name_rect = (x, y, w, name_h)
        y += name_h + int(12 * s)
        self._desc_label_rect = (x, y, w, label_h)
        y += label_h + int(4 * s)

        buttons_y = panel_y + panel_h - pad - btn_h
        self._buttons_y = buttons_y
        self._status_rect = (x, buttons_y - int(4 * s) - status_h, w, status_h)
        desc_bottom = self._status_rect[1] - int(6 * s)
        desc_h = max(1, desc_bottom - y)
        self._desc_rect = (x, y, w, desc_h)

        nx, ny, nw, nh = self._name_rect
        self._arrow_rect = (nx + nw - arrow_w, ny, arrow_w, nh)
        name_inner_w = max(10, nw - input_pad * 2 - arrow_w)
        input_w = max(10, w - input_pad * 2)
        self._name_inner_w = name_inner_w
        desc_visible = max(1, int((desc_h - input_pad * 2) // line_h))

        cancel_w = max(60, int(88 * s))
        save_w = max(60, int(88 * s))
        spacing = max(6, int(12 * s))
        cancel_x = panel_x + panel_w - pad - cancel_w
        save_x = cancel_x - spacing - save_w
        self._cancel_rect = (cancel_x, buttons_y, cancel_w, btn_h)
        self._save_rect = (save_x, buttons_y, save_w, btn_h)

        gap = max(5, int(8 * s))
        cw = max(56, (w - gap * 2) // 3)
        self._cf_keep_rect = (x, buttons_y, cw, btn_h)
        self._cf_discard_rect = (x + cw + gap, buttons_y, cw, btn_h)
        self._cf_back_rect = (x + (cw + gap) * 2, buttons_y,
                              max(56, w - (cw + gap) * 2), btn_h)

        layout_key = (width, height, scale, input_font_size,
                      input_w, name_inner_w, desc_visible)
        if layout_key != self._layout_key:
            old_name = self._capture_box(self.name_box)
            old_desc = self._capture_box(self.desc_box)
            self.name_box = InputBox(
                width=name_inner_w, font_getter=self.get_font,
                line_spacing=line_spacing, padding=input_pad,
                visible_lines=1, font_size=input_font_size,
            )
            self.desc_box = InputBox(
                width=input_w, font_getter=self.get_font,
                line_spacing=line_spacing, padding=input_pad,
                visible_lines=desc_visible, font_size=input_font_size,
            )
            self._restore_box(self.name_box, old_name)
            self._restore_box(self.desc_box, old_desc)
            if self.focus not in ("name", "desc", "list"):
                self.focus = "name"
            self._layout_key = layout_key
            self._text_cache.clear()

        self._sync_dropdown_layout()

    @staticmethod
    def _capture_box(box: Optional[InputBox]):
        if box is None:
            return None
        try:
            cursor = box.get_line_abs_start(box.cursor_line) + box.cursor_col
        except Exception:
            cursor = 0
        try:
            sel = box.get_selection()
        except Exception:
            sel = None
        return {
            "text": box.get_text(),
            "cursor": cursor,
            "sel": sel,
            "scroll": box.scroll_offset,
        }

    @staticmethod
    def _restore_box(box: InputBox, state) -> None:
        if state is None:
            return
        box.set_text(state["text"])
        total = len(box.text)
        try:
            box.set_cursor(max(0, min(state["cursor"], total)))
        except Exception:
            pass
        sel = state["sel"]
        if sel:
            a, b = sel
            box.selection_start = max(0, min(a, total))
            box.selection_end = max(0, min(b, total))
        max_off = max(0, len(box.lines) - box.visible_lines)
        box.scroll_offset = max(0, min(state["scroll"], max_off))

    def _sync_dropdown_layout(self) -> None:
        if not self._name_rect or not self._panel_rect:
            return
        s = self.scale
        nx, ny, nw, nh = self._name_rect
        px, py, pw, ph = self._panel_rect
        pad = max(8, int(18 * s))
        item_h = max(28, int(34 * s))
        actions_h = max(32, int(40 * s))

        dd_x = nx
        dd_y = ny + nh + max(3, int(4 * s))
        dd_w = nw
        bottom = py + ph - pad
        avail = bottom - dd_y - actions_h
        max_vis = max(2, min(self.DD_MAX_VISIBLE, int(avail // item_h)))
        n = max(1, self.store.count())
        vis = max(1, min(n, max_vis))

        self._dd_visible = vis
        self._dd_item_h = item_h
        max_scroll = max(0, self.store.count() - vis)
        self._dd_scroll = max(0, min(self._dd_scroll, max_scroll))

        list_h = vis * item_h
        self._dd_list_rect = (dd_x, dd_y, dd_w, list_h)
        self._dd_actions_rect = (dd_x, dd_y + list_h, dd_w, actions_h)
        self._dd_rect = (dd_x, dd_y, dd_w, list_h + actions_h)

        self._dd_item_rects = [
            (dd_x, dd_y + i * item_h, dd_w, item_h) for i in range(vis)
        ]

        ax, ay, aw, ah = self._dd_actions_rect
        apad = max(6, int(8 * s))
        agap = max(4, int(6 * s))
        bh = max(22, int(26 * s))
        bw = max(40, (aw - apad * 2 - agap * 2) // 3)
        by = ay + (ah - bh) // 2
        self._dd_new_rect = (ax + apad, by, bw, bh)
        self._dd_dup_rect = (ax + apad + bw + agap, by, bw, bh)
        self._dd_del_rect = (ax + apad + (bw + agap) * 2, by,
                             max(40, aw - apad * 2 - (bw + agap) * 2), bh)

        if self.store.count() > vis:
            tw = max(3, int(4 * s))
            inset = max(3, int(4 * s))
            track = (dd_x + dd_w - tw - inset, dd_y + inset,
                     tw, max(8, list_h - inset * 2))
            self._dd_track_rect = track
            th = max(12, int(track[3] * vis / self.store.count()))
            th = min(th, track[3])
            ratio = (self._dd_scroll / max_scroll) if max_scroll > 0 else 0.0
            ty = track[1] + int((track[3] - th) * ratio)
            self._dd_thumb_rect = (track[0], ty, tw, th)
        else:
            self._dd_track_rect = None
            self._dd_thumb_rect = None

    # ============================================================
    # 光标闪烁
    # ============================================================
    def update_cursor_blink(self, current_time: float) -> bool:
        if not self.visible:
            return False
        box = self._focused_box()
        if box is None:
            return False
        before = box.get_cursor_visible()
        box.update_cursor_blink(current_time)
        after = box.get_cursor_visible()
        if before != after:
            self._request(True)
            return True
        return False

    # ============================================================
    # 渲染
    # ============================================================
    def render(self, img: Image.Image, draw: ImageDraw.ImageDraw,
               ctx: Any) -> Optional[Tuple[int, int, int, int]]:
        if not self.visible:
            return None
        self._sync_layout(ctx.width, ctx.height, ctx.scale)

        overlay = Image.new("RGBA", img.size, (0, 0, 0, 60))
        img.paste(overlay, (0, 0), overlay)

        px, py, pw, ph = self._panel_rect
        radius = max(6, int(12 * self.scale))

        bg = self._get_background_image(pw, ph)
        painted = False
        if bg is not None:
            try:
                tint = Image.new("RGBA", (pw, ph), (15, 20, 25, 60))
                panel_img = Image.alpha_composite(bg, tint)
                mask = Image.new("L", (pw, ph), 0)
                md = ImageDraw.Draw(mask)
                md.rounded_rectangle((0, 0, pw - 1, ph - 1), radius=radius, fill=255)
                img.paste(panel_img, (px, py), mask)
                draw.rounded_rectangle(
                    self._rect_xyxy(self._panel_rect), radius=radius,
                    outline=(235, 235, 235, 130), width=max(1, int(2 * self.scale)),
                )
                painted = True
            except Exception as e:
                print(f"[CharacterEditor] 背景图渲染失败: {e}")
        if not painted:
            draw.rounded_rectangle(
                self._rect_xyxy(self._panel_rect), radius=radius,
                fill=(24, 32, 38, 235), outline=(225, 225, 230, 130),
                width=max(1, int(2 * self.scale)),
            )

        title_font = self.get_font(int(self.font_sizes.get("title", max(18, int(26 * self.scale)))))
        self._draw_center_text(draw, self._title_rect, "模型人设", title_font, (250, 250, 250, 255))

        label_font = self.get_font(max(12, int(self._input_font_size * 0.85)))
        lx, ly, lw, lh = self._name_label_rect
        draw.text((lx, ly), "名字", font=label_font, fill=C_LABEL)
        hint = "点击选择"
        hint_font = self.get_font(max(11, int(self._input_font_size * 0.72)))
        hw = self._text_width(hint_font, hint)
        draw.text((lx + lw - hw, ly + max(0, (lh - self._input_font_size * 0.72) // 2)),
                  hint, font=hint_font, fill=C_MUTED)
        draw.text((self._desc_label_rect[0], self._desc_label_rect[1]),
                  "人设", font=label_font, fill=C_LABEL)

        limit_x = self._arrow_rect[0] - max(2, int(3 * self.scale))
        self._draw_input(draw, self.name_box, self._name_rect,
                         self.focus == "name", text_limit_x=limit_x)
        self._draw_input(draw, self.desc_box, self._desc_rect, self.focus == "desc")
        self._draw_arrow(draw)

        self._draw_status(draw)

        if self._confirm is not None:
            self._draw_button(draw, self._cf_keep_rect, "保留修改", "primary",
                              self._hover_area == "cf_keep", small=True)
            self._draw_button(draw, self._cf_discard_rect, "放弃修改", "danger",
                              self._hover_area == "cf_discard", small=True)
            self._draw_button(draw, self._cf_back_rect, "返回", "normal",
                              self._hover_area == "cf_back", small=True)
        else:
            self._draw_button(draw, self._save_rect, "保存", "primary",
                              self._hover_area == "save")
            self._draw_button(draw, self._cancel_rect, "取消", "normal",
                              self._hover_area == "cancel")

        if self._dropdown_open:
            self._draw_dropdown(draw)
        return None

    def _draw_status(self, draw) -> None:
        rect = self._status_rect
        if not rect:
            return
        x, y, w, h = rect
        font = self.get_font(max(11, int(self._input_font_size * 0.78)))

        if self.error:
            text, color = self.error, C_ERR
        elif self._confirm is not None:
            cur = self.store.get(self._current_id) or {}
            tgt = self.store.get(self._confirm["target"]) or {}
            text = f"「{cur.get('name', '')}」有未保存修改 → 切换到「{tgt.get('name', '')}」"
            color = C_WARN
        elif self._delete_armed and time.time() - self._delete_armed <= self.DELETE_ARM_SECONDS:
            cur = self.store.get(self._current_id) or {}
            text = f"再次点击「确认删除」以删除「{cur.get('name', '')}」"
            color = C_WARN
        elif self.message:
            text, color = self.message, C_OK
        elif self._is_dirty():
            text, color = "● 有未保存的修改（Ctrl+S 保存）", C_WARN
        else:
            act = self.store.active()
            text = f"当前生效：{act['name']} · 共 {self.store.count()} 个人格"
            color = C_MUTED

        text = self._fit(font, text, w, True)
        self._draw_center_text(draw, rect, text, font, color)

    def _draw_arrow(self, draw) -> None:
        rect = self._arrow_rect
        if not rect:
            return
        ax, ay, aw, ah = rect
        s = self.scale
        hot = self._dropdown_open or self._hover_area == "toggle"
        draw.line((ax, ay + int(6 * s), ax, ay + ah - int(6 * s)),
                  fill=(190, 182, 164, 255), width=max(1, int(1 * s)))
        btn = (ax + int(3 * s), ay + int(4 * s),
               ax + aw - int(4 * s), ay + ah - int(4 * s))
        draw.rounded_rectangle(btn, radius=max(3, int(5 * s)),
                               fill=C_ACCENT_HI if hot else (226, 218, 200, 255))
        cx = (btn[0] + btn[2]) // 2
        cy = (btn[1] + btn[3]) // 2
        r = max(4, int(5 * s))
        color = (255, 255, 255, 255) if hot else (70, 66, 54, 255)
        if self._dropdown_open:
            pts = [(cx - r, cy + r // 2), (cx + r, cy + r // 2), (cx, cy - r // 2 - 1)]
        else:
            pts = [(cx - r, cy - r // 2), (cx + r, cy - r // 2), (cx, cy + r // 2 + 1)]
        draw.polygon(pts, fill=color)

    def _draw_dropdown(self, draw) -> None:
        if not self._dd_rect:
            return
        s = self.scale
        radius = max(4, int(8 * s))
        dx, dy, dw, dh = self._dd_rect
        draw.rounded_rectangle((dx + 2, dy + 3, dx + dw + 2, dy + dh + 3),
                               radius=radius, fill=(0, 0, 0, 90))
        draw.rounded_rectangle(self._rect_xyxy(self._dd_rect), radius=radius,
                               fill=(30, 39, 48, 252),
                               outline=(150, 190, 235, 200),
                               width=max(1, int(2 * s)))

        font = self.get_font(max(13, int(self._input_font_size * 0.92)))
        inset = max(3, int(4 * s))
        templates = self.store.templates()
        active_id = self.store.active_id
        text_right = dx + dw - inset * 2
        if self._dd_track_rect:
            text_right = self._dd_track_rect[0] - inset

        for i, rect in enumerate(self._dd_item_rects):
            idx = self._dd_scroll + i
            if idx >= len(templates):
                break
            tpl = templates[idx]
            ix, iy, iw, ih = rect
            selected = tpl["id"] == self._current_id
            hovered = idx == self._dd_hover
            kb = (idx == self._dd_cursor and self.focus == "list")
            if hovered:
                fill = (62, 84, 116, 255)
            elif selected:
                fill = (46, 62, 84, 255)
            else:
                fill = None
            if fill is not None:
                draw.rectangle((ix + inset, iy + 1, ix + iw - inset, iy + ih - 1), fill=fill)
            if kb:
                draw.rectangle((ix + inset, iy + 3, ix + inset + max(2, int(3 * s)),
                                iy + ih - 3), fill=(140, 190, 255, 255))

            dot_x = ix + inset + max(7, int(10 * s))
            dot_y = iy + ih // 2
            rr = max(3, int(4 * s))
            if tpl["id"] == active_id:
                draw.ellipse((dot_x - rr, dot_y - rr, dot_x + rr, dot_y + rr),
                             fill=(120, 220, 150, 255))
            else:
                draw.ellipse((dot_x - rr, dot_y - rr, dot_x + rr, dot_y + rr),
                             outline=(120, 132, 148, 255), width=max(1, int(1 * s)))

            tx = dot_x + rr + max(6, int(8 * s))
            label = self._fit(font, tpl["name"], max(10, text_right - tx), True)
            self._draw_center_text(draw, (tx, iy, max(10, text_right - tx), ih),
                                   label, font,
                                   (255, 255, 255, 255) if (selected or hovered)
                                   else (218, 226, 236, 255))
            if i > 0:
                draw.line((ix + inset, iy, ix + iw - inset, iy),
                          fill=(255, 255, 255, 22), width=1)

        if self._dd_track_rect:
            draw.rounded_rectangle(self._rect_xyxy(self._dd_track_rect),
                                   radius=max(1, int(2 * s)), fill=(255, 255, 255, 30))
        if self._dd_thumb_rect:
            draw.rounded_rectangle(self._rect_xyxy(self._dd_thumb_rect),
                                   radius=max(1, int(2 * s)), fill=(150, 190, 235, 220))

        ax, ay, aw, ah = self._dd_actions_rect
        draw.line((ax + inset, ay, ax + aw - inset, ay),
                  fill=(150, 190, 235, 90), width=max(1, int(1 * s)))
        armed = (self._delete_armed
                 and time.time() - self._delete_armed <= self.DELETE_ARM_SECONDS)
        self._draw_button(draw, self._dd_new_rect, "新建", "normal",
                          self._hover_area == "dd_new", small=True)
        self._draw_button(draw, self._dd_dup_rect, "复制", "normal",
                          self._hover_area == "dd_dup", small=True)
        self._draw_button(draw, self._dd_del_rect,
                          "确认删除" if armed else "删除",
                          "danger" if armed else "normal",
                          self._hover_area == "dd_del", small=True)

    def _draw_center_text(self, draw, rect, text, font, fill) -> None:
        if not rect:
            return
        x, y, w, h = rect
        cx = x + w // 2
        cy = y + h // 2
        try:
            draw.text((cx, cy), text, font=font, fill=fill, anchor="mm")
            return
        except Exception:
            pass
        try:
            bbox = font.getbbox(text)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            tx = x + (w - tw) // 2 - bbox[0]
            ty = y + (h - th) // 2 - bbox[1]
        except Exception:
            tw, th = font.getsize(text)
            tx = x + (w - tw) // 2
            ty = y + (h - th) // 2
        draw.text((tx, ty), text, font=font, fill=fill)

    def _draw_button(self, draw, rect, text, kind="normal",
                     hover=False, small=False) -> None:
        if not rect:
            return
        x, y, w, h = rect
        radius = max(4, int(8 * self.scale))
        if kind == "primary":
            fill = C_ACCENT_HI if hover else C_ACCENT
            outline = (200, 220, 255, 190)
        elif kind == "danger":
            fill = C_DANGER_HI if hover else C_DANGER
            outline = (255, 190, 190, 180)
        else:
            fill = (112, 112, 134, 240) if hover else (90, 90, 110, 235)
            outline = (220, 220, 230, 150)
        draw.rounded_rectangle((x, y, x + w, y + h), radius=radius,
                               fill=fill, outline=outline,
                               width=max(1, int(1 * self.scale)))
        size = max(11, int((14 if small else 18) * self.scale))
        font = self.get_font(size)
        label = self._fit(font, text, max(8, w - int(8 * self.scale)), True)
        self._draw_center_text(draw, rect, label, font, (255, 255, 255, 255))

    def _draw_input(self, draw, box, rect, active, text_limit_x=None):
        if box is None or rect is None:
            return None
        x, y, w, h = rect
        radius = max(4, int(8 * self.scale))
        border_color = (120, 180, 255, 235) if active else (130, 120, 100, 200)
        draw.rounded_rectangle(
            (x, y, x + w, y + h), radius=radius, fill=C_INPUT_BG,
            outline=border_color,
            width=max(1, int(2 * self.scale) if active else int(1 * self.scale)),
        )

        font = box._font
        pad = box.padding
        text_x = x + pad
        text_y = y + pad
        start = box.scroll_offset
        end = min(len(box.lines), start + box.visible_lines)

        selection = box.get_selection()
        if selection is not None:
            sel_start, sel_end = selection
            if sel_start > sel_end:
                sel_start, sel_end = sel_end, sel_start
        else:
            sel_start = sel_end = None

        cursor_rect = None
        for i in range(start, end):
            row_top = text_y + (i - start) * self._line_h
            if row_top + self._line_h > y + h - pad:
                break
            text_h = self._ascent + self._descent
            text_top = row_top + max(0, (self._line_h - text_h) // 2)
            line = box.lines[i]
            line_abs_start = box.get_line_abs_start(i)
            line_abs_end = line_abs_start + len(line)

            segments = []
            if sel_start is not None and sel_end is not None and sel_start < sel_end:
                seg1_end = max(line_abs_start, min(line_abs_end, sel_start))
                if seg1_end > line_abs_start:
                    segments.append((line_abs_start, seg1_end, False))
                seg2_start = max(line_abs_start, sel_start)
                seg2_end = min(line_abs_end, sel_end)
                if seg2_end > seg2_start:
                    segments.append((seg2_start, seg2_end, True))
                seg3_start = max(line_abs_start, sel_end)
                if seg3_start < line_abs_end:
                    segments.append((seg3_start, line_abs_end, False))
            else:
                segments.append((line_abs_start, line_abs_end, False))

            x_offset = text_x
            y_baseline = text_top + self._ascent
            for seg_start, seg_end, is_selected in segments:
                sub_text = line[seg_start - line_abs_start: seg_end - line_abs_start]
                if not sub_text:
                    continue
                if text_limit_x is not None:
                    avail = text_limit_x - x_offset
                    if avail <= 0:
                        break
                    sub_text = self._fit(font, sub_text, avail, False)
                    if not sub_text:
                        break
                w_text = self._text_width(font, sub_text)
                if is_selected:
                    draw.rectangle(
                        (x_offset, row_top, x_offset + w_text, row_top + self._line_h),
                        fill=(30, 100, 255, 160),
                    )
                    text_color = (255, 255, 255, 255)
                else:
                    text_color = C_TEXT
                draw.text((x_offset, y_baseline), sub_text, font=font, fill=text_color)
                x_offset += w_text

            if active and i == box.cursor_line:
                prefix = line[:box.cursor_col]
                cursor_x = text_x + self._text_width(font, prefix)
                cursor_y = text_top + int(6 * self.scale)
                cursor_h = max(6, text_h - int(2 * self.scale))
                within = text_limit_x is None or cursor_x <= text_limit_x
                if within and box.get_cursor_visible():
                    cursor_w = max(1, int(2 * self.scale))
                    draw.rectangle(
                        (cursor_x, cursor_y, cursor_x + cursor_w, cursor_y + cursor_h),
                        fill=(30, 30, 30, 255),
                    )
                cursor_rect = (int(cursor_x), int(cursor_y), 0, int(cursor_h))
        return cursor_rect

    # ============================================================
    # 背景图
    # ============================================================
    def _find_background_path(self) -> Optional[str]:
        names = [
            "character_editor_bg.png", "character_editor_bg.jpg",
            "character_editor_bg.jpeg", "character_editor_bg.webp",
            "character_editor_bg.gif",
            "editor_bg.png", "editor_bg.jpg", "editor_bg.jpeg",
            "editor_bg.webp", "editor_bg.gif",
        ]
        dirs = [os.path.join(BASE_DIR, "Image")]
        try:
            dirs.append(os.path.dirname(_get_character_file_path()))
        except Exception:
            pass
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            dirs.append(base_dir)
            dirs.append(os.path.dirname(base_dir))
            dirs.append(os.path.dirname(os.path.dirname(base_dir)))
        except Exception:
            pass
        try:
            import sys
            if getattr(sys, "frozen", False):
                dirs.append(os.path.dirname(sys.executable))
        except Exception:
            pass
        try:
            dirs.append(os.getcwd())
        except Exception:
            pass
        seen = set()
        for d in dirs:
            if not d or d in seen:
                continue
            seen.add(d)
            for name in names:
                p = os.path.join(d, name)
                if os.path.exists(p):
                    return p
        return None

    def _get_background_image(self, panel_w: int, panel_h: int) -> Optional[Image.Image]:
        if panel_w <= 0 or panel_h <= 0:
            return None
        if self._bg_path_cache is None:
            self._bg_path_cache = self._find_background_path()
        path = self._bg_path_cache
        if not path:
            return None
        try:
            mtime = os.path.getmtime(path)
        except Exception:
            mtime = 0
        key = (path, panel_w, panel_h, mtime)
        if self._bg_key == key and self._bg_img is not None:
            return self._bg_img
        try:
            img = Image.open(path).convert("RGBA")
            if img.size != (panel_w, panel_h):
                try:
                    resample = Image.Resampling.LANCZOS
                except Exception:
                    resample = Image.LANCZOS
                img = img.resize((panel_w, panel_h), resample)
            self._bg_img = img
            self._bg_key = key
            return img
        except Exception as e:
            print(f"[CharacterEditor] 背景图加载失败: {e}")
            self._bg_img = None
            self._bg_key = key
            return None

    # ============================================================
    # 命中测试
    # ============================================================
    def hit_test(self, x: int, y: int, ctx: Any = None,
                 is_click: bool = False) -> Dict[str, Any]:
        if not self.visible:
            return {"area": "empty"}

        if self._confirm is not None:
            if self._rect_contains(self._cf_keep_rect, x, y):
                return {"area": "character_editor_confirm_keep"}
            if self._rect_contains(self._cf_discard_rect, x, y):
                return {"area": "character_editor_confirm_discard"}
            if self._rect_contains(self._cf_back_rect, x, y):
                return {"area": "character_editor_confirm_back"}
            return {"area": "character_editor_panel"}

        if self._dropdown_open:
            for i, r in enumerate(self._dd_item_rects):
                if self._rect_contains(r, x, y):
                    idx = self._dd_scroll + i
                    if idx < self.store.count():
                        return {"area": "character_editor_dd_item", "index": idx}
            if self._rect_contains(self._dd_new_rect, x, y):
                return {"area": "character_editor_dd_new"}
            if self._rect_contains(self._dd_dup_rect, x, y):
                return {"area": "character_editor_dd_dup"}
            if self._rect_contains(self._dd_del_rect, x, y):
                return {"area": "character_editor_dd_del"}
            if self._rect_contains(self._arrow_rect, x, y):
                return {"area": "character_editor_toggle"}
            if self._rect_contains(self._dd_rect, x, y):
                return {"area": "character_editor_dd_panel"}

        if self._rect_contains(self._arrow_rect, x, y):
            return {"area": "character_editor_toggle"}
        if self._rect_contains(self._save_rect, x, y):
            return {"area": "character_editor_save"}
        if self._rect_contains(self._cancel_rect, x, y):
            return {"area": "character_editor_cancel"}
        if self._rect_contains(self._name_rect, x, y):
            return {"area": "character_editor_name_input"}
        if self._rect_contains(self._desc_rect, x, y):
            return {"area": "character_editor_desc_input"}
        if self._rect_contains(self._panel_rect, x, y):
            return {"area": "character_editor_panel"}
        return {"area": "character_editor_modal"}

    # ============================================================
    # 鼠标
    # ============================================================
    def handle_mouse_button(self, button: int, action: int, mods: int,
                            x: int, y: int) -> bool:
        if not self.visible:
            return False
        if glfw is None:
            return True
        if action != glfw.PRESS:
            return True
        if button != glfw.MOUSE_BUTTON_LEFT:
            return True

        if self._confirm is not None:
            if self._rect_contains(self._cf_keep_rect, x, y):
                self._confirm_keep()
            elif self._rect_contains(self._cf_discard_rect, x, y):
                self._confirm_discard()
            elif self._rect_contains(self._cf_back_rect, x, y):
                self._confirm = None
                self.message = ""
                self._request(True)
            return True

        if self._dropdown_open:
            if self._rect_contains(self._arrow_rect, x, y):
                self._close_dropdown()
                return True
            for i, r in enumerate(self._dd_item_rects):
                if self._rect_contains(r, x, y):
                    self._on_pick(self._dd_scroll + i)
                    return True
            if self._rect_contains(self._dd_new_rect, x, y):
                self._action_new()
                return True
            if self._rect_contains(self._dd_dup_rect, x, y):
                self._action_duplicate()
                return True
            if self._rect_contains(self._dd_del_rect, x, y):
                self._action_delete()
                return True
            if self._rect_contains(self._dd_rect, x, y):
                return True
            self._close_dropdown()
            return True

        if self._rect_contains(self._arrow_rect, x, y):
            self._open_dropdown()
            return True
        if self._rect_contains(self._save_rect, x, y):
            self.save()
            return True
        if self._rect_contains(self._cancel_rect, x, y):
            self.close()
            return True
        if self._rect_contains(self._name_rect, x, y):
            self.focus = "name"
            self._prev_focus = "name"
            self.message = ""
            if self.name_box is not None:
                idx = self._get_index_by_pos(self.name_box, self._name_rect, x, y)
                self.name_box.clear_selection()
                self.name_box.set_cursor(idx)
                self.name_box.reset_cursor_blink()
            self._request(True)
            return True
        if self._rect_contains(self._desc_rect, x, y):
            self.focus = "desc"
            self._prev_focus = "desc"
            self.message = ""
            if self.desc_box is not None:
                idx = self._get_index_by_pos(self.desc_box, self._desc_rect, x, y)
                self.desc_box.clear_selection()
                self.desc_box.set_cursor(idx)
                self.desc_box.reset_cursor_blink()
            self._request(True)
            return True
        return True

    def handle_mouse_move(self, x: int, y: int) -> bool:
        if not self.visible:
            return False
        changed = False
        area = ""

        if self._confirm is not None:
            if self._rect_contains(self._cf_keep_rect, x, y):
                area = "cf_keep"
            elif self._rect_contains(self._cf_discard_rect, x, y):
                area = "cf_discard"
            elif self._rect_contains(self._cf_back_rect, x, y):
                area = "cf_back"
        elif self._dropdown_open:
            hover = -1
            for i, r in enumerate(self._dd_item_rects):
                if self._rect_contains(r, x, y):
                    idx = self._dd_scroll + i
                    if idx < self.store.count():
                        hover = idx
                    break
            if hover != self._dd_hover:
                self._dd_hover = hover
                changed = True
            if self._rect_contains(self._dd_new_rect, x, y):
                area = "dd_new"
            elif self._rect_contains(self._dd_dup_rect, x, y):
                area = "dd_dup"
            elif self._rect_contains(self._dd_del_rect, x, y):
                area = "dd_del"
            elif self._rect_contains(self._arrow_rect, x, y):
                area = "toggle"
        else:
            if self._rect_contains(self._arrow_rect, x, y):
                area = "toggle"
            elif self._rect_contains(self._save_rect, x, y):
                area = "save"
            elif self._rect_contains(self._cancel_rect, x, y):
                area = "cancel"

        if area != self._hover_area:
            self._hover_area = area
            changed = True
        return changed

    def handle_scroll(self, x: int, y: int, x_offset: float, y_offset: float) -> bool:
        if not self.visible:
            return False
        delta = -int(y_offset)
        if delta == 0:
            delta = -1 if y_offset > 0 else 1

        if self._dropdown_open and self._rect_contains(self._dd_list_rect, x, y):
            max_scroll = max(0, self.store.count() - self._dd_visible)
            new_off = max(0, min(self._dd_scroll + delta, max_scroll))
            if new_off != self._dd_scroll:
                self._dd_scroll = new_off
                self._sync_dropdown_layout()
                self._request(True)
            return True

        if self._rect_contains(self._desc_rect, x, y) and self.desc_box is not None:
            self.desc_box.scroll(delta)
            self._request(True)
            return True
        return True

    def _get_index_by_pos(self, box: InputBox, rect, x: int, y: int) -> int:
        if not box.lines:
            return 0
        pad = box.padding
        rel_y = y - (rect[1] + pad)
        if rel_y < 0:
            clicked_line = box.scroll_offset
        else:
            clicked_line = box.scroll_offset + int(rel_y // self._line_h)
        clicked_line = max(0, min(clicked_line, len(box.lines) - 1))
        target_x = x - (rect[0] + pad)
        if rect == self._name_rect and self._arrow_rect:
            target_x = min(target_x, self._name_inner_w)
        line_text = box.lines[clicked_line]
        line_start_abs = box.get_line_abs_start(clicked_line)
        char_idx = 0
        if target_x > 0:
            for i in range(len(line_text)):
                if self._text_width(box._font, line_text[: i + 1]) > target_x:
                    break
                char_idx = i + 1
        return max(0, min(line_start_abs + char_idx, len(box.text)))

    # ============================================================
    # 键盘
    # ============================================================
    def handle_key(self, key: int, scancode: int, action: int, mods: int) -> bool:
        if not self.visible:
            return False
        if glfw is None:
            return True
        if action == glfw.RELEASE:
            return False
        mods = mods or 0
        ctrl = bool(mods & glfw.MOD_CONTROL)
        alt = bool(mods & glfw.MOD_ALT)
        kp_enter = getattr(glfw, "KEY_KP_ENTER", -1)

        if key == glfw.KEY_ESCAPE:
            if self._confirm is not None:
                self._confirm = None
                self.message = ""
            elif self._dropdown_open:
                self._close_dropdown()
            else:
                self.close()
            self._request(True)
            return True

        if ctrl and key == glfw.KEY_S:
            if self._confirm is not None:
                self._confirm_keep()
            else:
                self.save()
            return True

        if ctrl and key == glfw.KEY_N:
            self._action_new()
            return True
        if ctrl and key == glfw.KEY_D:
            self._action_duplicate()
            return True

        if self._confirm is not None:
            if key in (glfw.KEY_ENTER, kp_enter):
                self._confirm_keep()
                return True
            return True

        if key == glfw.KEY_TAB:
            if self._dropdown_open:
                self._close_dropdown()
            self.focus = "desc" if self.focus == "name" else "name"
            self._prev_focus = self.focus
            self._reset_cursor_blink()
            self._request(True)
            return True

        if alt and key == glfw.KEY_DOWN:
            self._open_dropdown()
            return True

        if self._dropdown_open:
            return self._handle_list_key(key, kp_enter)

        box = self._focused_box()
        if box is None:
            return True

        if ctrl:
            if key == glfw.KEY_A:
                box.select_all()
                self._request(True)
                return True
            if key == glfw.KEY_C:
                text = box.copy_selected()
                if text:
                    ClipboardService.set_text(text)
                return True
            if key == glfw.KEY_X:
                text = box.cut_selected()
                if text:
                    ClipboardService.set_text(text)
                self._request(True)
                return True
            if key == glfw.KEY_V:
                text = ClipboardService.get_text()
                if text:
                    box.paste(text)
                self._request(True)
                return True

        if key in (glfw.KEY_ENTER, kp_enter):
            if self.focus == "name":
                self.focus = "desc"
                self._prev_focus = "desc"
                if self.desc_box is not None:
                    self.desc_box.reset_cursor_blink()
            else:
                box.insert_text("\n")
            self._request(True)
            return True

        if key == glfw.KEY_DOWN and self.focus == "name":
            self._open_dropdown()
            return True

        if key == glfw.KEY_BACKSPACE:
            if ctrl and hasattr(box, "delete_word_backward"):
                box.delete_word_backward()
            else:
                box.delete_backward()
            self._request(True)
            return True
        if key == glfw.KEY_DELETE:
            box.delete_forward()
            self._request(True)
            return True
        if key == glfw.KEY_LEFT:
            box.move_cursor_left()
            self._request(True)
            return True
        if key == glfw.KEY_RIGHT:
            box.move_cursor_right()
            self._request(True)
            return True
        if key == glfw.KEY_UP:
            if self.focus == "desc":
                box.move_cursor_up()
            self._request(True)
            return True
        if key == glfw.KEY_DOWN:
            if self.focus == "desc":
                box.move_cursor_down()
            self._request(True)
            return True
        if key == glfw.KEY_HOME:
            line = box.cursor_line
            box.set_cursor(box.get_line_abs_start(line))
            self._request(True)
            return True
        if key == glfw.KEY_END:
            line = box.cursor_line
            box.set_cursor(box.get_line_abs_start(line) + len(box.lines[line]))
            self._request(True)
            return True
        return True

    def _handle_list_key(self, key: int, kp_enter: int) -> bool:
        n = self.store.count()
        if key == glfw.KEY_UP:
            self._dd_cursor = max(0, self._dd_cursor - 1)
        elif key == glfw.KEY_DOWN:
            self._dd_cursor = min(n - 1, self._dd_cursor + 1)
        elif key == glfw.KEY_HOME:
            self._dd_cursor = 0
        elif key == glfw.KEY_END:
            self._dd_cursor = n - 1
        elif key == getattr(glfw, "KEY_PAGE_UP", -2):
            self._dd_cursor = max(0, self._dd_cursor - self._dd_visible)
        elif key == getattr(glfw, "KEY_PAGE_DOWN", -3):
            self._dd_cursor = min(n - 1, self._dd_cursor + self._dd_visible)
        elif key in (glfw.KEY_ENTER, kp_enter):
            self._on_pick(self._dd_cursor)
            return True
        elif key == glfw.KEY_DELETE:
            self._action_delete()
            return True
        else:
            return True
        self._dd_hover = -1
        self._ensure_cursor_visible()
        self._request(True)
        return True

    def handle_char(self, text: str) -> bool:
        if not self.visible or not text:
            return False
        if self._dropdown_open or self._confirm is not None:
            return True
        box = self._focused_box()
        if box is None:
            return True
        if self.focus == "name":
            text = text.replace("\n", "").replace("\r", "")
        if not text:
            return False
        box.insert_text(text)
        self.message = ""
        self._request(True)
        return True
