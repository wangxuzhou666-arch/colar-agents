#!/usr/bin/env python3
"""读每仓一份的 pr-loop.json，校验后交给 pr_lane / known_red / gate_status / batch 共用。纯标准库，Python 3.9+。

用途：起步包里所有脚本只从这一处读配置，分档与判红依赖的解析不留第二份。
输入：仓根的 pr-loop.json（或调用方给的路径 / 文本）。字段的权威说明在同目录 pr-loop.schema.json，
  模板是 pr-loop.example.json；两边的字段集合由 tests/test_config.py 钉住，改一边忘了另一边会红。
输出：Config（不可变）。配置不合法抛 ConfigError，信息里点名是哪个字段。
  认不出的字段直接报错：拼错的键（test_root）静默落成默认值，会让分档悄悄变宽。
退出码：本模块不单独运行。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

CONFIG_NAME = "pr-loop.json"
DEFAULT_MAIN_BRANCH = "main"
DEFAULT_HIGH_RISK_CODE_LINES = 1500
DEFAULT_KNOWN_RED_PATH = "pr-loop-known-red.json"
DEFAULT_KNOWN_RED_MAX_DAYS = 30
# 「可执行代码」按后缀认（不分大小写）：只用于高风险档的行数门槛，以及把文档目录里的脚本踢出快档。
# 仓里有别的语言就在 pr-loop.json 的 code_suffixes 里整份重写。
DEFAULT_CODE_SUFFIXES = (
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte",
    ".go", ".rs", ".java", ".kt", ".kts", ".scala", ".swift", ".m", ".mm", ".c", ".h", ".cc", ".cpp", ".hpp",
    ".cs", ".rb", ".php", ".pl", ".lua", ".sh", ".bash", ".zsh", ".ps1", ".sql", ".r", ".dart", ".ex", ".exs",
)
KNOWN_KEYS = frozenset({
    "$schema", "version", "main_branch", "test_roots", "docs_dirs", "high_risk_code_lines", "code_suffixes",
    "full_gate", "area_gate_command", "batch_post_merge_command", "batch_pre_commands", "required_gates", "known_red",
})
FULL_GATE_KEYS = frozenset({"command", "results"})
KNOWN_RED_KEYS = frozenset({"path", "max_days"})


class ConfigError(ValueError):
    """pr-loop.json 读不了、不是合法 JSON，或字段不合法。"""


@dataclass(frozen=True)
class Config:
    main_branch: str
    test_roots: dict[str, tuple[str, ...]]   # 测试根 → 该根的测试文件命名（fnmatch，区分大小写）；空元组 = 这个根不收测试
    docs_dirs: tuple[str, ...]
    high_risk_code_lines: int
    code_suffixes: tuple[str, ...]           # 已转小写
    full_gate_command: str
    full_gate_results: str                   # 相对仓根
    area_gate_command: str | None
    batch_post_merge_command: str | None    # 批次里每合进一个 PR 跑一次；None = 不跑
    batch_pre_commands: tuple[str, ...]
    required_gates: tuple[str, ...]
    known_red_path: str                      # 相对仓根
    known_red_max_days: int


def load(path: Path) -> Config:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"读不了配置 {path}：{exc.strerror or exc}") from exc
    return loads(text, str(path))


def loads(text: str, source: str) -> Config:
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"{source} 不是合法 JSON：{exc}") from exc
    return parse(raw, source)


def parse(raw: object, source: str) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError(f"{source} 的顶层要是 JSON 对象")
    unknown = sorted(set(raw) - KNOWN_KEYS)
    if unknown:
        raise ConfigError(f"{source} 有认不出的字段 {unknown}（拼错了？）")
    if raw.get("version") != 1:
        raise ConfigError(f"{source}：version 必须是 1")
    full_gate = _object(raw, "full_gate", FULL_GATE_KEYS, source, required=True)
    known_red = _object(raw, "known_red", KNOWN_RED_KEYS, source, required=False)
    return Config(
        main_branch=_text(raw.get("main_branch", DEFAULT_MAIN_BRANCH), "main_branch", source),
        test_roots=_test_roots(raw.get("test_roots"), source),
        docs_dirs=tuple(_repo_path(item, "docs_dirs", source) for item in _list(raw.get("docs_dirs"), "docs_dirs", source)),
        high_risk_code_lines=_positive(raw.get("high_risk_code_lines", DEFAULT_HIGH_RISK_CODE_LINES),
                                       "high_risk_code_lines", source),
        code_suffixes=_suffixes(raw.get("code_suffixes", list(DEFAULT_CODE_SUFFIXES)), source),
        full_gate_command=_text(full_gate.get("command"), "full_gate.command", source),
        full_gate_results=_repo_path(full_gate.get("results"), "full_gate.results", source),
        area_gate_command=_optional_text(raw.get("area_gate_command"), "area_gate_command", source),
        batch_post_merge_command=_optional_text(raw.get("batch_post_merge_command"), "batch_post_merge_command",
                                                source),
        batch_pre_commands=tuple(_text(item, "batch_pre_commands[]", source)
                                 for item in _list(raw.get("batch_pre_commands", []), "batch_pre_commands", source)),
        required_gates=_required_gates(raw.get("required_gates"), source),
        known_red_path=_repo_path(known_red.get("path", DEFAULT_KNOWN_RED_PATH), "known_red.path", source),
        known_red_max_days=_positive(known_red.get("max_days", DEFAULT_KNOWN_RED_MAX_DAYS), "known_red.max_days", source),
    )


def _object(raw: dict, key: str, allowed: frozenset, source: str, *, required: bool) -> dict:
    if key not in raw and not required:
        return {}
    value = raw.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"{source}：{key} 必须是 JSON 对象")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ConfigError(f"{source}：{key} 里有认不出的字段 {unknown}")
    return value


def _list(value: object, field: str, source: str) -> list:
    if not isinstance(value, list):
        raise ConfigError(f"{source}：{field} 必须是数组")
    return value


def _text(value: object, field: str, source: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{source}：{field} 必须是非空字符串")
    return value


def _optional_text(value: object, field: str, source: str) -> str | None:
    if value is None:
        return None
    else:
        return _text(value, field, source)


def _positive(value: object, field: str, source: str) -> int:
    # bool 是 int 的子类，true 不能当 1
    if type(value) is not int or value < 1:
        raise ConfigError(f"{source}：{field} 必须是正整数")
    return value


def _repo_path(value: object, field: str, source: str) -> str:
    """相对仓根的路径：不许绝对路径、不许 ..，去掉末尾的 /。"""
    text = _text(value, field, source).rstrip("/")
    parts = PurePosixPath(text).parts
    if text.startswith("/") or "\\" in text or ".." in parts or not parts:
        raise ConfigError(f"{source}：{field} 必须是相对仓根的路径（不带 .. 和 \\），实际是 {value!r}")
    return "/".join(parts)


def _test_roots(value: object, source: str) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, dict):
        raise ConfigError(f"{source}：test_roots 必须是对象（测试根 → 测试文件命名数组）")
    roots: dict[str, tuple[str, ...]] = {}
    for root, patterns in value.items():
        names = _list(patterns, f"test_roots[{root!r}]", source)
        roots[_repo_path(root, "test_roots 的键", source)] = tuple(
            _text(name, f"test_roots[{root!r}][]", source) for name in names)
    return roots


def _suffixes(value: object, source: str) -> tuple[str, ...]:
    items = [_text(item, "code_suffixes[]", source) for item in _list(value, "code_suffixes", source)]
    bad = [item for item in items if not item.startswith(".") or "/" in item]
    if bad:
        raise ConfigError(f"{source}：code_suffixes 的每一项都要以 . 开头，例如 .py；不合法：{bad}")
    return tuple(item.lower() for item in items)


def _required_gates(value: object, source: str) -> tuple[str, ...]:
    """必过门不许为空：空清单下一份一行都没有的门结果也能「全绿」。"""
    names = [_text(item, "required_gates[]", source) for item in _list(value, "required_gates", source)]
    if not names or len(set(names)) != len(names):
        raise ConfigError(f"{source}：required_gates 必须是非空、不重复的门名数组")
    return tuple(names)
