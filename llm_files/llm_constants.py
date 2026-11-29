# -*- coding: utf-8 -*-

from budget_planner import MOE_OVERRIDE_SUFFIX

MOE_OVERRIDE = MOE_OVERRIDE_SUFFIX + "=CPU"

GGML_TYPE_MAP = {
    "f32": 0, "f16": 1, "q4_0": 2, "q4_1": 3, "q5_0": 6, "q5_1": 7,
    "q8_0": 8, "q8_1": 9, "q2_k": 10, "q3_k": 11, "q4_k": 12,
    "q5_k": 13, "q6_k": 14, "q8_k": 15, "iq4_nl": 20,
}

MOE_NAME_KEYS = (
    "moe", "mixtral", "olmoe", "phimoe", "granite-moe", "grok", "dbrx",
    "jamba", "arctic", "deepseek-v2", "deepseek-v3", "qwen2moe",
    "qwen3moe", "qwen3-next", "llama4", "glm4moe", "bailingmoe",
    "ernie4.5moe", "hunyuan-moe", "minimax-m", "dots1",
)

SPEC_ENUM = {
    "mtp":    "COMMON_SPECULATIVE_TYPE_DRAFT_MTP",
    "eagle3": "COMMON_SPECULATIVE_TYPE_DRAFT_EAGLE3",
    "dflash": "COMMON_SPECULATIVE_TYPE_DRAFT_DFLASH",
    "dspark": "COMMON_SPECULATIVE_TYPE_DRAFT_DSPARK",
    "ngram":  "COMMON_SPECULATIVE_TYPE_NGRAM_SIMPLE",
}

STATE_SPEC_MODES = tuple(k for k in SPEC_ENUM if k != "ngram")
