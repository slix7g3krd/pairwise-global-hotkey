"""六类缺陷的端到端行为用例。

每个用例使用独立的 app_id 和独立的 backend，避免状态互相污染。
"""

import desktop.hotkey as mod


class FakeClock:
    """可控时钟：不自动走秒，只有 advance() 才推进。"""

    def __init__(self, start=100.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds
        return self.t


def _new_manager(app_id, occupied=None):
    backend = mod.HotkeyBackend(occupied=occupied)
    return mod.create_manager(app_id, backend=backend)


# ---------------------------------------------------------------- 场景 1：注册失败有提示


def test_register_failure_on_ime_occupied_gives_notice_and_fallback():
    mgr = _new_manager(101)
    result = mgr.register("Ctrl+Shift+S")  # 被输入法占用

    assert result["ok"] is False
    assert result["reason"] == "occupied"
    notice = result["notice"]
    assert notice["level"] == "error"
    assert "输入法" in notice["message"]
    assert any(action["id"] == "use_fallback" for action in notice["actions"])

    assert mod.metrics_hotkey(101)["register_failed"] == 1

    fallback = result["fallback"]
    assert fallback["spec"] is not None
    assert fallback["spec"]["id"] not in mgr.backend.occupied


def test_register_success_has_no_notice():
    mgr = _new_manager(102)
    result = mgr.register("Ctrl+Alt+S")
    assert result["ok"] is True
    assert result["notice"] is None


def test_invalid_spec_is_rejected_with_notice():
    mgr = _new_manager(112)
    result = mgr.register(mod.build_hotkey(83))  # 缺少修饰键
    assert result["ok"] is False
    assert result["reason"] == "invalid"
    assert result["notice"]["reason"] == "invalid"


# ---------------------------------------------------------------- 场景 2：输入态屏蔽且不吞输入


def test_input_focus_mutes_global_hotkey_and_passes_through():
    mgr = _new_manager(103)
    mgr.register("Ctrl+Alt+S")
    event = {"spec_id": "ctrl+alt+s", "input_focused": True, "text": "S"}
    decision = mod.hky_input_mute(event, 103)
    assert decision["muted"] is True
    assert decision["pass_through"] is True
    assert decision["swallow"] is False  # 字符交给输入框，不会被吞掉

    result = mod.hky_dedupe(event, 103)
    assert result["accepted"] is False
    assert result["stage"] == "input_mute"
    assert mod.metrics_hotkey(103)["muted_input"] == 1
    assert mod.metrics_hotkey(103)["triggered"] == 0


def test_non_input_focus_fires_normally():
    mgr = _new_manager(104)
    mgr.register("Ctrl+Alt+S")
    result = mod.hky_dedupe({"spec_id": "ctrl+alt+s", "input_focused": False}, 104)
    assert result["accepted"] is True


# ---------------------------------------------------------------- 场景 3：冲突/占用检测


def test_conflict_detect_finds_ime_occupant():
    _new_manager(105)
    conflict = mod.hky_conflict_detect("Ctrl+Shift+S", 105)
    assert conflict["conflict"] is True
    assert conflict["occupant"] == "输入法（IME）"


def test_conflict_detect_internal_duplicate_registration():
    backend = mod.HotkeyBackend(occupied={})
    mgr_a = mod.create_manager(201, backend=backend)
    mgr_b = mod.create_manager(202, backend=backend)
    assert mgr_a.register("Ctrl+Alt+S")["ok"] is True
    assert mgr_b.register("Ctrl+Alt+S")["ok"] is False
    assert mgr_b.detect_conflict(mod.build_hotkey("Ctrl+Alt+S"))["other_owner"] == "app:201"


def test_no_conflict_when_free():
    _new_manager(106)
    assert mod.hky_conflict_detect("Ctrl+Alt+S", 106)["conflict"] is False


# ---------------------------------------------------------------- 场景 4：改键先注销旧键


def test_change_hotkey_unregisters_old_id():
    mgr = _new_manager(107)
    mgr.register("Ctrl+Alt+S")
    result = mgr.change_hotkey("Alt+Shift+S")
    assert result["ok"] is True
    assert result["old_spec_id"] == "ctrl+alt+s"
    assert result["old_still_active"] is False

    # OS 注册表里只剩新键
    assert mgr.backend.registered == {"alt+shift+s": "app:107"}

    # 旧键触发被直接拦截
    old_event = mgr.trigger({"spec_id": "ctrl+alt+s", "input_focused": False})
    assert old_event["accepted"] is False
    assert old_event["stage"] == "release_check"

    # 显式注销同样生效
    mgr.register("Ctrl+Alt+S")
    gone = mod.hky_unregister_old(107)
    assert gone["ok"] is True
    assert mgr.backend.registered == {}


def test_change_failure_rolls_back_to_old_hotkey():
    mgr = _new_manager(108)
    mgr.register("Ctrl+Alt+S")
    result = mgr.change_hotkey("Ctrl+Shift+S")  # 被 IME 占用
    assert result["ok"] is False
    assert result["rollback"]["restored"] == "ctrl+alt+s"
    assert mgr.backend.registered == {"ctrl+alt+s": "app:108"}


# ---------------------------------------------------------------- 场景 5：托盘后台仍全局生效


def test_tray_background_keeps_global_registration():
    mgr = _new_manager(109)
    mgr.register("Ctrl+Alt+S")
    mgr.minimize_to_tray()
    sync = mod.hky_background_register(109)
    assert sync["ok"] is True
    assert sync["global"] is True
    assert sync["window_visible"] is False
    assert "ctrl+alt+s" in sync["active_ids"]

    # 托盘态触发仍然工作
    fired = mod.hky_dedupe({"spec_id": "ctrl+alt+s", "input_focused": False}, 109)
    assert fired["accepted"] is True


def test_background_register_bootstraps_default_binding():
    mgr = _new_manager(110)  # 尚未注册任何热键
    sync = mod.hky_background_register(110)
    assert sync["ok"] is True
    assert mgr.binding is not None
    assert mgr.backend.registered  # OS 后端已有全局注册


# ---------------------------------------------------------------- 场景 6：触发去重


def test_dedupe_collapses_repeated_triggers():
    clock = FakeClock()
    backend = mod.HotkeyBackend(occupied={})
    mgr = mod.create_manager(111, backend=backend, clock=clock)
    mgr.register("Ctrl+Alt+S")

    first = mod.hky_dedupe({"spec_id": "ctrl+alt+s"}, 111)
    clock.advance(0.1)  # 仍在 0.5s 防抖窗口内
    second = mod.hky_dedupe({"spec_id": "ctrl+alt+s"}, 111)
    clock.advance(0.6)  # 超出防抖窗口
    third = mod.hky_dedupe({"spec_id": "ctrl+alt+s"}, 111)

    assert first["accepted"] is True
    assert second["accepted"] is False
    assert second["stage"] == "dedupe"
    assert third["accepted"] is True

    metrics = mod.metrics_hotkey(111)
    assert metrics["triggered"] == 2
    assert metrics["deduped"] == 1


# ---------------------------------------------------------------- 配套能力


def test_build_render_validate_and_determinism():
    hk = mod.build_hotkey(["shift", "ctrl", "ctrl"], "s")  # 乱序 + 去重
    assert hk.spec_id == "ctrl+shift+s"
    assert mod.render_hotkey(hk) == "Ctrl+Shift+S"
    assert mod.validate_hotkey(hk)["ok"] is True
    assert mod.validate_hotkey(mod.build_hotkey(83))["ok"] is False  # 无修饰键

    # 确定性：相同组合的修饰键顺序不影响指纹
    a = mod.determinism_hotkey("Shift+Ctrl+S")
    b = mod.determinism_hotkey("Ctrl+Shift+S")
    assert a["fingerprint"] == b["fingerprint"] == "ctrl+shift+s:2"
    assert mod.render_hotkey("") == "（未设置）"


def test_load_hotkey_fallback_and_warnings():
    loaded = mod.load_hotkey({"modifiers": ["ctrl"], "key": "a"})
    assert loaded["source"] == "user"
    assert loaded["warnings"] == []

    bad = mod.load_hotkey({"modifiers": [], "key": "a"})  # 无修饰键不合法
    assert bad["source"] == "default"
    assert bad["warnings"]

    missing = mod.load_hotkey(None)
    assert missing["spec"]["id"] == mod.DEFAULT_HOTKEY_ID


def test_fallback_skips_occupied_candidates():
    backend = mod.HotkeyBackend(
        occupied={"ctrl+alt+s": "别的程序", "ctrl+shift+a": "输入法"}
    )
    mod.create_manager(301, backend=backend)
    rec = mod.fallback_hotkey(301)
    assert rec["spec"]["id"] == "alt+shift+s"
    assert {s["spec_id"] for s in rec["skipped"]} == {"ctrl+alt+s", "ctrl+shift+a"}


def test_audit_and_replay_rebuild_state():
    clock = FakeClock(start=1.0)
    backend = mod.HotkeyBackend(occupied={})
    mgr = mod.create_manager(401, backend=backend, clock=clock)
    mgr.register("Ctrl+Alt+S")
    mod.hky_dedupe({"spec_id": "ctrl+alt+s"}, 401)
    mod.hky_dedupe({"spec_id": "ctrl+alt+s"}, 401)  # 去重
    mgr.change_hotkey("Alt+Shift+S")

    log = mod.audit_hotkey(401)
    assert [entry["action"] for entry in log][:2] == ["register", "trigger"]

    replay = mod.replay_hotkey(401)
    assert replay["events"] == len(log)
    assert replay["matches"] is True
    assert replay["replayed"]["binding"] == "alt+shift+s"
    assert replay["replayed"]["metrics"]["deduped"] == 1
