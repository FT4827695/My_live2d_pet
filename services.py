import os
import sys
import re
import io
import json
import ast
import subprocess
import contextlib
import pandas as pd
import win32clipboard as wc
import win32con
import math
import numpy as np
from typing import Union, Any
from rag_utils import AttachmentCachePool
import time
import traceback
import random
from _sandbox_builtins import get_safe_builtins
import sandbox_codec
import image_ops
import tempfile
import shutil
from settings_store import BASE_DIR
from prompt import get_character_name

from response_stats import (
    ResponseStats,
    estimate_text_tokens,
    get_n_ctx,
    get_max_prompt_tokens,
    get_image_token_cost,
    get_prompt_overhead,
    get_compact_trigger_tokens,
    get_compact_target_tokens,
    get_summary_max_tokens,
)

from protocol_guard import (
    FAKED_TOOL_BLOCK_RE,
    STRAY_TOOL_ID_RE,
    FAKED_TRACE_LINE_RE,
    drop_faked_tool_blocks as _pg_drop_faked,
)

ASSISTANT_NAME = get_character_name()
ASSISTANT_PREFIX = ASSISTANT_NAME + ": "

_PROTOCOL_NAMES = {"image_tool_result", "tool_result", "tool_result_id",
                   "source_type", "note", "system", "think"}

def _mood_alias_set():
    raw = os.environ.get("XLLAMA_MOOD_TAGS", "mood,emotion,bubble,气泡,情绪,吐槽,心情")
    return {n.strip().lower() for n in raw.split(",") if n.strip()}

# ================== 0. 代码执行安全预检 =================

_PANDAS_IO_BLOCKLIST = {
    "read_csv", "read_json", "read_html", "read_fwf", "read_clipboard", "read_table",
    "read_xml", "read_sql", "read_excel", "read_parquet", "read_pickle", "read_feather",
    "read_hdf", "read_orc", "read_sas", "read_spss", "read_stata",
    "to_csv", "to_json", "to_pickle", "to_xml", "to_excel", "to_parquet",
    "to_feather", "to_hdf", "to_stata", "to_orc",
}
_NUMPY_IO_BLOCKLIST = {"save", "load", "savetxt", "loadtxt", "genfromtxt", "fromfile"}
_EXTRA_IO_ATTRS = {"ExcelWriter", "HDFStore", "tofile", "fromfile"}

class _PandasIOVisitor(ast.NodeVisitor):
    def __init__(self):
        self.violations = []

    def visit_Call(self, node):
        func = node.func
        # ========== pandas / DataFrame IO：一律拦截 ==========
        if isinstance(func, ast.Attribute):
            if (func.attr in _PANDAS_IO_BLOCKLIST
                    and isinstance(func.value, ast.Name)
                    and func.value.id in ("pd", "df", "df1", "df2", "dfs")):
                self.violations.append(
                    f"第 {node.lineno} 行：禁止 {func.attr}。数据已在 df/dfs 变量中；"
                    f"保存/导出必须使用 export_result 工具。"
                )
            if (isinstance(func.value, ast.Name) and func.value.id == "np"
                    and func.attr in _NUMPY_IO_BLOCKLIST):
                self.violations.append(
                    f"第 {node.lineno} 行：禁止 np.{func.attr} 磁盘 IO。"
                )
            if func.attr in _EXTRA_IO_ATTRS:
                self.violations.append(
                    f"第 {node.lineno} 行：禁止 {func.attr} 磁盘 IO。"
                )
        # ========== 拦截 Image.open() ==========
        if isinstance(func, ast.Attribute):
            if func.attr == "open" and isinstance(func.value, ast.Name) and func.value.id == "Image":
                self.violations.append(
                    f"第 {node.lineno} 行：禁止调用 Image.open()，上传图片由变量 df 传入，禁止读取磁盘文件。"
                )
        # ========== 拦截内置 open() ==========
        if isinstance(func, ast.Name) and func.id == "open":
            self.violations.append(
                f"第 {node.lineno} 行：禁止调用内置 open()，沙箱不允许直接读写磁盘文件。"
            )
        self.generic_visit(node)

# ================== 1. 剪贴板服务 =================
class ClipboardService:

    @staticmethod
    def get_text() -> str:
        try:
            wc.OpenClipboard()
        except Exception:
            return ""
        try:
            data = wc.GetClipboardData(win32con.CF_UNICODETEXT)
            return data if data else ""
        except Exception:
            return ""
        finally:
            try:
                wc.CloseClipboard()
            except Exception:
                pass

    @staticmethod
    def set_text(text: str):
        if not text:
            return
        try:
            wc.OpenClipboard()
        except Exception:
            return
        try:
            wc.EmptyClipboard()
            wc.SetClipboardText(text, win32con.CF_UNICODETEXT)
        except Exception:
            pass
        finally:
            try:
                wc.CloseClipboard()
            except Exception:
                pass
            
    @staticmethod
    def get_files() -> list:
        try:
            if not wc.IsClipboardFormatAvailable(win32con.CF_HDROP):
                return []
            wc.OpenClipboard()
            try:
                data = wc.GetClipboardData(win32con.CF_HDROP)
            finally:
                wc.CloseClipboard()
            if not data:
                return []
            
            if isinstance(data, str):
                return [data]
                
            return [str(p) for p in data if p]
        except Exception:
            return []
        
# ================== 2. 文本工具 =================
class TextUtils:

    @staticmethod
    def clean_text(text: str) -> str:
        if not text:
            return ""

        text = text.encode('utf-8', 'replace').decode('utf-8')
        text = re.sub(
            r'[\x00-\x09\x0B-\x1F\x7F-\x9F\u200b-\u200f\u2028-\u202f\u2060-\u206f\ufeff\u3000]',
            '',
            text
        )

        return text.replace('​', '').replace('□', '').replace('\r', '')

    @staticmethod
    def extract_code_block(text: str):
        if not text:
            return None

        match = re.search(r"```python\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)

        if not match:
            match = re.search(r"```\s*(.*?)```", text, re.DOTALL)

        if match:
            code = match.group(1).strip()
            return code if code else None

        return None

    @staticmethod
    def wrap_text_to_lines(text: str, max_width: float, get_width_func) -> list:
        if not text:
            return [""]

        text = text.replace('\r\n', '\n').replace('\r', '\n')
        lines = []

        for para in text.split('\n'):
            if not para:
                lines.append("")
                continue

            cur = ""

            for ch in para:
                test = cur + ch

                if get_width_func(test) > max_width and cur:
                    lines.append(cur)
                    cur = ch
                else:
                    cur = test

            if cur:
                lines.append(cur)

        return lines if lines else [""]

    @staticmethod
    def get_message_lines(sender, text, max_width, get_width_func):
        if sender == "user":
            prefix = "我: "
        elif sender == "stats":
            prefix = ""
        else:
            if sender and sender != get_character_name():
                prefix = f"{sender}: "
            else:
                prefix = f"{get_character_name()}: "
        text = TextUtils.clean_text(text).replace('\r\n', '\n').replace('\r', '\n')
        full = prefix + text
        lines = []
        last_was_empty = False

        for para in full.split('\n'):
            is_empty = (para.strip() == "")

            if is_empty:
                if not last_was_empty:
                    lines.append("")
                last_was_empty = True
                continue

            last_was_empty = False
            cur = ""

            for ch in para:
                test = cur + ch

                if get_width_func(test) > max_width and cur:
                    lines.append(cur)
                    cur = ch
                else:
                    cur = test

            if cur:
                lines.append(cur)

        return lines

    @staticmethod
    def clean_math_delimiters(text: str) -> str:
        if not text:
            return text
        pattern_block = re.compile(r'\$\$([\s\S]*?)\$\$', re.DOTALL)
        return pattern_block.sub(r'\1', text)


# ================== 3. 统一代码执行引擎 =================

_SANDBOX_RUNNER = os.path.join(BASE_DIR, "llm_files", "sandbox_runner.py")


class CodeExecutor:

    @staticmethod
    def _sanitize_json_value(value):
        if value is None or isinstance(value, (str, bool, int)):
            return value

        if isinstance(value, float):
            return value if math.isfinite(value) else None

        if isinstance(value, np.integer):
            return int(value)

        if isinstance(value, np.floating):
            value = float(value)
            return value if math.isfinite(value) else None

        if isinstance(value, np.bool_):
            return bool(value)

        if isinstance(value, np.ndarray):
            return [CodeExecutor._sanitize_json_value(x) for x in value.tolist()]

        if isinstance(value, (pd.Timestamp, pd.Period, pd.Interval, pd.Timedelta)):
            return str(value)

        if isinstance(value, dict):
            return {
                str(k): CodeExecutor._sanitize_json_value(v)
                for k, v in value.items()
            }

        if isinstance(value, (list, tuple, set)):
            return [CodeExecutor._sanitize_json_value(x) for x in value]

        try:
            if pd.isna(value):
                return None
        except Exception:
            pass

        return str(value)

    @staticmethod
    def _df_to_json_payload(d: Any):
        if not isinstance(d, pd.DataFrame):
            return d
        d = d.copy(deep=True)
        d.columns = [str(c) for c in d.columns]
        enc = sandbox_codec.encode_table(d)
        if enc is not None:
            return enc
        # 极端MultiIndex列回退逻辑
        payload = d.to_dict(orient="split")
        payload["dtypes"] = {str(c): str(t) for c, t in d.dtypes.items()}
        return CodeExecutor._sanitize_json_value(payload)
    
    # ===== 沙箱共享核心 =====
    @staticmethod
    def _safe_builtins():
        return get_safe_builtins()

    @staticmethod
    def _assign_last_expr(code_str):
        try:
            tree = ast.parse(code_str)
            if not tree.body or not isinstance(tree.body[-1], ast.Expr):
                return code_str
            last = tree.body[-1].value
            if (isinstance(last, ast.Call)
                    and isinstance(last.func, ast.Name)
                    and last.func.id == "print"):
                return code_str
            for node in ast.walk(tree):
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    targets = (node.targets if isinstance(node, ast.Assign)
                               else [node.target])
                    for t in targets:
                        if isinstance(t, ast.Name) and t.id == "result":
                            return code_str
                        if isinstance(t, (ast.Tuple, ast.List)):
                            for e in t.elts:
                                if isinstance(e, ast.Name) and e.id == "result":
                                    return code_str
            tree.body[-1] = ast.Assign(
                targets=[ast.Name(id="result", ctx=ast.Store())], value=last
            )
            ast.fix_missing_locations(tree)
            return ast.unparse(tree)
        except Exception:
            return code_str
        
    @staticmethod
    def _finalize_exec_result(success, output, result):
        if not success:
            return False, output, None
        if isinstance(result, np.generic):
            result = result.item()
        output = (output or "").strip()
        if output:
            return True, output, result
        if result is not None:
            if isinstance(result, pd.DataFrame):
                display = result.to_csv(index=False)
            elif isinstance(result, pd.Series):
                display = result.to_string(index=True)
            else:
                display = str(result)
            return True, display, result
        return False, (
            "代码执行成功但没有产生任何输出。"
            "请在代码末尾用 `result = ...` 赋值，或用 `print(...)` 输出结果。"
        ), None
    
    @staticmethod
    def execute_code(code_str: str, df: pd.DataFrame = None, dfs: list = None):
        success, output, _ = CodeExecutor.execute_code_with_raw(code_str, df=df, dfs=dfs)
        return success, output

    @staticmethod
    def _execute_in_sandbox_namespace(code_str, df, dfs):
        import math as _math
        import re as _re
        import json as _json
        import datetime as _datetime
        import collections as _collections
        import itertools as _itertools
        import statistics as _statistics

        # ===== 解码编码后的 payload =====
        def _restore(d):
            if isinstance(d, dict) and (d.get(sandbox_codec.PIL_MARKER)
                                        or d.get(sandbox_codec.PD_MARKER)):
                return sandbox_codec.decode_result(d)
            return d

        df = _restore(df)
        dfs = [_restore(d) for d in dfs] if dfs else dfs

        namespace = {
            "__builtins__": CodeExecutor._safe_builtins(),
            "pd": pd, "np": np,
            "math": _math, "re": _re, "json": _json,
            "datetime": _datetime, "collections": _collections,
            "itertools": _itertools, "statistics": _statistics,
            "df": df, "dfs": dfs, "result": None,
        }

        _PILRef = None
        _orig_save = None
        _save_patched = False
        try:
            from PIL import Image as _Img, ImageDraw as _ImgDraw, ImageFont as _ImgFont
            _font = None
            for _fn in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc"):
                try:
                    _font = _ImgFont.truetype(_fn, 24)
                    break
                except Exception:
                    continue
            namespace["Image"] = _Img
            namespace["ImageDraw"] = _ImgDraw
            namespace["ImageFont"] = _ImgFont
            namespace["_DEFAULT_FONT"] = _font

            # ===== 禁止 Image.save 写磁盘 =====
            _PILRef = _Img
            _orig_save = _Img.Image.save

            def _disabled_save(self, fp, *args, **kwargs):
                if not isinstance(fp, io.BytesIO):
                    raise RuntimeError(
                        "沙箱环境禁止 Image.save() 写磁盘。图片对象需保存到变量 result，"
                        "调用 export_result 工具导出图片文件。"
                    )
                return _orig_save(self, fp, *args, **kwargs)

            _Img.Image.save = _disabled_save
            _save_patched = True
        except Exception:
            namespace["Image"] = None
            namespace["ImageDraw"] = None
            namespace["ImageFont"] = None
            namespace["_DEFAULT_FONT"] = None

        if dfs:
            for i, d in enumerate(dfs):
                namespace[f"df{i + 1}"] = d

        code_str = CodeExecutor._assign_last_expr(code_str)
        stdout_capture = io.StringIO()
        try:
            try:
                with contextlib.redirect_stdout(stdout_capture):
                    exec(code_str, namespace)
            except Exception:
                output = stdout_capture.getvalue()
                tb = traceback.format_exc()
                return False, f"代码执行出错:\n{tb}\n--- stdout ---\n{output}", None
            return True, stdout_capture.getvalue(), namespace.get("result", None)
        finally:
            if _save_patched and _PILRef is not None and _orig_save is not None:
                try:
                    _PILRef.Image.save = _orig_save
                except Exception:
                    pass
                
    @staticmethod
    def execute_code_with_raw(code_str, df=None, dfs=None):
        # ===== 1. 数据预处理 =====
        import pandas as pd
        if df is not None:
            if isinstance(df, pd.DataFrame):
                df = df.copy(deep=True)
                df.columns = [str(c) for c in df.columns]
        if dfs is not None:
            new_dfs = []
            for d in dfs:
                if d is not None and isinstance(d, pd.DataFrame):
                    d = d.copy(deep=True)
                    d.columns = [str(c) for c in d.columns]
                new_dfs.append(d)
            dfs = new_dfs

        # ===== 2. 剥离白名单内的 import 语句 =====
        allowed_imports = r'(pandas|numpy|math|re|json|datetime|collections|itertools|statistics)'
        code_str = re.sub(rf'^\s*import\s+{allowed_imports}\b.*$', '', code_str, flags=re.MULTILINE)
        code_str = re.sub(rf'^\s*from\s+{allowed_imports}\s+import\b.*$', '', code_str, flags=re.MULTILINE)

        # ===== 3. regex 第一道过滤 =====
        code_no_lit = re.sub(
            r'("""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')',
            '""', code_str,
        )
        if re.search(r'\bopen\s*\(|\bread_excel\s*\(|\bread_csv\s*\(', code_no_lit):
            return False, "代码中禁止读取外部文件，直接使用已有的 df 或 dfs 变量。", None
        
        # ===== 4. AST 预检 =====
        try:
            tree = ast.parse(code_str)
        except SyntaxError as e:
            return False, f"代码语法错误: {e}", None
        visitor = _PandasIOVisitor()
        visitor.visit(tree)
        if visitor.violations:
            return False, "代码包含被禁止的 I/O 操作：\n" + "\n".join(visitor.violations), None

        # ===== 5. 根据环境选择执行方式 =====
        if getattr(sys, 'frozen', False):
            return CodeExecutor._finalize_exec_result(
                *CodeExecutor._execute_in_sandbox_namespace(code_str, df, dfs)
            )
        
        payload = {
            "code": code_str,
            "df": CodeExecutor._df_to_json_payload(df),
            "dfs": [CodeExecutor._df_to_json_payload(d) for d in dfs] if dfs else None,
        }
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        sandbox_cwd = tempfile.mkdtemp(prefix="xllama_sandbox_")
        
        try:
            proc = subprocess.Popen(
                [sys.executable, _SANDBOX_RUNNER],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8", errors="ignore",
                env=env,
                cwd=sandbox_cwd,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            try:
                payload_text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            except Exception as e:
                return False, f"表格数据无法安全序列化为 JSON：{e}", None
            stdout, stderr = proc.communicate(payload_text, timeout=600)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.call(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    encoding="utf-8", errors="ignore",
                )
            else:
                proc.kill()
            proc.communicate()
            return False, "代码执行超时（超过600秒），子进程已终止。", None
        except Exception as e:
            return False, f"子进程启动失败: {e}", None
        finally:
            shutil.rmtree(sandbox_cwd, ignore_errors=True)

        if not stdout.strip():
            return False, f"子进程无输出。stderr: {(stderr or '')[:2000]}", None
        try:
            res = json.loads(stdout)
        except json.JSONDecodeError:
            return False, f"子进程返回非 JSON 内容: {stdout[:2000]}", None
        if not res.get("success"):
            return False, res.get("output", "子进程执行失败"), None
        return CodeExecutor._finalize_exec_result(
            True, res.get("output", ""),
            sandbox_codec.decode_result(res.get("result")),
        )
    
# ================== 4. 消息处理中枢 =================
class MessageProcessor:

    def __init__(self, pet_instance):
        self.pet = pet_instance
        self.uploader = getattr(pet_instance, "docs_uploader", None)
        self.cache_pool = AttachmentCachePool()
        self.last_exportable = None
        self._export_candidates = []
        self._export_seq = 0
        self._turn_index = 0
        self.last_stats = None
        self.active_image_paths = []
        self._turns_since_image_access = 0

        self._compacting = False
        self._compact_failures = 0
        self._last_compact_turn = -999
        
        self.emoji_mapping = {
            "😊": "(^_^)", "😄": "(^▽^)", "😃": "(*▽*)", "😀": "(^_^)",
            "😁": "(￣▽￣)", "😆": "(>▽<)", "✨": "☆*",
            "😅": "(￣▽￣*)", "😂": "(T_T)", "🤣": "(>▽<)", "😉": "(^_-)",
            "😗": "(￣3￣)", "😙": "(￣3￣)",
            "🙂": "(^-^)", "🙃": "(-_-;)", "😇": "(^_^)", "😌": "(￣ω￣)",
            "😏": "(￣ー￣)", "😒": "(￣へ￣)",
            "💢": "(>皿<)", "💪": "(o>_<)o", "👌": "(OK)",
            "✌️": "V(＾－＾)V", "❌": "×", "✅": "√", "❗": "!",
        }
        
    _FONT_SAFE = set(
        "\u2014\u2013\u2018\u2019\u201c\u201d\u2026\u2030\u2032\u2033\u00b7"
        "\u2190\u2191\u2192\u2193"
        "\u221a\u221e\u2264\u2265\u2260\u2248\u2261\u2235\u2234\u2220\u2312"
        "\u2299\u222b\u222e\u221d\u2225\u22a5\u2208\u222a\u2229\u2211\u220f"
        "\u2606\u2605\u25cb\u25cf\u25ce\u25c7\u25c6\u25a1\u25a0"
        "\u25b3\u25b2\u25bd\u25bc"
        "\u02c7\u02c9\u02ca\u02cb\u02d9"
    )

    _RISKY_RANGES = (
        (0x0250, 0x02FF),   # IPA / 修饰字母
        (0x0300, 0x036F),   # 组合音标
        (0x0E00, 0x0E7F),   # 泰文
        (0x1D00, 0x1DBF),   # 音标
        (0x2000, 0x206F),
        (0x2190, 0x21FF),
        (0x2200, 0x22FF),
        (0x2500, 0x25FF),
        (0x2600, 0x27BF),
        (0x2B00, 0x2BFF),
        (0x2E00, 0x2E7F),   # 标点 ⸜ ⸝
        (0xFE00, 0xFE0F),
    )
    
    _GLYPH_FALLBACK = {
        "\u203f": "_", "\u25e0": "^", "\u25e1": "^", "\u25d5": "o",
        "\u2727": "*", "\u273f": "*",
        "\u2714": "\u221a", "\u2716": "\u00d7",
        "\u21c0": ">", "\u21bc": "<", "\u2038": "^", "\u2036": '"',
        "\u0e07": "o", "\u2022": "\u00b7",
        "\u2267": ">", "\u2266": "<", "\u2207": "\u25bd",
        "\u1d17": "_", "\u1d16": "^", "\u1d55": "_",
        "\u0296": "_", "\u02c3": ">", "\u02c2": "<",
        "\u2e1c": "(", "\u2e1d": ")",
        "\u02f6": '"', "\u02f5": '"',        
    }

    _PAIRED_TAG_RE = re.compile(
        r"<\s*([A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff\-]{0,31})(?:\s[^<>]*)?>"
        r"([\s\S]*?)<\s*/\s*\1\s*>",
        re.IGNORECASE,
    )
    _TAG_TOKEN_RE = re.compile(
        r"<\s*(/?)\s*\|?\s*([A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff\-]{0,31})"
        r"(\s[^<>]*?)?\s*\|?\s*>",
    )
    _MOOD_CUT_PUNCT = "，,。．.!！?？～~、；;：:…\u3000 "

    def _fit_mood(self, inner, cap):
        inner = (inner or "").strip()
        if not inner:
            return None, ""
        if len(inner) <= cap:
            return inner, ""
        cut = -1
        for i in range(min(len(inner), cap) - 1, 1, -1):
            if inner[i] in self._MOOD_CUT_PUNCT:
                cut = i
                break
        if cut >= 2:
            frag = inner[:cut].rstrip(self._MOOD_CUT_PUNCT)
            if len(frag) >= 2:
                return frag, ""
        return None, inner

    @classmethod
    def _degrade_glyph(cls, ch):
        if ch in cls._GLYPH_FALLBACK:
            return cls._GLYPH_FALLBACK[ch]
        if ch in cls._FONT_SAFE:
            return ch
        cp = ord(ch)
        for lo, hi in cls._RISKY_RANGES:
            if lo <= cp <= hi:
                return ""
        return ch
    
    def emoji_to_kaomoji(self, text: str) -> str:
        if not text:
            return text
        for emoji, kaomoji in self.emoji_mapping.items():
            text = text.replace(emoji, kaomoji)
        text = re.sub(r'[^\u0000-\uFFFF]', '', text)
        return "".join(self._degrade_glyph(ch) for ch in text)
    
    def _is_thinking_mode(self) -> bool:
        env_value = os.environ.get("XLLAMA_ENABLE_THINKING", "0").strip().lower()
        env_enabled = env_value in ("1", "true", "yes", "on")

        engine = getattr(self.pet, "llm_engine", None)
        capabilities = getattr(engine, "capabilities", {}) or {}
        supports_thinking = capabilities.get("thinking", None)

        if supports_thinking is False:
            return False

        return env_enabled
    
    _SUMMARY_SYSTEM = (
        "你是对话历史压缩器。只输出摘要正文，不要前言、不要解释、不要思考过程。"
        "严格只依据给定文本，禁止补充任何未出现的事实、数字、文件名或结论。"
    )

    def _build_summary_prompt(self, old_summary, turns_text, max_chars):
        return (
            "请把下面的历史对话压缩成简要摘要，供后续对话继续使用。\n"
            "要求：\n"
            "1. 只保留对后续对话有用的信息：用户目标与偏好、已确认的事实与结论、"
            "已做过的操作、尚未完成的事项。\n"
            "2. 只保留原文中已经出现的数字，并在括号里标注来源"
            "（工具输出／图片识读／用户提供）；原文没有的数字一律不得新增。\n"
            "3. 文件只记录「编号 + 已出现过的名称 + 做过什么」，"
            "禁止声称当前仍持有文件原文；需要细节时会重新读取。\n"
            "4. 已有摘要也要一并压缩：合并重复、删除过时和琐碎内容，不要简单追加。\n"
            "5. 纯文本分节输出，最多四节：用户目标 / 已确认事实 / 文件与操作 / 待办。\n"
            f"6. 总长度不超过 {max_chars} 字。\n\n"
            f"[已有摘要]\n{old_summary or '（无）'}\n\n"
            f"[需要合并的历史对话]\n{turns_text}\n"
        )

    # ===== 闲聊判定 =====
    _CHITCHAT_MAX_A = 80
    _CHITCHAT_MAX_U = 60

    @classmethod
    def _is_chitchat_turn(cls, turn) -> bool:
        try:
            if turn.get("tool_trace"):
                return False 
            a = str(turn.get("assistant") or "")
            u = str(turn.get("user") or "")
            if not a.strip():
                return True
            try:
                max_a = int(os.environ.get("XLLAMA_COMPACT_CHITCHAT_A", cls._CHITCHAT_MAX_A))
                max_u = int(os.environ.get("XLLAMA_COMPACT_CHITCHAT_U", cls._CHITCHAT_MAX_U))
            except Exception:
                max_a, max_u = cls._CHITCHAT_MAX_A, cls._CHITCHAT_MAX_U
            if len(a) > max_a or len(u) > max_u:
                return False
            if re.search(r"\d", a) or re.search(r"\d", u):
                return False 
            return True
        except Exception:
            return False
        
    # ===== 内联 mood 标签 =====
    _MOOD_RE_CACHE = {}
    _MOOD_ATTRS = r"(?:[ \t]+[^<>\n]*)?"

    @classmethod
    def _mood_patterns(cls):
        raw = os.environ.get(
            "XLLAMA_MOOD_TAGS", "mood,emotion,bubble,气泡,情绪,吐槽,心情")
        hit = cls._MOOD_RE_CACHE.get(raw)
        if hit is not None:
            return hit
        names = [n.strip() for n in raw.split(",") if n.strip()] or ["mood"]
        alt = "|".join(re.escape(n) for n in names)
        a = cls._MOOD_ATTRS
        pair = (
            re.compile(rf"<\s*({alt}){a}\s*>(.*?)<\s*/\s*\1{a}\s*>",
                       re.DOTALL | re.IGNORECASE),
            re.compile(rf"<\s*/?\s*(?:{alt}){a}\s*>", re.IGNORECASE),
        )
        cls._MOOD_RE_CACHE[raw] = pair
        return pair
    
    @staticmethod
    def _mood_cap() -> int:
        try:
            return max(4, int(os.environ.get("XLLAMA_MOOD_MAX_CHARS", "10")))
        except Exception:
            return 10

    def _extract_mood_tag(self, text):
        if not text or not isinstance(text, str):
            return text, None
        if os.environ.get("XLLAMA_MOOD_BUBBLE", "1").strip().lower() in ("0","false","no","off"):
            return text, None
        pat_pair, pat_mark = self._mood_patterns()
        cap = self._mood_cap()
        mood = None
        m = pat_pair.search(text)
        if m:
            inner = self.emoji_to_kaomoji((m.group(2) or "").strip()).strip()
            text = text[:m.start()] + text[m.end():]
            if inner and not re.search(r"\d|https?://|www\.|来源", inner, re.IGNORECASE):
                mood, leftover = self._fit_mood(inner, cap)
            else:
                leftover = inner
            if leftover:
                text = leftover + "\n" + text
        text = pat_mark.sub("", text)
        return text.strip(), mood

    # ===== 控制标记剥离（默认拒绝）=====
    _PROTECTED_RE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)

    _CONTROL_OPEN_TAG_RE = re.compile(
        r"(?<![A-Za-z0-9_])<\s*\|?\s*[A-Za-z_][A-Za-z0-9_]{0,31}\s*\|?\s*>"
    )
    
    @classmethod
    def _drop_faked_tool_blocks(cls, text):
        return _pg_drop_faked(text)
    
    @classmethod
    def _strip_control_tokens(cls, text, verbose=True):
        if not text or not isinstance(text, str):
            return text, False
        original = text
        found = []
        alias = _mood_alias_set()

        def _clean(seg):
            seg, n2 = FAKED_TOOL_BLOCK_RE.subn("", seg)
            seg, n3 = STRAY_TOOL_ID_RE.subn("", seg)
            seg, n4 = FAKED_TRACE_LINE_RE.subn("", seg)
            if n2 + n3 + n4:
                found.append("[protocol]")
            def _unwrap(m):
                found.append(m.group(0)[:40])
                return m.group(2)
            seg = cls._PAIRED_TAG_RE.sub(_unwrap, seg)
            def _tok(m):
                slash, name, attrs = m.group(1), m.group(2), m.group(3)
                ln = name.lower()
                token = m.group(0)
                if (ln in _PROTOCOL_NAMES or ln in alias or attrs or "|" in token
                        or slash or len(name) >= 2):
                    found.append(token)
                    return ""
                return token
            return cls._TAG_TOKEN_RE.sub(_tok, seg)

        out, pos = [], 0
        for m in cls._PROTECTED_RE.finditer(text):
            out.append(_clean(text[pos:m.start()]))
            out.append(m.group(0))
            pos = m.end()
        out.append(_clean(text[pos:]))
        result = "".join(out).strip()

        if not result and original.strip():
            result = original
            for rx in (FAKED_TOOL_BLOCK_RE, STRAY_TOOL_ID_RE, FAKED_TRACE_LINE_RE):
                result = rx.sub("", result)
            result = result.strip() or original.strip()

        if found and verbose:
            print(f"[Sanitize] 解包/剥离标记: {sorted(set(found))[:12]}")
        return result, bool(found)

    def _emit_mood_bubble(self, text, generation_id=None):
        if not text:
            return
        text = self.emoji_to_kaomoji(str(text)).strip()
        cap = self._mood_cap()
        if len(text) > cap:
            text = text[:cap]
        if not text:
            return
        if generation_id is not None:
            try:
                if not self.pet.is_generation_current(generation_id):
                    return
            except Exception:
                pass
        try:
            fn = getattr(self.pet, "queue_bubble", None)
            if callable(fn):
                fn(text)
        except Exception as e:
            print(f"[Mood] 气泡投递失败: {e}")
            
    def compact_history_if_needed(self, generation_id=None, stats=None, force=False):
        if getattr(self, "_compacting", False):
            return False
        store = getattr(self.pet, "conversation_store", None)
        engine = getattr(self.pet, "llm_engine", None)
        if store is None or engine is None or not self.pet.model_ready:
            return False
        if not hasattr(store, "snapshot_for_compaction"):
            return False

        def _alive():
            if generation_id is None:
                return True
            try:
                return self.pet.is_generation_current(generation_id)
            except Exception:
                return True

        if not _alive():
            return False

        n_ctx = get_n_ctx()
        trigger = get_compact_trigger_tokens(n_ctx, has_tools=True)
        target = min(get_compact_target_tokens(n_ctx, has_tools=True), trigger - 64)
        total = store.estimate_tokens(estimate_text_tokens)
        if total <= trigger and not force:
            return False

        try:
            cooldown = max(0, int(os.environ.get("XLLAMA_COMPACT_COOLDOWN", "3")))
        except Exception:
            cooldown = 3
        if (not force and total <= trigger * 1.6
                and self._turn_index - getattr(self, "_last_compact_turn", -999) < cooldown):
            return False

        old_summary, turns, epoch = store.snapshot_for_compaction()
        if len(turns) < 2:
            return False

        summary_cap = min(get_summary_max_tokens(), max(96, int(target * 0.5)))
        max_chars = max(80, int(summary_cap * 1.3))
        keep_recent = 1 if estimate_text_tokens(old_summary) > target * 0.5 else 2

        acc, consume = total, 0
        for t in turns:
            if acc <= target:
                break
            acc -= (estimate_text_tokens(t["user"]) + estimate_text_tokens(
                store.compose_assistant(t["assistant"], t.get("tool_trace") or [])))
            consume += 1
        consume = max(1, min(consume, len(turns) - keep_recent))
        if consume <= 0:
            return False

        prefilter = os.environ.get(
            "XLLAMA_COMPACT_PREFILTER", "1"
        ).strip().lower() not in ("0", "false", "no", "off")

        def _skip(t):
            return prefilter and self._is_chitchat_turn(t)

        def _commit_fastpath(reason):
            if not _alive():
                return False
            if store.commit_compaction(old_summary, consume, epoch):
                self._compact_failures = 0
                self._last_compact_turn = self._turn_index
                print(f"[Compact] {reason}：驱逐{consume}轮，摘要不变"
                      f"({estimate_text_tokens(old_summary)}tok)；历史 {total} → "
                      f"{store.estimate_tokens(estimate_text_tokens)}tok")
                return True
            return False

        kept = [t for t in turns[:consume] if not _skip(t)]
        skipped = consume - len(kept)
        if not kept:
            return _commit_fastpath("闲聊快路径")

        span_budget = get_max_prompt_tokens(n_ctx) - summary_cap - 512

        def _render(n):
            lines, sk = [], 0
            for i, t in enumerate(turns[:n], start=1):
                if _skip(t):
                    sk += 1
                    continue
                fl = store.turn_facts_line(t.get("tool_trace") or [])
                a = t["assistant"] + (f"（操作：{fl}）" if fl else "")
                lines.append(f"第{i}轮 用户：{t['user']}")
                lines.append(f"第{i}轮 助手：{a}")
            if sk:
                lines.append(f"[另有 {sk} 轮日常闲聊，无事实信息，不需要保留内容]")
            return "\n".join(lines)

        turns_text = _render(consume)
        while consume > 1 and estimate_text_tokens(turns_text) > span_budget:
            consume -= 1
            turns_text = _render(consume)
        kept = [t for t in turns[:consume] if not _skip(t)]
        skipped = consume - len(kept)
        if not kept:
            return _commit_fastpath("收缩后全为闲聊")

        self._compacting = True
        t0 = time.perf_counter()
        try:
            msgs = [
                {"role": "system", "content": self._SUMMARY_SYSTEM},
                {"role": "user", "content": self._build_summary_prompt(
                    old_summary, turns_text, max_chars)},
            ]
            resp = engine.generate(
                msgs, image_paths=None, tools=None, return_raw_dict=True,
                max_tokens_override=summary_cap, enable_thinking_override=False,
            )
            if not _alive():
                return False
            text = (resp or {}).get("content", "") if isinstance(resp, dict) else ""
            text = self._strip_think_tags((text or "").strip())
            if not text or text in ("（放弃思考）", "（模型未返回内容）"):
                raise ValueError("摘要为空")
            hard_cap = int(max_chars * 1.2)
            if len(text) > hard_cap:
                cut = text[:hard_cap]
                nl = cut.rfind("\n")
                if nl > hard_cap * 0.6:
                    cut = cut[:nl]
                text = cut.rstrip()
            if not store.commit_compaction(text, consume, epoch):
                return False
            self._compact_failures = 0
            self._last_compact_turn = self._turn_index
            print(f"[Compact] 合并{consume}轮(跳过闲聊{skipped}) → "
                  f"摘要{estimate_text_tokens(text)}tok(上限{summary_cap})；"
                  f"历史 {total} → {store.estimate_tokens(estimate_text_tokens)}tok；"
                  f"目标{target}；耗时{time.perf_counter() - t0:.1f}s")
            return True
        except Exception as e:
            self._compact_failures += 1
            print(f"[Compact] 第{self._compact_failures}次失败：{e}")
            if self._compact_failures >= 3 and total > trigger * 1.5 and _alive():
                n = store.drop_oldest(consume)
                print(f"[Compact] 降级普通驱逐，丢弃最旧 {n} 轮")
            return False
        finally:
            self._compacting = False
            
    # ---------- 失败提示 ----------
    def _is_vision_available(self) -> bool:
        pet = self.pet

        if not pet or not pet.model_ready:
            return False

        engine = getattr(pet, "llm_engine", None)

        if engine is None:
            return False

        mmproj = getattr(engine, "mmproj_path", None)

        return mmproj is not None and os.path.exists(mmproj)

    def _make_failure_reply(self, fail_code, entries):
        if entries and len(entries) == 1:
            meta = entries[0].get("meta") or {}
            target = meta.get("spoken_label", "文件")
        elif entries and len(entries) > 1:
            target = "文件"
        else:
            target = "内容"

        if fail_code == "timeout":
            base = f"刚才处理{target}时模型响应超时了"
        elif fail_code == "empty":
            base = f"刚才处理{target}时模型没有给出有效结果"
        elif fail_code == "model_not_ready":
            base = "我的模型好像还没准备好"
        elif fail_code == "pdf_parse":
            base = "这个PDF转成图片失败了"
        elif fail_code == "excel_parse":
            base = "这个表格读取失败了"
        elif fail_code == "txt_parse":
            base = "这个文本读取失败了"
        elif fail_code == "exception":
            base = "刚才处理时出了点意外"
        else:
            base = "刚才处理失败了"

        return f"{base}，要重试一次吗？"

    def _detect_reply_failure(self, reply):
        if reply is None:
            return "timeout"

        if reply == "（模型未加载）":
            return "model_not_ready"

        if reply == "（模型响应超时）":
            return "timeout"

        if reply in (
            "（模型无回复）",
            "（模型未返回内容）",
            "（模型未输出有效内容）",
            "（模型没有生成有效回复）",
            "（处理轮数达到上限）",
            "（代码执行失败，请检查代码）",
            "（已停止）",
        ):
            return "empty"

        return None

    # ---------- 缓存池 ----------
    def cache_attachments(self, attachments):
        if not attachments:
            return

        for att in attachments:
            if not att:
                continue

            file_no = att.get("file_no")

            if file_no in (None, 0):
                continue

            key = str(file_no)

            if self.cache_pool.has(key):
                continue

            att_type = att.get("type", "")
            normalized_type = att_type

            if normalized_type in ("txt", "pdf"):
                normalized_type = "markdown"

            scan_info = att.get("pdf_scan_info") or {}

            meta = {
                "filename": att.get("filename", ""),
                "type": normalized_type,
                "group": att.get("group", ""),
                "group_no": att.get("group_no"),
                "type_no": att.get("type_no"),
                "spoken_label": att.get("spoken_label", ""),
                "exact_label": att.get("exact_label", ""),
                "source_format": att.get("source_format", ""),
                "pdf_scan_info": scan_info,
                "doc_original_chars": att.get("doc_original_chars"),
                "doc_upload_truncated": bool(att.get("doc_upload_truncated", False)),                
            }

            if normalized_type == "markdown" and scan_info.get("has_scanned_pages"):
                base_label = meta.get("spoken_label") or "文档"
                if "扫描" not in base_label:
                    meta["spoken_label"] = f"{base_label}（含扫描页）"

            ttl = att.get("ttl_turns", 30)

            if normalized_type == "excel":
                self.cache_pool.put(key, "excel", att.get("dataframe"),
                                    meta, file_no=file_no, ttl_turns=ttl)
            elif normalized_type == "markdown":
                self.cache_pool.put(key, "markdown", att.get("content") or "",
                                    meta, file_no=file_no, ttl_turns=ttl)
            elif normalized_type == "image":
                img_path = image_ops.ensure_normalized(att.get("path"))
                self.cache_pool.put(key, "image", img_path, meta, file_no=file_no, ttl_turns=ttl)                

        print(f"[CachePool] 上传入库完成，当前缓存 {self.cache_pool.size} 个文件")

    def _prune_image_workspace(self):
        keep = set(self.active_image_paths)
        for c in self._export_candidates:
            if isinstance(c, dict) and c.get("kind") == "image" and isinstance(c.get("data"), str):
                keep.add(c["data"])
        for key in self.cache_pool.keys():
            e = self.cache_pool.get(key)
            if e and e.get("type") == "image" and isinstance(e.get("data"), str):
                keep.add(e["data"])
        image_ops.prune(keep)

    def invalidate_exports(self, reason=""):
        self.last_exportable = None
        for c in self._export_candidates:
            if isinstance(c, dict):
                c["stale"] = True
        if reason:
            print(f"[Export] 候选已标记过期: {reason}")

    def remove_files(self, file_nos):
        removed_src = set()
        for fn in file_nos or []:
            entry = self.cache_pool.get(str(fn))
            if entry and entry.get("type") == "image":
                p = entry.get("data")
                if isinstance(p, str) and p in self.active_image_paths:
                    self.active_image_paths.remove(p)
                try:
                    removed_src.add(int(fn))
                except Exception:
                    pass
            self.cache_pool.remove_by_file_no(fn)
        if removed_src:
            kept = [c for c in self._export_candidates
                    if not (isinstance(c, dict) and c.get("kind") == "image"
                            and c.get("source_no") in removed_src)]
            if self.last_exportable is not None and self.last_exportable not in kept:
                self.last_exportable = None
            self._export_candidates = kept
        self._prune_image_workspace()
        
    def _age_export_candidates(self, ttl=8):
        cur = self._turn_index
        kept = [c for c in self._export_candidates
                if isinstance(c, dict) and cur - int(c.get("turn", cur)) <= ttl]
        for c in self._export_candidates:
            if isinstance(c, dict) and c.get("kind") == "image" and c not in kept:
                p = c.get("data")
                if isinstance(p, str) and p in self.active_image_paths:
                    self.active_image_paths.remove(p)
        self._export_candidates = kept
        if self.last_exportable is not None and self.last_exportable not in kept:
           self.last_exportable = None

    def reset_session_state(self):
        self.last_exportable = None
        self._export_candidates = []
        self._export_seq = 0
        self.active_image_paths.clear()
        self._turns_since_image_access = 0
        self.cache_pool.clear()
        image_ops.clear_all()

    def clear_cache(self):
        self.reset_session_state()

    def force_clear_cache(self):
        self.reset_session_state()

    @staticmethod
    def _looks_like_table(kind, data):
        if kind == "table":
            return True
        if isinstance(data, (pd.DataFrame, pd.Series)):
            return True
        if isinstance(data, dict):
            if any(isinstance(v, (pd.DataFrame, pd.Series)) for v in data.values()):
                return True
            return any(isinstance(v, (list, tuple)) and v and isinstance(v[0], dict)
                       for v in data.values())
        if isinstance(data, (list, tuple)):
            if not data:
                return False
            if all(isinstance(x, dict) for x in data):
                return True
            if all(isinstance(x, (pd.DataFrame, pd.Series)) for x in data):
                return True
            if all(isinstance(x, (list, tuple)) for x in data):
                return len({len(x) for x in data}) == 1
            return False
        return False

    @staticmethod
    def _summarize_exportable(kind, data):
        try:
            if kind == "image" and isinstance(data, str):
                try:
                    from PIL import Image as _PIL
                    with _PIL.open(data) as im:
                        return f"图片 {im.size[0]}x{im.size[1]}（{os.path.basename(data)}）"
                except Exception:
                    return f"图片文件 {os.path.basename(data)}"
            
            if isinstance(data, pd.DataFrame):
                cols = "、".join(str(c) for c in list(data.columns)[:8])
                return f"表格 {data.shape[0]}行×{data.shape[1]}列；列名：{cols}"
            if isinstance(data, pd.Series):
                return f"序列 {len(data)}项；名称：{data.name}"
            if isinstance(data, dict):
                parts = []
                for k, v in list(data.items())[:5]:
                    if isinstance(v, pd.DataFrame):
                        parts.append(f"{k}({v.shape[0]}×{v.shape[1]})")
                    elif isinstance(v, pd.Series):
                        parts.append(f"{k}(序列{len(v)})")
                    else:
                        parts.append(f"{k}({type(v).__name__})")
                return "多表/字典：" + "、".join(parts)
            if isinstance(data, (list, tuple)):
                head = data[0] if data else None
                if isinstance(head, dict):
                    return f"记录集 {len(data)}条；字段：{'、'.join(str(k) for k in list(head)[:8])}"
                return f"列表 {len(data)}项"
            s = str(data)
            return f"文本 {len(s)}字符；开头：{s[:60]!r}"
        except Exception:
            return str(kind)

    def _register_exportable(self, kind, data, base, summary_override=None):
        entry = None
        for c in self._export_candidates:
            if not isinstance(c, dict) or c.get("kind") != kind:
                continue
            cd = c.get("data")
            if cd is data or (isinstance(cd, str) and isinstance(data, str) and cd == data):
                entry = c
                break
        if entry is None:
            self._export_seq += 1
            entry = {
                "id": self._export_seq,
                "turn": self._turn_index,
                "kind": kind,
                "data": data,
                "is_table": self._looks_like_table(kind, data),
                "summary": summary_override or self._summarize_exportable(kind, data),
            }
            self._export_candidates.append(entry)
            while len(self._export_candidates) > 5:
                dropped = self._export_candidates.pop(0)
                if isinstance(dropped, dict) and dropped.get("kind") == "image":
                    p = dropped.get("data")
                    if isinstance(p, str) and p in self.active_image_paths:
                        self.active_image_paths.remove(p)
        entry["filename_base"] = base
        entry["source_label"] = base
        if summary_override:
            entry["summary"] = summary_override
        self.last_exportable = entry
        self._prune_image_workspace()
        return entry

    # ---------- Agent 核心 ----------
    def _record_tool_result(self, raw_result, output):
        if raw_result is None and not output:
            return

        if raw_result is not None:
            if isinstance(raw_result, (pd.DataFrame, pd.Series)):
                kind, data = "table", raw_result
            elif isinstance(raw_result, (dict, list)):
                kind, data = "auto_struct", raw_result
            else:
                kind, data = "text", str(raw_result)
        else:
            kind, data = "text", output

        self._register_exportable(kind, data, "计算结果")

    def _safe_append_history_agent(self, u_msg, a_msg, generation_id, tool_trace=None):
        if generation_id is not None and not self.pet.is_generation_current(generation_id):
            return
        self.pet.conversation_store.append_turn(
            user=u_msg,
            assistant=a_msg,
            tool_trace=tool_trace or [],
        )
        
    def _reply_agent_mode(self, user_msg, file_nos, entries, generation_id=None, stream_callback=None, stats=None):
        if not self.pet.model_ready or not self.pet.llm_engine:
            if getattr(self.pet, "model_loading", False):
                return "咦？我的脑子呢？", None

            fallback = getattr(self.pet, "_fallback_reply", None)

            if fallback:
                return fallback(user_msg), None

            return "（模型未加载）", None

        self._turns_since_image_access += 1
        self._turn_index += 1
        self._last_user_msg = user_msg or ""
        if self._turns_since_image_access > 6 and self.active_image_paths:
            print(f"[MessageProcessor] 清理过期活动图片：{len(self.active_image_paths)} 张")
            self.active_image_paths.clear()
            self._turns_since_image_access = 0
            self._prune_image_workspace()
            
        # ===== 提取请求中的图片路径 =====
        image_paths = []

        supports_fc = self.pet.llm_engine.supports_function_calling()
        thinking_mode = self._is_thinking_mode()
        from prompt import (
            get_tool_agent_system_prompt,
            get_legacy_code_agent_system_prompt,
            get_system_date_line,
        )
        # ===== 联网搜索开关与白名单来源 =====
        web_search_enabled = False
        web_search_source_names = ""
        if supports_fc:
            try:
                from internet_settings import InternetSettings
                _internet = InternetSettings.get_instance()
                if _internet.is_enabled and (
                    _internet.tavily_enabled or bool(_internet.enabled_sources())
                ):
                    web_search_enabled = True
                    web_search_source_names = _internet.enabled_source_names()
            except Exception as e:
                print(f"[MessageProcessor] 读取联网设置失败: {e}")
                web_search_enabled = False
        if supports_fc:
            system_prompt = get_tool_agent_system_prompt(
                thinking_mode=thinking_mode,
                web_search_enabled=web_search_enabled
            )
        else:
            system_prompt = get_legacy_code_agent_system_prompt(
                thinking_mode=thinking_mode
            )
        system_prompt = system_prompt + "\n" + get_system_date_line()            

        # ===== index_hint =====
        index_hint = ""

        if self.cache_pool.size > 0:
            excel_entries = []
            total_markdown = 0
            total_image = 0

            focus_set = set(file_nos) if file_nos else set()
            has_focus = len(focus_set) > 0

            raw_desc_items = []

            for key in self.cache_pool.keys():
                entry = self.cache_pool.get(key)

                if not entry:
                    continue

                ftype = entry.get("type")
                meta = entry.get("meta") or {}
                fname = meta.get("filename", "") or key
                file_no = entry.get("file_no", "?")
                is_focus = (not has_focus) or (file_no in focus_set)

                read_status = entry.get("read_status", "unread")
                status_map = {
                    "unread": "[未读取]",
                    "read": "[已读取]",
                    "mounted": "[已挂载]",
                }
                status_label = status_map.get(read_status, "[未读取]")

                if ftype == "excel":
                    excel_entries.append((entry, is_focus, status_label))

                elif ftype == "markdown":
                    total_markdown += 1
                    if supports_fc:
                        spoken_label = meta.get("spoken_label") or "文档"
                        disclosed = bool(entry.get("filename_disclosed", True))

                        scan_info = meta.get("pdf_scan_info") or {}
                        scan_note = ""

                        if scan_info.get("has_scanned_pages"):
                            pages = scan_info.get("scanned_pages") or []
                            count = int(scan_info.get("scanned_page_count") or len(pages))

                            if pages:
                                pages_text = "、".join(str(p) for p in pages[:10])
                                if count > len(pages) or scan_info.get("scanned_pages_truncated"):
                                    scan_note = f" [含扫描页：第{pages_text}等共{count}页]"
                                else:
                                    scan_note = f" [含扫描页：第{pages_text}页]"
                            else:
                                scan_note = f" [含扫描页：共{count}页]" if count else " [含扫描页]"

                            scan_note += (
                                " 扫描页文本无效；当前未接入视觉提取，"
                                "禁止描述这些页内容。"
                            )

                        if disclosed:
                            desc = (
                                f"- {file_no}号文件 ({fname}) {status_label} [{spoken_label}]，"
                                f"可通过 read_cached_file(file_no={file_no}) 读取内容"
                                f"{scan_note}"
                            )
                        else:
                            desc = (
                                f"- 文件{file_no}（{spoken_label}）{status_label}，"
                                f"可通过 read_cached_file(file_no={file_no}) 读取内容"
                                f"{scan_note}"
                            )

                        raw_desc_items.append((is_focus, desc))

                elif ftype == "image":
                    total_image += 1
                    if supports_fc:
                        spoken_label = meta.get("spoken_label", fname)
                        vision_ok = self._is_vision_available()

                        if not vision_ok:
                            desc = (
                                f"- 文件{file_no}（{spoken_label}）[不可用]："
                                f"当前视觉模块不可用，禁止声称能看到图片。"
                            )
                        else:
                            img_path = entry.get("data")
                            size_note = ""
                            try:
                                from PIL import Image as _PILSize
                                with _PILSize.open(img_path) as _im:
                                    size_note = (f" 画布 {_im.size[0]}x{_im.size[1]} 像素"
                                                 f"（仅供字号参考；坐标一律 0-1000 归一化）。")
                            except Exception:
                                size_note = ""
                            is_active = (
                                isinstance(img_path, str)
                                and img_path in self.active_image_paths
                            )
                            if is_active:
                                desc = (
                                    f"- 文件{file_no}（{spoken_label}）[已注入]：{size_note}"
                                    f"该图片已在当前视觉输入中，可直接基于图片内容回答，"
                                    f"不要重复调用 view_cached_image。"
                                )
                            else:
                                desc = (
                                    f"- 文件{file_no}（{spoken_label}）[未注入]：{size_note}"
                                   f"当前主对话没有看到该图片。"
                                    f"如果用户询问图片内容，必须调用 view_cached_image(file_no={file_no})。"
                                    f"调用成功后，该图片会进入下一轮视觉输入；当前轮禁止描述图片内容。"
                                )

                        raw_desc_items.append((is_focus, desc))

            total_excel = len(excel_entries)

            if supports_fc:
                for i, (entry, is_focus, status_label) in enumerate(excel_entries):
                    var_name = "df" if total_excel == 1 else f"df{i + 1}"
                    desc = self._describe_excel_entry(entry, var_name, status_label)
                    raw_desc_items.append((is_focus, desc))

                if total_excel > 1:
                    raw_desc_items.append((
                        True,
                        "- 所有表格还可通过 `dfs` 列表访问：dfs[0], dfs[1], …（顺序与 df1, df2, … 一一对应）"
                    ))

                raw_desc_items.sort(key=lambda x: not x[0])
                var_desc_lines = [item[1] for item in raw_desc_items]

                fact_statement = (
                    "[环境与规则]：\n"
                    "- 文件编号 = 上传顺序。文件正文只能通过工具获取。\n"
                    "- 标记为 [未读取] 的文件，上下文中不存在该文件的任何实质内容。\n"
                    "- 标记为 [未注入] 的图片，图片不在视觉输入里。view_cached_image(file_no=N) 使它进入下一轮；"
                    "调用成功后，下一轮才能基于图片回答。\n"
                    "- 标记为 [已注入] 的图片已在当前视觉输入中，可直接回答，无需再次 view_cached_image。\n"
                    "- 标记为 [已挂载] 的表格数据已在 df/dfs 中，必须调用 execute_python_code 进行计算。\n"
                    "- 标记为 [已读取] 只表示该文件曾经被读取过，不代表当前上下文仍保留原文。"
                    "若用户追问 [已读取] 文件的细节，可调用 read_cached_file(file_no=N)，允许重复调用；返回会告知总页数和续读方式。\n"
                    "- 标记为 [含扫描页] 的文档，只能通过视觉模块提取内容。\n"
                    "- 未读取文档的真实文件名不可见，禁止猜测文档内容。\n"
                    "- 取证不足可以直接说明。\n"
                )
                index_hint = (
                    fact_statement
                    + "[当前缓存池文件清单（仅供需要时查阅）：\n"
                    + "\n".join(var_desc_lines) + "\n]\n\n"
                )

            else:
                legacy_lines = []

                for i, (entry, is_focus, status_label) in enumerate(excel_entries):
                    var_name = "df" if total_excel == 1 else f"df{i + 1}"
                    meta = entry.get("meta") or {}
                    label = meta.get("spoken_label", "表格")
                    file_no = entry.get("file_no", "?")
                    fname = meta.get("filename", "")

                    legacy_lines.append(
                        f"- {file_no}号文件 ({fname}) [{label}] 已挂载为 {var_name}"
                    )

                if total_excel > 1:
                    legacy_lines.append("- 所有表格还可通过 `dfs` 列表访问：dfs[0], dfs[1], …")

                if total_markdown > 0:
                    legacy_lines.append(f"- 当前有 {total_markdown} 个文档。")

                if total_image > 0:
                    legacy_lines.append(
                        f"- 当前有 {total_image} 个图片，但旧模式不支持按需查看图片，禁止声称看到图片内容。"
                    )

                index_hint = (
                    "[当前为旧模式：不支持工具调用]\n"
                    "- 文件编号代表上传顺序，编号越小上传越早。\n"
                    "- 需要计算表格时，输出一个 ```python 代码块。\n"
                    "- 代码只能使用 df / df1 / df2 / dfs 变量，禁止 import。\n"
                )

                if legacy_lines:
                    index_hint += "\n".join(legacy_lines) + "\n\n"
                else:
                    index_hint += "\n"

        active_image_count = 0
        if supports_fc and self.active_image_paths and self._is_vision_available():
            active_image_count = len(self.active_image_paths)

        try:
            facts = self.pet.conversation_store.recent_operation_facts()
            if facts:
                index_hint = (index_hint + "\n" + facts) if index_hint else facts
        except Exception:
            pass
        
        aug_msg = index_hint + user_msg
        messages = self._build_messages_with_history(
            aug_msg,
            system_override=system_prompt,
            image_count=active_image_count,
            has_tools=supports_fc,
        )
        image_anchor_index = len(messages) - 1

        tools = None
        final_reply = None
        raw_result = None
        output = ""
        used_fc = False
        tool_trace = []

        if supports_fc:
            from tools import (
                ToolLoopDriver,
                get_execute_code_tool_schema,
                get_list_files_tool_schema,
                get_read_file_tool_schema,
                get_export_result_tool_schema,
                get_view_image_tool_schema,
                get_web_search_tool_schema,
                get_read_web_article_tool_schema,
                get_image_operate_tool_schema,
                get_current_time_tool_schema,
            )

            tools = [
                get_execute_code_tool_schema(),
                get_list_files_tool_schema(),
                get_read_file_tool_schema(),
                get_export_result_tool_schema(),
                get_view_image_tool_schema(),
                get_image_operate_tool_schema(),
                get_current_time_tool_schema(),
            ]

            if web_search_enabled:
                tools.append(get_web_search_tool_schema(web_search_source_names))
                tools.append(get_read_web_article_tool_schema())

            try:
                tool_max_loops = max(1, int(os.environ.get("XLLAMA_TOOL_MAX_LOOPS", "12")))
            except Exception:
                tool_max_loops = 12

            save_requested = bool(re.search(
                r"保存|导出|存到|存成|存为|存一份|另存|落盘|存桌?面", user_msg or ""))

            driver = ToolLoopDriver(self.pet)
            _res = driver.run(
                messages, tools, cache_pool=self.cache_pool,
                max_loops=tool_max_loops, generation_id=generation_id,
                message_processor=self, stats=stats, image_paths=[],
                image_anchor_index=image_anchor_index,
                save_requested=save_requested,
            )
            if not isinstance(_res, tuple) or len(_res) != 5:
                _res = ("（处理轮数达到上限）", None, "", False, [])
            final_reply, raw_result, output, used_fc, tool_trace = _res
        else:
            from legacy_tools import LegacyCodeBlockDriver

            legacy_driver = LegacyCodeBlockDriver(self.pet)

            final_reply, raw_result, output, used_fc, _ = legacy_driver.run(
                messages, cache_pool=self.cache_pool,
                max_loops=3, generation_id=generation_id,
                message_processor=self, stats=stats, image_paths=[],
            )

        # ============ 防幻觉拦截  ============
        if (supports_fc and not used_fc and web_search_enabled
                and final_reply and isinstance(final_reply, str)):
            current_year = time.localtime().tm_year
            fact_patterns = [
                rf"(?:{current_year}|{current_year - 1})\s*年",
                r"\d{1,2}\s*月\s*\d{1,2}\s*日",
            ]

            _date_line = get_system_date_line()

            def _has_unverified_fact(text):
                for p in fact_patterns:
                    for m in re.finditer(p, text):
                        token = m.group(0)
                        if (token not in user_msg and token not in index_hint
                                and token not in _date_line):
                            return True
                return False
        
            has_specific_date = _has_unverified_fact(final_reply)
            has_quote_source = ("来源：" in final_reply or "来源:" in final_reply
                                or "http://" in final_reply or "https://" in final_reply)

            if has_specific_date or has_quote_source:
                print("[MessageProcessor] 检测到未验证的时效性事实，强制重试并调用 web_search")
                reflect_messages = messages + [
                    {"role": "assistant", "content": final_reply},
                    {"role": "user", "content": (
                        "[系统校验] 你的回复包含具体的时效性事实（年份/日期/来源），"
                        "但本轮没有调用任何工具。\n"
                        "现在必须调用 web_search 验证这些信息，禁止基于记忆作答。"
                        "搜索后，若结果与你的记忆冲突，以搜索结果为准。"
                    )},
                ]
                from tools import ToolLoopDriver
                
                driver = ToolLoopDriver(self.pet)
                _res = driver.run(
                    reflect_messages, tools,
                    cache_pool=self.cache_pool,
                    max_loops=6,
                    generation_id=generation_id,
                    message_processor=self,
                    stats=stats,
                   image_paths=[],
                    image_anchor_index=image_anchor_index,
                    save_requested=save_requested,
                )
                if not isinstance(_res, tuple) or len(_res) != 5:
                    _res = ("（处理轮数达到上限）", None, "", False, [])
                retry_reply, raw_result, output, retry_used_fc, retry_trace = _res
                if retry_reply and retry_used_fc:
                    final_reply = retry_reply
                    used_fc = True
                    tool_trace = retry_trace
                    
        # ==================================================
        final_reply, faked_dropped = self._drop_faked_tool_blocks(final_reply)
        if faked_dropped:
            print("[Sanitize] 移除正文中模拟的工具返回块")
            
        final_reply, mood_text = self._extract_mood_tag(final_reply)
        final_reply, ctrl_stripped = self._strip_control_tokens(final_reply)
        if mood_text and not (final_reply or "").strip():
            final_reply = mood_text
        final_reply = self.emoji_to_kaomoji(final_reply)
        if mood_text:
            self._emit_mood_bubble(mood_text, generation_id)
        fail_code = self._detect_reply_failure(final_reply)
        
        if fail_code:
            failure_msg = self._make_failure_reply(fail_code, entries)
            self._safe_append_history_agent(
                user_msg, final_reply, generation_id, tool_trace=tool_trace
            )
            return final_reply, fail_code

        self._safe_append_history_agent(
            user_msg, final_reply, generation_id, tool_trace=tool_trace
        )
        
        has_substantive_result = (raw_result is not None) or bool(output)

        if has_substantive_result:
            base = "计算结果"

            if entries:
                if len(entries) == 1:
                    meta = entries[0].get("meta") or {}
                    filename = meta.get("filename", "")
                    base = os.path.splitext(filename)[0] if filename else "文件结果"
                else:
                    base = "文件处理结果"

            if raw_result is not None:
                if isinstance(raw_result, (pd.DataFrame, pd.Series)):
                    kind, data = "table", raw_result
                elif isinstance(raw_result, (dict, list)):
                    kind, data = "auto_struct", raw_result
                else:
                    kind, data = "text", str(raw_result)
            else:
                kind, data = "text", output

            self._register_exportable(kind, data, base)
                        
        elif not self.last_exportable and final_reply:
            _chat_cand = self._register_exportable("text", final_reply, "对话记录")
            _chat_cand["chat_record"] = True
            
        if stats is not None:
            stats.finish()
        if stream_callback and final_reply:
            chunk_size = 8

            for i in range(0, len(final_reply), chunk_size):
                if generation_id is not None and not self.pet.is_generation_current(generation_id):
                    break

                try:
                    stream_callback(final_reply[i:i + chunk_size])
                except Exception:
                    pass

                time.sleep(0.04)

        return final_reply, None

    @staticmethod
    def _strip_think_tags(text: str) -> str:
        if not text or not isinstance(text, str):
            return text

        text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<think>.*$', '', text, flags=re.DOTALL | re.IGNORECASE)

        return text.strip()

    # ---------- 主入口 ----------
    def get_reply(self, user_msg: str, file_nos=None, generation_id=None, stream_callback=None) -> str:
        file_nos = file_nos or []
        stats = ResponseStats()
        self.last_stats = stats
        entries = []
        for fn in file_nos:
            entry = self.cache_pool.get(str(fn))
            if entry is not None:
                entries.append(entry)
        try:
            final_reply, fail_code = self._reply_agent_mode(
                user_msg, file_nos, entries,
                generation_id=generation_id, stream_callback=stream_callback, stats=stats
            )
            if fail_code:
                stats.finish()
                return self.emoji_to_kaomoji(self._make_failure_reply(fail_code, entries))
            if not final_reply:
                final_reply = "（模型没有生成有效回复）"
            final_reply = self._strip_think_tags(final_reply)
            final_reply = TextUtils.clean_math_delimiters(final_reply)
            try:
                if os.environ.get("XLLAMA_COMPACT_MODE", "post").strip().lower() == "sync":
                    self.compact_history_if_needed(generation_id=generation_id, stats=None)
            except Exception as e:
                print(f"[Compact] 压缩钩子异常: {e}")
            stats.finish()
            return final_reply
        finally:
            try:
                self.cache_pool.tick()
                self._age_export_candidates()
                self._prune_image_workspace()
            except Exception as e:
                print(f"[Lifecycle] 轮末清理异常: {e}")
            
    # ---------- 辅助：构建带历史的 messages ----------
    def _build_messages_with_history(self, user_msg, system_override=None, image_count=0, has_tools=False):
        system = system_override or getattr(self.pet, "system_prompt", "")
        user_content = user_msg
        n_ctx = get_n_ctx()
        max_prompt_tokens = get_max_prompt_tokens(n_ctx)
        max_prompt_tokens = max(
            256,
            max_prompt_tokens - get_prompt_overhead(has_tools=has_tools, n_ctx=n_ctx),
        )
        return self.pet.conversation_store.build_api_messages(
            system=system,
            user_content=user_content,
            estimate_fn=estimate_text_tokens,
            max_prompt_tokens=max_prompt_tokens,
            image_tokens=image_count * get_image_token_cost(),
        )
    
    def _describe_excel_entry(self, entry, var_name: str, status_label: str) -> str:
        meta = entry.get("meta") or {}
        label = meta.get("spoken_label", "表格")
        filename = meta.get("filename", "")
        file_no = entry.get("file_no", "?")
        df = entry.get("data")

        if df is None or not hasattr(df, "columns"):
            return f"- {file_no}号文件 ({filename}) {status_label} [{label}] → 变量 `{var_name}`（DataFrame，数据为空）"

        try:
            shape = df.shape
            dtypes_str = ", ".join(f"{c}({df[c].dtype})" for c in df.columns)

            return (
                f"- {file_no}号文件 ({filename}) {status_label} [{label}] → 变量 `{var_name}` (pandas DataFrame)\n"
                f"    结构：{shape[0]} 行 × {shape[1]} 列\n"
                f"    列名及类型：{dtypes_str}"
            )

        except Exception:
            cols = [str(c) for c in df.columns]
            return f"- {file_no}号文件 ({filename}) {status_label} [{label}] → 变量 `{var_name}` (pandas DataFrame)，列名：{cols}"

    def _run_image_ops(self, file_no: int, ops: list):
        entry = self.cache_pool.get(str(file_no))
        if entry is None:
            return False, None, f"缓存池找不到 file_no={file_no}"
        if entry.get("type") != "image":
            return False, None, f"file_no={file_no} 不是图片文件"
        res = image_ops.execute_image_ops(entry.get("data"), ops)
        if not res.get("ok"):
            return False, None, res.get("error", "图片操作失败")
        result_path = res["result_path"]
        cand = self._register_exportable(
            kind="image", data=result_path, base="编辑后的图片",
            summary_override=f"编辑后图片 {res['width']}x{res['height']}（源文件{file_no}）",
        )
        cand["source_no"] = int(file_no)
        log = (f"原画布 {res['origin_size'][0]}x{res['origin_size'][1]} → "
               f"结果画布 {res['width']}x{res['height']}；{res['log']}")
        return True, {"result_path": result_path, "candidate_id": cand["id"],
                      "width": res["width"], "height": res["height"],
                      "origin_size": res["origin_size"]}, log
