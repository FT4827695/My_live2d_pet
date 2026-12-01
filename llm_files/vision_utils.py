# -*- coding: utf-8 -*-
import os
import base64
from io import BytesIO
from PIL import Image, ImageOps

from env_utils import env_int
import math

DEFAULT_MAX_SIZE = 1024
JPEG_QUALITY = 95
VISION_TARGET_TOKENS = 1024
PATCH_FACTOR = 28

def resize_for_vision(img, target_tokens=None, factor=PATCH_FACTOR):
    if target_tokens is None:
        target_tokens = env_int("XLLAMA_VISION_TARGET_TOKENS", VISION_TARGET_TOKENS)
    w, h = img.size
    cur = (w * h) / float(factor * factor)
    if cur <= target_tokens:
        return img
    scale = math.sqrt(target_tokens / cur)
    nw = max(factor, int(round(w * scale / factor)) * factor)
    nh = max(factor, int(round(h * scale / factor)) * factor)
    return img.resize((nw, nh), Image.Resampling.LANCZOS)

def resize_image(img, max_size=DEFAULT_MAX_SIZE):
    if max(img.size) <= max_size:
        return img
    ratio = max_size / max(img.size)
    return img.resize(
        (int(img.size[0] * ratio), int(img.size[1] * ratio)),
        Image.Resampling.LANCZOS
    )


def encode_pil_image(pil_img, max_size=None):
    src = ImageOps.exif_transpose(pil_img)
    owns_src = src is not pil_img
    explicit = os.environ.get("XLLAMA_VISION_MAX_SIZE", "").strip()
    if max_size is not None:
        resized = resize_image(src, int(max_size))
    elif explicit:
        resized = resize_image(src, int(explicit))
    else:
        resized = resize_for_vision(src)
    owns_resized = resized is not src
    converted = resized.convert("RGB")
    buffer = BytesIO()
    try:
        fmt = os.environ.get("XLLAMA_VISION_FORMAT", "png").strip().lower()
        if fmt in ("jpg", "jpeg"):
            converted.save(buffer, format="JPEG",
                           quality=env_int("XLLAMA_VISION_JPEG_QUALITY", JPEG_QUALITY))
            mime = "image/jpeg"
        else:
            converted.save(buffer, format="PNG", compress_level=1)
            mime = "image/png"
        data = base64.b64encode(buffer.getvalue()).decode("utf-8")
        return f"data:{mime};base64,{data}"    
    finally:
        buffer.close()
        converted.close()
        if owns_resized:
            resized.close()
        if owns_src:
            src.close()


def build_multimodal_content(text, image_paths):
    if not image_paths:
        return text
    if isinstance(image_paths, (str, Image.Image)):
        image_paths = [image_paths]
    content = []
    for img in image_paths:
        try:
            if isinstance(img, str):
                if not os.path.exists(img):
                    continue
                with Image.open(img) as pil_img:
                    data_uri = encode_pil_image(pil_img)
            elif isinstance(img, Image.Image):
                data_uri = encode_pil_image(img)
            else:
                continue
            content.append({
                "type": "image_url",
                "image_url": {"url": data_uri}
            })
        except Exception as e:
            print(f"[Worker] 图片处理失败: {e}")
            continue
    if not content:
        return text
    content.append({"type": "text", "text": text})
    return content
