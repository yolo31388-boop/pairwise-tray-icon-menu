import pytest
import desktop.traymenu as mod

CASES = [
    ("trm_real_state", (1,)),
    ("trm_menu_width", (1,)),
    ("trm_screen_position", (1,)),
    ("trm_theme_icon", (1,)),
    ("trm_singleton", (1,)),
    ("trm_exit_release", (1,)),
    ("load_traymenu", (1,)),
    ("build_traymenu", (1,)),
    ("render_traymenu", (1,)),
    ("validate_traymenu", (1,)),
    ("metrics_traymenu", (1,)),
    ("audit_traymenu", (1,)),
    ("fallback_traymenu", (1,)),
    ("determinism_traymenu", (1,)),
    ("replay_traymenu", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
