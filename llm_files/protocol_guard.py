# -*- coding: utf-8 -*-
"""
protocol_guard.py —— 协议防伪。
"""
import re

_ATTRS = r"(?:[ \t]+[^<>\n]*)?"

_BLOCK_NAMES = ("image_tool_result", "tool_result", "tool_result_id",
                "source_type", "note")
_TAG_NAMES = _BLOCK_NAMES + ("system",)

_BLOCK_ALT = "|".join(_BLOCK_NAMES)
_TAG_ALT = "|".join(_TAG_NAMES)

PROTOCOL_XML_TAG_RE = re.compile(
    rf"<\s*/?\s*(?:{_TAG_ALT}){_ATTRS}\s*>", re.IGNORECASE)

FAKED_TOOL_BLOCK_RE = re.compile(
    rf"<\s*({_BLOCK_ALT}){_ATTRS}\s*>[\s\S]*?<\s*/\s*\1\s*>", re.IGNORECASE)

STRAY_TOOL_ID_RE = re.compile(r"\btoolu_[A-Za-z0-9_\-]{6,}\b")

FAKED_TRACE_LINE_RE = re.compile(
    r"^\s*(?:\[上轮工具调用\]|\[工具执行(?:成功|失败)\s*[:：][^\n]*"
    r"|-\s*\w+\([^\n]*\)\s*→\s*(?:成功|失败)[^\n]*)$", re.M)

_TRACE_TOKEN_RE = re.compile(
    r"\[上轮工具调用\]|\[工具执行(?:成功|失败)\s*[:：][^\]\n]*\]")

SYS_TIME_BLOCK_RE = re.compile(
    rf"<\s*sys_time{_ATTRS}\s*>[\s\S]*?<\s*/\s*sys_time\s*>", re.IGNORECASE)
SYS_TIME_TAG_RE = re.compile(
    rf"<\s*/?\s*sys_time{_ATTRS}\s*>", re.IGNORECASE)

PROTOCOL_LEAK_RE = re.compile(
    "(?:" + PROTOCOL_XML_TAG_RE.pattern + ")"
    "|(?:" + STRAY_TOOL_ID_RE.pattern + ")"
    "|(?:" + _TRACE_TOKEN_RE.pattern + ")",
    re.IGNORECASE)

PROTOCOL_TAG_NAMES = frozenset(_TAG_NAMES) | {"sys_time"}


def has_protocol_leak(text) -> bool:
    if not text or not isinstance(text, str):
        return False
    return PROTOCOL_LEAK_RE.search(text) is not None


def drop_faked_tool_blocks(text):
    if not text or not isinstance(text, str):
        return text, False
    hit = (FAKED_TOOL_BLOCK_RE.search(text) is not None
           or STRAY_TOOL_ID_RE.search(text) is not None
           or FAKED_TRACE_LINE_RE.search(text) is not None)
    if not hit:
        return text, False
    text = FAKED_TOOL_BLOCK_RE.sub("", text)
    text = STRAY_TOOL_ID_RE.sub("", text)
    text = FAKED_TRACE_LINE_RE.sub("", text)
    return text.strip(), True


def strip_sys_time(text):
    if not text or not isinstance(text, str):
        return text, 0
    text, n = SYS_TIME_BLOCK_RE.subn("", text)
    text, m = SYS_TIME_TAG_RE.subn("", text)
    return text, n + m


def strip_protocol_forgeries(text):
    if not text or not isinstance(text, str):
        return text, False
    original = text
    text, _ = strip_sys_time(text)
    text, _ = drop_faked_tool_blocks(text)
    return text.strip(), text != original
