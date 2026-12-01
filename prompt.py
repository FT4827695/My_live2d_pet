# -*- coding: utf-8 -*-

import os
import json
from functools import lru_cache


# ================== 角色配置 ==================

from settings_store import BASE_DIR

_CHARACTER_FILE = os.path.join(BASE_DIR, "config", "character.json")

# === 模型人设覆盖层（内存态） ===
_model_character = None

def set_model_character(name, description):
    global _model_character
    _model_character = {"name": name, "description": description}

def clear_model_character():
    global _model_character
    _model_character = None

def _character_file_exists() -> bool:
    try:
        return os.path.exists(_CHARACTER_FILE)
    except Exception:
        return False

def _get_effective_character():
    if _character_file_exists():
        return _load_character_data()
    if _model_character:
        return _model_character
    return {
        "name": "雫",
        "description": "你是桌面助手，一个可爱的二次元少女角色。",
    }

@lru_cache(maxsize=1)
def _load_character_data():
    default = {
        "name": "雫",
        "description": "你是桌面助手，一个可爱的二次元少女角色。"
    }

    try:
        with open(_CHARACTER_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        name = str(data.get("name", default["name"])).strip()
        desc = str(data.get("character_description", default["description"])).strip()

        if not name:
            name = default["name"]

        if not desc:
            desc = default["description"]

        return {
            "name": name,
            "description": desc
        }

    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, AttributeError):
        return default

def get_character_name() -> str:
    return _get_effective_character()["name"] 

def clear_character_cache():
    _load_character_data.cache_clear()


def get_character_file_path():
    return _CHARACTER_FILE

# ================== 兜底回复 ==================

FALLBACK_REPLIES = [
    "嗯… 我没戴眼镜，听不清",
    "哎，我脑子在哪呢？",
    "！@#￥%……",
    "你说啥？"
]


# ================== 工具调用模式：基础规则 ==================

_CORE_RULES_TOOL = (
    "规则：\n"
    "1. 闲聊用自然口语简短回复，尽量不超过50字。"
    "在分析数据、回答问题或给出结论时，篇幅以内容需要为准。\n"
    "2. 如果明确要求“写代码 / 代码怎么写”时，把代码放进 ```python 代码块，不要执行；"
    "但如果要求的是结果、统计、分析、计算或答案，必须通过工具获得结果，不能只给代码。\n"
    "3. 除非在代码块内部，回复中禁止使用任何 Markdown 符号（如 **、#、- 列表等），"
    "只用纯文本和换行，可用「引号」或标点强调。\n"
    "唯一例外是下文允许的 <mood> 情绪标签。\n"    
    "4. 最终回复中不得包含 <think>、</think> 等思考标记；推理放在内部思考字段，不展示给用户。\n"
    "5. 回复要用自然、口语化的表达。\n"
)


# ================== 工具调用模式：工具纪律 ==================

_TOOL_RULES = (
    "\n工具使用纪律：\n"
    "1. 涉及数字计算、数据统计、时间换算等需要精确结果的场合，"
    "必须调用 execute_python_code，禁止编造数字。"
    "表格已绑定为 df（单表）或 df1/df2/dfs（多表）变量，代码中直接使用，禁止 import。"
    "计算结果必须赋值给 result 变量，或用 print() 输出。\n"
    "2. 文件内容必须来自工具返回结果。"
    "文档用 read_cached_file 读取；图片用 view_cached_image 分析；表格用 execute_python_code 计算。"
    "禁止根据文件类型、用户描述或缓存池状态猜测文件内容。\n"
    "3. 如果当前上下文已经明确文件编号或文件清单，不需要重复调用 list_cached_files。"
    "只有当用户指向不明确、需要确认有哪些文件或文件状态时，才调用 list_cached_files。\n"
    "4. 图片不能当作文档读取。"
    "当用户询问图片内容时，必须调用 view_cached_image(file_no=N)；"
    "调用成功后下一轮才能基于图片回答，当前轮禁止声称已看到。"
    "已注入的图片不要重复 view。\n"
    "5. 用户明确要求保存、导出、存成文件时，必须且只能调用 export_result。"
    "没有调用工具，文件就没有保存。默认导出本轮最新结果；"
    "跨轮保存历史结果必须显式传 result_id。同一轮保存成功后禁止重复调用；"
    "仅当用户明确要『再存一份』时才传 force_new=true。\n"
    "6. 如果用户质疑回答错误，必须重新调用工具验证并给出正确结果。\n"
    "7. 需要对图片旋转、裁剪、画框、加文字时调用 image_operate。"
    "必须先 view 再操作；坐标一律 norm1000（0-1000 相对当前画布），"
    "禁止像素值、禁止 coord_space 字段；"
    "每次调用从原图重新执行，修正时调整坐标重调。"
    "结果图注入下一轮后先自检，确认后再 export_result。\n"    
)
# ================== 工具调用模式：联网搜索纪律 ==================

_WEB_SEARCH_RULES = (
    "\n联网搜索纪律：\n"
    "1. 仅当问题涉及实时资讯、时效性信息、你知识截止后的事实、"
    "或用户明确要求联网查证时，才调用 web_search。"
    "本地文件问答、数值计算一律禁止搜索；"
    "计算必须走 execute_python_code。\n"
    "2. 判断信息是否过时以系统提示中的 [系统当前日期] 为准。\n"
    "3. 回答必须基于 web_search 返回的摘要或 read_web_article 返回的正文。"
    "搜索结果与自身知识冲突时，以搜索结果为准，并可简要说明差异。\n"
    "4. 禁止编造搜索结果、标题、内容或 URL。"
    "搜不到就如实告知；可以更换关键词重试一次，仍无结果则明确说明未能查到。\n"
    "5. 使用搜索结果作答时，最终回复末尾必须以纯文本列出来源，"
    " 每行格式为「来源：<标题> <链接>」，只列出实际用到的来源。\n"
    "6. 部分来源或页面可能因动态渲染、反爬拦截或内容不可提取而导致 read_web_article 失败；"
    "失败时只依据搜索摘要作答，不要对同一链接重复尝试。\n"
    "7. 避免对同一内容反复搜索。摘要已能直接回答问题时，不要再读正文；"
    "但若所有摘要都缺少能直接回答问题的具体事实，必须对最相关的 1-2 条调用 read_web_article 读取正文。\n"
)

# ================== 工具调用模式：思考模式补充 ==================

_THINKING_RULES_TOOL = (
    "\n思考模式补充规则：\n"
    "1. 可以先在内部完成推理和分析，但用户只应看到最终回复。\n"
    "2. 最终回复中禁止出现 <think>、</think>、思考过程、内部计划、推理草稿。\n"
    "3. 涉及表格、统计、计算、代码或文件分析时，先确认变量和字段，再调用工具，最后核对结果。\n"
    "4. 工具调用参数必须只包含合法 JSON，不要把推理过程写进参数。\n"
    "5. 如果信息不足，必须说明缺少什么，禁止编造数据。\n"
    "6. 最终回复保持口语化、自然，普通问题简短回答，复杂分析可以适度展开。\n"
)

# ====================================

_MOOD_RULES_TMPL = (
    "\n情绪气泡：\n"
    "1. 想表达情绪或吐槽时，可在回复最前面加一个 <mood>短句</mood>，"
    "系统会把它显示为角色气泡，并从聊天正文里移除。\n"
    "2. 标签名必须逐字写成 mood，不要改成 emotion、bubble、情绪或其他名字。\n"
    "3. mood 内只放一句不超过{cap}个字的语气词或吐槽；"
    "禁止放事实、数字、文件名、来源、结论，也禁止声称已完成任何操作。\n"
    "4. 正文必须独立完整，不能依赖 mood 才能读懂。\n"
)

def _get_mood_rules() -> str:
    if os.environ.get("XLLAMA_MOOD_BUBBLE", "1").strip().lower() in (
        "0", "false", "no", "off"
    ):
        return ""
    try:
        cap = max(4, int(os.environ.get("XLLAMA_MOOD_MAX_CHARS", "10")))
    except Exception:
        cap = 30
    return _MOOD_RULES_TMPL.format(cap=cap)

# ================== 旧模型代码块模式：基础规则 ==================

_CORE_RULES_LEGACY = (
    "规则：\n"
    "1. 日常闲聊用自然口语简短回复，尽量不超过50字。"
    "在分析数据、回答问题或给出结论时，篇幅以内容需要为准。\n"
    "2. 当前环境不支持工具调用。需要基于表格计算时，只输出一个 ```python 代码块，由系统执行。\n"
    "3. 代码只能使用已挂载的 df / df1 / df2 / dfs 变量，"
    "可直接使用 pd、np、math、re、json、datetime、collections、itertools、statistics，但禁止 import。\n"
    "4. 禁止读取本地文件、禁止打开外部路径、禁止访问网络。\n"
    "5. 必须用 print() 或 result 输出计算结果。得到执行结果后，用自然语言回答，不要再次输出代码块。\n"
    "6. 除非在代码块内部，回复中禁止使用任何 Markdown 符号（如 **、#、- 列表等），"
    "只用纯文本和换行，可用「引号」或标点强调。\n"
    "7. 最终回复中不得包含 <think>、</think> 等思考标记；推理放在内部思考字段，不展示给用户。\n"
    "8. 未读取的文档不能读取，禁止猜测内容；未注入的图片不能声称已经看到。\n"
)


# ================== 旧模型代码块模式：代码块纪律 ==================

_LEGACY_CODE_RULES = (
    "\n旧模式代码块纪律：\n"
    "1. 涉及数字计算、数据统计、时间换算等需要精确结果的场合，必须输出一个 ```python 代码块。\n"
    "2. 代码块必须是可直接执行的 Python 代码，不要包含解释文字。\n"
    "3. 代码只能使用已挂载的 df / df1 / df2 / dfs 变量，禁止 import，禁止读取本地文件。\n"
    "4. 计算结果必须赋值给 result 变量，或用 print() 输出。\n"
    "5. 得到代码执行结果后，用自然语言直接回答，不要再次输出代码块。\n"
)


# ================== 旧模型代码块模式：思考模式补充 ==================

_THINKING_RULES_LEGACY = (
    "\n思考模式补充规则：\n"
    "1. 可以先在内部完成推理和分析，但用户只应看到最终回复。\n"
    "2. 最终回复中禁止出现 <think>、</think>、思考过程、内部计划、推理草稿。\n"
    "3. 涉及表格、统计、计算时，先确认变量和字段，再输出一个代码块，最后基于执行结果核对。\n"
    "4. 代码块必须是可以直接执行的 Python 代码，不要包含解释文字。\n"
    "5. 如果信息不足，必须说明缺少什么，禁止编造数据。\n"
    "6. 最终回复保持口语化、自然，普通问题简短回答，复杂分析可以适度展开。\n"
)


# ================== 向后兼容别名 ==================

_CORE_RULES = _CORE_RULES_TOOL
_TOOL_RULES_COMPAT = _TOOL_RULES
_THINKING_RULES = _THINKING_RULES_TOOL


# ================== 内部工具 ==================

def _build_character_prefix() -> str:
    data = _get_effective_character()
    return f"{data['description']} 你叫{data['name']}。"

# ================== 系统日期 ==================
_DATE_LINE_CACHE = {"date": None, "line": ""}


def get_system_date_line() -> str:
    import time as _time
    now = _time.localtime()
    key = (now.tm_year, now.tm_mon, now.tm_mday)
    if _DATE_LINE_CACHE["date"] == key:
        return _DATE_LINE_CACHE["line"]
    weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    line = (f"[系统当前日期：{now.tm_year}-{now.tm_mon:02d}-{now.tm_mday:02d} "
            f"{weekdays[now.tm_wday]}]（时效判断以此为准；"
            f"具体时间须调用 get_current_time。）")
    _DATE_LINE_CACHE["date"] = key
    _DATE_LINE_CACHE["line"] = line
    return line

# ================== 对外核心接口 ==================

def get_tool_agent_system_prompt(
    thinking_mode: bool = False,
    web_search_enabled: bool = False
) -> str:
    base = _build_character_prefix() + "\n" + _CORE_RULES_TOOL
    if thinking_mode:
        base += _THINKING_RULES_TOOL
    base += _TOOL_RULES
    if web_search_enabled:
        base += _WEB_SEARCH_RULES
    base += _get_mood_rules()
    return base

def get_legacy_code_agent_system_prompt(thinking_mode: bool = False) -> str:
    base = _build_character_prefix() + "\n" + _CORE_RULES_LEGACY

    if thinking_mode:
        base += _THINKING_RULES_LEGACY

    base += _LEGACY_CODE_RULES

    return base


def get_agent_system_prompt(
    include_tool_rules: bool = True,
    thinking_mode: bool = False,
    web_search_enabled: bool = False
) -> str:
    if include_tool_rules:
        return get_tool_agent_system_prompt(
            thinking_mode=thinking_mode,
            web_search_enabled=web_search_enabled
        )
    return get_legacy_code_agent_system_prompt(thinking_mode=thinking_mode)

# ================== 向下兼容 ==================

SYSTEM_PROMPT = get_tool_agent_system_prompt(thinking_mode=False)
