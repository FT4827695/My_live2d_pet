"""
多人格模板存储层：单文件多模板 + 旧格式迁移 + 原子写入。
"""

import os
import json
import uuid
from typing import Callable, Dict, List, Optional

SCHEMA_VERSION = 2
DEFAULT_NAME = "雫"
DEFAULT_DESCRIPTION = "你是桌面助手，一个可爱、有一点点傲娇的二次元少女角色。"


class CharacterStoreError(Exception):
    """人设存储层异常。"""
    pass
    
def _new_id() -> str:
    return "p_" + uuid.uuid4().hex[:10]


def _clean_name(value) -> str:
    return str(value or "").strip().replace("\n", " ").replace("\r", " ")


def _clean_desc(value) -> str:
    return str(value or "").strip()


class CharacterStore:
    def __init__(self, path_provider: Callable[[], str]):
        self._path_provider = path_provider
        self._templates: List[Dict[str, str]] = []
        self._active_id: str = ""
        self.load_error: str = ""
        self.reload()
        
    # ==================== 路径 ====================
    @property
    def path(self) -> str:
        try:
            return self._path_provider()
        except Exception:
            return os.path.join(os.getcwd(), "config", "character.json")

    # ==================== 读取 ====================
    def reload(self) -> "CharacterStore":
        self._templates = []
        self._active_id = ""
        self.load_error = ""

        path = self.path
        data = None
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                self.load_error = f"人设文件读取失败，已使用默认值：{e}"
                data = None

        if isinstance(data, dict):
            raw = data.get("templates")
            if isinstance(raw, list) and raw:
                seen = set()
                for item in raw:
                    if not isinstance(item, dict):
                        continue
                    tid = str(item.get("id") or "").strip()
                    if not tid or tid in seen:
                        tid = _new_id()
                    seen.add(tid)
                    self._templates.append({
                        "id": tid,
                        "name": _clean_name(item.get("name")) or DEFAULT_NAME,
                        "character_description":
                            _clean_desc(item.get("character_description")) or DEFAULT_DESCRIPTION,
                    })
                if self._templates:
                    aid = str(data.get("active_id") or "").strip()
                    self._active_id = aid if self.index_of(aid) >= 0 else self._templates[0]["id"]

        if not self._templates:
            name, desc = DEFAULT_NAME, DEFAULT_DESCRIPTION
            if isinstance(data, dict):
                name = _clean_name(data.get("name")) or DEFAULT_NAME
                desc = _clean_desc(data.get("character_description")) or DEFAULT_DESCRIPTION
            tid = _new_id()
            self._templates = [{"id": tid, "name": name, "character_description": desc}]
            self._active_id = tid

        return self
    
    # ==================== 查询 ====================
    def templates(self) -> List[Dict[str, str]]:
        return [dict(t) for t in self._templates]

    def count(self) -> int:
        return len(self._templates)

    def index_of(self, tid: str) -> int:
        for i, t in enumerate(self._templates):
            if t["id"] == tid:
                return i
        return -1

    def get(self, tid: str) -> Optional[Dict[str, str]]:
        i = self.index_of(tid)
        return dict(self._templates[i]) if i >= 0 else None

    def at(self, index: int) -> Optional[Dict[str, str]]:
        if 0 <= index < len(self._templates):
            return dict(self._templates[index])
        return None

    @property
    def active_id(self) -> str:
        return self._active_id

    def active(self) -> Dict[str, str]:
        return self.get(self._active_id) or dict(self._templates[0])

    def unique_name(self, base: str) -> str:
        base = _clean_name(base) or "新人格"
        existing = {t["name"] for t in self._templates}
        if base not in existing:
            return base
        n = 2
        while f"{base} {n}" in existing:
            n += 1
        return f"{base} {n}"

    # ==================== 内存态修改 ====================
    def set_active(self, tid: str) -> bool:
        if self.index_of(tid) < 0:
            return False
        self._active_id = tid
        return True

    def update(self, tid: str, name: str, desc: str) -> bool:
        i = self.index_of(tid)
        if i < 0:
            return False
        self._templates[i]["name"] = _clean_name(name) or DEFAULT_NAME
        self._templates[i]["character_description"] = _clean_desc(desc) or DEFAULT_DESCRIPTION
        return True

    def create(self, name: Optional[str] = None, desc: Optional[str] = None) -> Dict[str, str]:
        tpl = {
            "id": _new_id(),
            "name": self.unique_name(name or "新人格"),
            "character_description": _clean_desc(desc) or DEFAULT_DESCRIPTION,
        }
        self._templates.append(tpl)
        return dict(tpl)

    def duplicate(self, tid: str, name: Optional[str] = None,
                  desc: Optional[str] = None) -> Optional[Dict[str, str]]:
        src = self.get(tid)
        if src is None:
            return None
        tpl = {
            "id": _new_id(),
            "name": self.unique_name(name or (src["name"] + " 副本")),
            "character_description":
                _clean_desc(desc) if desc is not None else src["character_description"],
        }
        i = self.index_of(tid)
        self._templates.insert(i + 1, tpl)
        return dict(tpl)

    def delete(self, tid: str) -> bool:
        if len(self._templates) <= 1:
            return False
        i = self.index_of(tid)
        if i < 0:
            return False
        self._templates.pop(i)
        if self._active_id == tid:
            self._active_id = self._templates[min(i, len(self._templates) - 1)]["id"]
        return True

    # ==================== 落盘 ====================
    def commit(self) -> None:
        path = self.path
        tmp = None
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)

            active = self.active()
            data = {
                "schema_version": SCHEMA_VERSION,
                "active_id": self._active_id,
                "templates": [dict(t) for t in self._templates],
                "name": active["name"],
                "character_description": active["character_description"],
            }

            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            os.replace(tmp, path)
            tmp = None
        except Exception as e:
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass
            raise CharacterStoreError(str(e))
