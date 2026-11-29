# -*- coding: utf-8 -*-
"""
env_utils.py
统一环境变量解析：bool / int / float，带默认值与坏值守护。
"""
import os

_TRUE_SET = ("1", "true", "yes", "on")


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in _TRUE_SET


def env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except Exception:
        return int(default)


def env_float(name, default):
    try:
        return float(os.environ.get(name, str(default)))
    except Exception:
        return float(default)
