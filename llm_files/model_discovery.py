# -*- coding: utf-8 -*-
"""
model_discovery.py
"""
import os
import re
import glob


def extract_model_keywords(stem):
    stem = re.sub(
        r'[-_.](q\d[_a-z0-9]*|f16|f32|gguf|safetensors|\d+of\d+)$',
        '', stem, flags=re.IGNORECASE
    )
    parts = re.split(r'[-_.]', stem)
    return [p for p in parts if len(p) >= 3]


def detect_models(models_dir):
    model_path = None
    mmproj_path = None
    mtp_draft_path = None
    if not os.path.isdir(models_dir):
        os.makedirs(models_dir, exist_ok=True)
        return model_path, mmproj_path, mtp_draft_path
    gguf_files = glob.glob(os.path.join(models_dir, "*.gguf"))
    if not gguf_files:
        return model_path, mmproj_path, mtp_draft_path
    main_candidates = []
    for f in gguf_files:
        fname = os.path.basename(f).lower()
        if "mmproj" not in fname and not fname.startswith("mtp-"):
            main_candidates.append(f)
    if not main_candidates:
        return model_path, mmproj_path, mtp_draft_path
    model_path = max(main_candidates, key=os.path.getsize)
    main_stem = os.path.splitext(os.path.basename(model_path))[0].lower()
    keywords = extract_model_keywords(main_stem)
    print(f"[Worker] 主模型：{os.path.basename(model_path)}")
    for f in gguf_files:
        fname = os.path.basename(f).lower()
        if "mmproj" in fname:
            if any(kw in fname for kw in keywords):
                mmproj_path = f
                print(f"[Worker] 视觉模块匹配：{os.path.basename(f)}")
                break
    if not mmproj_path:
        print("[Worker] 未找到与主模型匹配的 mmproj，视觉功能未加载")
    for f in gguf_files:
        fname = os.path.basename(f).lower()
        if fname.startswith("mtp-"):
            if any(kw in fname for kw in keywords):
                mtp_draft_path = f
                print(f"[Worker] MTP 草稿模型匹配：{os.path.basename(f)}")
                break
    if not mtp_draft_path:
        print("[Worker] 未找到与主模型匹配的 MTP draft")
    return model_path, mmproj_path, mtp_draft_path
