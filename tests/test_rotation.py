import pytest
import mobile.rotation as mod

CASES = [
    ("rot_playback_keep", (1,)),
    ("rot_form_stash", (1,)),
    ("rot_keyboard_suppress", (1,)),
    ("rot_safe_area", (1,)),
    ("rot_lock_priority", (1,)),
    ("rot_layout_resize", (1,)),
    ("load_rotation", (1,)),
    ("build_rotation", (1,)),
    ("render_rotation", (1,)),
    ("validate_rotation", (1,)),
    ("metrics_rotation", (1,)),
    ("audit_rotation", (1,)),
    ("fallback_rotation", (1,)),
    ("determinism_rotation", (1,)),
    ("replay_rotation", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
