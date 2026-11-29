# -*- coding: utf-8 -*-
"""
device_utils.py
设备探测 / 分类 / 选卡
"""

# ============================================================
# 设备分类常量
# ============================================================
DISCRETE_KEYS = (
    "nvidia", "geforce", "rtx", "gtx", "quadro",
    "radeon rx", "arc",
)
INTEGRATED_KEYS = (
    "intel", "iris", "uhd", "amd radeon graphics",
)
SOFTWARE_KEYS = (
    "microsoft basic render", "llvmpipe",
    "swiftshader", "software rasterizer",
)
CPU_KEYS = (
    "core(tm)", "core i", "ryzen", "xeon", "threadripper",
)
# ggml_backend_dev_type: CPU=0 GPU=1 IGPU=2 ACCEL=3
DEV_TYPE_KIND = {0: "cpu", 1: "dgpu", 2: "igpu", 3: "accel"}


def device_name(d):
    return str(d.get("description") or d.get("name") or "").lower()


def to_mb(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return 0.0
    if v <= 0:
        return 0.0
    return v / (1024 ** 2) if v > 10 * 1024 * 1024 else float(v)


def device_mem_mb(d, key):
    return to_mb(d.get(key) or 0)


def classify_device(d):
    n = device_name(d)
    if any(k in n for k in SOFTWARE_KEYS):
        return "software"
    dt_str = str(d.get("device_type") or "").lower()
    if "cpu" in dt_str:
        return "cpu"
    dev_type = d.get("type")
    if hasattr(dev_type, "value"):
        dev_type = dev_type.value
    try:
        dev_type = int(dev_type)
    except (TypeError, ValueError):
        dev_type = None
    if dev_type in DEV_TYPE_KIND:
        return DEV_TYPE_KIND[dev_type]
    if any(k in n for k in CPU_KEYS) and not any(
            k in n for k in DISCRETE_KEYS + INTEGRATED_KEYS):
        return "cpu"
    if any(k in n for k in DISCRETE_KEYS):
        return "dgpu"
    if any(k in n for k in INTEGRATED_KEYS):
        return "igpu"
    return "unknown"


def classify_scene(devices):
    if not devices:
        return "CPU_ONLY"
    kinds = [classify_device(d) for d in devices]
    has_dgpu = "dgpu" in kinds
    has_igpu = "igpu" in kinds
    if has_dgpu and has_igpu:
        return "MIXED"
    if has_dgpu:
        return "PURE_DGPU"
    if has_igpu:
        return "PURE_IGPU"
    if "unknown" in kinds:
        return "UNKNOWN_GPU"
    return "CPU_ONLY"


def igpu_available_mb():
    try:
        import psutil
        return (psutil.virtual_memory().available / (1024 ** 2),
                "集显：psutil available")
    except Exception:
        return 0.0, "集显：psutil 不可用"


def pick_gpu_device(gpu_devices):
    kinds = [classify_device(d) for d in gpu_devices]

    def _mem_key(i):
        return (device_mem_mb(gpu_devices[i], "memory_free"),
                device_mem_mb(gpu_devices[i], "memory_total"))

    for kind in ("dgpu", "igpu"):
        cand = [i for i, k in enumerate(kinds) if k == kind]
        if cand:
            best = max(cand, key=_mem_key)
            return best, gpu_devices[best], kind
    cand = [i for i, k in enumerate(kinds)
            if k not in ("cpu", "accel", "software")]
    if cand:
        best = max(cand, key=_mem_key)
        return best, gpu_devices[best], kinds[best]
    return 0, gpu_devices[0], kinds[0]
