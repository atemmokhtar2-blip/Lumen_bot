"""use_toolset: assistant tool set is scoped; coding-agent default is unchanged."""
from lumen.engine.services.cline_runtime import agent_brain as ab


def test_default_unchanged():
    assert ab._normalize_decision({"tool": "browser_open"}, "")["tool"] is None
    assert ab._normalize_decision({"tool": "read_file"}, "")["tool"] == "read_file"
    assert ab._schema_hint() == ab._JSON_SCHEMA_HINT


def test_toolset_scoped_and_restored():
    with ab.use_toolset({"browser_open", "finish"}, "HINT"):
        assert ab._normalize_decision({"tool": "browser_open"}, "")["tool"] == "browser_open"
        assert ab._normalize_decision({"tool": "run_shell"}, "")["tool"] is None  # not in assistant set
        assert ab._schema_hint() == "HINT"
    assert ab._normalize_decision({"tool": "browser_open"}, "")["tool"] is None
    assert ab._schema_hint() == ab._JSON_SCHEMA_HINT
