# -*- coding: utf-8 -*-
import os
import base64
from io import BytesIO
from PIL import Image, ImageOps

from env_utils import env_int

DEFAULT_MAX_SIZE = 1024   # 图片最长边上限
JPEG_QUALITY = 85

def resize_image(img, max_size=DEFAULT_MAX_SIZE):
    if max(img.size) <= max_size:
        return img
    ratio = max_size / max(img.size)
    return img.resize(
        (int(img.size[0] * ratio), int(img.size[1] * ratio)),
        Image.Resampling.LANCZOS
    )


def encode_pil_image(pil_img, max_size=None):
    if max_size is None:
        max_size = env_int("XLLAMA_VISION_MAX_SIZE", DEFAULT_MAX_SIZE)
    src = ImageOps.exif_transpose(pil_img)
    owns_src = src is not pil_img
    resized = resize_image(src, max_size)
    owns_resized = resized is not src
    converted = resized.convert("RGB")
    buffer = BytesIO()
    try:
        converted.save(buffer, format="JPEG", quality=JPEG_QUALITY)
        data = base64.b64encode(buffer.getvalue()).decode("utf-8")
        return f"data:image/jpeg;base64,{data}"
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
