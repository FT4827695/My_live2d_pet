import os
import re
import threading
import sys
import copy
import multiprocessing as mp
import queue
import time

from capabilities import match_capabilities

from response_stats import (
    inject_stream_options,
    capture_usage_from_chunk,
    probe_kv_cache_usage,
    probe_slot_ctx,
    get_n_ctx,
    get_max_gen_tokens,
)

from env_utils import env_bool, env_int, env_float

from budget_planner import BudgetPlanner

from device_utils import (
    classify_device,
    classify_scene,
    device_mem_mb,
    igpu_available_mb,
    pick_gpu_device,
)

from model_discovery import detect_models
from vision_utils import build_multimodal_content

from llm_constants import (
    MOE_OVERRIDE,
    GGML_TYPE_MAP as _GGML_TYPE_MAP,
    MOE_NAME_KEYS as _MOE_NAME_KEYS,
    SPEC_ENUM as _SPEC_ENUM,
    STATE_SPEC_MODES as _STATE_SPEC_MODES,
)

def _get_enable_thinking_from_env() -> bool:
    value = os.environ.get("XLLAMA_ENABLE_THINKING", "0").strip().lower()
    return value in ("1", "true", "yes", "on")

# ================================================================
# 基目录
# ================================================================
def get_base_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    else:
        return os.path.dirname(os.path.abspath(__file__))

# ================================================================
# 子进程引擎
# ================================================================
class _RealXllamaEngine:

    def __init__(self, abort_event):
        self.abort_event = abort_event
        self.base_dir = get_base_dir()
        self.models_dir = os.path.join(self.base_dir, "models")
        self.model_path = None
        self.mmproj_path = None
        self.mtp_draft_path = None
        self.server = None
        self._planner = BudgetPlanner()
        self._placement_mode = "cpu"
        self._budget_plan = None
        self._auto_detect_models()

        if self.model_path is None:
            print("[Worker] 未找到主模型文件")

    # ----------------------------------------------------------
    def _auto_detect_models(self):
        (self.model_path,
         self.mmproj_path,
         self.mtp_draft_path) = detect_models(self.models_dir)    
    # ----------------------------------------------------------
    def start_server(self, use_gpu=False, use_mmproj=True):
        if self.model_path is None or not os.path.exists(self.model_path):
            print("[Worker] 未找到可用的主模型文件，启动失败")
            return False

        if not use_mmproj:
            self.mmproj_path = None
            print("[Worker] 纯文本模式：跳过视觉模块 (mmproj)")
        elif self.mmproj_path and not os.path.exists(self.mmproj_path):
            self.mmproj_path = None

        try:
            import xllamacpp as xlc
        except ImportError as e:
            print(f"[Worker] xllamacpp 未安装: {e}")
            return False

        def _is_cpu(_d):
            return classify_device(_d) in ("cpu", "software")
                                
        try:
            params = self._build_params(xlc, use_gpu=use_gpu)

            margins = None
            extra_mb = env_int("XLLAMA_VRAM_EXTRA_MB", 0)
            if extra_mb > 0:
                step_mb = 256
                seq = list(range(step_mb, extra_mb + 1, step_mb))
                if not seq or seq[-1] != extra_mb:
                    seq.append(extra_mb)
                margins = tuple(m * 1024 * 1024 for m in seq)
                print(f"[智能加载] OOM 重试余量序列（首试不带余量）："
                      f"{[m // (1024 ** 2) for m in margins]} MB")
                
            _mem_before = {}
            try:
                for _d in (xlc.get_device_info() or []):
                    if _is_cpu(_d):
                        continue
                    _n = str(_d.get("name") or _d.get("description") or "")
                    _mem_before[_n] = int(_d.get("memory_free") or 0)
            except Exception as e:
                print(f"[显存] 采集加载前快照失败: {e}")

            self.server = self._create_server(xlc, params, margins)
            
            try:
                for _d in (xlc.get_device_info() or []):
                    if _is_cpu(_d):
                        continue
                    _n = _d.get("name")
                    _now = int(_d.get("memory_free") or 0)
                    _was = _mem_before.get(_n, _now)
                    used_bytes = _was - _now
                    if used_bytes > 0:
                        used_mb = used_bytes / (1024 ** 2)
                        print(f"[显存] {str(_n):<8} 本次占用 "
                              f"{used_mb:7.0f}MB"
                              f"（剩余 {_now / 1024 ** 2:7.0f}MB）")                        
            except Exception:
                print(f"GPU ({params.n_gpu_layers} 层 offload)")

            # ===== 生成长度上限 =====
            slot_ctx, n_slots = probe_slot_ctx(self.server)
            if slot_ctx > 0:
                self.max_gen_tokens = get_max_gen_tokens(slot_ctx)
                print(f"[上下文] 每槽实际 ctx={slot_ctx}，槽位={n_slots}，"
                      f"max_tokens={self.max_gen_tokens}")
                if params.n_ctx and slot_ctx * max(1, n_slots) < params.n_ctx:
                    print(f"[上下文] 注意：Auto-fit 已把请求 ctx {params.n_ctx} "
                          f"缩减为 {slot_ctx}×{n_slots}")
            else:
                per_slot = max(512, int(params.n_ctx / max(1, params.n_parallel)))
                self.max_gen_tokens = get_max_gen_tokens(per_slot)
                print(f"[上下文] /slots 探测失败，按请求值估算 "
                      f"每槽 ctx≈{per_slot}，max_tokens={self.max_gen_tokens}")
                
            plan = getattr(self, "_budget_plan", None)
            if params.n_gpu_layers == 0:
                mode_desc = "CPU"
            elif params.n_gpu_layers == -1:
                mode_desc = "GPU (Auto-fit)"
            elif params.n_gpu_layers == -2:
                mode_desc = "GPU (预算制)"
                if plan:
                    n_full = len(plan.get("offload_full_layers", []))
                    n_exp = len(plan.get("offload_expert_layers", []))
                    if n_full:
                        mode_desc += f" 卸载{n_full}层"
                    if n_exp:
                        mode_desc += f" 专家卸载{n_exp}层"
                    if not n_full and not n_exp:
                        mode_desc += " 全量GPU"
            else:
                mode_desc = f"GPU (智能 {params.n_gpu_layers} 层)"
            
            mm_desc = "多模态" if self.mmproj_path else "纯文本"
            
            ctx_desc = str(slot_ctx) if slot_ctx > 0 else f"{params.n_ctx}(请求值)"
            print(f"[Worker] 模型加载成功！({mode_desc} / {mm_desc}, CTX={ctx_desc})")
            return True

        except Exception as e:
            print(f"[Worker] 模型加载失败: {e}")
            import traceback
            traceback.print_exc()
            return False

    # ----------------------------------------------------------
    def _scan_moe(self, model_path):
        if not model_path:
            return False, 0.0, 0.0
        cache = getattr(self, "_moe_cache", None)
        if cache is None:
            cache = self._moe_cache = {}
        if model_path in cache:
            return cache[model_path]

        info = self._planner.analyze_model(model_path)
        if info is None:
            fname = os.path.basename(model_path).lower()
            if any(k in fname for k in _MOE_NAME_KEYS):
                print(f"[MoE] GGUF 不可解析，按文件名判定为 MoE：{fname}")
                result = (True, 0.0, 0.0)
            else:
                result = (False, 0.0, 0.0)
            cache[model_path] = result
            return result

        is_moe = bool(info["is_moe"])
        total_mb = info["total_mb"]
        exps_mb = info["total_moe_mb"]
        if is_moe:
            pct = (exps_mb / total_mb * 100) if total_mb > 0 else 0
            print(f"[MoE] {os.path.basename(model_path)} arch={info['arch']} "
                  f"experts={info['expert_count']} 总权重={total_mb:.0f}MB "
                  f"专家权重={exps_mb:.0f}MB（{pct:.0f}%）"
                  f" 专家层数={info['expert_layer_count']}")
            try:
                expect = (info["block_count_meta"] * info["expert_count"] * 3
                          * info["embedding_length"]
                          * info["expert_ffn_length"])
                hit = info["expert_elements"]
                if expect > 0 and hit < expect * 0.7:
                    nb, nm = info["largest_non_expert"]
                    print(f"[MoE] 警告：专家张量覆盖不全，命中 "
                          f"{hit / 1e9:.2f}B / 理论 {expect / 1e9:.2f}B 元素"
                          f"（{hit / expect * 100:.0f}%）；"
                          f"最大未命中张量={nm}（{nb / 1024 ** 2:.0f}MB）")
            except Exception:
                pass
        result = (is_moe, total_mb, exps_mb)
        cache[model_path] = result
        return result
        
    def _apply_moe_policy(self, params, model_path, budget_mb, label,
                          force="auto"):
        is_moe, total_mb, exps_mb = self._scan_moe(model_path)
        if not is_moe:
            return total_mb
        if force == "off":
            print(f"[MoE] {label} 已按 XLLAMA_MOE_OFFLOAD=off 禁用卸载")
            return total_mb

        if force == "on":
            reason = "XLLAMA_MOE_OFFLOAD=on 强制卸载专家"
        elif budget_mb <= 0:
            print(f"[MoE] {label} 无显存预算，交由 Auto-fit 切分")
            return total_mb
        elif exps_mb <= 0:
            reason = "无法读取专家体积，保守全量卸载"
        elif total_mb <= budget_mb:
            print(f"[MoE] {label} 总权重 {total_mb:.0f}MB ≤ 预算 "
                  f"{budget_mb:.0f}MB，全留 GPU")
            return total_mb
        elif total_mb - exps_mb > budget_mb:
            print(f"[MoE] {label} 非专家部分已超预算，交由 Auto-fit 切分")
            return total_mb
        else:
            reason = (f"超出预算 {total_mb - budget_mb:.0f}MB，"
                      f"全量卸载专家（{exps_mb:.0f}MB）")

        if not hasattr(params, "tensor_buft_overrides"):
            print(f"[MoE] {label} 无 tensor_buft_overrides 字段，跳过")
            return total_mb
        cur = str(getattr(params, "tensor_buft_overrides", "") or "").strip()
        try:
            params.tensor_buft_overrides = (
                f"{cur},{MOE_OVERRIDE}" if cur else MOE_OVERRIDE)
        except Exception as e:
            print(f"[MoE] {label} 设置专家卸载失败：{e}")
            return total_mb
        print(f"[MoE] {label} 决策：卸载专家到 CPU（{reason}）")

        resident = max(0.0, total_mb - exps_mb)
        info = self._planner.analyze_model(model_path) or {}
        if info.get("moe_confirmed") and hasattr(params, "moe_cache_size"):
            cache_mb = max(0.0, budget_mb - resident) * 0.6
            if cache_mb >= 256:
                try:
                    params.moe_cache_size = int(cache_mb * 1024 ** 2)
                    print(f"[MoE] {label} 专家 GPU 缓存={cache_mb:.0f}MB")
                except Exception as e:
                    print(f"[MoE] {label} 设置 moe_cache_size 失败：{e}")
        return resident

    @staticmethod
    def _reset_placement(params, n_gpu_layers):
        targets = [params]
        draft = getattr(getattr(params, "speculative", None), "draft", None)
        if draft is not None:
            targets.append(draft)
        for obj in targets:
            for attr, val in (("tensor_buft_overrides", ""),
                              ("moe_cache_size", 0)):
                if hasattr(obj, attr):
                    try:
                        setattr(obj, attr, val)
                    except Exception:
                        pass
            if obj is not params and hasattr(obj, "n_gpu_layers"):
                try:
                    obj.n_gpu_layers = n_gpu_layers
                except Exception:
                    pass
        params.n_gpu_layers = n_gpu_layers
        if hasattr(params, "fit_params"):
            try:
                params.fit_params = (n_gpu_layers == -1)
            except Exception:
                pass
            
    def _capture_memory_estimate(self, err):
        est = getattr(err, "memory_estimate", None)
        if not est:
            return
        self._last_memory_estimate = est
        try:
            print(f"[显存估算] n_ctx={est.get('n_ctx')} "
                  f"basis={est.get('basis')} "
                  f"需求={est.get('required_bytes', 0) / 1024 ** 2:.0f}MB "
                  f"缺口={est.get('max_device_shortfall_bytes', 0) / 1024 ** 2:.0f}MB")
            for row in est.get("buffers", []) or []:
                if row.get("kind") == "host":
                    continue
                print(f"[显存估算] {row.get('name')}: "
                      f"权重={row.get('model_bytes', 0) / 1024 ** 2:.0f}MB "
                      f"KV={row.get('context_bytes', 0) / 1024 ** 2:.0f}MB "
                      f"计算={row.get('compute_bytes', 0) / 1024 ** 2:.0f}MB")
        except Exception:
            pass

    def _create_server(self, xlc, params, margins):
        def _new(use_margins):
            if use_margins is not None:
                return xlc.Server(params, fit_retry_margins_bytes=use_margins)
            return xlc.Server(params)

        def _new_auto():
            try:
                return xlc.Server(params, fit_retry_margins_bytes="auto")
            except TypeError:
                return xlc.Server(params)

        try:
            return _new(margins)
        except Exception as e:
            self._capture_memory_estimate(e)
            if getattr(self, "_placement_mode", "auto") == "budget":
                print(f"[降级] 预算制加载失败，回退 Auto-fit：{e}")
                self._budget_plan = None
                self._placement_mode = "auto"
                self._reset_placement(params, -1)
            elif str(getattr(params, "tensor_buft_overrides", "") or ""):
                print(f"[降级] MoE 卸载加载失败，清空放置设置重试：{e}")
                self._reset_placement(params, -1)
            else:
                raise

        try:
            return _new_auto()
        except Exception as e:
            self._capture_memory_estimate(e)
            allow_cpu = env_bool("XLLAMA_ALLOW_CPU_FALLBACK", False)
            if not allow_cpu:
                raise
            print(f"[降级] Auto-fit 仍失败，回退纯 CPU：{e}")

        self._placement_mode = "cpu"
        self._budget_plan = None
        self._reset_placement(params, 0)
        return _new(None)
    
    def _has_builtin_mtp(self, model_path):
        if not model_path:
            return False
        cache = getattr(self, "_mtp_cache", None)
        if cache is None:
            cache = self._mtp_cache = {}
        if model_path in cache:
            return cache[model_path]
        info = self._planner.analyze_model(model_path)
        found = bool(info and info.get("has_mtp"))
        cache[model_path] = found
        return found
    
    def _resolve_spec_plan(self, spec_mode, draft_path):
        if spec_mode == "off":
            return "off", None, False
        if spec_mode not in _SPEC_ENUM:
            print(f"[投机解码] 未知模式 '{spec_mode}'，已禁用"
                  f"（可用: off / {' / '.join(_SPEC_ENUM)}）")
            return "off", None, False
        if draft_path:
            if os.path.exists(draft_path):
                return spec_mode, draft_path, False
            print(f"[投机解码] 草稿文件不存在，已禁用：{draft_path}")
            return "off", None, False
        if spec_mode == "mtp":
            if env_bool("XLLAMA_SPEC_BUILTIN_MTP", False):
                print("[投机解码] 按 XLLAMA_SPEC_BUILTIN_MTP 强制使用内置 MTP")
                return "mtp", None, True
            if self._has_builtin_mtp(self.model_path):
                print("[投机解码] 检测到主模型内置 MTP/NextN 层")
                return "mtp", None, True
            print("[投机解码] 主模型无内置 MTP 层，也未匹配到外挂草稿，已禁用投机")
            return "off", None, False
        return spec_mode, None, False
    
    # ----------------------------------------------------------            
    def _build_params(self, xlc, use_gpu):
        self._budget_plan = None
        self._placement_mode = "cpu"        
        media_dir = self.base_dir

        params = xlc.CommonParams()

        params.verbosity = 0
            
        params.model.path = self.model_path

        if hasattr(params, "use_jinja"):
            params.use_jinja = True
            
        params.n_ctx = get_n_ctx()
        params.n_batch = env_int("XLLAMA_BATCH", 512)

        if hasattr(params, "cache_prompt"):
            params.cache_prompt = True

        if hasattr(params, "n_cache_reuse"):
            params.n_cache_reuse = env_int("XLLAMA_CACHE_REUSE", 0)
            if params.n_cache_reuse > 0:
                print(f"[优化] cache_reuse={params.n_cache_reuse}（chunk 级 KV 复用）")
        
        spec_mode = os.environ.get("XLLAMA_SPEC_MODE", "off").strip().lower()
        draft_path = (self.mtp_draft_path
                      if spec_mode in _STATE_SPEC_MODES else None)
        spec_mode, draft_path, spec_builtin_mtp = self._resolve_spec_plan(
            spec_mode, draft_path)
        if spec_builtin_mtp and hasattr(params, "load_mtp"):
            try:
                params.load_mtp = True
                print("[投机解码] 已开启 load_mtp（加载主模型 MTP/NextN 层）")
            except Exception as e:
                print(f"[投机解码] 设置 load_mtp 失败: {e}")
        if spec_mode != "off":
            n_parallel = 1
            print(f"[并行] 投机解码已开启 ({spec_mode})，parallel = 1")
        else:
            n_parallel = max(1, env_int("XLLAMA_PARALLEL", 1))
            print(f"[并行] 并行 slot = {n_parallel}")
        if hasattr(params, "n_parallel"):
            params.n_parallel = n_parallel
            
        # ==========================================================
        # KV Cache 压缩设置
        # ==========================================================
        kv_cache_str = os.environ.get("XLLAMA_KV_CACHE", "q8_0").strip().lower()
        _VULKAN_UNSUPPORTED_KV = {"q2_k", "q3_k", "q4_k", "q5_k", "q6_k", "q8_k"}

        if kv_cache_str == "q8_iq4":
            kv_int_k = _GGML_TYPE_MAP.get("q8_0")     # 8
            kv_int_v = _GGML_TYPE_MAP.get("iq4_nl")   # 20
        else:
            if kv_cache_str in _VULKAN_UNSUPPORTED_KV:
                print(f"[KV] {kv_cache_str} 在 Vulkan 后端不支持 SET_ROWS，"
                      f"自动回退到 q8_0")
                kv_cache_str = "q8_0"
            kv_int_k = kv_int_v = _GGML_TYPE_MAP.get(kv_cache_str)

        if kv_int_k is not None and kv_int_v is not None:
            try:
                params.cache_type_k = kv_int_k
                params.cache_type_v = kv_int_v

                if kv_cache_str == "q8_iq4":
                    print("[KV] KV Cache 压缩格式: 混合模式 (K=q8_0, V=iq4_nl)")
                else:
                    print(f"[KV] KV Cache 压缩格式: {kv_cache_str}")

            except Exception as e:
                print(f"[KV] 设置 KV Cache 失败: {e}，回退默认 f16")
                params.cache_type_k = 1
                params.cache_type_v = 1
        else:
            print(f"[KV] 未知的 KV Cache 类型: {kv_cache_str}，使用默认 f16 (1)")
            params.cache_type_k = 1
            params.cache_type_v = 1

        # ==========================================================
        # Flash Attention 优化设置
        # ==========================================================
        enable_flash_attn = env_bool("XLLAMA_FLASH_ATTN", True)

        if enable_flash_attn:
            if hasattr(params, "flash_attn_type"):
                flash_attn_type = env_int("XLLAMA_FLASH_ATTN_TYPE", -1)
                try:
                    params.flash_attn_type = flash_attn_type
                    print(f"[优化] 已开启 Flash Attention (flash_attn_type={flash_attn_type})")
                except Exception as e:
                    print(f"[优化] 设置 flash_attn_type 失败: {e}")
            else:
                print("[优化] 未找到 flash_attn_type 字段，跳过 Flash Attention")
        else:
            if hasattr(params, "flash_attn_type"):
                try:
                    params.flash_attn_type = 0
                    print("[优化] Flash Attention 已手动关闭")
                except Exception:
                    pass

        gpu_dev_name = None
        scene = "CPU_ONLY"
        moe_gpu_free_mb = 0.0        
        if use_gpu:
             # ============  xllamacpp (v2026.11+) Auto-fit  ============
            get_device_info = getattr(xlc, "get_device_info", None)
            gpu_devices = []
            if callable(get_device_info):
                try:
                    gpu_devices = get_device_info()
                except Exception:
                    gpu_devices = []
            if not isinstance(gpu_devices, list) or not gpu_devices:
                gpu_devices = [{"name": "Vulkan0"}]

            scene = classify_scene(gpu_devices)
            print(f"[GPU设备] 场景识别：{scene}，设备数={len(gpu_devices)}")
            chosen_index, chosen, chosen_kind = pick_gpu_device(gpu_devices)
            
            if chosen_kind in ("cpu", "accel", "software"):
                print(f"[GPU设备] 无可用 GPU（选中 kind={chosen_kind}），回退 CPU 模式")
                use_gpu = False

            if scene == "MIXED" and chosen_kind != "dgpu":
                print(f"[GPU设备] 警告：混合显卡但自动选中 kind={chosen_kind}，"
                      f"未按预期使用独显（可能是 Optimus 未上电）")
                
            if use_gpu and scene == "PURE_IGPU":
                usable_mb, src = igpu_available_mb()
                print(f"[显存] 纯集显可用 {usable_mb:.0f}MB（{src}）")
                min_mb = env_float("XLLAMA_IGPU_MIN_MB", 2048.0)
                if usable_mb < min_mb:
                    print(f"[显存] 可用 < {min_mb:.0f}MB，回退 CPU 模式")
                    use_gpu = False

            if use_gpu:
                dev_desc = chosen.get("description") or chosen.get("name", "Unknown")
                gpu_dev_name = str(chosen.get("name") or "").strip() or None
                print(f"[GPU设备] 选择设备：#{chosen_index} {dev_desc} "
                      f"(kind={chosen_kind}, name={gpu_dev_name})")

                split_env = os.environ.get("XLLAMA_SPLIT_MODE", "none").strip().lower()
                enum_cls = getattr(xlc, "llama_split_mode", None)
                split_val = getattr(enum_cls, "LLAMA_SPLIT_MODE_" + split_env.upper(), None)
                if split_val is None:
                    print(f"[GPU设备] 未知 XLLAMA_SPLIT_MODE='{split_env}'")
                    split_env = "default"
                else:
                    try:
                        params.split_mode = split_val
                        print(f"[GPU设备] Split_mode={split_env.upper()}")
                    except Exception as e:
                        print(f"[GPU设备] 设置 split_mode 失败: {e}")
                        split_env = "default"

                params.main_gpu = 0
                moe_gpu_free_mb = device_mem_mb(chosen, "memory_free")

                if gpu_dev_name:
                    try:
                        params.mmproj_device = gpu_dev_name
                        print(f"[GPU设备] 名称绑定：mmproj_device={gpu_dev_name}")
                    except Exception as e:
                        print(f"[GPU设备] 名称绑定失败: {e}")
                
                # ===== 预算制加载规划 =====
                planner_mode = os.environ.get(
                    "XLLAMA_PLANNER", "budget").strip().lower()
                plan = None
                if planner_mode == "budget":
                    try:
                        user_reserve = env_int("XLLAMA_VRAM_EXTRA_MB", 0)
                        mmproj_mb = 0.0

                        if self.mmproj_path and os.path.exists(self.mmproj_path):
                            mmproj_mb = os.path.getsize(
                                self.mmproj_path) / 1024 ** 2
                        draft_mb = 0.0
                        if draft_path and os.path.exists(draft_path):
                            draft_mb = os.path.getsize(draft_path) / 1024 ** 2
                        plan = self._planner.plan(
                            model_path=self.model_path,
                            n_ctx=params.n_ctx,
                            kv_format=kv_cache_str,
                            user_reserve_mb=user_reserve,
                            mmproj_size_mb=mmproj_mb,
                            draft_size_mb=draft_mb,
                            xlc=xlc,
                            target_device=gpu_dev_name,
                        )
                    except Exception as e:
                        print(f"[智能加载] 预算制规划异常: {e}")
                        plan = None

                if planner_mode == "off":
                    params.n_gpu_layers = 0
                    self._placement_mode = "cpu"
                    print("[智能加载] XLLAMA_PLANNER=off，强制纯 CPU")
                elif plan and plan.get("mode") == "budget":
                    ok = True
                    overrides = plan.get("tensor_buft_overrides", "")
                    params.n_gpu_layers = plan["n_gpu_layers"]
                    if overrides:
                        try:
                            params.tensor_buft_overrides = overrides
                        except Exception as e:
                            print(f"[智能加载] 写入 overrides 失败: {e}")
                            ok = False
                    if ok:
                        self._budget_plan = plan
                        self._placement_mode = "budget"
                        if hasattr(params, "fit_params"):
                            try:
                                params.fit_params = False
                            except Exception:
                                 pass
                        # KV 必须留在显存
                        if hasattr(params, "no_kv_offload"):
                            try:
                                params.no_kv_offload = False
                            except Exception:
                                pass
                    else:
                        self._reset_placement(params, -1)
                        self._placement_mode = "auto"
                        print("[智能加载] 回退 Auto-fit (n_gpu_layers = -1)")
                else:
                    params.n_gpu_layers = -1
                    self._placement_mode = "auto"
                    reason = (plan.get("reason", "规划失败")
                             if plan else "未启用预算制")
                    print(f"[智能加载] Auto-fit (n_gpu_layers = -1)，"
                        f"原因: {reason}")                
                
                if scene == "MIXED":
                    print(f"[混合显卡] 单卡模式（Split_mode={split_env.upper()}），"
                          f"请求设备 {gpu_dev_name}")                        
        if not use_gpu:
            params.n_gpu_layers = 0
            gpu_dev_name = None
            print("[加载] 纯 CPU 模式 (n_gpu_layers = 0)")

        # ===== 视觉模块联动 =====
        if self.mmproj_path:
            params.mmproj.path = self.mmproj_path
            params.mmproj_use_gpu = (params.n_gpu_layers != 0)
            params.image_min_tokens = 1024
            
        # ===== MoE 专家卸载 =====
        moe_force = os.environ.get("XLLAMA_MOE_OFFLOAD", "auto").strip().lower()
        if moe_force not in ("auto", "on", "off"):
            moe_force = "auto"
        budget_plan = getattr(self, "_budget_plan", None)
        moe_budget_mb = 0.0
        if budget_plan:
            print("[MoE] 预算制已接管层分配")
        else:
            main_is_moe = self._scan_moe(self.model_path)[0]
            draft_is_moe = self._scan_moe(draft_path)[0] if draft_path else False
            if (main_is_moe or draft_is_moe) and params.n_gpu_layers != 0 \
                    and scene != "PURE_IGPU" and moe_gpu_free_mb > 0:
                other_mb = 0.0
                for p in (self.mmproj_path, draft_path):
                    if p and os.path.exists(p):
                        other_mb += os.path.getsize(p) / 1024 ** 2
                info = self._planner.analyze_model(self.model_path) or {}
                reserve_mb, _ = self._planner.calculate_reserve(
                    info.get("total_mb", 0.0), main_is_moe, 0.0,
                    user_reserve_mb=0.0, other_models_mb=other_mb)
                moe_budget_mb = moe_gpu_free_mb - reserve_mb
                print(f"[MoE] 兜底预算 = {moe_gpu_free_mb:.0f} - "
                      f"{reserve_mb:.0f}(预留，含视觉/草稿 {other_mb:.0f}) "
                      f"= {moe_budget_mb:.0f}MB")
            main_resident_mb = self._apply_moe_policy(
                params, self.model_path, moe_budget_mb, "主模型", moe_force)
            
        params.media_path = os.path.join(media_dir, '')
        params.n_predict = -1

        # ===== 投机解码 / MTP =====
        if spec_mode != "off" and hasattr(params, "speculative"):
            try:
                spec = params.speculative
                n_draft = max(1, env_int("XLLAMA_SPEC_DRAFT", 1))
                enum_cls = getattr(xlc, "common_speculative_type", None)
                spec_type = getattr(enum_cls, _SPEC_ENUM[spec_mode], None)
                if spec_type is None:
                    raise RuntimeError(
                        f"当前 xllamacpp 缺少枚举 {_SPEC_ENUM[spec_mode]}")
                spec.types = [spec_type]
                if not hasattr(spec, "draft"):
                    raise RuntimeError("当前 xllamacpp 缺少 spec.draft 字段")
                d = spec.draft
                if draft_path:
                    if not hasattr(d, "mparams"):
                        raise RuntimeError("当前 xllamacpp 缺少 spec.draft.mparams")
                    d.mparams.path = draft_path
                d.n_max = n_draft
                d.n_min = 0
                if hasattr(d, "n_gpu_layers"):
                    d.n_gpu_layers = params.n_gpu_layers
                if draft_path and gpu_dev_name and hasattr(d, "devices"):
                    try:
                        d.devices = gpu_dev_name
                        print(f"[投机解码] Draft 绑定设备：{gpu_dev_name}")
                    except Exception as e:
                        print(f"[投机解码] 设置 draft.devices 失败: {e}")
                if draft_path and not budget_plan:
                    self._apply_moe_policy(
                        d, draft_path,
                        max(0.0, moe_budget_mb - main_resident_mb),
                        "MTP draft", moe_force)
                                       
                draft_kv = os.environ.get("XLLAMA_SPEC_DRAFT_KV", "").strip().lower()
                if not draft_kv:
                    draft_kv = kv_cache_str
                if draft_kv in _VULKAN_UNSUPPORTED_KV:
                    draft_kv = "q8_0"
                if draft_kv == "q8_iq4":
                    dkv_k = _GGML_TYPE_MAP.get("q8_0")
                    dkv_v = _GGML_TYPE_MAP.get("iq4_nl")
                else:
                    dkv_k = dkv_v = _GGML_TYPE_MAP.get(draft_kv)
                if dkv_k is None or dkv_v is None:
                    print(f"[投机解码] 未知 Draft KV '{draft_kv}'，回退 q8_0")
                    draft_kv, dkv_k, dkv_v = "q8_0", 8, 8
                d.cache_type_k = dkv_k
                d.cache_type_v = dkv_v
                rb = params.speculative
                rb_types = list(rb.types)
                if not rb_types or int(rb_types[0]) != int(spec_type):
                    raise RuntimeError("spec.types 写入未生效")
                rb_path = getattr(getattr(rb.draft, "mparams", None), "path", "")
                if draft_path and rb_path != draft_path:
                    raise RuntimeError(f"草稿路径写入未生效（读回 '{rb_path}'）")
                if spec_builtin_mtp:
                    src_desc = "主模型内置 MTP"
                elif rb_path:
                    src_desc = os.path.basename(rb_path)
                else:
                    src_desc = "主模型"
                print(f"[投机解码] types={spec_mode}({int(spec_type)}), "
                      f"n_max={rb.draft.n_max}, KV={draft_kv}, 权重={src_desc}")
            except Exception as e:
                print(f"[投机解码] 配置失败，已禁用投机: {e}")
                try:
                    none_type = getattr(xlc.common_speculative_type,
                                        "COMMON_SPECULATIVE_TYPE_NONE", 0)
                    params.speculative.types = [none_type]
                    if hasattr(params, "load_mtp"):
                        params.load_mtp = False
                except Exception:
                    pass
        elif spec_mode != "off":
            print("[投机解码] 当前 xllamacpp 缺少 speculative 字段，投机未启用")
            
        # ==========================================================
        # 采样参数
        # ==========================================================
        s = params.sampling
        s.temp = env_float("XLLAMA_TEMPERATURE", 0.7)
        s.penalty_repeat = env_float("XLLAMA_REPEAT_PENALTY", 1.0)
        s.penalty_present = env_float("XLLAMA_PRESENCE_PENALTY", 0.0)
        s.top_k = env_int("XLLAMA_TOP_K", 40)
        s.top_p = env_float("XLLAMA_TOP_P", 0.95)
        s.min_p = env_float("XLLAMA_MIN_P", 0.05)

        print(
            f"[采样] temp={s.temp:g}, repeat={s.penalty_repeat:g}, "
            f"present={s.penalty_present:g}, top_k={s.top_k}, "
            f"top_p={s.top_p:g}, min_p={s.min_p:g}"
        )
        return params

    # ----------------------------------------------------------
    def stop_server(self):
        if self.server is not None:
            self.server = None
            self._budget_plan = None
            self._placement_mode = "cpu"            
            import gc
            gc.collect()
            print("[Worker] 模型已卸载")

    # ----------------------------------------------------------
    def _clean_reply(self, raw_text):
        if not raw_text:
            return ""

        return re.sub(
            r'(srv\s+.*?update_slots.*|srv\s+.*?params.*|'
            r'llama_.*?timings.*|slot\s+\d+.*)',
            '', raw_text, flags=re.IGNORECASE | re.MULTILINE
        ).strip()

    # ----------------------------------------------------------
    # enable_thinking 兼容处理
    # ----------------------------------------------------------
    def _build_chat_payload(self, msgs, enable_thinking, include_thinking_kwarg,
                            tools=None, max_tokens=None):
        try:
            max_tokens = int(max_tokens) if max_tokens else None
        except (TypeError, ValueError):
            max_tokens = None
        payload = {
            "messages": msgs,
            "max_tokens": max_tokens if max_tokens else getattr(self, 'max_gen_tokens', 2048),
            "stream": True,
        }
        
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
            payload["parallel_tool_calls"] = False

        if include_thinking_kwarg:
            payload["chat_template_kwargs"] = {
                "enable_thinking": bool(enable_thinking)
            }

        inject_stream_options(payload)
        return payload

    def _build_thinking_fallback_payloads(self, msgs, tools=None,
                                          enable_thinking_override=None,
                                          max_tokens=None):
        enable = (env_bool("XLLAMA_ENABLE_THINKING", False)
                  if enable_thinking_override is None
                  else bool(enable_thinking_override))
        payloads = [
            self._build_chat_payload(msgs, enable, True, tools, max_tokens),
            self._build_chat_payload(msgs, enable, False, tools, max_tokens),
        ]
        if enable:
            payloads.append(self._build_chat_payload(msgs, False, True, tools, max_tokens))
        return payloads
    
    def _run_chat_completion_with_fallback(self, msgs, tools=None,
                                           enable_thinking_override=None,
                                           max_tokens=None):
        payloads = self._build_thinking_fallback_payloads(
            msgs, tools, enable_thinking_override, max_tokens
        )
        
        for idx, payload in enumerate(payloads):
            if self.abort_event.is_set():
                return {"content": "", "reasoning_content": "", "tool_calls": None}, True

            collected_text = []
            collected_reasoning = []
            tool_calls_map = {}
            abort_triggered = False
            usage_holder = {}

            def stream_callback(chunk):
                nonlocal abort_triggered

                if self.abort_event.is_set():
                    abort_triggered = True
                    return True

                capture_usage_from_chunk(chunk, usage_holder)

                try:
                    choices = chunk.get("choices", [])
                    if choices:
                        delta = choices[0].get("delta", {})

                        reasoning = delta.get("reasoning_content", "")
                        if reasoning:
                            collected_reasoning.append(reasoning)

                        content = delta.get("content", "")
                        if content:
                            collected_text.append(content)

                        delta_tool_calls = delta.get("tool_calls")
                        if delta_tool_calls:
                            for tc_chunk in delta_tool_calls:
                                tc_idx = tc_chunk.get("index", 0)

                                if tc_idx not in tool_calls_map:
                                    tool_calls_map[tc_idx] = {
                                        "id": tc_chunk.get("id", f"call_{tc_idx}"),
                                        "type": "function",
                                        "function": {
                                            "name": tc_chunk.get("function", {}).get("name", "") or "",
                                            "arguments": tc_chunk.get("function", {}).get("arguments", "") or ""
                                        }
                                    }
                                else:
                                    func_chunk = tc_chunk.get("function", {})

                                    if func_chunk.get("name"):
                                        tool_calls_map[tc_idx]["function"]["name"] += func_chunk["name"]

                                    if func_chunk.get("arguments"):
                                        tool_calls_map[tc_idx]["function"]["arguments"] += func_chunk["arguments"]

                except Exception:
                    pass

                return False

            try:
                self.server.handle_chat_completions(payload, stream_callback)

                result = {
                    "content": "".join(collected_text).strip(),
                    "reasoning_content": "".join(collected_reasoning).strip(),
                    "tool_calls": list(tool_calls_map.values()) if tool_calls_map else None,
                    "usage": usage_holder.get("usage"),
                }

                return result, abort_triggered

            except Exception as e:
                err_text = str(e)

                if "parse tool call arguments as JSON" in err_text:
                    print(
                        f"[Worker] tool call arguments 非法 JSON"
                        f"（可能是生成被截断，第 {idx + 1} 次尝试）: "
                        f"{err_text[:300]}"
                    )
                    return {
                        "content": "".join(collected_text).strip(),
                        "reasoning_content": "".join(collected_reasoning).strip(),
                        "tool_calls": None,
                        "usage": usage_holder.get("usage"),
                        "_tool_args_broken": True,
                    }, abort_triggered

                if collected_text or abort_triggered or self.abort_event.is_set():
                    result = {
                        "content": "".join(collected_text).strip(),
                        "reasoning_content": "".join(collected_reasoning).strip(),
                        "tool_calls": list(tool_calls_map.values()) if tool_calls_map else None,
                        "usage": usage_holder.get("usage"),
                    }
                    return result, abort_triggered

                if idx < len(payloads) - 1:
                    print(f"[Worker] enable_thinking 兼容回退 {idx + 1}: {err_text}")
                    continue

                print(f"[Worker] 推理请求失败: {err_text}")
                
        return {"content": "", "reasoning_content": "", "tool_calls": None, "usage": None}, False

    def _run_stream_completion_with_fallback(self, req_id, res_queue, msgs):
        payloads = self._build_thinking_fallback_payloads(msgs)
        usage_holder = {}

        for idx, payload in enumerate(payloads):
            if self.abort_event.is_set():
                return usage_holder.get("usage")

            emitted = False

            def stream_callback(chunk):
                nonlocal emitted

                if self.abort_event.is_set():
                    return True

                capture_usage_from_chunk(chunk, usage_holder)

                try:
                    choices = chunk.get("choices", [])
                    if choices:
                        delta = choices[0].get("delta", {})
                        content = delta.get("content", "")
                        if content:
                            res_queue.put((req_id, "chunk", content))
                            emitted = True
                except Exception:
                    pass

                return False

            try:
                self.server.handle_chat_completions(payload, stream_callback)

                return usage_holder.get("usage")

            except Exception as e:
                if emitted or self.abort_event.is_set():
                    return usage_holder.get("usage")

                if idx < len(payloads) - 1:
                    print(f"[Worker] enable_thinking 兼容回退 {idx + 1}: {e}")
                    continue

                print(f"[Worker] 流式推理请求失败: {e}")
                return usage_holder.get("usage")

    @staticmethod
    def _resolve_image_anchor(msgs, image_anchor_index):
        if image_anchor_index is not None:
            try:
                idx = int(image_anchor_index)
            except Exception:
                idx = -1
            if 0 <= idx < len(msgs):
                m = msgs[idx]
                if isinstance(m, dict) and m.get("role") == "user" \
                        and isinstance(m.get("content"), str):
                    return idx
        for i in range(len(msgs) - 1, -1, -1):
            m = msgs[i]
            if isinstance(m, dict) and m.get("role") == "user":
                return i
        return None

    def _prepare_messages(self, messages, image_paths=None, image_anchor_index=None):
        msgs = copy.deepcopy(messages)
        if not image_paths:
            return msgs
        if not self.mmproj_path:
            print("[Worker] 当前模型不支持视觉输入，已忽略图片")
            return msgs
        if isinstance(image_paths, str):
            image_paths = [image_paths]
        target_idx = self._resolve_image_anchor(msgs, image_anchor_index)
        if target_idx is None:
            return msgs
        original_content = msgs[target_idx].get("content")
        if not isinstance(original_content, str):
            return msgs
        multimodal_content = build_multimodal_content(
            original_content, image_paths
        )
        if isinstance(multimodal_content, list):
            msgs[target_idx]["content"] = multimodal_content
        return msgs
    
    # ----------------------------------------------------------
    def generate(self, messages, image_paths=None, tools=None, return_raw_dict=False,
                 image_anchor_index=None, max_tokens_override=None,
                 enable_thinking_override=None):
        if self.server is None:
            return None

        msgs = self._prepare_messages(messages, image_paths, image_anchor_index)
        
        self.abort_event.clear()

        resp_dict, abort_triggered = self._run_chat_completion_with_fallback(
            msgs, tools, enable_thinking_override, max_tokens_override
        )

        resp_dict["content"] = self._clean_reply(resp_dict.get("content", ""))
        resp_dict["kv_cache_used"] = probe_kv_cache_usage(self.server)

        if abort_triggered:
            if return_raw_dict:
                resp_dict["content"] = resp_dict["content"] if resp_dict["content"] else "（放弃思考）"
                return resp_dict
            return resp_dict["content"] if resp_dict["content"] else "（放弃思考）"

        if not resp_dict["content"] and not resp_dict.get("tool_calls"):
            if return_raw_dict:
                resp_dict["content"] = "（模型未返回内容）"
                return resp_dict
            return "（模型未返回内容）"

        if return_raw_dict:
            return resp_dict

        return resp_dict["content"]

    def generate_stream_to_queue(self, req_id, res_queue, messages, image_paths=None, image_anchor_index=None):
        if self.server is None:
            res_queue.put((req_id, "done", ""))
            return

        msgs = self._prepare_messages(messages, image_paths, image_anchor_index)
        
        self.abort_event.clear()

        usage = None

        try:
            usage = self._run_stream_completion_with_fallback(
                req_id,
                res_queue,
                msgs,
            )
        except Exception as e:
            print(f"[Worker] 流式推理错误: {e}")
        finally:
            kv = probe_kv_cache_usage(self.server)
            res_queue.put((req_id, "usage", {"usage": usage, "kv_cache_used": kv}))
            res_queue.put((req_id, "done", ""))


# ================================================================
# 子进程入口
# ================================================================
def _put_task_error(res_queue, task, err):
    try:
        cmd = task[0] if task else None
        req_id = task[1] if task and len(task) > 1 else 0
        if cmd == 'generate_stream':
            res_queue.put((req_id, "usage",
                           {"usage": None, "kv_cache_used": None,
                            "error": str(err)}))
            res_queue.put((req_id, "done", ""))
        else:
            res_queue.put((req_id, None))
    except Exception:
        pass

def _engine_worker_process(cmd_queue, res_queue,
                           use_gpu, use_mmproj, abort_event):
    try:
        engine = _RealXllamaEngine(abort_event)
        success = engine.start_server(use_gpu=use_gpu, use_mmproj=use_mmproj)
        mmproj_path = engine.mmproj_path if success else None
        capabilities = {}
        if success and engine.model_path:
            model_name = os.path.basename(engine.model_path)
            capabilities = match_capabilities(model_name)
            print(f"[Worker] 模型能力: {capabilities}")
        res_queue.put((0, {
            "success": success,
            "mmproj_path": mmproj_path,
            "capabilities": capabilities,
        }))
        if not success:
            return
        try:
            parent = mp.parent_process()
        except Exception:
            parent = None
        while True:
            task = None
            try:
                try:
                    task = cmd_queue.get(timeout=5)
                except queue.Empty:
                    if parent is not None and not parent.is_alive():
                        print("[Worker] 主进程已退出，worker 自行结束")
                        break
                    continue
                if task is None:
                    break
                cmd = task[0]
                req_id = task[1] if len(task) > 1 else 0
                if cmd == 'generate':
                    res = engine.generate(*task[2:])
                    res_queue.put((req_id, res))
                elif cmd == 'generate_stream':
                    engine.generate_stream_to_queue(req_id, res_queue, *task[2:])
                elif cmd == 'ping':
                    res_queue.put((req_id, True))
                elif cmd == 'stop':
                    engine.stop_server()
                    break
            except (EOFError, OSError):
                print("[Worker] 命令管道已关闭，worker 结束")
                break
            except Exception as e:
                print(f"[Worker] 任务异常: {e}")
                import traceback
                traceback.print_exc()
                _put_task_error(res_queue, task, e)
        engine.stop_server()
    except Exception as e:
        print(f"[Worker] 致命异常: {e}")
        import traceback
        traceback.print_exc()
        try:
            res_queue.put((0, False))
        except Exception:
            pass

# ================================================================
# 主进程代理
# ================================================================
class XllamaEngine:

    def __init__(self):
        self.ctx = mp.get_context('spawn')
        self.cmd_queue = self.ctx.Queue()
        self.res_queue = self.ctx.Queue()
        self.abort_event = self.ctx.Event()
        self.process = None
        self._is_ready = False
        self._req_lock = threading.Lock()
        self._req_counter = 0
        self.capabilities = {}
        self.mmproj_path = None
        self.last_stream_usage = None
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._dispatcher = None
        self._dispatch_stop = None
        
    @property
    def server(self):
        return "ProxyServer" if self._is_ready else None

    def start_server(self, use_gpu=False, use_mmproj=True):
        if self.process is not None and self.process.is_alive():
            return self._is_ready
        self.cmd_queue = self.ctx.Queue()
        self.res_queue = self.ctx.Queue()
        self.abort_event = self.ctx.Event()
        with self._pending_lock:
            self._pending.clear()
        self._dispatch_stop = threading.Event()
        handshake = self._register(0)
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop,
            args=(self.res_queue, self._dispatch_stop),
            daemon=True,
        )
        self._dispatcher.start()
        self.process = self.ctx.Process(
            target=_engine_worker_process,
            args=(self.cmd_queue, self.res_queue,
                  use_gpu, use_mmproj, self.abort_event),
            daemon=True,
        )
        self.process.start()
        try:
            deadline = time.time() + 300
            while True:
                try:
                    item = handshake.get(timeout=1)
                    break
                except queue.Empty:
                    if not self._worker_alive():
                        print(f"[XllamaEngine] 子进程异常退出 "
                              f"exitcode={self.process.exitcode}"
                              f"（3 / 负值 / 0xC0000409 多为底层 GGML_ASSERT abort）")
                        self._is_ready = False
                        self.stop_server()
                        return False
                    if time.time() >= deadline:
                        raise queue.Empty
            if isinstance(item, tuple) and len(item) >= 2:
                data = item[1]
                if isinstance(data, dict):
                    success = data.get("success", False)
                    self.mmproj_path = data.get("mmproj_path")
                    self.capabilities = data.get("capabilities", {}) or {}
                else:
                    success = bool(data)
                    self.mmproj_path = None
                    self.capabilities = {}
            else:
                success = False
                self.mmproj_path = None
                self.capabilities = {}
            self._is_ready = bool(success)
            if self._is_ready:
                print(f"[XllamaEngine] 能力标志: {self.capabilities}")
            return self._is_ready
        except queue.Empty:
            print("[XllamaEngine] 子进程加载超时")
            self._is_ready = False
            self.stop_server()
            return False
        except Exception as e:
            print(f"[XllamaEngine] 等待子进程异常: {e}")
            self._is_ready = False
            self.stop_server()
            return False
        finally:
            self._unregister(0)
            
    def _worker_alive(self):
        proc = self.process
        return proc is not None and proc.is_alive()

    @staticmethod
    def _gen_timeout():
        return max(1, env_int("XLLAMA_GEN_TIMEOUT", 600))

    # ---------- 请求响应路由 ----------
    def _register(self, req_id):
        inbox = queue.Queue()
        with self._pending_lock:
            self._pending[req_id] = inbox
        return inbox

    def _unregister(self, req_id):
        with self._pending_lock:
            self._pending.pop(req_id, None)

    def _dispatch_loop(self, res_q, stop_event):
        while not stop_event.is_set():
            try:
                item = res_q.get(timeout=0.5)
            except queue.Empty:
                continue
            except (EOFError, OSError, ValueError):
                break
            except Exception:
                continue
            if not isinstance(item, tuple) or not item:
                continue
            with self._pending_lock:
                inbox = self._pending.get(item[0])
            if inbox is not None:
                inbox.put(item)

    @staticmethod
    def _join_dispatcher(t):
        if t is not None:
            try:
                t.join(timeout=1.5)
            except Exception:
                pass
            
    def generate(self, messages, image_paths=None, tools=None,
                 return_raw_dict=False, image_anchor_index=None,
                 max_tokens_override=None, enable_thinking_override=None):
        if not self._is_ready or not self._worker_alive():
            self._is_ready = False
            return None
        timeout_s = self._gen_timeout()
        with self._req_lock:
            if not self._is_ready or not self._worker_alive():
                self._is_ready = False
                return None
            self._req_counter += 1
            req_id = self._req_counter
            inbox = self._register(req_id)
            try:
                self.cmd_queue.put(('generate', req_id, messages, image_paths,
                                    tools, return_raw_dict, image_anchor_index,
                                    max_tokens_override, enable_thinking_override))
                deadline = time.time() + timeout_s
                while True:
                    try:
                        item = inbox.get(timeout=1)
                    except queue.Empty:
                        if not self._worker_alive():
                            print("[XllamaEngine] 子进程已退出，generate 中止")
                            self._is_ready = False
                            return None
                        if time.time() >= deadline:
                            print(f"[XllamaEngine] generate 超时（{timeout_s}s），"
                                  f"req_id={req_id}，已请求中止")
                            self.abort_event.set()
                            return None
                        continue
                    if item is None or len(item) != 2:
                        continue
                    return item[1]
            finally:
                self._unregister(req_id)

    def generate_stream(self, messages, image_paths=None, image_anchor_index=None):
        if not self._is_ready or not self._worker_alive():
            self._is_ready = False
            return
        timeout_s = self._gen_timeout()
        with self._req_lock:
            if not self._is_ready or not self._worker_alive():
                self._is_ready = False
                return
            self.last_stream_usage = None
            self._req_counter += 1
            req_id = self._req_counter
            inbox = self._register(req_id)
            try:
                self.cmd_queue.put(('generate_stream', req_id, messages,
                                    image_paths, image_anchor_index))
                idle_deadline = time.time() + timeout_s
                while True:
                    try:
                        item = inbox.get(timeout=1)
                    except queue.Empty:
                        if not self._worker_alive():
                            print("[XllamaEngine] 子进程已退出，generate_stream 中止")
                            self._is_ready = False
                            break
                        if time.time() >= idle_deadline:
                            print(f"[XllamaEngine] generate_stream 空闲超时"
                                  f"（{timeout_s}s），req_id={req_id}，已请求中止")
                            self.abort_event.set()
                            break
                        continue
                    if item is None or len(item) != 3:
                        continue
                    _, msg_type, data = item
                    if msg_type == 'chunk':
                        idle_deadline = time.time() + timeout_s
                        yield data
                    elif msg_type == 'usage':
                        self.last_stream_usage = data
                    elif msg_type == 'done':
                        break
            finally:
                self._unregister(req_id)
                
    def abort_generation(self):
        if self._is_ready:
            self.abort_event.set()

    def supports_function_calling(self) -> bool:
        return bool(self.capabilities.get("function_calling", True))

    def stop_server(self):
        self._is_ready = False
        self.capabilities = {}
        if self._dispatch_stop is not None:
            self._dispatch_stop.set()
        disp = self._dispatcher
        self._dispatcher = None
        self._dispatch_stop = None
        with self._pending_lock:
            self._pending.clear()
        proc = self.process
        cmd_q = self.cmd_queue
        res_q = self.res_queue
        self.process = None
        if proc is not None and proc.is_alive():
            try:
                cmd_q.put(('stop', 0, None))
            except Exception:
                pass
            threading.Thread(
                target=self._async_cleanup,
                args=(proc, cmd_q, res_q, disp),
                daemon=True,
            ).start()
        else:
            self._join_dispatcher(disp)
            self._drain_queue(cmd_q)
            self._drain_queue(res_q)

    def _async_cleanup(self, proc, cmd_q, res_q, disp=None):
        try:
            proc.join(timeout=10)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=3)
            if proc.is_alive():
                try:
                    proc.kill()
                except Exception:
                    pass
                proc.join(timeout=3)
        except Exception:
            pass
        try:
            proc.close()
        except Exception:
            pass
        self._join_dispatcher(disp)
        self._drain_queue(cmd_q)
        self._drain_queue(res_q)
        
    @staticmethod
    def _drain_queue(q):
        if q is None:
            return
        try:
            while True:
                q.get_nowait()
        except Exception:
            pass
        try:
            q.cancel_join_thread()
        except Exception:
            pass
        try:
            q.close()
        except Exception:
            pass
