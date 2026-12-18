"""pr_loop_config.py：模板能读、schema 与加载器字段集合一致、配置错时点名字段。"""
from __future__ import annotations

import json

import pytest

import pr_loop_config
from conftest import KIT

MINIMAL = {"version": 1, "test_roots": {}, "docs_dirs": [], "full_gate": {"command": "true", "results": "r.json"},
           "required_gates": ["tests"]}


def test_example_config_loads() -> None:
    config = pr_loop_config.load(KIT / "pr-loop.example.json")
    assert config.required_gates == ("tests", "lint")
    assert config.test_roots["api/tests"] == ("test_*.py",)


def test_schema_and_loader_know_the_same_fields() -> None:
    schema = json.loads((KIT / "pr-loop.schema.json").read_text(encoding="utf-8"))
    assert set(schema["properties"]) == pr_loop_config.KNOWN_KEYS
    assert set(schema["properties"]["full_gate"]["properties"]) == pr_loop_config.FULL_GATE_KEYS
    assert set(schema["properties"]["known_red"]["properties"]) == pr_loop_config.KNOWN_RED_KEYS
    example = json.loads((KIT / "pr-loop.example.json").read_text(encoding="utf-8"))
    assert set(example) <= pr_loop_config.KNOWN_KEYS


def test_defaults_fill_optional_fields() -> None:
    config = pr_loop_config.parse(MINIMAL, "t")
    assert (config.main_branch, config.high_risk_code_lines, config.known_red_max_days) == ("main", 1500, 30)
    assert ".py" in config.code_suffixes and config.batch_pre_commands == ()


@pytest.mark.parametrize("change, field", [
    ({"test_root": {}}, "test_root"),
    ({"required_gates": []}, "required_gates"),
    ({"required_gates": ["tests", "tests"]}, "required_gates"),
    ({"version": 2}, "version"),
    ({"high_risk_code_lines": True}, "high_risk_code_lines"),
    ({"high_risk_code_lines": 0}, "high_risk_code_lines"),
    ({"docs_dirs": ["../outside"]}, "docs_dirs"),
    ({"docs_dirs": ["/abs"]}, "docs_dirs"),
    ({"code_suffixes": ["py"]}, "code_suffixes"),
    ({"full_gate": {"command": "true"}}, "full_gate.results"),
    ({"full_gate": {"command": "true", "results": "r", "extra": 1}}, "full_gate"),
    ({"known_red": {"max_days": 0}}, "known_red.max_days"),
])
def test_bad_field_is_named_in_the_error(change: dict, field: str) -> None:
    with pytest.raises(pr_loop_config.ConfigError, match=field.replace(".", r"\.")):
        pr_loop_config.parse({**MINIMAL, **change}, "t")


def test_code_suffixes_are_lowercased_and_dirs_normalised() -> None:
    config = pr_loop_config.parse({**MINIMAL, "code_suffixes": [".PY"], "docs_dirs": ["docs/"]}, "t")
    assert config.code_suffixes == (".py",) and config.docs_dirs == ("docs",)


def test_unreadable_or_broken_file_raises_config_error(tmp_path) -> None:
    with pytest.raises(pr_loop_config.ConfigError):
        pr_loop_config.load(tmp_path / "missing.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    with pytest.raises(pr_loop_config.ConfigError):
        pr_loop_config.load(broken)
