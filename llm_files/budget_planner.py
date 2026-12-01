"""
budget_planner.py
预算制加载规划器：接管 n_gpu_layers 的分配权
"""
import os
import re
from collections import defaultdict
from device_utils import classify_device, device_mem_mb

# ============================================================
# 常量定义
# ============================================================

KV_FORMAT_BYTES = {
    "q8_0":   1.0625,   # 34 bytes / 32 elements
    "f16":    2.0,
    "f32":    4.0,
    "q4_0":   0.5625,   # 18 bytes / 32 elements
    "iq4_nl": 0.5625,   # 18 bytes / 32 elements
}

KV_MIXED_FORMAT = {
    "q8_iq4": (1.0625, 0.5625),  # (K_bytes, V_bytes)
}

_MOE_EXPERT_ALT = r"(gate_up|up_gate|gate|up|down)"
MOE_EXPERT_RE = re.compile(rf"\.ffn_{_MOE_EXPERT_ALT}_exps")
MOE_OVERRIDE_SUFFIX = rf"\.ffn_{_MOE_EXPERT_ALT}_exps"

# blk 索引正则
BLK_IDX_RE = re.compile(r"^blk\.(\d+)\.")

# 预留常量
DEFAULT_SAFETY_MARGIN_MB = 128
KV_HEADROOM_RATIO = 0.05
MOE_HEADROOM_MB = 256.0

def gguf_field_value(field):
    if field is None:
        return None
    try:
        val = field.contents()
        if hasattr(val, "tolist"):
            return val.tolist()
        if isinstance(val, bytes):
            try:
                return val.decode("utf-8")
            except Exception:
                return val
        return val
    except Exception:
        pass
    try:
        part = field.parts[field.data[0]]
        if len(part) == 1:
            return part[0]
        return bytes(part).decode("utf-8", errors="ignore")
    except Exception:
        return None


def kv_bytes_per_elem(kv_format):
    f = str(kv_format or "").strip().lower()
    if f in KV_MIXED_FORMAT:
        return KV_MIXED_FORMAT[f]
    b = KV_FORMAT_BYTES.get(f, KV_FORMAT_BYTES["q8_0"])
    return b, b

class BudgetPlanner:

    def __init__(self):
        self._model_cache = {}
    
    # ============================================================
    # Phase 1: GGUF 元数据解剖
    # ============================================================

    def analyze_model(self, model_path):
        if model_path in self._model_cache:
            return self._model_cache[model_path]

        try:
            import gguf
        except ImportError:
            print("[Planner] gguf 库不可用，无法进行预算规划")
            return None

        if not model_path or not os.path.exists(model_path):
            return None

        try:
            reader = gguf.GGUFReader(model_path)
        except Exception as e:
            print(f"[Planner] GGUF 读取失败: {e}")
            return None

        # 1. 架构
        arch = ""
        arch_field = reader.get_field("general.architecture")
        if arch_field:
            try:
                arch = str(gguf_field_value(arch_field)).lower()
            except Exception:
                pass
        if not arch:
            print("[Planner] 无法识别模型架构")
            return None

        # 2. 元数据（KV / MoE / MTP）
        kv_meta = {}
        attn_keys = ("head_count", "key_length", "value_length",
                     "sliding_window", "layer_types", "recurrent_layers")
        plain_keys = ("block_count", "expert_count",
                      "expert_feed_forward_length", "embedding_length",
                      "full_attention_interval")
        has_mtp = False
        
        for key in reader.fields:
            kl = key.lower()
            if not has_mtp and ("nextn" in kl or "mtp" in kl):
                try:
                    if int(gguf_field_value(reader.get_field(key)) or 0) > 0:
                        has_mtp = True
                except (TypeError, ValueError):
                    pass
            if not kl.startswith(f"{arch}."):
                continue
            sub_key = kl[len(f"{arch}."):]
            if sub_key.startswith("attention."):
                clean_key = sub_key[len("attention."):]
                if any(ak in clean_key for ak in attn_keys):
                    val = gguf_field_value(reader.get_field(key))
                    kv_meta[clean_key] = {
                        "val": val,
                        "is_array": isinstance(val, (list, tuple)),
                    }
            elif sub_key in plain_keys:
                val = gguf_field_value(reader.get_field(key))
                kv_meta[sub_key] = {"val": val, "is_array": False}

        # 3. 逐层张量审计
        layer_stats = defaultdict(lambda: {
            "bytes": 0, "elements": 0,
            "moe_bytes": 0, "non_moe_bytes": 0,
        })
        non_layer_bytes = 0
        total_bytes = 0
        expert_elements = 0
        largest_non_expert = (0, "")

        for t in reader.tensors:
            nb = int(getattr(t, "n_bytes", 0) or 0)
            ne = int(getattr(t, "n_elements", 0) or 0)
            total_bytes += nb
            is_expert = bool(MOE_EXPERT_RE.search(t.name))
            if not is_expert and nb > largest_non_expert[0]:
                largest_non_expert = (nb, t.name)

            m = BLK_IDX_RE.match(t.name)
            if m:
                idx = int(m.group(1))
                layer_stats[idx]["bytes"] += nb
                layer_stats[idx]["elements"] += ne
                if is_expert:
                    layer_stats[idx]["moe_bytes"] += nb
                    expert_elements += ne
                else:
                    layer_stats[idx]["non_moe_bytes"] += nb
            else:
                non_layer_bytes += nb

            if not has_mtp:
                nl = t.name.lower()
                if "nextn" in nl or ".mtp" in nl or nl.startswith("mtp."):
                    has_mtp = True

        if not layer_stats:
            print("[Planner] 未找到任何 blk.X 张量")
            return None

        total_layers = max(layer_stats.keys()) + 1

        def _meta_int(k):
            try:
                return int(kv_meta.get(k, {}).get("val", 0) or 0)
            except (TypeError, ValueError):
                return 0

        expert_count = _meta_int("expert_count")
        total_layer_bytes = sum(s["bytes"] for s in layer_stats.values())
        total_moe_bytes = sum(s["moe_bytes"] for s in layer_stats.values())
        total_non_moe_bytes = sum(
            s["non_moe_bytes"] for s in layer_stats.values())

        result = {
            "arch": arch,
            "total_layers": total_layers,
            "layer_stats": dict(layer_stats),
            "total_layer_bytes": total_layer_bytes,
            "non_layer_bytes": non_layer_bytes,
            "total_bytes": total_bytes,
            "total_layer_mb": total_layer_bytes / 1024 ** 2,
            "non_layer_mb": non_layer_bytes / 1024 ** 2,
            "total_mb": total_bytes / 1024 ** 2,
            "kv_meta": kv_meta,
            "is_moe": expert_count > 0 or total_moe_bytes > 0,
            "moe_confirmed": expert_count > 0,
            "expert_count": expert_count,
            "total_moe_mb": total_moe_bytes / 1024 ** 2,
            "total_non_moe_mb": total_non_moe_bytes / 1024 ** 2,
            "expert_layer_count": sum(
                1 for s in layer_stats.values() if s["moe_bytes"] > 0),
            "expert_elements": expert_elements,
            "block_count_meta": _meta_int("block_count"),
            "embedding_length": _meta_int("embedding_length"),
            "expert_ffn_length": _meta_int("expert_feed_forward_length"),
            "largest_non_expert": largest_non_expert,
            "has_mtp": has_mtp,
            "recurrent_layers": kv_meta.get(
                "recurrent_layers", {}).get("val", None),
            "full_attn_interval": _meta_int("full_attention_interval") or None,
        }

        self._model_cache[model_path] = result
        return result

    @staticmethod
    def _build_kv_produces_mask(model_info, warnings=None):
        total_layers = model_info["total_layers"]
        mask = [True] * total_layers

        recurrent = model_info.get("recurrent_layers")
        interval = model_info.get("full_attn_interval")

        if isinstance(recurrent, (list, tuple)) and recurrent:
            # 路径 1
            for i in range(total_layers):
                if i < len(recurrent):
                    mask[i] = not bool(recurrent[i])
            return mask

        if isinstance(interval, int) and interval > 0:
            # 路径 2
            for i in range(total_layers):
                mask[i] = ((i + 1) % interval == 0)
            if warnings is not None:
                warnings.append(
                    f"未找到 recurrent_layers 数组，"
                    f"按 full_attention_interval={interval} 推断线性注意力层"
                )
            return mask

        # 路径 3
        hck_field = model_info.get("kv_meta", {}).get("head_count_kv", {})
        if hck_field.get("is_array"):
            hck = hck_field.get("val")
            if isinstance(hck, (list, tuple)):
                for i in range(total_layers):
                    if i < len(hck):
                        try:
                            if int(hck[i]) == 0:
                                mask[i] = False
                        except (TypeError, ValueError):
                            pass
                return mask

        return mask
    
    # ============================================================
    # Phase 2: KV 需求计算（逐层异构）
    # ============================================================
    def calculate_kv_need(self, model_info, n_ctx, kv_format, warnings=None):
        kv_meta = model_info["kv_meta"]
        total_layers = model_info["total_layers"]

        # ---- head_count ----
        head_count = kv_meta.get("head_count", {}).get("val", None)
        head_count_is_arr = kv_meta.get("head_count", {}).get("is_array", False)

        # ---- head_count_kv 回退到 head_count ----
        head_count_kv = kv_meta.get("head_count_kv", {}).get("val", None)
        head_count_kv_is_arr = kv_meta.get("head_count_kv", {}).get("is_array", False)
        if head_count_kv is None:
            head_count_kv = head_count if head_count is not None else 1
            head_count_kv_is_arr = head_count_is_arr
            if head_count_kv is None:
                head_count_kv = 1
                head_count_kv_is_arr = False

        # ---- key_length / value_length 回退 ----
        emb = kv_meta.get("embedding_length", {}).get("val", 0) or 0
        try:
            emb = int(emb)
        except (TypeError, ValueError):
            emb = 0
        _hc_scalar = head_count
        if head_count_is_arr and isinstance(head_count, (list, tuple)) and head_count:
            _hc_scalar = head_count[0]
        try:
            _hc_scalar = int(_hc_scalar)
        except (TypeError, ValueError):
            _hc_scalar = 0
        default_head_dim = (emb // _hc_scalar) if (emb and _hc_scalar) else 128

        key_length = kv_meta.get("key_length", {}).get("val", default_head_dim)
        value_length = kv_meta.get("value_length", {}).get("val", default_head_dim)

        # ---- SWA 元数据与模式识别 ----
        sw_window = kv_meta.get("sliding_window", {}).get("val", None)
        try:
            sw_window = int(sw_window) if sw_window is not None else None
        except (TypeError, ValueError):
            sw_window = None

        sw_pattern = kv_meta.get("sliding_window_pattern", {}).get("val", None)
        _has_pattern = sw_pattern is not None
        _pattern_is_arr = isinstance(sw_pattern, (list, tuple))

        key_len_swa = kv_meta.get("key_length_swa", {}).get("val", None)
        value_len_swa = kv_meta.get("value_length_swa", {}).get("val", None)

        if (not _has_pattern and sw_window is not None
                and sw_window > 0 and n_ctx > sw_window
                and warnings is not None):
            warnings.append(
                f"模型含 sliding_window={sw_window} 但缺少 sliding_window_pattern，"
                f"无法区分混合 SWA 层，按全注意力保守估算 KV"
            )

        # ---- 构建掩码 ----
        produces_kv = self._build_kv_produces_mask(model_info, warnings)

        # KV 格式字节数
        k_bytes, v_bytes = kv_bytes_per_elem(kv_format)

        total_kv_bytes = 0

        for i in range(total_layers):
            if not produces_kv[i]:
                continue

            # 获取该层的 KV head 数
            if head_count_kv_is_arr and isinstance(
                    head_count_kv, (list, tuple)):
                kv_heads_i = head_count_kv[i % len(head_count_kv)]
            else:
                kv_heads_i = head_count_kv               

            # 逐层 SWA 判定
            is_swa = False
            if _has_pattern:
                if _pattern_is_arr:
                    is_swa = bool(sw_pattern[i % len(sw_pattern)])
                else:
                    is_swa = bool(sw_pattern)

            if is_swa:
                tokens = min(n_ctx, sw_window) if sw_window else n_ctx
                kl = key_len_swa if key_len_swa is not None else key_length
                vl = value_len_swa if value_len_swa is not None else value_length
            else:
                tokens = n_ctx
                kl = key_length
                vl = value_length

            total_kv_bytes += tokens * kv_heads_i * (kl * k_bytes + vl * v_bytes)

        return total_kv_bytes / 1024**2

    # ============================================================
    # Phase 3: 跨平台获取真实空闲显存
    # ============================================================

    def get_real_gpu_free_mb(self, xlc=None, target_device=None):
        if xlc is not None:
            try:
                devs = xlc.get_device_info() or []
                # 1) 优先已选定的设备
                if target_device:
                    tl = str(target_device).strip().lower()
                    for d in devs:
                        nm = str(d.get("name") or "")
                        if nm and nm.lower() == tl:
                            return device_mem_mb(d, "memory_free"), nm
                    for d in devs:
                        nm = str(d.get("name") or "")
                        if nm and tl in nm.lower():
                            return device_mem_mb(d, "memory_free"), nm
                # 2)dgpu > igpu > other （避免误选 UMA 集显）
                buckets = {"dgpu": [], "igpu": [], "other": []}
                for d in devs:
                    kind = classify_device(d)
                    if kind in ("cpu", "software"):
                        continue
                    nm = str(d.get("name") or d.get("description") or "")
                    key = kind if kind in ("dgpu", "igpu") else "other"
                    buckets[key].append(
                        (device_mem_mb(d, "memory_free"), nm))
                for key in ("dgpu", "igpu", "other"):
                    if buckets[key]:
                        best = max(buckets[key], key=lambda x: x[0])
                        return best[0], best[1]
            except Exception as e:
                print(f"[Planner] xlc.get_device_info() 失败: {e}")
                
        # pynvml
        try:
            import pynvml
            pynvml.nvmlInit()
            for i in range(pynvml.nvmlDeviceGetCount()):
                handle = pynvml.nvmlDeviceGetHandleByIndex(i)
                name = pynvml.nvmlDeviceGetName(handle)
                if isinstance(name, bytes):
                    name = name.decode("utf-8")
                nl = name.lower()
                if "rtx" in nl or "gtx" in nl or "nvidia" in nl:
                    mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
                    pynvml.nvmlShutdown()
                    return mem.free / 1024**2, name
            pynvml.nvmlShutdown()
        except Exception:
            pass

        # iGPU 使用系统内存
        try:
            import psutil
            avail = psutil.virtual_memory().available / 1024**2
            return avail, "System RAM (iGPU)"
        except Exception:
            pass

        return 0.0, "Unknown"
    
    # ============================================================
    # Phase 4: 预留计算
    # ============================================================
    def calculate_reserve(self, total_mb, is_moe, kv_need_mb,
                          user_reserve_mb=0.0, other_models_mb=0.0):
        compute_buffer = (max(512.0, total_mb * 0.03) if is_moe
                          else max(256.0, total_mb * 0.02))
        mmproj_reserve = other_models_mb
        if other_models_mb > 0:
            mmproj_reserve += 128.0
        kv_headroom = kv_need_mb * KV_HEADROOM_RATIO
        reserve = (compute_buffer + mmproj_reserve + kv_headroom
                   + user_reserve_mb)        
        reserve = max(0.0, reserve)
        return reserve, {
            "compute_buffer_mb": compute_buffer,
            "mmproj_reserve_mb": mmproj_reserve,
            "kv_headroom_mb": kv_headroom,
            "user_delta_mb": user_reserve_mb,
        }
    
    # ============================================================
    # Phase 5: 层分配决策
    # ============================================================

    def _decide_offload(self, model_info, weight_budget_mb):
        layer_stats = model_info["layer_stats"]
        total_layers = model_info["total_layers"]
        is_moe = model_info["is_moe"]

        # 非层张量
        gpu_weight_mb = model_info["non_layer_mb"]
        all_layers_mb = model_info["total_layer_mb"]
        headroom_mb = MOE_HEADROOM_MB if is_moe else 0.0
        if (gpu_weight_mb + all_layers_mb + headroom_mb) <= weight_budget_mb:
            return [], [], gpu_weight_mb + all_layers_mb
        need_mb = (gpu_weight_mb + all_layers_mb + headroom_mb) - weight_budget_mb
        offload_full_layers = []
        offload_expert_layers = []
        freed_mb = 0.0

        if is_moe:
            # ===== MoE：优先卸载专家层 =====
            # 第一轮
            for idx in range(total_layers - 1, -1, -1):
                if freed_mb >= need_mb:
                    break
                stats = layer_stats.get(idx, {})
                moe_mb = stats.get("moe_bytes", 0) / 1024**2
                if moe_mb > 0:
                    offload_expert_layers.append(idx)
                    freed_mb += moe_mb

            # 第二轮
            if freed_mb < need_mb:
                for idx in range(total_layers - 1, -1, -1):
                    if freed_mb >= need_mb:
                        break
                    if idx in offload_expert_layers:
                        stats = layer_stats.get(idx, {})
                        non_moe_mb = stats.get(
                            "non_moe_bytes", 0) / 1024**2
                        if non_moe_mb > 0:
                            offload_expert_layers.remove(idx)
                            offload_full_layers.append(idx)
                            freed_mb += non_moe_mb
                    elif idx not in offload_full_layers:
                        stats = layer_stats.get(idx, {})
                        layer_mb = stats.get("bytes", 0) / 1024**2
                        offload_full_layers.append(idx)
                        freed_mb += layer_mb
        else:
            for idx in range(total_layers - 1, -1, -1):
                if freed_mb >= need_mb:
                    break
                stats = layer_stats.get(idx, {})
                layer_mb = stats.get("bytes", 0) / 1024**2
                offload_full_layers.append(idx)
                freed_mb += layer_mb

        gpu_weight_mb = gpu_weight_mb + all_layers_mb - freed_mb

        return offload_full_layers, offload_expert_layers, gpu_weight_mb

    # ============================================================
    # Phase 6: 生成 overrides 正则
    # ============================================================

    def _generate_overrides(self, offload_full_layers,
                            offload_expert_layers):
        patterns = []

        # 整层卸载
        if offload_full_layers:
            idx_pat = "|".join(
                str(i) for i in sorted(offload_full_layers))
            patterns.append(rf"blk\.({idx_pat})\..*=CPU")

        # 仅专家卸载
        if offload_expert_layers:
            idx_pat = "|".join(
                str(i) for i in sorted(offload_expert_layers))
            patterns.append(
                rf"blk\.({idx_pat}){MOE_OVERRIDE_SUFFIX}=CPU")

        return ",".join(patterns) if patterns else ""

    # ============================================================
    # 主入口
    # ============================================================

    def plan(self, model_path, n_ctx, kv_format="q8_0",
             user_reserve_mb=0.0, mmproj_size_mb=0.0,
             draft_size_mb=0.0, xlc=None, target_device=None):
        warnings = []

        # 1. 分析模型
        model_info = self.analyze_model(model_path)
        if model_info is None:
            return {
                "mode": "auto_fit",
                "reason": "GGUF 元数据解析失败，回退 Auto-fit",
                "warnings": ["gguf 库不可用或模型文件无法解析"],
            }

        # 2. 计算 KV 需求
        kv_need_mb = self.calculate_kv_need(model_info, n_ctx, kv_format)

        # 3. 获取真实空闲显存
        real_free_mb, device_name = self.get_real_gpu_free_mb(
            xlc, target_device)

        if real_free_mb <= 0:
            return {
                "mode": "auto_fit",
                "reason": "无法获取显存信息，回退 Auto-fit",
                "warnings": ["显存探测失败"],
            }

        # 4. 计算预留
        total_other_mb = mmproj_size_mb + draft_size_mb
        reserve_mb, reserve_detail = self.calculate_reserve(
            model_info["total_mb"], model_info["is_moe"], kv_need_mb,
            user_reserve_mb, total_other_mb)
     
        # 5. 计算权重预算
        weight_budget_mb = real_free_mb - reserve_mb - kv_need_mb

        if weight_budget_mb < model_info["non_layer_mb"]:
            warnings.append(
                f"预算不足：权重预算 {weight_budget_mb:.0f}MB < "
                f"非层张量 {model_info['non_layer_mb']:.0f}MB")
            return {
                "mode": "auto_fit",
                "reason": "显存不足以容纳模型基础结构",
                "warnings": warnings,
            }

        # 6. 决定层分配
        offload_full, offload_expert, gpu_weight_mb = \
            self._decide_offload(model_info, weight_budget_mb)

        # 7. 生成正则
        overrides = self._generate_overrides(
            offload_full, offload_expert)

        # 8. 组装结果
        total_estimated = gpu_weight_mb + kv_need_mb + reserve_mb

        result = {
            "mode": "budget",
            "n_gpu_layers": -2,  # 全部层进 GPU，用 overrides 踢出
            "tensor_buft_overrides": overrides,
            "offload_full_layers": offload_full,
            "offload_expert_layers": offload_expert,
            "gpu_weight_mb": gpu_weight_mb,
            "kv_need_mb": kv_need_mb,
            "reserve_mb": reserve_mb,
            "reserve_detail": reserve_detail,
            "weight_budget_mb": weight_budget_mb,
            "real_free_mb": real_free_mb,
            "device_name": device_name,
            "total_estimated_mb": total_estimated,
            "model_info": model_info,
            "warnings": warnings,
        }

        # 9. 打印摘要
        self._print_plan_summary(result)

        return result

    # ============================================================
    # 打印摘要
    # ============================================================

    def _print_plan_summary(self, result):
        info = result["model_info"]
        offload_full = result["offload_full_layers"]
        offload_expert = result["offload_expert_layers"]
        detail = result["reserve_detail"]

        print(f"{'=' * 66}")
        
        # --- 权重打印 ---
        print(f"架构: {info['arch']}, 总层数: {info['total_layers']}, "
              f"MoE: {'是' if info['is_moe'] else '否'}")
        
        # 按 专家 / 非专家 / 非层 拆分打印
        weight_parts = []
        if info['is_moe']:
            weight_parts.append(f"专家: {info['total_moe_mb']:.0f}MB")
        weight_parts.append(f"非专家层: {info['total_non_moe_mb']:.0f}MB")
        weight_parts.append(f"非层张量: {info['non_layer_mb']:.0f}MB")
        
        weight_str = " + ".join(weight_parts)
        print(f"权重: {weight_str} = 总计: {info['total_mb']:.0f}MB")

        print(f"KV 需求: {result['kv_need_mb']:.0f}MB")
        print(f"其它占用: {result['reserve_mb']:.0f}MB = "
              f"计算缓冲 {detail['compute_buffer_mb']:.0f}MB + "
              f"多模态/草稿 {detail['mmproj_reserve_mb']:.0f}MB + "
              f"KV 碎片余量 {detail['kv_headroom_mb']:.0f}MB + " 
              f"用户微调 {detail['user_delta_mb']:.0f}MB")

        if result["warnings"]:
            print(f"\n  警告:")
            for w in result["warnings"]:
                print(f"    ⚠️ {w}")

        print(f"{'=' * 66}")
