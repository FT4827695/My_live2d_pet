# -*- coding: utf-8 -*-
import json
import threading
import re

class ConversationStore:
    MAX_TRACE_HEAD = 160
    SUMMARY_HEADER = "\n\n[历史对话摘要（系统压缩，只有结论没有原文）]\n"
    SUMMARY_FOOTER = "\n[摘要结束]\n"

    def __init__(self, max_turns: int = 0):
        self.max_turns = int(max_turns or 0)
        self._turns = []
        self._summary = ""
        self._summary_turns = 0
        self._epoch = 0
        self._lock = threading.RLock()

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch
        
    # ---------- 写 ----------
    def append_turn(self, user: str, assistant: str, tool_trace=None):
        with self._lock:
            self._turns.append({
                "user": user or "",
                "assistant": assistant or "",
                "tool_trace": tool_trace or [],
            })
            if self.max_turns > 0 and len(self._turns) > self.max_turns:
                self._turns = self._turns[-self.max_turns:]
                self._epoch += 1

    def clear(self):
        with self._lock:
            self._turns.clear()
            self._summary = ""
            self._summary_turns = 0
            self._epoch += 1


    # ---------- 摘要 ----------
    @property
    def summary(self) -> str:
        with self._lock:
            return self._summary

    @property
    def summary_turns(self) -> int:
        with self._lock:
            return self._summary_turns

    def snapshot_for_compaction(self):
        with self._lock:
            return self._summary, list(self._turns), self._epoch

    def commit_compaction(self, new_summary: str, consumed_turns: int, epoch) -> bool:
        with self._lock:
            if int(epoch) != self._epoch:
                return False
            n = int(consumed_turns)
            if n <= 0 or n > len(self._turns):
                return False
            self._summary = (new_summary or "").strip()
            self._turns = self._turns[n:]
            self._summary_turns += n
            self._epoch += 1
            return True

    def drop_oldest(self, count: int) -> int:
        with self._lock:
            n = min(max(0, int(count)), len(self._turns))
            if n:
                self._turns = self._turns[n:]
                self._epoch += 1
            return n
        
    def estimate_tokens(self, estimate_fn) -> int:
        with self._lock:
            total = estimate_fn(self._summary) if self._summary else 0
            for t in self._turns:
                total += estimate_fn(t["user"]) + estimate_fn(
                    self._compose_assistant_content(
                        t["assistant"], t.get("tool_trace") or []
                    )
                )
            return total

    # ---------- 工具摘要 ----------
    _TRACE_DROP_PREFIXES = ("可导出结果", "若导出的不是", "本轮保存已完成", "（该文件此前已生成")

    @classmethod
    def _slim_trace(cls, name, args, head):
        try:
            if name == "export_result":
                slim_args = {k: args.get(k) for k in ("format", "result_id")
                             if args.get(k) is not None}
                lines = [ln for ln in head.splitlines()
                         if ln.strip() and not ln.strip().startswith(cls._TRACE_DROP_PREFIXES)]
                return slim_args, (lines[0] if lines else "")
            if name == "image_operate":
                ops = args.get("ops") or []
                op_names = [str(o.get("op")) for o in ops if isinstance(o, dict)]
                return {"file_no": args.get("file_no"), "ops": op_names}, \
                       (head.splitlines()[0] if head else "")
        except Exception:
            pass
        return args, head
    
    @classmethod
    def _format_tool_trace(cls, tool_trace) -> str:
        if not tool_trace:
            return ""
        lines = ["\n[上轮工具调用]"]
        for t in tool_trace:
            name = t.get("name", "?")
            args = t.get("args") or {}
            ok = bool(t.get("ok", False))
            head = str(t.get("result_head", "") or "").strip()
            args, head = cls._slim_trace(name, args, head)
            if len(head) > cls.MAX_TRACE_HEAD:
                head = head[:cls.MAX_TRACE_HEAD] + "..."
            try:
                args_str = json.dumps(args, ensure_ascii=False)
            except Exception:
                args_str = str(args)
            if len(args_str) > 80:
                args_str = args_str[:80] + "..."
            status = "成功" if ok else "失败"
            if head:
                lines.append(f"- {name}({args_str}) → {status}：{head}")
            else:
                lines.append(f"- {name}({args_str}) → {status}")
        return "\n".join(lines)

    _FACT_EXPORT_RE = re.compile(r"已成功保存到桌面：([^\s\n]+)")

    @classmethod
    def turn_facts_line(cls, tool_trace) -> str:
        if not tool_trace:
            return ""
        parts, files = [], []
        for t in tool_trace:
            if not t.get("ok"):
                continue
            n, a = t.get("name"), (t.get("args") or {})
            if n == "view_cached_image":
                parts.append(f"查看{a.get('file_no','?')}号图片")
            elif n == "image_operate":
                names = "、".join(str(o.get("op")) for o in (a.get("ops") or [])
                                 if isinstance(o, dict))
                parts.append(f"编辑{a.get('file_no','?')}号图片({names})")
            elif n == "execute_python_code":
                parts.append("执行计算")
            elif n == "export_result":
                m = cls._FACT_EXPORT_RE.search(str(t.get("result_head") or ""))
                if m:
                    files.append(m.group(1))
        seg = "、".join(dict.fromkeys(parts))
        if files:
            seg = (seg + "；" if seg else "") + "已导出文件 " + "、".join(dict.fromkeys(files))
        return seg

    @classmethod
    def _compose_assistant_content(cls, assistant_text: str, tool_trace) -> str:
        return assistant_text or ""

    def recent_operation_facts(self, max_turns=3, max_chars=500) -> str:
        with self._lock:
            lines = [s for s in (self.turn_facts_line(t.get("tool_trace") or [])
                                 for t in self._turns[-max_turns:]) if s]
            if not lines:
                return ""
            body = "\n".join(lines)[-max_chars:]
            return ("[系统操作记录（客观事实，供参考；这不是你的输出格式，禁止在回复中复述）]\n"
                    + body + "\n")
        
    @classmethod
    def compose_assistant(cls, assistant_text: str, tool_trace) -> str:
        return cls._compose_assistant_content(assistant_text, tool_trace)

    # ---------- 读 ----------
    def build_api_messages(self, system, user_content, estimate_fn,
                           max_prompt_tokens, image_tokens=0):
        with self._lock:
            sys_text = system or ""
            if self._summary:
                sys_text += self.SUMMARY_HEADER + self._summary + self.SUMMARY_FOOTER
            fixed = (estimate_fn(sys_text) + estimate_fn(user_content)
                     + max(0, image_tokens))
            remaining = max_prompt_tokens - fixed
            selected = []
            if remaining > 0:
                used = 0
                for turn in reversed(self._turns):
                    u = turn["user"]
                    a = self._compose_assistant_content(
                        turn["assistant"], turn.get("tool_trace") or []
                    )
                    need = estimate_fn(u) + estimate_fn(a)
                    if used + need > remaining:
                        break
                    selected.append((u, a))
                    used += need
            selected.reverse()
            flat = []
            for u, a in selected:
                flat.append({"role": "user", "content": u})
                flat.append({"role": "assistant", "content": a})
            return [
                {"role": "system", "content": sys_text},
                *flat,
                {"role": "user", "content": user_content},
            ]

    def to_flat_list(self):
        with self._lock:
            flat = []
            for turn in self._turns:
                flat.append({"role": "user", "content": turn["user"]})
                flat.append({
                    "role": "assistant",
                    "content": self._compose_assistant_content(
                        turn["assistant"], turn.get("tool_trace") or []
                    ),
                })
            return flat

    def __len__(self):
        with self._lock:
            return len(self._turns)
