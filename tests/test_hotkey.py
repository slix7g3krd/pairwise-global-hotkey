import pytest
import desktop.hotkey as mod

CASES = [
    ("hky_register_notice", (1,)),
    ("hky_input_mute", (1,)),
    ("hky_conflict_detect", (1,)),
    ("hky_unregister_old", (1,)),
    ("hky_background_register", (1,)),
    ("hky_dedupe", (1,)),
    ("load_hotkey", (1,)),
    ("build_hotkey", (1,)),
    ("render_hotkey", (1,)),
    ("validate_hotkey", (1,)),
    ("metrics_hotkey", (1,)),
    ("audit_hotkey", (1,)),
    ("fallback_hotkey", (1,)),
    ("determinism_hotkey", (1,)),
    ("replay_hotkey", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
