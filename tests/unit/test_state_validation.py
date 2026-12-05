import sys
from pathlib import Path


_AGENT_DIR = Path(__file__).resolve().parent.parent.parent / ".agent"
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(_AGENT_DIR))

import state_validation  # noqa: E402


def test_m01() -> None:
    content = "El campo **Estado:** se escribe abajo.\n- **Estado:** APPROVED\n"
    assert state_validation.get_status(content, "**Estado:**") == "APPROVED"


def test_m02() -> None:
    content = "El **Tipo:** se detalla abajo.\n- **Tipo:** code\n"
    assert state_validation.get_plan_type(content) == "CODE"


def test_m03() -> None:
    assert (
        state_validation.get_status("- **Estado:** APPROVED\n", "**Estado:**")
        == "APPROVED"
    )
    assert (
        state_validation.get_status("**Estado:** APPROVED\n", "**Estado:**")
        == "APPROVED"
    )
    assert state_validation.get_plan_type("- **Tipo:** code\n") == "CODE"
    assert state_validation.get_plan_type("**Tipo:** code\n") == "CODE"
