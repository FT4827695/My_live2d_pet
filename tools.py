# -*- coding: utf-8 -*-

import json
import os
import time
import re
import image_ops
import math
from services import CodeExecutor
from protocol_guard import PROTOCOL_LEAK_RE as _PROTOCOL_LEAK_RE

import tempfile

# ==================== 1. 工具 Schema 定义 ====================

def get_execute_code_tool_schema():
    return {
        "type": "function",
        "function": {
            "name": "execute_python_code",
            "strict": True,
            "description": (
                "执行 Python 代码进行精确计算。"
                "当缓存池中存在表格时，环境内置 pd, np, math, re, json, datetime, collections, itertools, statistics。"
                "以及 df（单表）/ df1, df2, dfs（多表）变量，可直接使用。禁止使用 import 语句。"
                "表格文件名和列名仅用于定位与写代码，禁止据此推断数据内容。"
                "所有数值、统计、筛选、排名、汇总结论必须来自代码输出。"
                "结果赋值给 result 变量或用 print() 输出。"
                "如果用户需要保存/导出结果，必须将 DataFrame 赋值给 result 变量，"
                "不要仅用 print() 输出。"
                "仅在用户只需要查看而不需要保存时才使用 print()。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "minLength": 1,
                        "description": "要执行的纯 Python 代码，不要包含 ```python 标记。"
                    }
                },
                "required": ["code"],
                "additionalProperties": False
            }
        }
    }


def get_list_files_tool_schema():
    return {
        "type": "function",
        "function": {
            "name": "list_cached_files",
            "strict": True,
            "description": (
                "列出当前缓存池中的文件编号、可见名称、类型和状态。"
                "未读取文档不会返回真实文件名。"
                "该工具仅返回文件清单，不是文件内容来源。"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False
            }
        }
    }


def get_read_file_tool_schema():
    return {
        "type": "function",
        "function": {
            "name": "read_cached_file",
            "strict": True,
            "description": (
                "读取指定编号的文档内容。"
                "图片不能通过此工具读取。"
                "未读取文档没有内容，禁止根据用户描述猜测内容。"
                "读取成功后，才会披露真实文件名。"
                "获取文件内容的唯一可靠途径，回答追问时可再次调用此工具。"
                "表格可通过此工具查看结构，但表格名和列名仅用于定位，不能代替代码计算。"
                "文档较长时会分页返回，返回信息会说明总页数与续读方式。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_no": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "要读取的文件编号，必须是正整数。"
                    },
                    "page": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "可选，文档页码，从1开始。不传时：能一次读完则返回全文，"
                            "否则返回第1页。续读时按返回信息里给出的页码传入。"
                        )
                    }
                },
                "required": ["file_no"],
                "additionalProperties": False
            }
        }
    }

def get_view_image_tool_schema():
    return {
        "type": "function",
        "function": {
            "name": "view_cached_image",
            "strict": True,
            "description": (
                "请求查看缓存池中的图片。"
                "调用成功后，该图片会加入下一轮主模型的视觉输入。"
                "当前轮仍不能声称已经看到图片；必须在下一轮基于图片内容回答。"
                "如果用户询问图片内容，优先调用此工具，而不是猜测。"
                "如果不确定图片编号，先调用 list_cached_files。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_no": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "要查看的图片文件编号，必须是正整数。"
                    }
                },
                "required": ["file_no"],
                "additionalProperties": False
            }
        }
    }

def get_export_result_tool_schema():
    return {
        "type": "function",
        "function": {
            "name": "export_result",
            "strict": True,
            "description": (
                "将分析/计算/图片编辑得到的结果保存为本地文件（保存到桌面）。"
                "仅当用户明确要求保存、导出时调用，未明确指定文件格式时，传 format='auto' 或不传 format。"
                "默认导出本轮最新结果；跨轮保存历史结果必须显式传 result_id。"
                "相同内容自动去重，同一轮重复调用不会重复落盘，保存成功后无需再次调用。"
                "工具返回导出内容概览与存储层校验结果。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "format": {"type": "string",
                               "enum": ["auto", "txt", "csv", "json", "excel"],
                               "description": "保存格式。auto 表示根据结果类型自动选择。"},
                    "result_id": {"type": "integer", "minimum": 1,
                                  "description": "可选。指定要导出的结果编号；跨轮保存历史结果时必传。"},
                    "force_new": {"type": "boolean",
                                  "description": "可选。仅当用户明确要求『再存一份/重新生成新文件』时传 true；默认 false。"},
                },
                "required": [],
                "additionalProperties": False
            }
        }
    }

def get_web_search_tool_schema(source_names: str):
    return {
        "type": "function",
        "function": {
            "name": "web_search",
            "strict": True,
            "description": (
                "在指定的白名单网站中搜索时效性信息或你不确定的事实。"
                f"当前允许搜索的来源仅限：{source_names}。禁止搜索白名单以外的网站。"
                "仅当问题涉及实时资讯、知识截止后的事实、或用户明确要求联网查证时才调用；"
                "本地文件分析、数值计算禁止使用本工具。"
                "返回带编号的结果摘要列表；如需某条结果的正文，再调用 read_web_article。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 100,
                        "description": "搜索关键词，简洁准确，必要时使用中文。"
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 8,
                        "description": "每个来源返回的最大结果数，默认3。"
                    }
                },
                "required": ["query"],
                "additionalProperties": False
            }
        }
    }


def get_read_web_article_tool_schema():
    return {
        "type": "function",
        "function": {
            "name": "read_web_article",
            "strict": True,
            "description": (
                "读取 web_search 返回的某条结果的正文内容。"
                "参数 identifier 传入搜索结果中的 ID（如 wiki_zh_3），"
                "或白名单域名内的完整链接。"
                "仅当摘要不足以回答问题时才调用；禁止用于白名单以外的网址。"
                "部分动态渲染来源（如百度百科、知乎）不支持读取正文，"
                "此时应依据摘要作答，不要重复尝试。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "identifier": {
                        "type": "string",
                        "minLength": 1,
                        "description": "web_search 结果中的引用 ID，或白名单域名内的 http/https 链接。"
                    }
                },
                "required": ["identifier"],
                "additionalProperties": False
            }
        }
    }

def get_image_operate_tool_schema():
    return {
        "type": "function",
        "function": {
            "name": "image_operate",
            "strict": True,
            "description": (
                "对已经通过 view_cached_image 查看的图片执行编辑，系统在主进程受信执行器中处理，禁止手写 PIL 代码。\n"
                "坐标协议：box/xy 一律使用 0-1000 归一化刻度（语义等同 bbox_2d），"
                "左上原点，x 向右 y 向下，相对当前画布。"
                "禁止输出像素坐标，禁止输出 coord_space 字段。"
                "视觉判断的精确值无需取整到 10 或 100 的倍数，禁止为保险取 0 或 1000。\n"
                "ops 按顺序执行；每次调用都从原图重新开始（修正=调整坐标重新调用，不是在上一结果上叠加）。\n"
                "rotate: {op:'rotate',angle:数字(正数=顺时针),expand:bool(默认true,扩展画布防裁切)}\n"
                "crop: {op:'crop',box:[x1,y1,x2,y2]} 裁剪后后续坐标相对新画布\n"
                "draw_rect: {op:'draw_rect',box:[x1,y1,x2,y2],outline:'red',width:3}\n"
                "draw_text: {op:'draw_text',xy:[x,y],text:'文字',fill:'red',size:24,"
                "anchor:'tl/tm/tr/ml/mm/mr/bl/bm/br'(默认tl)} 系统自动测量文本、溢出自动缩字号并保证可见。\n"
                "返回结果编号与新旧画布尺寸；结果图注入下一轮供自检，确认后 export_result(result_id=编号) 保存。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_no": {"type": "integer", "minimum": 1,
                                "description": "要处理的缓存图片编号。必须先调用 view_cached_image 查看。"},
                    "ops": {
                        "type": "array",
                        "minItems": 1,
                        "description": "图片操作序列，按顺序执行。所有 box/xy 均为 0-1000 刻度。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "op": {"type": "string",
                                       "enum": ["rotate", "crop", "draw_rect", "draw_text"]},
                                "box": {"type": "array",
                                        "items": {"type": "number"},
                                        "minItems": 4, "maxItems": 4,
                                        "description": "crop/draw_rect 必填，[x1,y1,x2,y2]"},
                                "xy": {"type": "array",
                                       "items": {"type": "number"},
                                       "minItems": 2, "maxItems": 2,
                                       "description": "draw_text 必填，[x,y]"},
                                "angle": {"type": "number",
                                          "description": "rotate 必填，正数=顺时针"},
                                "expand": {"type": "boolean"},
                                "outline": {"type": "string"},
                                "width": {"type": "integer", "minimum": 1},
                                "text": {"type": "string"},
                                "fill": {"type": "string"},
                                "size": {"type": "integer", "minimum": 8},
                                "anchor": {"type": "string",
                                           "enum": ["tl", "tm", "tr", "ml", "mm",
                                                    "mr", "bl", "bm", "br"]},
                            },
                            "required": ["op"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["file_no", "ops"],
                "additionalProperties": False
            }
        }
    }

# ==================== 2. Tool Loop 驱动器 ====================
class ToolLoopDriver:

    MAX_ACTIVE_IMAGES = 10
    
    _SUCCESS_BODY_FORMATTERS = {
        "list_cached_files": lambda data: (
            f"当前缓存池文件列表：\n"
            f"{json.dumps(data, ensure_ascii=False)}"
        ),
        "execute_python_code": lambda data: f"代码输出结果：\n{data}",
        "web_search": lambda data: f"联网搜索结果：\n{data}",
        "read_web_article": lambda data: f"网页正文内容：\n{data}",
    }

    def __init__(self, pet_instance):
        self.pet = pet_instance

    @staticmethod
    def _normalize_file_no(value):
        if isinstance(value, bool):
            return None, "参数 'file_no' 必须是正整数，不能是布尔值。"

        if isinstance(value, int):
            file_no = value

        elif isinstance(value, float):
            if value.is_integer():
                file_no = int(value)
            else:
                return None, f"参数 'file_no' 必须是正整数，当前值为 {value}。"

        elif isinstance(value, str):
            s = value.strip()

            if s.isdigit():
                file_no = int(s)
            else:
                try:
                    f = float(s)
                except (ValueError, TypeError):
                    return None, f"参数 'file_no' 必须是正整数，当前值为 '{value}'。"

                if f.is_integer():
                    file_no = int(f)
                else:
                    return None, f"参数 'file_no' 必须是正整数，当前值为 '{value}'。"

        else:
            return None, f"参数 'file_no' 必须是正整数，当前类型为 {type(value).__name__}。"

        if file_no < 1:
            return None, f"参数 'file_no' 必须大于等于 1，当前值为 {file_no}。"

        return file_no, None

    @staticmethod
    def _normalize_page(value):
        if isinstance(value, bool):
            return None, "参数 'page' 必须是正整数，不能是布尔值。"
        if isinstance(value, int):
            page = value
        elif isinstance(value, float):
            if value.is_integer():
                page = int(value)
            else:
                return None, f"参数 'page' 必须是正整数，当前值为 {value}。"
        elif isinstance(value, str):
            s = value.strip()
            if s.isdigit():
                page = int(s)
            else:
                try:
                    f = float(s)
                except (ValueError, TypeError):
                    return None, f"参数 'page' 必须是正整数，当前值为 '{value}'。"
                if f.is_integer():
                    page = int(f)
                else:
                    return None, f"参数 'page' 必须是正整数，当前值为 '{value}'。"
        else:
            return None, f"参数 'page' 必须是正整数，当前类型为 {type(value).__name__}。"
        if page < 1:
            return None, f"参数 'page' 必须大于等于 1，当前值为 {page}。"
        return page, None

    _IMG_OPS = ("rotate", "crop", "draw_rect", "draw_text")
    _IMG_ANCHORS = ("tl", "tm", "tr", "ml", "mm", "mr", "bl", "bm", "br")

    @staticmethod
    def _img_nums(value, n):
        if not isinstance(value, (list, tuple)) or len(value) != n:
            return None, f"必须是 {n} 元数组"
        out = []
        for v in value:
            if isinstance(v, bool):
                return None, "元素必须是数字，不能是布尔值"
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None, f"元素必须是数字，当前 {v!r}"
            if not math.isfinite(f):
                return None, "元素必须是有限数字"
            out.append(f)
        return out, None

    @staticmethod
    def _img_norm_range(nums, op, field):
        if max(nums) > 1020 or min(nums) < -20:
            return (f"{op} 的 {field} 超出 0-1000 归一化范围: {nums}；"
                    f"必须相对当前画布使用 0-1000 刻度，禁止填像素值")
        return None

    @staticmethod
    def _img_opt_int(item, key, op, minimum):
        if key not in item or item[key] is None:
            return None
        v = item[key]
        if isinstance(v, bool):
            return f"{op} 的 {key} 必须是整数"
        try:
            iv = int(float(v))
        except (TypeError, ValueError):
            return f"{op} 的 {key} 必须是整数，当前 {v!r}"
        item[key] = max(minimum, iv)
        return None
    
    def _validate_tool_args(self, func_name, args_str):
        try:
            args = json.loads(args_str) if args_str else {}
        except json.JSONDecodeError as e:
            return None, f"JSON 解析失败: {str(e)}。请确保 arguments 是合法的 JSON 格式，不要包含多余的解释文字或注释。"

        if not isinstance(args, dict):
            return None, "参数必须是 JSON 对象 (object)。"

        if func_name == "execute_python_code":
            code = args.get("code")

            if not isinstance(code, str) or not code.strip():
                return None, "缺少必填参数 'code'，或 'code' 为空字符串。"

            code = code.strip()

            if code.startswith("```python"):
                code = code[9:]
            elif code.startswith("```"):
                code = code[3:]

            if code.endswith("```"):
                code = code[:-3]

            args["code"] = code.strip()
            return args, None

        elif func_name == "list_cached_files":
            return {}, None

        elif func_name == "read_cached_file":
            file_no = args.get("file_no")
            if file_no is None:
                return None, "缺少必填参数 'file_no'。"
            file_no, err = ToolLoopDriver._normalize_file_no(file_no)
            if err is not None:
                return None, err
            normalized = {"file_no": file_no}
            page = args.get("page")
            if page is not None:
                page, page_err = ToolLoopDriver._normalize_page(page)
                if page_err is not None:
                    return None, page_err
                normalized["page"] = page
            return normalized, None
        
        elif func_name == "view_cached_image":
            file_no = args.get("file_no")
            if file_no is None:
                return None, "缺少必填参数 'file_no'。"
            file_no, err = ToolLoopDriver._normalize_file_no(file_no)
            if err is not None:
                return None, err
            return {"file_no": file_no}, None

        elif func_name == "export_result":
            out = {}
            fmt = args.get("format")
            if fmt is not None:
                if not isinstance(fmt, str):
                    return None, f"参数 'format' 必须是字符串，当前类型为 {type(fmt).__name__}。"
                fmt = fmt.strip().lower()
                if fmt not in ("auto", "txt", "csv", "json", "excel"):
                    return None, f"参数 'format' 的值 '{fmt}' 不合法。只允许: auto, txt, csv, json, excel。"
                out["format"] = fmt
            rid = args.get("result_id")
            if rid is not None:
                if isinstance(rid, str) and rid.strip().isdigit():
                    rid = int(rid.strip())
                if isinstance(rid, bool) or not isinstance(rid, int) or rid < 1:
                    return None, "参数 'result_id' 必须是正整数。"
                out["result_id"] = rid

            fn = args.get("force_new")
            if fn is not None:
                if not isinstance(fn, bool):
                    return None, "参数 'force_new' 必须是布尔值。"
                out["force_new"] = fn
            return out, None

        elif func_name == "web_search":
            query = args.get("query")
            if not isinstance(query, str) or not query.strip():
                return None, "缺少必填参数 'query'，或 'query' 为空。"
            query = query.strip()
            if len(query) > 100:
                return None, "参数 'query' 过长，精简到100字以内再搜索。"
            max_results = args.get("max_results")
            if max_results is None:
                return {"query": query}, None
            if isinstance(max_results, bool):
                return None, "参数 'max_results' 必须是1到8之间的整数。"
            try:
                max_results = int(float(max_results))
            except (ValueError, TypeError):
                return None, f"参数 'max_results' 必须是1到8之间的整数，当前值为 '{max_results}'。"
            if max_results < 1 or max_results > 8:
                return None, f"参数 'max_results' 必须在1到8之间，当前值为 {max_results}。"
            return {"query": query, "max_results": max_results}, None
        elif func_name == "read_web_article":
            identifier = args.get("identifier")
            if not isinstance(identifier, str) or not identifier.strip():
                return None, "缺少必填参数 'identifier'，或 'identifier' 为空。"
            return {"identifier": identifier.strip()}, None

        elif func_name == "image_operate":
            file_no = args.get("file_no")
            ops = args.get("ops")
            if file_no is None:
                return None, "缺少必填参数 file_no"
            file_no, err = ToolLoopDriver._normalize_file_no(file_no)
            if err:
                return None, err
            if not isinstance(ops, list):
                return None, "参数 ops 必须是操作对象数组"
            if not ops or not all(isinstance(x, dict) for x in ops):
                return None, "ops 必须是非空操作对象数组"

            args.pop("coord_space", None)
            dropped = []
            clean_ops = []
            for x in ops:
                op = x.get("op")
                if op not in ToolLoopDriver._IMG_OPS:
                    return None, (f"不支持的 op: {op!r}，"
                                  f"只允许 rotate/crop/draw_rect/draw_text")
                if "coord_space" in x:
                    dropped.append(x.get("coord_space"))
                item = {k: v for k, v in x.items() if k != "coord_space"}

                if op == "rotate":
                    ang = item.get("angle")
                    if ang is None:
                        return None, "rotate 缺少 angle（正数=顺时针）"
                    if isinstance(ang, bool):
                        return None, "rotate 的 angle 必须是数字，不能是布尔值"
                    try:
                        item["angle"] = float(ang)
                    except (TypeError, ValueError):
                        return None, f"rotate 的 angle 必须是数字，当前 {ang!r}"
                    if "expand" in item and not isinstance(item["expand"], bool):
                        return None, "rotate 的 expand 必须是布尔值"

                elif op in ("crop", "draw_rect"):
                    nums, e = ToolLoopDriver._img_nums(item.get("box"), 4)
                    if e:
                        return None, (f"{op} 的 box {e}；"
                                      f"格式 box=[x1,y1,x2,y2]，0-1000 刻度")
                    rng = ToolLoopDriver._img_norm_range(nums, op, "box")
                    if rng:
                        return None, rng
                    item["box"] = nums
                    if op == "draw_rect":
                        e = ToolLoopDriver._img_opt_int(item, "width", op, 1)
                        if e:
                            return None, e

                elif op == "draw_text":
                    nums, e = ToolLoopDriver._img_nums(item.get("xy"), 2)
                    if e:
                        return None, f"draw_text 的 xy {e}；格式 xy=[x,y]，0-1000 刻度"
                    rng = ToolLoopDriver._img_norm_range(nums, "draw_text", "xy")
                    if rng:
                        return None, rng
                    item["xy"] = nums
                    if not str(item.get("text") or "").strip():
                        return None, "draw_text 的 text 不能为空"
                    anchor = item.get("anchor")
                    if anchor is not None:
                        a = str(anchor).strip().lower()
                        if a not in ToolLoopDriver._IMG_ANCHORS:
                            return None, ("draw_text 的 anchor 只支持 "
                                          + "/".join(ToolLoopDriver._IMG_ANCHORS))
                        item["anchor"] = a
                    e = ToolLoopDriver._img_opt_int(item, "size", op, 8)
                    if e:
                        return None, e

                clean_ops.append(item)

            if dropped:
                print(f"[image_operate] 忽略模型自述 coord_space={dropped}，统一按 norm1000")
            return {"file_no": file_no, "ops": clean_ops}, None
        else:
            return None, f"未知工具: {func_name}"

    def _format_tool_result(self, result_dict: dict) -> str:
        tool_name = result_dict.get("tool_name", "unknown")

        if result_dict.get("ok", False):
            data = result_dict.get("data", "")
            formatter = self._SUCCESS_BODY_FORMATTERS.get(tool_name)
            body = formatter(data) if formatter else data
            return f"[工具执行成功: {tool_name}]\n{body}"

        error_type = result_dict.get("error_type", "unknown_error")
        error_msg = result_dict.get("error", "未知错误")
        next_action = result_dict.get(
            "next_action", "请检查参数或工具调用是否正确。"
        )

        return (
            f"[工具执行失败: {tool_name}]\n"
            f"错误类型: {error_type}\n"
            f"原因: {error_msg}\n"
            f"下一步建议: {next_action}"
        )

    @staticmethod
    def _trim_tool_history(messages):
        try:
            from response_stats import (
                estimate_messages_tokens, get_n_ctx, get_max_prompt_tokens,
            )
            budget = get_max_prompt_tokens(get_n_ctx())
            ratio = float(os.environ.get("XLLAMA_LOOP_TRIM_RATIO", "0.8"))
            limit = int(budget * min(0.95, max(0.3, ratio)))
            if estimate_messages_tokens(messages) <= limit:
                return
            keep = max(64, int(os.environ.get("XLLAMA_LOOP_TRIM_KEEP", "200")))
            for m in messages:
                if m.get("role") != "tool":
                    continue
                c = m.get("content")
                if not isinstance(c, str) or len(c) <= keep + 60:
                    continue
                m["content"] = (
                    c[:keep] +
                    "\n[系统] 该工具结果较早，正文已省略以节省上下文；"
                    "如仍需完整内容，请重新调用对应工具。"
                )
                if estimate_messages_tokens(messages) <= limit:
                    return
        except Exception:
            pass

    def _run_image_operate(self, args, message_processor):
        file_no = args["file_no"]
        ops = args["ops"]
        if message_processor is None:
            return {"ok": False, "error_type": "env_error", "error": "message_processor不可用"}
        entry = message_processor.cache_pool.get(str(file_no)) \
            if hasattr(message_processor, "cache_pool") else None
        img_path = entry.get("data") if entry else None
        if not img_path or img_path not in message_processor.active_image_paths:
            return {"ok": False, "error_type": "image_not_viewed",
                    "error": f"图片 {file_no} 尚未注入视觉上下文，禁止盲操作。",
                    "next_action": f"先调用 view_cached_image(file_no={file_no})，下一轮看到图片后再调用 image_operate。"}
        ok, meta, log = message_processor._run_image_ops(file_no=file_no, ops=ops)
        if not ok:
            return {"ok": False, "error_type": "operate_failed", "error": log}
        result_path = meta["result_path"]
        paths = message_processor.active_image_paths
        for p in [p for p in paths
                  if os.path.dirname(os.path.abspath(p)) == os.path.abspath(image_ops.WORK_DIR)
                  and os.path.basename(p).startswith("edit_")]:
            paths.remove(p)
        if result_path not in paths:
            paths.append(result_path)
            while len(paths) > self.MAX_ACTIVE_IMAGES:
                paths.pop(0)
        message_processor._turns_since_image_access = 0
        message_processor._prune_image_workspace()
        note = (f"\n[自检] 编辑结果图（画布 {meta['width']}x{meta['height']}）已注入下一轮视觉输入。"
                f"下一轮对照原图核对，用户的编辑指令是否精准达成。"
                f"若有偏差，修正坐标后重新调用 image_operate；确认无误后调用 "
                f"export_result(result_id={meta['candidate_id']}) 保存。")
        return {"ok": True,
                "data": f"图片 {file_no} 处理完成，结果编号 #{meta['candidate_id']}。\n执行日志：{log}{note}"}

    @staticmethod
    def _dump_trace(tool_trace):
        if os.environ.get("XLLAMA_TOOL_TRACE_PRINT", "0").strip().lower() not in ("1", "true", "on"):
            return
        try:
            seq = " → ".join(
                f"{t.get('name')}({'ok' if t.get('ok') else 'fail'})" for t in tool_trace)
            print(f"[ToolLoop] trace({len(tool_trace)}): {seq or '（无工具调用）'}")
            for t in tool_trace:
                if t.get("name") in ("image_operate", "export_result"):
                    print(f"    {t.get('name')} args="
                          f"{json.dumps(t.get('args'), ensure_ascii=False)[:300]}")
        except Exception:
            pass

    def run(self, messages, tools, df=None, dfs=None, cache_pool=None,
            max_loops=5, generation_id=None, message_processor=None,
            stats=None, image_paths=None, image_anchor_index=None,
            save_requested=False):
        _trace = []
        try:
            return self._run_loop(
                messages, tools,
                df=df, dfs=dfs, cache_pool=cache_pool,
                max_loops=max_loops, generation_id=generation_id,
                message_processor=message_processor, stats=stats,
                image_paths=image_paths, image_anchor_index=image_anchor_index,
                save_requested=save_requested, _trace=_trace,
            )
        finally:
            self._dump_trace(_trace)
            
    def _run_loop(self, messages, tools, df=None, dfs=None, cache_pool=None,
                  max_loops=5, generation_id=None, message_processor=None,
                  stats=None, image_paths=None, image_anchor_index=None,
                  save_requested=False, _trace=None):
        engine = self.pet.llm_engine
        current_messages = list(messages)
        if image_anchor_index is None:
            image_anchor_index = len(current_messages) - 1
            
        used_fc = False
        tool_trace = _trace if _trace is not None else []
        image_pending_export = False
        self._export_gate_fired = False
        searched_queries = set()
        
        if message_processor is not None and hasattr(message_processor, "active_image_paths"):
            active_image_paths = message_processor.active_image_paths
        else:
            active_image_paths = []

        if df is None and dfs is None and cache_pool:
            excel_dfs = []

            for key in cache_pool.keys():
                entry = cache_pool.get(key)

                if entry and entry.get("type") == "excel" and entry.get("data") is not None:
                    excel_dfs.append(entry["data"])

            if len(excel_dfs) == 1:
                df = excel_dfs[0]
            elif len(excel_dfs) > 1:
                dfs = excel_dfs

        last_raw_result = None
        last_output = ""

        def _aborted():
            if generation_id is None or self.pet is None:
                return False

            try:
                return not self.pet.is_generation_current(generation_id)
            except Exception:
                return False

        def _record(raw, out):
            if message_processor is not None and hasattr(message_processor, "_record_tool_result"):
                try:
                    message_processor._record_tool_result(raw, out)
                except Exception:
                    pass

        for loop_idx in range(max_loops):
            if _aborted():
                return "（已停止）", last_raw_result, last_output, used_fc, tool_trace

            is_last_loop = (loop_idx >= max_loops - 1) and loop_idx > 0
            if is_last_loop and loop_idx > 0:
                current_messages.append({
                    "role": "user",
                    "content": (
                        "[系统提示] 本轮工具预算已用尽，不能再调用工具。"
                        "请基于已经获得的信息直接给出结论；"
                        "如果信息不足，说明已完成到哪一步、还缺什么，并询问用户是否继续。"
                    ),
                })

            if image_pending_export and loop_idx == max_loops - 3:
                current_messages.append({
                    "role": "user",
                    "content": (
                        "[系统提示] 编辑图尚未导出，本轮起只剩 3 次工具预算。"
                        "请在接下来 2 轮内完成 export_result；自检修正最多一次且修正后立刻导出。"
                    ),
                })
            if image_pending_export and loop_idx == max_loops - 2:
                current_messages.append({
                    "role": "user",
                    "content": (
                        "[系统提示] 编辑图尚未导出且只剩本轮一次工具预算。"
                        "本轮须调用 export_result 落盘；优先保证正确；如仍有明显偏差可修正一次，修正后立即导出。"
                    ),
                })
            
            self._trim_tool_history(current_messages)                
            _t_model = time.perf_counter()
            resp = engine.generate(
                current_messages,
                image_paths=active_image_paths,
                tools=None if is_last_loop else tools,
                return_raw_dict=True,
                image_anchor_index=image_anchor_index,
            )            
            if stats is not None:
                try:
                    stats.add_model_time(time.perf_counter() - _t_model)
                except Exception:
                    pass

            if _aborted():
                return "（已停止）", last_raw_result, last_output, used_fc, tool_trace

            if resp is None:
                return None, None, "", used_fc, tool_trace

            if stats is not None:
                stats.record_raw_dict(resp, messages=current_messages)

            # ===== 处理 arguments 坏掉的返回 =====
            if resp.get("_tool_args_broken"):
                broken_content = resp.get("content", "")

                current_messages.append({
                    "role": "assistant",
                    "content": broken_content or "（上一次输出因过长被截断）",
                })
                current_messages.append({
                    "role": "user",
                    "content": (
                        "[系统提示] 上一次 execute_python_code 的 code 参数太长，"
                        "生成被截断导致 JSON 非法，工具没有执行。\n"
                        "本次请务必遵守：\n"
                        "1) 删除所有解释性注释；\n"
                        "2) 重新调用 execute_python_code。"
                    ),
                })

                tool_trace.append({
                    "name": "execute_python_code",
                    "args": {"_broken": True},
                    "ok": False,
                    "result_head": "arguments JSON 非法（生成被截断）",
                })

                continue

            try:
                _usage = resp.get("usage") or {}
                _pt = int(_usage.get("prompt_tokens") or 0)
                if _pt > 0:
                    from response_stats import note_prompt_overhead
                    _has_images = bool(active_image_paths) and bool(
                        getattr(engine, "mmproj_path", None)
                    )
                    note_prompt_overhead(
                        current_messages, _pt,
                        has_tools=bool(tools) and not is_last_loop,
                        has_images=_has_images,
                    )
            except Exception:
                pass
            
            content = resp.get("content", "")
            tool_calls = resp.get("tool_calls")            
            reasoning = resp.get("reasoning_content", "")

            if (not tool_calls and content and not is_last_loop
                    and _PROTOCOL_LEAK_RE.search(content)):
                current_messages.append({"role": "assistant", "content": content})
                current_messages.append({
                    "role": "user",
                    "content": (
                        "[系统提示] 你在正文中模拟了工具返回（image_tool_result / tool_result_id / "
                        "source_type / note 等 XML，或 toolu_ 开头的 ID）。"
                        "工具返回只能由系统以 tool 消息注入，禁止伪造，也禁止抢先声称“已保存/已完成”。\n"
                        "若任务未完成，请继续以 function calling 规范调用工具；"
                        "若已完成，用自然语言直接回复用户。"
                    ),
                })
                tool_trace.append({
                    "name": "_protocol_violation", "args": {}, "ok": False,
                    "result_head": "正文模拟工具返回，已注入纠正提示",
                })
                continue
        
            if tool_calls:
                used_fc = True

                assistant_msg = {"role": "assistant", "content": content or ""}

                if reasoning:
                    assistant_msg["reasoning_content"] = reasoning

                assistant_msg["tool_calls"] = tool_calls
                current_messages.append(assistant_msg)

                _t_tool = time.perf_counter()
                for tc in tool_calls:
                    if _aborted():
                        return "（已停止）", last_raw_result, last_output, used_fc, tool_trace
                    
                    func_name = tc.get("function", {}).get("name")
                    args_str = tc.get("function", {}).get("arguments", "{}")
                    tc_id = tc.get("id", "call_0")

                    args, validation_error = self._validate_tool_args(func_name, args_str)

                    tool_result = ""

                    if validation_error:
                        tool_result = (
                            f"【系统拦截】工具 {func_name} 参数校验失败，未执行。\n"
                            f"错误详情：{validation_error}\n"
                            f"修正要求：请检查参数类型、必填项和枚举值，确保完全符合 JSON Schema，然后重新调用该工具。"
                        )
                        tool_trace.append({
                            "name": func_name,
                            "args": {"_raw": args_str[:120]},
                            "ok": False,
                            "result_head": validation_error[:150],
                        })
                    else:
                        structured_result = {"tool_name": func_name, "ok": False}

                        if func_name == "execute_python_code":
                            code = args["code"]

                            success, output, raw_result = CodeExecutor.execute_code_with_raw(
                                code,
                                df=df,
                                dfs=dfs
                            )

                            if success:
                                structured_result["ok"] = True
                                structured_result["data"] = output if output else "(代码执行成功，但无标准输出。结果已保存在 result 变量中)"

                                if raw_result is not None:
                                    last_raw_result = raw_result

                                if output:
                                    last_output = output
                                    
                                if raw_result is not None:
                                    _record(raw_result, output)

                            else:
                                structured_result["error_type"] = "code_execution_error"
                                structured_result["error"] = output
                                structured_result["next_action"] = (
                                    "请修正代码中的语法或逻辑错误，确保只使用 df/dfs 且不使用 import，然后重新调用。"
                                )

                        elif func_name == "list_cached_files":
                            structured_result["ok"] = True
                            structured_result["data"] = cache_pool.list_index() if cache_pool else []

                        elif func_name == "read_cached_file":
                            file_no = args["file_no"]
                            if cache_pool and file_no is not None:
                                res = cache_pool.retrieve(file_no, page=args.get("page"))
                                if res.get("ok"):
                                    if res.get("type") == "image":
                                        structured_result["error_type"] = "wrong_tool_for_image"
                                        structured_result["error"] = f"文件 {file_no} 是图片，不能通过文本读取。"
                                        structured_result["next_action"] = (
                                            f"请改用 view_cached_image(file_no={file_no})，调用后下一轮即可直接查看该图片。"
                                        )
                                    else:
                                        cache_pool.mark_as_read(str(file_no))
                                        structured_result["ok"] = True
                                        structured_result["data"] = f"文件名：{res['display_name']}\n内容：\n{res['content']}"
                                else:
                                    structured_result["error_type"] = "file_retrieve_failed"
                                    structured_result["error"] = res.get("error", "未知读取错误")
                                    structured_result["next_action"] = res.get("next_action") or (
                                        "请检查 file_no 是否正确，或调用 list_cached_files 确认文件编号。"
                                    )
                            else:
                                structured_result["error_type"] = "invalid_environment"
                                structured_result["error"] = "缓存池不可用或未提供有效的文件编号。"
                                structured_result["next_action"] = "请确认当前环境是否有文件，并提供正确的 file_no。"
                            
                        elif func_name == "view_cached_image":
                            view_res = self._request_view_cached_image(
                                engine=engine,
                                cache_pool=cache_pool,
                                file_no=args["file_no"],
                                active_image_paths=active_image_paths
                            )
                            structured_result.update(view_res)

                            if structured_result.get("ok") and message_processor is not None:
                                message_processor._turns_since_image_access = 0

                            if not structured_result.get("ok"):
                                structured_result.setdefault(
                                    "next_action",
                                    "请检查 file_no 是否对应图片文件，或确认当前视觉模块是否可用。"
                                )
                                
                        elif func_name == "export_result":
                            exp_res = self._run_export(args, message_processor)
                            structured_result.update(exp_res)
                            if structured_result.get("ok"):
                                image_pending_export = False
                            if not structured_result.get("ok"):
                                structured_result.setdefault(
                                    "next_action",
                                    "请确认是否有可导出的结果（需先进行计算或分析），或检查 format 参数是否合法。"
                                )

                        elif func_name == "image_operate":
                            io_res = self._run_image_operate(args, message_processor)
                            structured_result.update(io_res)
                            if structured_result.get("ok"):
                                image_pending_export = True                            
                            if not structured_result.get("ok"):
                                structured_result.setdefault(
                                    "next_action",
                                    "检查file_no是否正确、ops操作格式是否符合要求。"
                                )

                        elif func_name == "web_search":
                            q = str(args.get("query", "")).strip().lower()
                            if q in searched_queries:
                                structured_result["ok"] = False
                                structured_result["error_type"] = "duplicate_query"
                                structured_result["error"] = (
                                    f"query '{args.get('query')}' 已经搜过，结果重复。"
                                )
                                structured_result["next_action"] = (
                                    "不要重复搜索同一个词。"
                                    "请从已有结果里选 1-2 条调用 read_web_article 读正文，"
                                    "或换一个明显不同且更短的关键词。"
                                )
                            else:
                                searched_queries.add(q)
                                sr = self._run_web_search(args, _aborted)
                                structured_result.update(sr)
                                if not structured_result.get("ok"):
                                    structured_result.setdefault(
                                        "next_action",
                                        "可更换关键词重试一次，仍失败则如实告知用户。"
                                    )

                        elif func_name == "read_web_article":
                            res = self._run_read_web_article(args)
                            structured_result.update(res)
                            if not structured_result.get("ok"):
                                structured_result["next_action"] = "请依据已有搜索摘要作答，不要重复读取正文。"

                        else:
                            structured_result["error_type"] = "unknown_tool"
                            structured_result["error"] = f"未知工具：{func_name}"
                            structured_result["next_action"] = "请检查工具名称拼写，只允许使用已定义的工具。"

                        tool_result = self._format_tool_result(structured_result)

                        tool_trace.append({
                            "name": func_name,
                            "args": args,
                            "ok": bool(structured_result.get("ok", False)),
                            "result_head": tool_result[:300],
                        })

                    if stats is not None:
                        try:
                            from response_stats import (
                                note_tool_result_tokens, estimate_text_tokens
                            )
                            note_tool_result_tokens(estimate_text_tokens(tool_result))
                        except Exception:
                            pass
                    
                    current_messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": tool_result
                    })

                if stats is not None:
                    try:
                        stats.add_tool_time(time.perf_counter() - _t_tool)
                    except Exception:
                        pass
                    
                    continue

                if not is_last_loop and not self._export_gate_fired:
                    exported_ok = any(t.get("name") == "export_result" and t.get("ok")
                                      for t in tool_trace)
                    fake_file = bool(re.search(
                        r"[\w\u4e00-\u9fff]+_\d{8}_\d{6}\.(?:png|xlsx|csv|txt|json)",
                        content or ""))
                    if (save_requested or fake_file) and not exported_ok:
                        self._export_gate_fired = True
                        current_messages.append({"role": "assistant", "content": content or ""})
                        current_messages.append({"role": "user", "content": (
                            "[系统校验] 本轮没有成功的 export_result 调用，文件并未保存。"
                            "禁止声称已保存，禁止在正文里复述工具调用格式。\n"
                            "现在必须调用 export_result 完成落盘；若图片还没编辑，先调用 image_operate。"
                        )})
                        tool_trace.append({"name": "_export_gate", "args": {}, "ok": False,
                                           "result_head": "声称完成但无成功导出，已注入纠正"})
                        continue
            return content, last_raw_result, last_output, used_fc, tool_trace
            
        print(f"[ToolLoop] 轮数耗尽仍未产出最终回复（max_loops={max_loops}）")
        return "（处理轮数达到上限）", last_raw_result, last_output, used_fc, tool_trace
    
    def _request_view_cached_image(self, engine, cache_pool, file_no, active_image_paths):
        if cache_pool is None:
            return {
                "ok": False,
                "error_type": "env_error",
                "error": "缓存池不可用。"
            }

        if file_no is None:
            return {
                "ok": False,
                "error_type": "missing_arg",
                "error": "缺少 file_no。"
            }

        key = str(file_no)
        entry = cache_pool.get(key)

        if entry is None:
            return {
                "ok": False,
                "error_type": "file_not_found",
                "error": f"文件{file_no}不在缓存池中。"
            }

        if entry.get("type") != "image":
            return {
                "ok": False,
                "error_type": "wrong_type",
                "error": f"文件{file_no}不是图片，无法使用 view_cached_image。"
            }

        img_path = entry.get("data")

        if not img_path or not isinstance(img_path, str) or not os.path.exists(img_path):
            return {
                "ok": False,
                "error_type": "file_not_found",
                "error": f"文件{file_no}的图片路径无效或不存在。"
            }

        mmproj = getattr(engine, "mmproj_path", None)
        if not mmproj or not os.path.exists(mmproj):
            return {
                "ok": False,
                "error_type": "vision_unavailable",
                "error": "当前模型没有加载视觉模块，无法查看图片。"
            }

        size_note = self._image_size_note(img_path)

        if img_path in active_image_paths:
            return {
                "ok": True,
                "data": (
                    f"图片{file_no}已在当前视觉上下文中。{size_note}"
                    f"编辑立即调用 image_operate，保存调用 export_result。"
                    f"请直接基于图片内容回答，不要重复调用 view_cached_image。"
                )
            }
        
        effective_cap = self.MAX_ACTIVE_IMAGES
        try:
            from response_stats import (
                get_n_ctx, get_max_prompt_tokens, get_image_token_cost,
            )
            prompt_budget = get_max_prompt_tokens(get_n_ctx())
            img_cost = get_image_token_cost()
            frac = float(os.environ.get("XLLAMA_IMAGE_BUDGET_FRAC", "0.5"))
            frac = min(0.9, max(0.1, frac))
            max_by_tokens = int((prompt_budget * frac) // img_cost)
            effective_cap = max(1, min(self.MAX_ACTIVE_IMAGES, max_by_tokens))
        except Exception:
            pass
        if len(active_image_paths) >= effective_cap:
            return {
                "ok": False,
                "error_type": "too_many_images",
                "error": (
                    f"当前同时查看的图片数量已达上限（{effective_cap}张）。"
                ),
                "next_action": (
                    "请先基于已查看的图片回答，或减少同时查看的图片数量。"
                )
            }
        
        active_image_paths.append(img_path)
        try:
            cache_pool.mark_as_read(str(file_no))
        except Exception:
            pass

        return {
            "ok": True,
            "data": (
                f"图片{file_no}已加入视觉输入。{size_note}"
                f"若用户要求编辑或保存，请立即继续调用 image_operate / export_result 完成任务。"
            )
        }
    
    @staticmethod
    def _image_size_note(img_path):
        try:
            from PIL import Image
            with Image.open(img_path) as im:
                return f"画布尺寸: {im.size[0]}x{im.size[1]} 像素（坐标原点为左上角）。"
        except Exception:
            return ""
    
    def _run_export(self, args, message_processor):
        try:
            import file_exporter
        except Exception as e:
            return {"ok": False, "error_type": "module_error", "error": f"导出模块不可用：{e}"}
        fmt = str(args.get("format") or "auto").strip().lower()
        requested = None if fmt in ("", "auto") else fmt
        need_table = fmt in ("excel", "csv")
        force_new = bool(args.get("force_new", False))
        candidates = [c for c in (getattr(message_processor, "_export_candidates", None) or [])
                      if isinstance(c, dict)]
        rid = args.get("result_id")
        cur_turn = getattr(message_processor, "_turn_index", None)

        def _listing():
            if not candidates:
                return "（空）"
            return "；".join(f"#{c['id']} [{c.get('kind')}] {c.get('summary', '')}" for c in candidates)

        def _compatible(c):
            return bool(c.get("is_table")) if need_table else True

        if rid is not None:
            payload = next((c for c in candidates if c.get("id") == rid), None)
            if payload is None:
                return {"ok": False, "error_type": "unknown_result_id",
                        "error": f"找不到编号 {rid} 的结果。当前可导出：{_listing()}",
                        "next_action": "改用正确的 result_id。"}
            if need_table and not payload.get("is_table"):
                return {"ok": False, "error_type": "not_table_payload",
                        "error": f"#{rid} 不是表格结果（kind={payload.get('kind')}），无法以 {fmt} 导出。",
                        "next_action": "改用 format='txt'/'json'，或先执行 execute_python_code 得到 DataFrame/Series 赋值给 result。"}
        else:
            compat = [c for c in candidates if _compatible(c)]
            current = [c for c in compat if cur_turn is not None and c.get("turn") == cur_turn]
            if current:
                payload = current[-1]
            elif len(compat) == 1:
                payload = compat[0]
            elif compat:
                return {"ok": False, "error_type": "ambiguous_result",
                        "error": f"本轮没有新的可导出结果，存在多个历史候选：{_listing()}",
                        "next_action": "请根据用户意图选择正确的 result_id 重新调用 export_result，不要猜测。"}
            elif need_table:
                return {"ok": False, "error_type": "no_table_payload",
                        "error": f"当前没有可导出的表格结果（请求格式 {fmt}）。现有候选：{_listing()}",
                        "next_action": "先执行 execute_python_code 把目标数据赋值给 result（DataFrame/Series），再导出。"}
            else:
                return {"ok": False, "error_type": "no_payload",
                        "error": "当前还没有可以保存的结果，请先进行分析或图片处理操作。"}

        exported = getattr(self, "_exported_this_run", {})
        pid = payload.get("id")
        if not force_new and pid in exported:
            return {"ok": True,
                    "data": exported[pid] + "\n（本轮该结果已保存，未重复写入；无需再次调用 export_result）"}

        payload = {**payload}
        if force_new:
            payload["force_new"] = True
        try:
            res = file_exporter.save_exportable(payload, requested)
        except Exception as e:
            return {"ok": False, "error_type": "save_exception", "error": f"保存过程异常：{e}"}

        if res.get("success"):
            try:
                if self.pet is not None:
                    kind = res.get("bubble_kind", "doc")
                    self.pet.queue_bubble("表格保存好啦" if kind == "table" else "文档保存好啦")
            except Exception:
                pass
            lines = [f"已成功保存到桌面：{os.path.basename(res.get('path', ''))}"]
            if res.get("deduped"):
                lines.append("（该文件此前已生成，本次未重复写入）")
            lines.append(f"导出内容：#{payload.get('id', '?')} {payload.get('summary', '')}")
            pt = payload.get("turn")
            if cur_turn is not None and pt is not None and pt < cur_turn:
                lines.append(f"注意：该结果产生于第 {pt} 轮（历史结果），请向用户说明。")
            if res.get("note"):
                lines.append(f"说明：{res['note']}")
            lines.append("本轮保存已完成，无需重复调用 export_result。")
            data = "\n".join(lines)
            if pid is not None:
                exported[pid] = data
                self._exported_this_run = exported
            return {"ok": True, "data": data}

        err = res.get("error_code", "unknown")
        if err == "desktop_unavailable":
            return {"ok": False, "error_type": "path_error", "error": "找不到桌面路径。"}
        return {"ok": False, "error_type": "save_failed", "error": f"保存失败（{err}）。"}

    def _run_web_search(self, args, aborted):
        try:
            from internet_settings import InternetSettings
            from web_search import run_web_search, format_search_results
        except Exception as e:
            return {
                "ok": False,
                "error_type": "module_error",
                "error": f"联网搜索模块不可用：{e}",
                "next_action": "请告知用户联网搜索功能暂不可用，依据已有知识作答。"
            }
        if not InternetSettings.get_instance().is_enabled:
            return {
                "ok": False,
                "error_type": "feature_disabled",
                "error": "联网搜索当前未开启。",
                "next_action": "请告知用户需在设置中开启联网搜索，本轮依据已有知识作答。"
            }
        try:
            res = run_web_search(args["query"], args.get("max_results"), aborted=aborted)
            titles = [r.get("title", "") for r in res.get("results", [])]
        except Exception as e:
            return {
                "ok": False,
                "error_type": "search_exception",
                "error": f"搜索过程异常：{e}",
                "next_action": "可更换关键词重试一次，仍失败则如实告知用户。"
            }
        if not res.get("ok"):
            return {
                "ok": False,
                "error_type": res.get("error_type", "search_failed"),
                "error": res.get("error", "搜索失败"),
                "next_action": res.get("next_action", "可更换关键词重试一次。")
            }
        data = format_search_results(res["results"], res.get("failed_sources"))
        return {"ok": True, "data": data}

    def _run_read_web_article(self, args):
        try:
            from internet_settings import InternetSettings
            from web_search import run_read_article, truncate_display_url
        except Exception as e:
            return {
                "ok": False,
                "error_type": "module_error",
                "error": f"联网搜索模块不可用：{e}",
                "next_action": "请告知用户联网搜索功能暂不可用，依据搜索摘要作答。"
            }
        if not InternetSettings.get_instance().is_enabled:
            return {
                "ok": False,
                "error_type": "feature_disabled",
                "error": "联网搜索当前未开启。",
                "next_action": "请告知用户需在设置中开启联网搜索，依据已有知识作答。"
            }
        try:
            res = run_read_article(args["identifier"])
        except Exception as e:
            return {
                "ok": False,
                "error_type": "fetch_exception",
                "error": f"正文读取异常：{e}",
                "next_action": "请依据已有搜索摘要作答。"
            }
        if not res.get("ok"):
            return {
                "ok": False,
                "error_type": res.get("error_type", "fetch_failed"),
                "error": res.get("error", "正文读取失败"),
                "next_action": res.get("next_action", "请依据搜索摘要作答，不要重复重试。")
            }
            
        display_url = truncate_display_url(res.get('url', ''), 80)
        
        data = (
            f"标题：{res.get('title', '')}\n"
            f"来源：{res.get('source_name', '')}\n"
            f"链接：{display_url}\n"
            f"正文：\n{res.get('text', '')}"
        )
        return {"ok": True, "data": data}
