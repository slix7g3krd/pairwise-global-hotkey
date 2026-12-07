"""全局快捷键注册、冲突检测与触发调度。

本模块围绕六类真实缺陷提供修复入口：

1. 注册失败要有提示          -> hky_register_notice / HotkeyManager.register
2. 输入态按屏蔽触发          -> hky_input_mute
3. 冲突按占用检测            -> hky_conflict_detect
4. 修改按注销旧键            -> hky_unregister_old / HotkeyManager.change_hotkey
5. 后台按全局注册            -> hky_background_register
6. 触发按去重                -> hky_dedupe

实现只用标准库。操作系统的全局热键表由 :class:`HotkeyBackend` 抽象出来，
注册关系挂在 OS 层而不是窗口层，因此窗口最小化到托盘后快捷键仍然有效。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# 规范化常量
# ---------------------------------------------------------------------------

MOD_CTRL = "ctrl"
MOD_ALT = "alt"
MOD_SHIFT = "shift"
MOD_META = "meta"

# 规范顺序：保证相同的物理组合总是得到相同的 spec_id / 指纹。
_MOD_ORDER = {MOD_CTRL: 0, MOD_ALT: 1, MOD_SHIFT: 2, MOD_META: 3}
_MOD_DISPLAY = {
    MOD_CTRL: "Ctrl",
    MOD_ALT: "Alt",
    MOD_SHIFT: "Shift",
    MOD_META: "Win",
}
_MOD_ALIASES = {
    "ctrl": MOD_CTRL,
    "control": MOD_CTRL,
    "alt": MOD_ALT,
    "option": MOD_ALT,
    "shift": MOD_SHIFT,
    "meta": MOD_META,
    "win": MOD_META,
    "windows": MOD_META,
    "super": MOD_META,
    "cmd": MOD_META,
    "command": MOD_META,
}

DEFAULT_APP_ID = 1
DEFAULT_HOTKEY_ID = "ctrl+alt+s"
DEFAULT_DEBOUNCE = 0.5  # 同一热键两次触发的最小间隔（秒）

# 注册失败时依次尝试的兜底候选。默认热键刻意避开了被输入法占用的 Ctrl+Shift+S。
FALLBACK_CANDIDATE_IDS = (
    "ctrl+alt+s",
    "ctrl+shift+a",
    "alt+shift+s",
    "ctrl+alt+x",
    "ctrl+shift+z",
)

# 模拟操作系统层面已经被别的程序占用的热键：spec_id -> 占用方名称。
# 对应用户报告：Ctrl+Shift+S 被输入法占用，按下后没有反应。
DEFAULT_OCCUPIED: dict[str, str] = {
    "ctrl+shift+s": "输入法（IME）",
}

# 整数入参（虚拟键码）到键名。未知键码退化为 VK<n>，仍然可以确定性处理。
_VK_CODES: dict[int, str] = {
    8: "Backspace",
    9: "Tab",
    13: "Enter",
    16: "Shift",
    17: "Ctrl",
    18: "Alt",
    27: "Esc",
    32: "Space",
    46: "Del",
}
for _code in range(26):
    _VK_CODES[65 + _code] = chr(65 + _code)
for _code in range(10):
    _VK_CODES[48 + _code] = str(_code)


# ---------------------------------------------------------------------------
# 热键值对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hotkey:
    """不可变热键描述，modifiers 已按规范顺序排列且去重。"""

    modifiers: tuple[str, ...]
    key: str

    @property
    def spec_id(self) -> str:
        """稳定的机器标识，例如 ``ctrl+shift+s``。"""
        return "+".join((*self.modifiers, self.key.lower()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "modifiers": list(self.modifiers),
            "key": self.key,
            "id": self.spec_id,
        }


def _normalize_key(key: Any) -> str:
    if key is None or isinstance(key, bool):
        return ""
    if isinstance(key, int):
        return _VK_CODES.get(key, f"VK{key}")
    text = str(key).strip()
    if not text:
        return ""
    if len(text) == 1:
        return text.upper()
    return text[0].upper() + text[1:]


def _normalize_modifiers(modifiers: Any) -> tuple[str, ...]:
    if modifiers is None:
        return ()
    if isinstance(modifiers, str):
        modifiers = [part for part in modifiers.replace(" ", "").split("+") if part]
    seen: list[str] = []
    for raw in modifiers:
        name = _MOD_ALIASES.get(str(raw).strip().lower(), str(raw).strip().lower())
        if name and name not in seen:
            seen.append(name)
    return tuple(sorted(seen, key=lambda mod: _MOD_ORDER.get(mod, 99)))


def build_hotkey(modifiers: Any = None, key: Any = None, *args: Any) -> Hotkey:
    """构建规范热键。

    支持的写法：

    - ``build_hotkey(["ctrl", "shift"], "s")``
    - ``build_hotkey("Ctrl+Shift+S")``
    - ``build_hotkey(83)``  （虚拟键码；没有修饰键，校验时会明确报错）
    """
    if isinstance(modifiers, Hotkey) and key is None:
        return modifiers
    if isinstance(modifiers, str) and key is None and "+" in modifiers:
        parts = [part.strip() for part in modifiers.split("+") if part.strip()]
        if not parts:
            return Hotkey((), "")
        return Hotkey(_normalize_modifiers(parts[:-1]), _normalize_key(parts[-1]))
    if isinstance(modifiers, int) and not isinstance(modifiers, bool) and key is None:
        return Hotkey((), _VK_CODES.get(modifiers, f"VK{modifiers}"))
    return Hotkey(_normalize_modifiers(modifiers), _normalize_key(key))


def coerce_hotkey(target: Any = None) -> Hotkey:
    """把 Hotkey / dict / 字符串 / 键码 / None 统一收敛为 :class:`Hotkey`。"""
    if isinstance(target, Hotkey):
        return target
    if target is None:
        return build_hotkey(DEFAULT_HOTKEY_ID)
    if isinstance(target, dict):
        return build_hotkey(target.get("modifiers"), target.get("key"))
    if isinstance(target, str):
        if "+" in target:
            return build_hotkey(target)
        return Hotkey((), _normalize_key(target))
    if isinstance(target, int) and not isinstance(target, bool):
        return build_hotkey(target)
    return build_hotkey(getattr(target, "modifiers", None), getattr(target, "key", None))


def render_hotkey(spec: Any = None, *args: Any) -> str:
    """渲染为用户可读字符串，例如 ``Ctrl+Shift+S``；空热键返回“（未设置）”。"""
    hotkey = coerce_hotkey(spec)
    if not hotkey.key:
        return "（未设置）"
    tokens = [_MOD_DISPLAY.get(mod, mod.capitalize()) for mod in hotkey.modifiers]
    tokens.append(hotkey.key)
    return "+".join(tokens)


def validate_hotkey(spec: Any = None, *args: Any) -> dict[str, Any]:
    """校验热键是否适合作为全局快捷键，返回结构化结果而不抛异常。"""
    hotkey = coerce_hotkey(spec)
    errors: list[str] = []

    unknown = [mod for mod in hotkey.modifiers if mod not in _MOD_ORDER]
    if unknown:
        errors.append(f"未知修饰键：{', '.join(unknown)}")
    if not hotkey.key:
        errors.append("缺少主键")
    elif hotkey.key.lower() in _MOD_ORDER or hotkey.key in {"Shift", "Ctrl", "Alt", "Win"}:
        errors.append("主键不能是修饰键")
    if not hotkey.modifiers:
        errors.append("全局快捷键必须至少包含一个修饰键，避免吞掉正常打字")

    return {"ok": not errors, "errors": errors, "spec": hotkey.to_dict()}


def load_hotkey(raw: Any = None, *args: Any) -> dict[str, Any]:
    """从持久化配置加载热键；缺失或非法时回退默认值并附带告警。"""
    warnings: list[str] = []
    source = "user"

    if not isinstance(raw, (dict, str, Hotkey)):
        warnings.append("配置缺失或格式无法识别，已恢复默认快捷键")
        hotkey = build_hotkey(DEFAULT_HOTKEY_ID)
        source = "default"
    else:
        try:
            hotkey = coerce_hotkey(raw)
        except Exception as exc:  # 防御性兜底，配置可能来自不可信来源
            warnings.append(f"配置解析失败：{exc}，已恢复默认快捷键")
            hotkey = build_hotkey(DEFAULT_HOTKEY_ID)
            source = "default"

    validation = validate_hotkey(hotkey)
    if not validation["ok"]:
        warnings.append("配置的快捷键不合法：" + "；".join(validation["errors"]))
        hotkey = build_hotkey(DEFAULT_HOTKEY_ID)
        source = "default"

    return {"spec": hotkey.to_dict(), "source": source, "warnings": warnings}


def determinism_hotkey(spec: Any = None, *args: Any) -> dict[str, Any]:
    """返回跨进程稳定的热键身份。

    不使用内置 ``hash()``（它会按进程随机加盐），而由规范化后的字段派生。
    """
    hotkey = coerce_hotkey(spec)
    fingerprint = f"{hotkey.spec_id}:{len(hotkey.modifiers)}"
    return {
        "spec_id": hotkey.spec_id,
        "ordered_modifiers": list(hotkey.modifiers),
        "fingerprint": fingerprint,
    }


# ---------------------------------------------------------------------------
# 操作系统热键后端（全局资源，与窗口生命周期无关）
# ---------------------------------------------------------------------------


class HotkeyBackend:
    """模拟操作系统的全局热键注册表。

    ``occupied``
        已被其他程序（输入法等）占住、本进程拿不到的热键。
    ``registered``
        已经成功注册到 OS 的 ``spec_id -> owner``。

    注册关系保存在 OS 层，而不是窗口层，因此应用最小化到托盘后依然有效。
    """

    def __init__(self, occupied: Optional[dict[str, str]] = None):
        self.occupied: dict[str, str] = dict(DEFAULT_OCCUPIED if occupied is None else occupied)
        self.registered: dict[str, str] = {}
        self._lock = threading.RLock()

    def register(self, spec_id: str, owner: str) -> tuple[bool, str, Optional[str]]:
        with self._lock:
            occupant = self.occupied.get(spec_id)
            if occupant is not None:
                return False, "occupied", occupant
            holder = self.registered.get(spec_id)
            if holder is not None and holder != owner:
                return False, "internal", holder
            self.registered[spec_id] = owner
            return True, "ok", None

    def unregister(self, spec_id: str, owner: str) -> bool:
        with self._lock:
            if self.registered.get(spec_id) == owner:
                del self.registered[spec_id]
                return True
            return False

    def is_held(self, spec_id: str, owner: str) -> bool:
        with self._lock:
            return self.registered.get(spec_id) == owner


_DEFAULT_BACKEND = HotkeyBackend()


# ---------------------------------------------------------------------------
# 热键管理器
# ---------------------------------------------------------------------------


class HotkeyManager:
    """注册 / 冲突 / 改键 / 托盘 / 输入态 / 去重 / 审计 的状态机。"""

    def __init__(
        self,
        app_id: int = DEFAULT_APP_ID,
        backend: Optional[HotkeyBackend] = None,
        clock: Callable[[], float] = time.monotonic,
        debounce: float = DEFAULT_DEBOUNCE,
    ):
        self.app_id = app_id
        self.owner = f"app:{app_id}"
        self.backend = backend if backend is not None else _DEFAULT_BACKEND
        self.clock = clock
        self.debounce = debounce

        self.binding: Optional[Hotkey] = None
        self.window_visible = True
        self.input_focused = False

        self._last_trigger_at: dict[str, float] = {}
        self._seq = 0
        self._lock = threading.RLock()
        self.audit_log: list[dict[str, Any]] = []
        self.metrics: dict[str, int] = {
            "register_ok": 0,
            "register_failed": 0,
            "conflict": 0,
            "unregistered": 0,
            "triggered": 0,
            "muted_input": 0,
            "deduped": 0,
            "background_sync": 0,
        }

    # -- 内部工具 ---------------------------------------------------------

    def _now(self) -> float:
        return self.clock()

    def _audit(
        self, action: str, spec_id: Optional[str], result: str, **detail: Any
    ) -> dict[str, Any]:
        self._seq += 1
        entry = {
            "seq": self._seq,
            "ts": self._now(),
            "actor": self.owner,
            "action": action,
            "spec_id": spec_id,
            "result": result,
            "detail": detail,
        }
        self.audit_log.append(entry)
        return entry

    def _active_ids(self) -> list[str]:
        with self.backend._lock:
            return [
                spec_id
                for spec_id, owner in self.backend.registered.items()
                if owner == self.owner
            ]

    def _release(self, hotkey: Hotkey) -> bool:
        """注销一个热键并清理其防抖状态。"""
        released = self.backend.unregister(hotkey.spec_id, self.owner)
        self._last_trigger_at.pop(hotkey.spec_id, None)
        return released

    # -- 冲突 / 注册 / 提示 ----------------------------------------------

    def detect_conflict(self, spec: Any) -> dict[str, Any]:
        """检测热键是否被系统程序占用，或已被应用内其他实例注册。"""
        hotkey = coerce_hotkey(spec)
        with self.backend._lock:
            occupant = self.backend.occupied.get(hotkey.spec_id)
            other_owner = None
            if occupant is None:
                holder = self.backend.registered.get(hotkey.spec_id)
                if holder is not None and holder != self.owner:
                    other_owner = holder
        return {
            "conflict": occupant is not None or other_owner is not None,
            "spec_id": hotkey.spec_id,
            "render": render_hotkey(hotkey),
            "occupant": occupant,
            "other_owner": other_owner,
        }

    def register(self, spec: Any) -> dict[str, Any]:
        """注册全局热键。

        注册失败时不再静默：返回结构化原因、面向用户的提示和兜底推荐。
        """
        with self._lock:
            hotkey = coerce_hotkey(spec)
            validation = validate_hotkey(hotkey)
            if not validation["ok"]:
                self.metrics["register_failed"] += 1
                self._audit("register", hotkey.spec_id, "invalid", errors=validation["errors"])
                return {
                    "ok": False,
                    "reason": "invalid",
                    "spec": hotkey.to_dict(),
                    "notice": hky_register_notice("invalid", validation=validation),
                }

            conflict = self.detect_conflict(hotkey)
            if conflict["conflict"]:
                self.metrics["register_failed"] += 1
                self.metrics["conflict"] += 1
                self._audit(
                    "register",
                    hotkey.spec_id,
                    "conflict",
                    occupant=conflict["occupant"],
                    other_owner=conflict["other_owner"],
                )
                return {
                    "ok": False,
                    "reason": "occupied" if conflict["occupant"] else "internal",
                    "spec": hotkey.to_dict(),
                    "conflict": conflict,
                    "notice": hky_register_notice(conflict),
                    "fallback": fallback_hotkey(self.app_id),
                }

            # 同一应用改绑时先注销旧键，避免新旧两个热键同时挂在 OS 注册表上。
            previous = self.binding
            if previous is not None and previous.spec_id != hotkey.spec_id:
                self._release(previous)
                self.metrics["unregistered"] += 1
                self._audit("register", previous.spec_id, "replaced_before_register")

            ok, _, _ = self.backend.register(hotkey.spec_id, self.owner)
            if not ok:  # detect_conflict 已覆盖两条失败路径，这里仅作最后防线
                self.metrics["register_failed"] += 1
                return {
                    "ok": False,
                    "reason": "backend_refused",
                    "spec": hotkey.to_dict(),
                    "notice": hky_register_notice("backend_refused"),
                }

            self.binding = hotkey
            self.metrics["register_ok"] += 1
            self._audit("register", hotkey.spec_id, "ok")
            return {"ok": True, "reason": "ok", "spec": hotkey.to_dict(), "notice": None}

    def unregister(self) -> dict[str, Any]:
        """注销当前热键，返回旧键是否已经彻底失效。"""
        with self._lock:
            old = self.binding
            if old is None:
                return {
                    "unregistered": None,
                    "released": False,
                    "ok": True,
                    "active_ids": self._active_ids(),
                }
            released = self._release(old)
            self.binding = None
            self.metrics["unregistered"] += 1
            self._audit("unregister", old.spec_id, "ok" if released else "not_held")
            return {
                "unregistered": old.spec_id,
                "released": released,
                "ok": released,
                "active_ids": self._active_ids(),
            }

    def change_hotkey(self, new_spec: Any) -> dict[str, Any]:
        """改键：先注销旧键再注册新键；新键失败时回滚旧键。"""
        with self._lock:
            old = self.binding
            old_id = old.spec_id if old is not None else None

            if old is not None:
                self._release(old)
                self.binding = None
                self.metrics["unregistered"] += 1

            result = self.register(new_spec)
            result["old_spec_id"] = old_id
            result["old_still_active"] = (
                old_id is not None and self.backend.is_held(old_id, self.owner)
            )

            if not result["ok"] and old is not None:
                # 新键没注册成功：恢复旧键，避免用户失去所有快捷键。
                self.backend.register(old.spec_id, self.owner)
                self.binding = old
                result["rollback"] = {"restored": old.spec_id}

            self._audit(
                "change",
                result.get("spec", {}).get("id"),
                "ok" if result["ok"] else "failed",
                old_spec_id=old_id,
                rollback=result.get("rollback"),
            )
            return result

    # -- 托盘 / 后台全局注册 ---------------------------------------------

    def minimize_to_tray(self) -> dict[str, Any]:
        """隐藏窗口到托盘；全局注册本身不依赖窗口可见性。"""
        with self._lock:
            self.window_visible = False
            self._audit(
                "lifecycle",
                self.binding.spec_id if self.binding is not None else None,
                "minimize_to_tray",
            )
            return {"window_visible": False}

    def sync_global_bindings(self) -> dict[str, Any]:
        """重新断言全局注册。

        托盘态、窗口隐藏或后端状态被重置后都可以调用；没有绑定时会先加载
        默认/持久化配置并完成注册，因此托盘应用启动后快捷键也能工作。
        """
        with self._lock:
            bindings: list[dict[str, Any]] = []
            if self.binding is None:
                loaded = load_hotkey(None)
                bindings.append(self.register(loaded["spec"]))
            elif self.backend.is_held(self.binding.spec_id, self.owner):
                bindings.append({"spec_id": self.binding.spec_id, "re_registered": False})
            else:
                ok, _, _ = self.backend.register(self.binding.spec_id, self.owner)
                bindings.append(
                    {"spec_id": self.binding.spec_id, "re_registered": True, "ok": ok}
                )

            self.metrics["background_sync"] += 1
            self._audit(
                "background_sync",
                self.binding.spec_id if self.binding is not None else None,
                "ok",
                window_visible=self.window_visible,
            )
            return {
                "ok": all(binding.get("ok", True) for binding in bindings),
                "window_visible": self.window_visible,
                "global": True,
                "bindings": bindings,
                "active_ids": self._active_ids(),
            }

    # -- 输入态屏蔽 -------------------------------------------------------

    def decide_input_mute(self, event: Any = None) -> dict[str, Any]:
        """输入框聚焦时屏蔽全局功能，同时把按键透传下去，不吞输入内容。"""
        evt = _coerce_event(event, self)
        input_focused = bool(evt.get("input_focused", self.input_focused))
        spec_id = evt.get("spec_id") or (
            self.binding.spec_id if self.binding is not None else "default"
        )

        if input_focused:
            return {
                "muted": True,
                "pass_through": True,  # 按键继续交给输入框
                "swallow": False,  # 不吞字符
                "deliver_to": "input_widget",
                "reason": "input_focus",
                "spec_id": spec_id,
            }
        return {
            "muted": False,
            "pass_through": False,
            "swallow": False,
            "deliver_to": "global_hotkey",
            "reason": None,
            "spec_id": spec_id,
        }

    # -- 触发与去重 -------------------------------------------------------

    def trigger(self, event: Any = None) -> dict[str, Any]:
        """处理一次触发：输入态屏蔽 -> 失效热键拦截 -> 防抖去重。"""
        with self._lock:
            evt = _coerce_event(event, self)
            spec_id = evt.get("spec_id") or (
                self.binding.spec_id if self.binding is not None else "default"
            )

            mute = self.decide_input_mute(evt)
            if mute["muted"]:
                self.metrics["muted_input"] += 1
                self._audit("trigger", spec_id, "muted_input", decision=mute)
                return {"accepted": False, "stage": "input_mute", **mute}

            # 改键后旧 id 已不在 OS 注册表，旧热键的触发必须被拦截。
            if self.binding is None or not self.backend.is_held(spec_id, self.owner):
                self._audit("trigger", spec_id, "released_hotkey")
                return {
                    "accepted": False,
                    "stage": "release_check",
                    "reason": "unknown_or_released_hotkey",
                    "spec_id": spec_id,
                }

            now = self._now()
            last = self._last_trigger_at.get(spec_id)
            if last is not None and (now - last) < self.debounce:
                # 拖车/长按会在一帧内重复投递同一热键，折叠为一次。
                self.metrics["deduped"] += 1
                self._audit(
                    "trigger",
                    spec_id,
                    "deduped",
                    gap=round(now - last, 6),
                    debounce=self.debounce,
                )
                return {
                    "accepted": False,
                    "stage": "dedupe",
                    "reason": "duplicate_within_debounce",
                    "spec_id": spec_id,
                    "retry_after": round(self.debounce - (now - last), 6),
                }

            self._last_trigger_at[spec_id] = now
            self.metrics["triggered"] += 1
            self._audit("trigger", spec_id, "accepted")
            return {"accepted": True, "stage": "fired", "spec_id": spec_id, "ts": now}

    # -- 快照 / 重放 -------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "binding": self.binding.spec_id if self.binding is not None else None,
            "metrics": dict(self.metrics),
            "active_ids": self._active_ids(),
        }

    def replay(self) -> dict[str, Any]:
        """把审计事件流重放到一个全新的管理器，校验状态是否可重建。"""
        fresh = HotkeyManager(
            self.app_id,
            backend=HotkeyBackend(occupied={}),
            clock=self.clock,
            debounce=self.debounce,
        )
        for entry in self.audit_log:
            action = entry["action"]
            spec_id = entry["spec_id"]
            result = entry["result"]

            if action == "register":
                if result == "ok" and spec_id:
                    fresh.binding = build_hotkey(spec_id)
                    fresh.backend.registered[spec_id] = fresh.owner
                    fresh.metrics["register_ok"] += 1
                elif result == "conflict":
                    fresh.metrics["register_failed"] += 1
                    fresh.metrics["conflict"] += 1
                elif result == "invalid":
                    fresh.metrics["register_failed"] += 1
                elif result == "replaced_before_register" and spec_id:
                    fresh.backend.registered.pop(spec_id, None)
                    if fresh.binding is not None and fresh.binding.spec_id == spec_id:
                        fresh.binding = None
                    fresh.metrics["unregistered"] += 1
            elif action == "unregister" and spec_id:
                fresh.backend.registered.pop(spec_id, None)
                if fresh.binding is not None and fresh.binding.spec_id == spec_id:
                    fresh.binding = None
                fresh.metrics["unregistered"] += 1
            elif action == "change":
                old_id = entry["detail"].get("old_spec_id")
                if result == "ok" and spec_id:
                    if old_id:
                        fresh.backend.registered.pop(old_id, None)
                        fresh.metrics["unregistered"] += 1
                    fresh.binding = build_hotkey(spec_id)
                    fresh.backend.registered[spec_id] = fresh.owner
                elif result == "failed" and old_id:
                    # 新键注册失败后的回滚：旧键恢复。
                    if old_id:
                        fresh.metrics["unregistered"] += 1
                    fresh.backend.registered[old_id] = fresh.owner
                    fresh.binding = build_hotkey(old_id)
            elif action == "trigger":
                if result == "accepted":
                    fresh.metrics["triggered"] += 1
                elif result == "muted_input":
                    fresh.metrics["muted_input"] += 1
                elif result == "deduped":
                    fresh.metrics["deduped"] += 1
            elif action == "background_sync":
                fresh.metrics["background_sync"] += 1

        replayed = fresh.snapshot()
        current = self.snapshot()
        return {
            "events": len(self.audit_log),
            "matches": (
                replayed["binding"] == current["binding"]
                and replayed["metrics"] == current["metrics"]
            ),
            "replayed": replayed,
            "current": current,
        }


def _coerce_event(event: Any, manager: HotkeyManager) -> dict[str, Any]:
    """把 dict / 事件序号 / 其它入参统一成事件字典。"""
    if isinstance(event, dict):
        return dict(event)
    binding_id = manager.binding.spec_id if manager.binding is not None else "default"
    if isinstance(event, int) and not isinstance(event, bool):
        return {"seq": event, "spec_id": binding_id}
    return {"spec_id": binding_id}


# ---------------------------------------------------------------------------
# 管理器注册表与对外 API
# ---------------------------------------------------------------------------

_MANAGERS: dict[int, HotkeyManager] = {}
_REGISTRY_LOCK = threading.RLock()


def get_manager(app_id: int = DEFAULT_APP_ID) -> HotkeyManager:
    with _REGISTRY_LOCK:
        manager = _MANAGERS.get(app_id)
        if manager is None:
            manager = HotkeyManager(app_id)
            _MANAGERS[app_id] = manager
        return manager


def create_manager(
    app_id: int = DEFAULT_APP_ID,
    backend: Optional[HotkeyBackend] = None,
    clock: Optional[Callable[[], float]] = None,
    debounce: float = DEFAULT_DEBOUNCE,
) -> HotkeyManager:
    """创建隔离的管理器（多实例/测试用），并登记到全局注册表。"""
    with _REGISTRY_LOCK:
        manager = HotkeyManager(
            app_id,
            backend=backend,
            clock=clock if clock is not None else time.monotonic,
            debounce=debounce,
        )
        _MANAGERS[app_id] = manager
        return manager


def hky_register_notice(result: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """注册失败时给用户看的提示。

    明确指出占用方，并给出“重新选择 / 使用推荐快捷键”等操作入口，
    避免用户以为设置成功而实际不可用。
    """
    if isinstance(result, dict) and ("occupant" in result or "other_owner" in result):
        occupant = result.get("occupant")
        other_owner = result.get("other_owner")
        label = result.get("render") or result.get("spec_id") or "该快捷键"
        if occupant:
            message = f"{label} 已被 {occupant} 占用，全局快捷键注册失败"
            reason = "occupied"
        else:
            message = (
                f"{label} 已被其他应用（{other_owner}）注册，无法重复占用"
            )
            reason = "internal"
        return {
            "level": "error",
            "reason": reason,
            "title": "快捷键设置失败",
            "message": message,
            "actions": [
                {"id": "rebind", "label": "重新选择快捷键"},
                {"id": "use_fallback", "label": "使用推荐快捷键"},
            ],
        }

    if result == "invalid":
        validation = kwargs.get("validation") or {}
        errors = validation.get("errors") or ["快捷键不合法"]
        return {
            "level": "error",
            "reason": "invalid",
            "title": "快捷键设置失败",
            "message": "快捷键不合法：" + "；".join(errors),
            "actions": [{"id": "rebind", "label": "重新选择快捷键"}],
        }

    reason = "register_failed" if result in (None, 1) or isinstance(result, dict) else str(result)
    return {
        "level": "error",
        "reason": reason,
        "title": "快捷键注册失败",
        "message": "全局快捷键注册失败，请检查系统权限或更换快捷键后重试。",
        "actions": [{"id": "open_settings", "label": "打开快捷键设置"}],
    }


def hky_input_mute(
    event: Any = None, app_id: int = DEFAULT_APP_ID, *args: Any
) -> dict[str, Any]:
    """输入态屏蔽：焦点在输入框时不触发全局功能，按键透传、不吞内容。"""
    return get_manager(app_id).decide_input_mute(event)


def hky_conflict_detect(
    target: Any = None, app_id: int = DEFAULT_APP_ID, *args: Any
) -> dict[str, Any]:
    """占用检测：识别输入法/其他程序占用与应用内重复注册。

    传入整数时检测该应用当前（或默认）热键，传入热键描述时检测该热键。
    """
    manager = get_manager(app_id)
    if isinstance(target, int) and not isinstance(target, bool):
        spec: Any = manager.binding if manager.binding is not None else DEFAULT_HOTKEY_ID
    else:
        spec = target
    return manager.detect_conflict(spec)


def hky_unregister_old(app_id: int = DEFAULT_APP_ID, *args: Any) -> dict[str, Any]:
    """注销当前热键，保证改键后旧 id 立即失效。"""
    return get_manager(app_id).unregister()


def hky_background_register(
    app_id: int = DEFAULT_APP_ID, *args: Any
) -> dict[str, Any]:
    """托盘/后台态下（重新）断言全局注册，与窗口是否可见无关。"""
    return get_manager(app_id).sync_global_bindings()


def hky_dedupe(event: Any = None, app_id: int = DEFAULT_APP_ID, *args: Any) -> dict[str, Any]:
    """触发去重：防抖窗口内的重复触发折叠，只放行第一次。"""
    return get_manager(app_id).trigger(event)


def metrics_hotkey(app_id: int = DEFAULT_APP_ID, *args: Any) -> dict[str, int]:
    """返回热键相关的计数指标。"""
    return dict(get_manager(app_id).metrics)


def audit_hotkey(app_id: int = DEFAULT_APP_ID, *args: Any) -> list[dict[str, Any]]:
    """返回审计事件流（同时作为重放数据源）。"""
    return list(get_manager(app_id).audit_log)


def fallback_hotkey(target: Any = None, *args: Any) -> dict[str, Any]:
    """注册失败后的兜底推荐：跳过已占用候选，返回首个可用热键。"""
    if isinstance(target, int) and not isinstance(target, bool):
        manager = get_manager(target)
        occupied = dict(manager.backend.occupied)
        failed_id = manager.binding.spec_id if manager.binding is not None else None
    elif target is None:
        occupied = dict(_DEFAULT_BACKEND.occupied)
        failed_id = None
    else:
        occupied = dict(_DEFAULT_BACKEND.occupied)
        failed_id = coerce_hotkey(target).spec_id

    skipped: list[dict[str, str]] = []
    chosen: Optional[Hotkey] = None
    for candidate_id in FALLBACK_CANDIDATE_IDS:
        if candidate_id == failed_id:
            skipped.append({"spec_id": candidate_id, "reason": "与失败热键相同"})
            continue
        occupant = occupied.get(candidate_id)
        if occupant:
            skipped.append({"spec_id": candidate_id, "reason": f"被 {occupant} 占用"})
            continue
        chosen = build_hotkey(candidate_id)
        break

    return {
        "spec": chosen.to_dict() if chosen is not None else None,
        "render": render_hotkey(chosen) if chosen is not None else "（无可用推荐）",
        "skipped": skipped,
    }


def replay_hotkey(app_id: int = DEFAULT_APP_ID, *args: Any) -> dict[str, Any]:
    """事件重放：用审计流重建管理器状态，并校验与当前快照一致。"""
    return get_manager(app_id).replay()


__all__ = [
    # 六类缺陷的修复入口
    "hky_register_notice",
    "hky_input_mute",
    "hky_conflict_detect",
    "hky_unregister_old",
    "hky_background_register",
    "hky_dedupe",
    # 配套能力
    "load_hotkey",
    "build_hotkey",
    "render_hotkey",
    "validate_hotkey",
    "metrics_hotkey",
    "audit_hotkey",
    "fallback_hotkey",
    "determinism_hotkey",
    "replay_hotkey",
    # 领域对象
    "Hotkey",
    "HotkeyBackend",
    "HotkeyManager",
    "get_manager",
    "create_manager",
]
