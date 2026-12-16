#!/usr/bin/env python3
"""审计优先、无第三方依赖的 Pi 配置 WebDAV 同步器。"""

from __future__ import annotations

import argparse
import base64
import copy
import difflib
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    Request,
    build_opener,
)
from xml.etree import ElementTree

FILES: tuple[str, ...] = (
    "AGENTS.md",
    "auth.json",
    "models.json",
    "settings.json",
    "presets-plus/config.json",
    "web-search.json",
    "extensions/pi-openai-toolkit/config.json",
)
# 递归同步目录（相对 root 的 POSIX 路径）；两端发现的文件取并集，排序后追加在 FILES 之后。
SYNC_DIRS: tuple[str, ...] = ("prompts",)
# PROPFIND 只请求 resourcetype；解析结果仅用于发现文件名，不读取内容。
PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:"><D:prop><D:resourcetype/></D:prop></D:propfind>'
)
PROPFIND_MAX_BYTES = 4 * 1024 * 1024
# 递归深度上限：防御返回自引用/异常深的服务器。
MAX_SYNC_DIR_DEPTH = 32
DEFAULT_BASE_URL = "https://dav.jianguoyun.com/dav/配置同步/pi/"
SETTINGS_FIELDS: tuple[str, ...] = (
    "defaultProvider",
    "defaultModel",
    "packages",
    "enabledModels",
    "defaultThinkingLevel",
)
EXPIRES_SENTINEL = 9007199254740991
# 固定排除：这些顶层条目永不参与差异计算，也不会被写入；两端各自保留原值。
# 键为文件路径，值为条目匹配模式（小写、大小写不敏感）：
#   "kimi"   → 前缀匹配（排除 kimi*）
#   "=openai" → 精确匹配（只排除 openai，不影响 openai-codex 等）
EXCLUDED_JSON_KEYS: dict[str, tuple[str, ...]] = {
    "auth.json": ("kimi", "=openai"),
}
# 固定排除（Markdown 段落）：由对应 skill 的 setup 流程管理的段落不参与比较，
# 不成差异块、不从一端传到另一端、不被覆盖或删除；两端各自保留。
# 段落范围：从匹配前缀的标题行起，到下一个同级或更高级标题（# / ##）或文件末尾。
EXCLUDED_MD_SECTIONS: dict[str, tuple[str, ...]] = {
    "AGENTS.md": ("## Self-Improving", "## Proactivity"),
}
# 文件 + 数组字段作用域；值为不带版本的 npm source，严格匹配包名。
EXCLUDED_PACKAGES: dict[str, dict[str, tuple[str, ...]]] = {
    "settings.json": {"packages": ("npm:@companion-ai/feynman",)},
}
# 逐包差异块作用域：只有这些文件的这些数组字段按“包标识”成块。
# 其余文件与字段（含 settings.json 的其他允许字段）仍按整数组成块。
PACKAGE_FIELDS: dict[str, tuple[str, ...]] = {"settings.json": ("packages",)}
# 包标识 -> 差异块 ID 的转义白名单；其余字符一律按 UTF-8 字节写成 %XX（大写十六进制）。
# 结果只含 [A-Za-z0-9-._~:/@+%]，因此是单个无空格 token，可逆且不与 :json:/:text:/:file 冲突。
PACKAGE_ID_SAFE = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~:/@+"
)
# 包标识里出现 URL userinfo（scheme://user:pass@host）视为疑似凭据。
# 这类标识不写进计划/差异报告/决策文件，改退回整数组块（ID 不含任何包标识）。
CREDENTIAL_IN_IDENTITY = re.compile(r"://[^/\s]*@")
# 退回整数组块的原因 -> 屏幕/报告标注。
PACKAGE_FALLBACK_NOTES: dict[str, str] = {
    "duplicate": "存在重复包，整数组成块，local/remote 可能连带删除另一端独有包",
    "unidentifiable": "存在无法识别包标识的条目，整数组成块，local/remote 可能连带删除另一端独有包",
    "non_array": "packages 字段存在非数组，整数组成块，local/remote 可能连带删除另一端独有包",
    "credential": "包标识疑似含凭据（不写入计划），整数组成块，local/remote 可能连带删除另一端独有包",
}
PLAN_VERSION = 8
TIMEOUT_SECONDS = 30
VALUE_LIMIT = 600
DEFAULT_MAX_LINES = 12
DEFAULT_MAX_UNITS = 60
SENSITIVE_KEY_PATTERN = re.compile(
    r"(api[-_]?key|apikey|secret|token|password|passwd|credential|cookie|"
    r"authorization|bearer|signature|session|access|refresh|private|(^|[_\-])key$)",
    re.IGNORECASE,
)
TOKEN_SHAPE_PATTERN = re.compile(r"^(?:[A-Za-z0-9_\-+/=]{32,}|eyJ[A-Za-z0-9_\-.]{20,})$")
TOKEN_INLINE_PATTERN = re.compile(r"[A-Za-z0-9_\-+/=]{32,}")
# URL userinfo（scheme://user:pass@host）一律当成凭据脱敏。
URL_USERINFO_PATTERN = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^/\s@]+)@")
INLINE_SECRET_PATTERN = re.compile(
    r"((?:password|passwd|pwd|secret|token|api[-_]?key|access[-_]?key|authorization|bearer|"
    r"密码|密钥|令牌)[^\s:：=]{0,24}[:：=]\s*[`\"']?)([^\s`\"',;）)]{6,})",
    re.IGNORECASE,
)


class SyncError(Exception):
    """其消息可安全展示给用户的错误。"""


class ConflictError(SyncError):
    pass


# 逐包重建用的内部哨兵；JSON 值永远不会等于它们。
_KEEP_OWN = object()
_ABSENT = object()


@dataclass
class ApplyFailure(SyncError):
    message: str
    completed: tuple[str, ...]
    backup_root: Path

    def __str__(self) -> str:
        return self.message


@dataclass
class Source:
    """单端文件快照；data 不出现在 repr 中。"""

    data: bytes | None = field(default=None, repr=False)
    etag: str | None = None

    @property
    def exists(self) -> bool:
        return self.data is not None

    @property
    def sha256(self) -> str | None:
        return hashlib.sha256(self.data).hexdigest() if self.data is not None else None

    def metadata(self, remote: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {"exists": self.exists, "sha256": self.sha256}
        if remote:
            result["etag"] = self.etag if self.exists else None
        return result


@dataclass
class Credentials:
    user: str = field(repr=False)
    password: str = field(repr=False)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> Any:
    raise ValueError("non-standard JSON number")


def parse_json(data: bytes, path: str) -> Any:
    """严格解析 UTF-8 JSON；错误消息绝不带原文片段。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SyncError(f"{path} 不是有效 UTF-8 JSON") from None
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise SyncError(f"{path} 不是有效、无重复键的标准 JSON") from None


def parse_object(data: bytes, path: str) -> dict[str, Any]:
    value = parse_json(data, path)
    if not isinstance(value, dict):
        raise SyncError(f"{path} 顶层必须是 JSON 对象")
    return value


def canonical_json(value: Any) -> bytes:
    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
    except (ValueError, TypeError, RecursionError):
        raise SyncError("配置含无法规范化的 JSON 值") from None
    return (text + "\n").encode("utf-8")


def canonical_token(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (ValueError, TypeError, RecursionError):
        raise SyncError("配置含无法规范化的 JSON 值") from None


def json_type(value: Any, missing: bool = False) -> str:
    if missing:
        return "missing"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return "unknown"


def pointer(segments: Sequence[str]) -> str:
    """RFC6901 形式的定位符；根对象用 "/"。"""
    if not segments:
        return "/"
    return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in segments)


def unpointer(locator: str) -> list[str]:
    if locator == "/":
        return []
    if not locator.startswith("/"):
        raise SyncError(f"定位符无效: {locator}")
    return [part.replace("~1", "/").replace("~0", "~") for part in locator[1:].split("/")]


def _suggest(
    path: str,
    segments: Sequence[str],
    change: str,
    local_value: Any,
    remote_value: Any,
) -> tuple[str | None, str | None]:
    """给出默认方向；返回 None 表示必须由用户显式决定。"""
    if change == "local_only":
        return "update_remote", None
    if change == "remote_only":
        return "update_local", None
    if path == "auth.json" and len(segments) == 1:
        if isinstance(local_value, dict) and isinstance(remote_value, dict):
            local_expiry = _expires_milliseconds(local_value.get("expires"))
            remote_expiry = _expires_milliseconds(remote_value.get("expires"))
            if (
                local_expiry is not None
                and remote_expiry is not None
                and local_expiry != remote_expiry
            ):
                direction = "update_remote" if local_expiry > remote_expiry else "update_local"
                return direction, "newer_expires"
    return None, None


def _json_units(
    path: str,
    local_obj: Mapping[str, Any],
    remote_obj: Mapping[str, Any],
    max_depth: int | None = None,
) -> list[dict[str, Any]]:
    """把两份 JSON 对象拆成最小可决策差异块。"""
    units: list[dict[str, Any]] = []

    def add(
        segments: list[str],
        change: str,
        local_present: bool,
        local_value: Any,
        remote_present: bool,
        remote_value: Any,
    ) -> None:
        allowed = ["local", "remote", "skip"]
        if change == "modified" and isinstance(local_value, list) and isinstance(remote_value, list):
            allowed.insert(0, "union")
        unit: dict[str, Any] = {
            "id": f"{path}:json:{pointer(segments)}",
            "kind": "json",
            "locator": pointer(segments),
            "change": change,
            "allowed": allowed,
            "local_type": json_type(local_value, not local_present),
            "remote_type": json_type(remote_value, not remote_present),
        }
        auto, reason = _suggest(path, segments, change, local_value, remote_value)
        if auto is not None:
            unit["auto"] = auto
        if reason is not None:
            unit["reason"] = reason
        units.append(unit)

    def walk(
        segments: list[str],
        local_present: bool,
        local_value: Any,
        remote_present: bool,
        remote_value: Any,
    ) -> None:
        if local_present and remote_present:
            if canonical_token(local_value) == canonical_token(remote_value):
                return
            if (
                isinstance(local_value, dict)
                and isinstance(remote_value, dict)
                and (max_depth is None or len(segments) < max_depth)
            ):
                for key in sorted(set(local_value) | set(remote_value)):
                    walk(
                        segments + [key],
                        key in local_value,
                        local_value.get(key),
                        key in remote_value,
                        remote_value.get(key),
                    )
                return
            add(segments, "modified", local_present, local_value, remote_present, remote_value)
            return
        add(
            segments,
            "local_only" if local_present else "remote_only",
            local_present,
            local_value,
            remote_present,
            remote_value,
        )

    walk([], True, local_obj, True, remote_obj)
    return units


def _text_parts(path: str, data: bytes) -> list[str]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SyncError(f"{path} 不是有效 UTF-8 Markdown") from None
    return text.replace("\r\n", "\n").replace("\r", "\n").splitlines(keepends=True)


def _text_opcodes(
    local_lines: Sequence[str],
    remote_lines: Sequence[str],
) -> list[tuple[str, int, int, int, int]]:
    return difflib.SequenceMatcher(
        None,
        list(local_lines),
        list(remote_lines),
        autojunk=False,
    ).get_opcodes()


def _md_tokenize(
    path: str, lines: Sequence[str]
) -> tuple[list[str], list[tuple[int, int]], dict[str, list[list[str]]]]:
    """把 Markdown 行序列变成 token 序列：普通行原样；每个排除段落整体换成
    一个与内容无关的占位符 token（\x00+前缀），两端同一前缀的段落视为相同。
    返回 (tokens, 每个 token 的原始行区间[0起,不含尾], 前缀->本端段落原文列表)。"""
    prefixes = EXCLUDED_MD_SECTIONS.get(path, ())
    if prefixes and any("\x00" in line for line in lines):
        raise SyncError(f"{path} 含 NUL 字符，无法安全处理排除段落")
    tokens: list[str] = []
    spans: list[tuple[int, int]] = []
    sections: dict[str, list[list[str]]] = {}
    i = 0
    while i < len(lines):
        prefix = next((p for p in prefixes if lines[i].startswith(p)), None)
        if prefix is None:
            tokens.append(lines[i])
            spans.append((i, i + 1))
            i += 1
            continue
        j = i + 1
        while j < len(lines) and not (lines[j].startswith("# ") or lines[j].startswith("## ")):
            j += 1
        tokens.append("\x00" + prefix)
        spans.append((i, j))
        sections.setdefault(prefix, []).append(list(lines[i:j]))
        i = j
    return tokens, spans, sections


def _md_pure_excluded(local_tokens: Sequence[str], remote_tokens: Sequence[str]) -> bool:
    """差异两侧都只含排除段落占位符：直接忽略，两端各自保留。"""
    return bool(local_tokens or remote_tokens) and all(
        token.startswith("\x00") for token in (*local_tokens, *remote_tokens)
    )


def _text_units(path: str, local: Source, remote: Source) -> list[dict[str, Any]]:
    local_lines = _text_parts(path, local.data)
    remote_lines = _text_parts(path, remote.data)
    local_tokens, local_spans, _ = _md_tokenize(path, local_lines)
    remote_tokens, remote_spans, _ = _md_tokenize(path, remote_lines)
    units: list[dict[str, Any]] = []
    index = 0
    for tag, i1, i2, j1, j2 in _text_opcodes(local_tokens, remote_tokens):
        if tag == "equal" or _md_pure_excluded(local_tokens[i1:i2], remote_tokens[j1:j2]):
            continue
        index += 1
        change = {"insert": "remote_only", "delete": "local_only", "replace": "modified"}[tag]
        units.append(
            {
                "id": f"{path}:text:{index}",
                "kind": "text",
                "index": index,
                "change": change,
                "allowed": ["local", "remote", "skip"],
                "local_lines": [local_spans[i1][0] + 1, local_spans[i2 - 1][1]] if i2 > i1 else None,
                "remote_lines": [remote_spans[j1][0] + 1, remote_spans[j2 - 1][1]] if j2 > j1 else None,
            }
        )
    return units


def _file_unit(path: str, change: str, auto: str | None) -> dict[str, Any]:
    unit: dict[str, Any] = {
        "id": f"{path}:file",
        "kind": "file",
        "change": change,
        "allowed": ["local", "remote", "skip"],
    }
    if auto is not None:
        unit["auto"] = auto
    return unit


def _parse_or_empty(source: Source, path: str) -> dict[str, Any]:
    return parse_object(source.data, path) if source.exists else {}


def _get_pointer(value: Any, segments: Sequence[str]) -> tuple[bool, Any]:
    current = value
    for part in segments:
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _set_pointer(value: dict[str, Any], segments: Sequence[str], present: bool, item: Any) -> None:
    if not segments:
        raise SyncError("内部错误：不允许整体替换根对象")
    current: dict[str, Any] = value
    for part in segments[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child
    if present:
        current[segments[-1]] = copy.deepcopy(item)
    else:
        current.pop(segments[-1], None)


def _file_plan(
    path: str,
    local: Source,
    remote: Source,
    units: list[dict[str, Any]],
) -> dict[str, Any]:
    if any(unit.get("auto") is None for unit in units):
        action = "conflict"
    else:
        directions = {str(unit.get("auto")) for unit in units}
        if not directions:
            action = "unchanged"
        elif directions == {"update_local"}:
            action = "update_local"
        elif directions == {"update_remote"}:
            action = "update_remote"
        else:
            action = "update_both"
    return {
        "path": path,
        "action": action,
        "local": local.metadata(),
        "remote": remote.metadata(remote=True),
        "units": units,
    }


def _single_file_plan(path: str, local: Source, remote: Source) -> dict[str, Any]:
    if local.exists and not remote.exists:
        return _file_plan(path, local, remote, [_file_unit(path, "local_only", "update_remote")])
    if remote.exists and not local.exists:
        return _file_plan(path, local, remote, [_file_unit(path, "remote_only", "update_local")])
    if local.exists and remote.exists:
        return _file_plan(path, local, remote, [_file_unit(path, "modified", None)])
    return _file_plan(path, local, remote, [])


def _expires_milliseconds(value: Any) -> int | None:
    """接受现实范围内的 Unix 秒/毫秒时间戳，统一为毫秒用于比较。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value == EXPIRES_SENTINEL:
        return None
    milliseconds = value * 1000 if abs(value) < 100_000_000_000 else value
    # 2000-01-01 至 3000-01-01；拒绝零、负数及明显异常值。
    if not 946_684_800_000 <= milliseconds <= 32_503_680_000_000:
        return None
    return int(milliseconds)


def _markdown_plan(path: str, local: Source, remote: Source) -> dict[str, Any]:
    if local.exists != remote.exists or not local.exists:
        return _single_file_plan(path, local, remote)
    if _text_parts(path, local.data) == _text_parts(path, remote.data):
        units: list[dict[str, Any]] = []
    else:
        units = _text_units(path, local, remote)
    plan = _file_plan(path, local, remote, units)
    names: set[str] = set()
    for source in (local, remote):
        _, _, sections = _md_tokenize(path, _text_parts(path, source.data))
        names.update(sections)
    if names:
        plan["excluded"] = sorted(names)
    return plan


def _is_excluded_key(path: str, key: str) -> bool:
    patterns = EXCLUDED_JSON_KEYS.get(path, ())
    lowered = key.lower()
    for pattern in patterns:
        if pattern.startswith("="):
            if lowered == pattern[1:]:
                return True
        elif lowered.startswith(pattern):
            return True
    return False


def _without_excluded(path: str, obj: Mapping[str, Any]) -> dict[str, Any]:
    if not EXCLUDED_JSON_KEYS.get(path):
        return dict(obj)
    return {key: value for key, value in obj.items() if not _is_excluded_key(path, key)}


def _excluded_names(path: str, *objects: Mapping[str, Any]) -> list[str]:
    names: set[str] = set()
    for obj in objects:
        if isinstance(obj, Mapping):
            names.update(key for key in obj if _is_excluded_key(path, key))
    return sorted(names)


def _json_plan(
    path: str,
    local: Source,
    remote: Source,
    max_depth: int | None = None,
) -> dict[str, Any]:
    if local.exists != remote.exists:
        return _single_file_plan(path, local, remote)
    local_obj = _parse_or_empty(local, path)
    remote_obj = _parse_or_empty(remote, path)
    excluded = _excluded_names(path, local_obj, remote_obj)
    plan = _file_plan(
        path,
        local,
        remote,
        _json_units(
            path,
            _without_excluded(path, local_obj),
            _without_excluded(path, remote_obj),
            max_depth,
        ),
    )
    if excluded:
        plan["excluded"] = excluded
    return plan


def _is_excluded_package(path: str, name: str, item: Any) -> bool:
    source = item.get("source") if isinstance(item, dict) else item
    if not isinstance(source, str):
        return False
    for package in EXCLUDED_PACKAGES.get(path, {}).get(name, ()):
        # npm scoped names contain @ themselves; only a suffix AFTER the full
        # identity is a version. No prefix/case/path/alias normalization.
        if source == package or (source.startswith(package + "@") and len(source) > len(package) + 1):
            return True
    return False


def _package_projection(path: str, obj: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(obj)
    for name in EXCLUDED_PACKAGES.get(path, {}):
        value = result.get(name, [])
        if isinstance(value, list):
            # Missing and empty arrays have the same package membership.
            result[name] = [item for item in value if not _is_excluded_package(path, name, item)]
    return result


def _restore_packages(
    path: str, name: str, original: Mapping[str, Any], output: dict[str, Any],
) -> None:
    old = original.get(name)
    excluded = [(i, item) for i, item in enumerate(old)
                if _is_excluded_package(path, name, item)] if isinstance(old, list) else []
    if not excluded:
        return
    value = output.get(name, [])
    if not isinstance(value, list):
        # A malformed scalar cannot represent a package list plus private entries.
        raise SyncError(f"{path} /{name} 非数组，无法安全保留固定排除包")
    value = copy.deepcopy(value)
    for index, item in excluded:
        value.insert(min(index, len(value)), copy.deepcopy(item))
    output[name] = value


def _package_identity(item: Any) -> str | None:
    """包标识：字符串条目取其本身，对象条目取其 source 字段。

    精确、大小写敏感，不做前缀/相似匹配。无法确定标识时返回 None。
    """
    if isinstance(item, str):
        return item or None
    if isinstance(item, dict):
        source = item.get("source")
        if isinstance(source, str) and source:
            return source
    return None


def encode_package_id(identity: str) -> str:
    """把包标识编码成单个无空格 token；可逆且不与 :json:/:text:/:file 形式的 ID 冲突。"""
    parts: list[str] = []
    for character in identity:
        if character in PACKAGE_ID_SAFE:
            parts.append(character)
        else:
            parts.extend(f"%{byte:02X}" for byte in character.encode("utf-8", "surrogatepass"))
    return "".join(parts)


def decode_package_id(token: str) -> str:
    """encode_package_id 的逆运算；只接受规范形式，否则报错。"""
    raw = bytearray()
    index = 0
    while index < len(token):
        character = token[index]
        if character == "%":
            digits = token[index + 1 : index + 3]
            if len(digits) != 2 or any(digit not in "0123456789ABCDEF" for digit in digits):
                raise SyncError("包差异块 ID 转义无效")
            raw.append(int(digits, 16))
            index += 3
        elif character in PACKAGE_ID_SAFE:
            raw.extend(character.encode("utf-8"))
            index += 1
        else:
            raise SyncError("包差异块 ID 含未转义字符")
    try:
        identity = raw.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        raise SyncError("包差异块 ID 转义无效") from None
    if encode_package_id(identity) != token:
        raise SyncError("包差异块 ID 转义无效")
    return identity


def _package_unit_id(path: str, name: str, identity: str) -> str:
    return f"{path}:pkg:{encode_package_id(identity)}"


def _package_array_ids() -> dict[str, str]:
    """整数组包决策 ID -> 文件路径（仅用于给出针对性的拒绝信息）。"""
    return {
        f"{path}:json:{pointer([name])}": path
        for path, names in PACKAGE_FIELDS.items()
        for name in names
    }


def _package_index(value: Any) -> tuple[dict[str, Any] | None, str | None]:
    """已剔除排除包的数组 -> {标识: 条目}（保持数组顺序）。

    无法逐包比较时返回 (None, 原因)；原因用于退回整数组块并在视图中标注。
    """
    if not isinstance(value, list):
        return None, "non_array"
    index: dict[str, Any] = {}
    for item in value:
        identity = _package_identity(item)
        if identity is None:
            return None, "unidentifiable"
        if identity in index:
            return None, "duplicate"
        index[identity] = item
    return index, None


def _package_diff(
    local_index: Mapping[str, Any],
    remote_index: Mapping[str, Any],
) -> list[tuple[str, bool, Any, bool, Any]]:
    """按“本地顺序在前、云端独有在后”列出标识相同但 JSON 不同或仅一侧存在的包。"""
    order = list(local_index) + [identity for identity in remote_index if identity not in local_index]
    diffs: list[tuple[str, bool, Any, bool, Any]] = []
    for identity in order:
        local_present = identity in local_index
        remote_present = identity in remote_index
        local_value = local_index.get(identity)
        remote_value = remote_index.get(identity)
        if local_present and remote_present and canonical_token(local_value) == canonical_token(remote_value):
            continue
        diffs.append((identity, local_present, local_value, remote_present, remote_value))
    return diffs


def _package_units(
    path: str,
    name: str,
    local_value: Any,
    remote_value: Any,
) -> tuple[list[dict[str, Any]], str | None]:
    """逐包差异块；包块永远不带 auto / reason / 预填决策。"""
    local_index, reason = _package_index(local_value)
    if reason is None:
        remote_index, reason = _package_index(remote_value)
    if reason is not None or local_index is None or remote_index is None:
        return [], reason or "unidentifiable"
    for identity in list(local_index) + [item for item in remote_index if item not in local_index]:
        if CREDENTIAL_IN_IDENTITY.search(identity):
            return [], "credential"
    units: list[dict[str, Any]] = []
    for identity, local_present, local_item, remote_present, remote_item in _package_diff(
        local_index, remote_index
    ):
        if local_present and remote_present:
            change = "modified"
        elif local_present:
            change = "local_only"
        else:
            change = "remote_only"
        units.append(
            {
                "id": _package_unit_id(path, name, identity),
                "kind": "pkg",
                "locator": pointer([name]),
                "change": change,
                "allowed": ["local", "remote", "skip"],
                "local_type": json_type(local_item, not local_present),
                "remote_type": json_type(remote_item, not remote_present),
            }
        )
    return units, None


def _settings_plan(path: str, local: Source, remote: Source) -> dict[str, Any]:
    # 即使文件单边缺失也按字段决策，禁止整文件复制带入私有包。
    local_obj = _package_projection(path, _parse_or_empty(local, path))
    remote_obj = _package_projection(path, _parse_or_empty(remote, path))
    filtered_local = {name: local_obj[name] for name in SETTINGS_FIELDS if name in local_obj}
    filtered_remote = {name: remote_obj[name] for name in SETTINGS_FIELDS if name in remote_obj}
    package_units: list[dict[str, Any]] = []
    fallback: str | None = None
    for name in PACKAGE_FIELDS.get(path, ()):
        units, reason = _package_units(
            path, name, filtered_local.get(name, []), filtered_remote.get(name, [])
        )
        if reason is not None:
            # 无法逐包比较：保留整数组块，但去掉自动建议（整数组决策会连带删除）。
            fallback = fallback or reason
            continue
        package_units.extend(units)
        filtered_local.pop(name, None)
        filtered_remote.pop(name, None)
    json_units = _json_units(path, filtered_local, filtered_remote)
    if fallback is not None:
        locators = {pointer([name]) for name in PACKAGE_FIELDS.get(path, ())}
        for unit in json_units:
            if unit.get("locator") in locators:
                unit.pop("auto", None)
                unit.pop("reason", None)
    plan = _file_plan(path, local, remote, json_units + package_units)
    if fallback is not None:
        plan["packages_fallback"] = fallback
    return plan


def _single_json_file_plan(path: str, local: Source, remote: Source) -> dict[str, Any]:
    """JSON 文件级语义比较；语义相同即 unchanged。"""
    if local.exists != remote.exists:
        return _single_file_plan(path, local, remote)
    if not local.exists:
        return _single_file_plan(path, local, remote)
    local_value = parse_json(local.data, path)
    remote_value = parse_json(remote.data, path)
    if canonical_json(local_value) == canonical_json(remote_value):
        return _file_plan(path, local, remote, [])
    return _single_file_plan(path, local, remote)


def plan_file(path: str, local: Source, remote: Source) -> dict[str, Any]:
    """根据两份当前快照生成只含元数据的单文件计划。"""
    if path not in FILES:
        if not _is_sync_dir_path(path):
            raise SyncError(f"拒绝白名单外路径: {path}")
        # 动态路径同样要通过路径安全检查（无 ..、空段、反斜杠、控制字符）。
        _validate_relative_path(path)
        # prompts/ 只按文件名（存在性）同步：两端都有即视为一致，不比较内容；
        # 仅单侧存在时整文件成块（带复制建议），按决策把源端内容复制到另一端。
        if local.exists and remote.exists:
            return _file_plan(path, local, remote, [])
        return _single_file_plan(path, local, remote)
    if path == "AGENTS.md":
        return _markdown_plan(path, local, remote)
    if path == "presets-plus/config.json":
        return _single_json_file_plan(path, local, remote)
    if path == "auth.json":
        # 认证条目整体决策，不把同一个 token 包拆散。
        return _json_plan(path, local, remote, max_depth=1)
    if path == "models.json":
        return _json_plan(path, local, remote)
    if path == "settings.json":
        return _settings_plan(path, local, remote)
    if path == "web-search.json":
        return _json_plan(path, local, remote)
    if path == "extensions/pi-openai-toolkit/config.json":
        return _json_plan(path, local, remote)
    raise SyncError(f"未实现的文件语义: {path}")


def _serialized_object(original: Source, value: dict[str, Any], path: str) -> bytes | None:
    if not original.exists:
        return canonical_json(value)
    original_value = parse_object(original.data, path)
    if canonical_token(original_value) == canonical_token(value):
        return original.data
    return canonical_json(value)


def _merge_list(local: list[Any], remote: list[Any]) -> list[Any]:
    result: list[Any] = []
    seen: set[str] = set()
    for value in local + remote:
        token = canonical_token(value)
        if token not in seen:
            seen.add(token)
            result.append(copy.deepcopy(value))
    return result


def _reject_choice(unit: Mapping[str, Any], identity: str, choice: str) -> None:
    if choice in unit.get("allowed", []):
        return
    if unit.get("kind") == "pkg" and choice == "union":
        raise SyncError(
            f"包差异块 {identity} 不支持 union（会连带安装或卸载其他包）；"
            "请对该包单独选择 local / remote / skip"
        )
    raise SyncError(f"差异 {identity} 不允许解决方案 {choice}")


def _choice_for(unit: Mapping[str, Any], resolutions: Mapping[str, str]) -> str:
    """显式决策优先于自动建议；都没有则拒绝。"""
    identity = unit["id"]
    if identity in resolutions:
        choice = resolutions[identity]
    else:
        auto = unit.get("auto")
        choice = {"update_remote": "local", "update_local": "remote"}.get(auto, "") if auto else ""
        if not choice:
            raise ConflictError(f"差异未解决: {identity}")
    _reject_choice(unit, identity, choice)
    return choice


def _merge_file_units(
    path: str,
    local: Source,
    remote: Source,
    units: Sequence[Mapping[str, Any]],
    resolutions: Mapping[str, str],
) -> tuple[bytes | None, bytes | None]:
    if len(units) != 1:
        raise SyncError("文件级差异只能有一个差异单元")
    local_out, remote_out = local.data, remote.data
    choice = _choice_for(units[0], resolutions)
    if choice == "local":
        remote_out = _md_copy_bytes(path, local, remote)
    elif choice == "remote":
        local_out = _md_copy_bytes(path, remote, local)
    return local_out, remote_out


def _md_copy_bytes(path: str, source: Source, destination: Source) -> bytes:
    """整文件复制时排除段落不随文件带入目标端；目标端已有自己的排除段落则拒绝覆盖。"""
    if not EXCLUDED_MD_SECTIONS.get(path):
        return source.data
    lines = _text_parts(path, source.data)
    tokens, spans, sections = _md_tokenize(path, lines)
    data = source.data
    if sections:
        kept = [
            line
            for token, (start, end) in zip(tokens, spans)
            if not token.startswith("\x00")
            for line in lines[start:end]
        ]
        data = "".join(kept).encode("utf-8")
    if destination.exists:
        _, _, own = _md_tokenize(path, _text_parts(path, destination.data))
        if own:
            raise SyncError(f"{path}: 整文件决策会覆盖目标端排除段落，拒绝；请人工处理")
    return data


def _text_bytes(original: Source, text: str) -> bytes:
    encoded = text.encode("utf-8")
    if original.exists:
        normalized = original.data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        if normalized == encoded:
            return original.data
    return encoded


def _assemble_text(
    path: str,
    local: Source,
    remote: Source,
    units: Sequence[Mapping[str, Any]],
    resolutions: Mapping[str, str],
) -> tuple[bytes | None, bytes | None]:
    local_lines = _text_parts(path, local.data)
    remote_lines = _text_parts(path, remote.data)
    local_tokens, _, local_sections = _md_tokenize(path, local_lines)
    remote_tokens, _, remote_sections = _md_tokenize(path, remote_lines)
    sections = {"local": local_sections, "remote": remote_sections}
    cursors = {"local": {p: 0 for p in local_sections}, "remote": {p: 0 for p in remote_sections}}
    out: dict[str, list[str]] = {"local": [], "remote": []}
    by_id = {unit["id"]: unit for unit in units}

    def take_section(side: str, prefix: str) -> list[str]:
        occurrences = sections[side].get(prefix, [])
        cursor = cursors[side].get(prefix, 0)
        if cursor >= len(occurrences):
            return []
        cursors[side][prefix] = cursor + 1
        return occurrences[cursor]

    def emit(side: str, tokens: Sequence[str]) -> dict[str, int]:
        """输出 token 序列；占位符展开为本端自己的下一段原文（没有则丢弃）。"""
        consumed: dict[str, int] = {}
        for token in tokens:
            if token.startswith("\x00"):
                prefix = token[1:]
                chunk = take_section(side, prefix)
                if chunk:
                    out[side].extend(chunk)
                    consumed[prefix] = consumed.get(prefix, 0) + 1
            else:
                out[side].append(token)
        return consumed

    def placeholder_counts(tokens: Sequence[str]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for token in tokens:
            if token.startswith("\x00"):
                counts[token[1:]] = counts.get(token[1:], 0) + 1
        return counts

    def keep_own(i1: int, i2: int, j1: int, j2: int) -> None:
        emit("local", local_tokens[i1:i2])
        emit("remote", remote_tokens[j1:j2])

    index = 0
    for tag, i1, i2, j1, j2 in _text_opcodes(local_tokens, remote_tokens):
        if tag == "equal" or _md_pure_excluded(local_tokens[i1:i2], remote_tokens[j1:j2]):
            keep_own(i1, i2, j1, j2)
            continue
        index += 1
        unit = by_id.get(f"{path}:text:{index}")
        if unit is None:
            raise SyncError(f"内部错误：文本差异与计划不一致: {path}")
        choice = _choice_for(unit, resolutions)
        if choice == "skip":
            keep_own(i1, i2, j1, j2)
            continue
        if choice == "local":
            src, dst = "local", "remote"
            src_tokens, dst_tokens = local_tokens[i1:i2], remote_tokens[j1:j2]
        else:
            src, dst = "remote", "local"
            src_tokens, dst_tokens = remote_tokens[j1:j2], local_tokens[i1:i2]
        emit(src, src_tokens)
        consumed = emit(dst, src_tokens)
        # 目标端被替换区间内自己的排除段落不得丢失：补足未被源块消耗的部分。
        for prefix, count in placeholder_counts(dst_tokens).items():
            for _ in range(max(0, count - consumed.get(prefix, 0))):
                out[dst].extend(take_section(dst, prefix))
    return _text_bytes(local, "".join(out["local"])), _text_bytes(remote, "".join(out["remote"]))


def _apply_package_units(
    path: str,
    name: str,
    raw_local: Mapping[str, Any],
    raw_remote: Mapping[str, Any],
    local_out: dict[str, Any],
    remote_out: dict[str, Any],
    units: Sequence[Mapping[str, Any]],
    resolutions: Mapping[str, str],
) -> None:
    """按逐包决策重建两端普通包数组；固定排除包只由各自原值恢复。"""
    local_index, _ = _package_index(_package_projection(path, raw_local).get(name, []))
    remote_index, _ = _package_index(_package_projection(path, raw_remote).get(name, []))
    if local_index is None or remote_index is None:
        raise SyncError(f"计划与当前快照不一致，无法逐包重建: {path} {pointer([name])}")
    by_id = {
        _package_unit_id(path, name, identity): identity
        for identity, *_ in _package_diff(local_index, remote_index)
    }
    identities = [str(unit.get("id")) for unit in units]
    if len(set(identities)) != len(identities) or set(identities) != set(by_id):
        raise SyncError(f"计划与当前快照不一致，无法逐包重建: {path} {pointer([name])}")
    decisions = {by_id[str(unit["id"])]: _choice_for(unit, resolutions) for unit in units}

    def desired(identity: str) -> Any:
        choice = decisions.get(identity)
        if choice in (None, "skip"):
            return _KEEP_OWN
        source = local_index if choice == "local" else remote_index
        return source.get(identity, _ABSENT)

    for output, raw, own_index, other_index in (
        (local_out, raw_local, local_index, remote_index),
        (remote_out, raw_remote, remote_index, local_index),
    ):
        rebuilt: list[Any] = []
        # 保留本端原有条目的相对顺序；值可能来自另一端（两端不同且已决策）。
        for identity, entry in own_index.items():
            target = desired(identity)
            if target is _ABSENT:
                continue
            rebuilt.append(copy.deepcopy(entry if target is _KEEP_OWN else target))
        # 本端新增的条目按来源端数组顺序追加到末尾。
        for identity in other_index:
            if identity in own_index:
                continue
            target = desired(identity)
            if target is _KEEP_OWN or target is _ABSENT:
                continue
            rebuilt.append(copy.deepcopy(target))
        if rebuilt or name in raw:
            output[name] = rebuilt
        else:
            output.pop(name, None)
        _restore_packages(path, name, raw, output)


def _merge_json(
    path: str,
    local: Source,
    remote: Source,
    units: Sequence[Mapping[str, Any]],
    resolutions: Mapping[str, str],
) -> tuple[bytes | None, bytes | None]:
    raw_local = _parse_or_empty(local, path)
    raw_remote = _parse_or_empty(remote, path)
    origin_local = _package_projection(path, raw_local)
    origin_remote = _package_projection(path, raw_remote)
    # Output starts from originals: skipped/unrelated fields stay byte-equivalent.
    local_out = copy.deepcopy(raw_local)
    remote_out = copy.deepcopy(raw_remote)
    package_units = [unit for unit in units if unit.get("kind") == "pkg"]
    json_units = [unit for unit in units if unit.get("kind") != "pkg"]
    if package_units:
        names = PACKAGE_FIELDS.get(path, ())
        if not names:
            raise SyncError(f"计划含非法包差异块: {path}")
        locators = {pointer([name]) for name in names}
        if any(str(unit.get("locator")) in locators for unit in json_units):
            raise SyncError("计划同时含包差异块与整数组包差异块，拒绝混合决策")
        for name in names:
            subset = [unit for unit in package_units if str(unit.get("locator")) == pointer([name])]
            if subset:
                _apply_package_units(
                    path, name, raw_local, raw_remote, local_out, remote_out, subset, resolutions
                )
        consumed = {
            str(unit.get("id"))
            for name in names
            for unit in package_units
            if str(unit.get("locator")) == pointer([name])
        }
        if consumed != {str(unit.get("id")) for unit in package_units}:
            raise SyncError(f"计划含定位符无效的包差异块: {path}")
    for unit in json_units:
        segments = unpointer(str(unit["locator"]))
        choice = _choice_for(unit, resolutions)
        if choice == "skip":
            continue
        private_array = len(segments) == 1 and segments[0] in EXCLUDED_PACKAGES.get(path, {})
        if private_array:
            # Strip each destination before applying, then restore ONLY its own entries.
            for output in (local_out, remote_out):
                output.pop(segments[0], None)
        if choice == "union":
            local_present, local_value = _get_pointer(origin_local, segments)
            remote_present, remote_value = _get_pointer(origin_remote, segments)
            if not (
                local_present
                and remote_present
                and isinstance(local_value, list)
                and isinstance(remote_value, list)
            ):
                raise SyncError(f"union 要求两端均为列表: {unit['id']}")
            merged = _merge_list(local_value, remote_value)
            _set_pointer(local_out, segments, True, merged)
            _set_pointer(remote_out, segments, True, merged)
            if private_array:
                _restore_packages(path, segments[0], raw_local, local_out)
                _restore_packages(path, segments[0], raw_remote, remote_out)
            continue
        source = origin_local if choice == "local" else origin_remote
        present, value = _get_pointer(source, segments)
        _set_pointer(local_out, segments, present, value)
        _set_pointer(remote_out, segments, present, value)
        if private_array:
            _restore_packages(path, segments[0], raw_local, local_out)
            _restore_packages(path, segments[0], raw_remote, remote_out)
    return (
        _serialized_object(local, local_out, path) if local.exists or local_out else None,
        _serialized_object(remote, remote_out, path) if remote.exists or remote_out else None,
    )


def compute_file_outputs(
    path: str,
    local: Source,
    remote: Source,
    file_plan: Mapping[str, Any],
    resolutions: Mapping[str, str],
) -> tuple[bytes | None, bytes | None]:
    """从当前内容和计划重新计算最终字节，不从计划读取任何配置值。"""
    if file_plan.get("path") != path or not _allowed_plan_path(path):
        raise SyncError("计划文件结构无效")
    units = file_plan.get("units")
    if not isinstance(units, list):
        raise SyncError("计划缺少差异单元列表")
    # 先统一校验所有差异块都有决策，未解决即拒绝。
    for unit in units:
        _choice_for(unit, resolutions)
    kinds = {unit["kind"] for unit in units}
    if not kinds:
        return local.data, remote.data
    if kinds == {"file"}:
        return _merge_file_units(path, local, remote, units, resolutions)
    if kinds == {"text"}:
        return _assemble_text(path, local, remote, units, resolutions)
    if kinds <= {"json", "pkg"}:
        return _merge_json(path, local, remote, units, resolutions)
    raise SyncError(f"计划含未知或混合差异类型: {path}")


RESOLUTION_CHOICES = ("local", "remote", "skip", "union")


def _add_resolution(resolutions: dict[str, str], identity: str, choice: str) -> None:
    if not identity or choice not in RESOLUTION_CHOICES:
        raise SyncError("决策必须为 ID=local|remote|skip|union")
    if identity in resolutions:
        raise SyncError(f"重复的决策: {identity}")
    resolutions[identity] = choice


def load_resolution_file(path: Path) -> dict[str, str]:
    try:
        data = path.read_bytes()
    except OSError:
        raise SyncError(f"无法读取决策文件: {path}") from None
    value = parse_json(data, "决策文件")
    if not isinstance(value, dict):
        raise SyncError("决策文件必须是 {差异ID: 决策} 形式的 JSON 对象")
    result: dict[str, str] = {}
    for identity, choice in value.items():
        if not isinstance(choice, str):
            raise SyncError("决策值必须是字符串")
        result[str(identity)] = choice
    return result


def collect_resolutions(
    resolve_args: Sequence[str],
    skip_args: Sequence[str],
    resolution_files: Sequence[str] = (),
) -> dict[str, str]:
    resolutions: dict[str, str] = {}
    for argument in resolve_args:
        identity, separator, choice = argument.rpartition("=")
        if not separator:
            raise SyncError("--resolve 格式必须为 ID=local|remote|skip|union")
        _add_resolution(resolutions, identity, choice)
    for path in resolution_files:
        for identity, choice in load_resolution_file(Path(path).expanduser()).items():
            _add_resolution(resolutions, identity, choice)
    for identity in skip_args:
        if not identity:
            raise SyncError("--skip 需要非空差异 ID")
        _add_resolution(resolutions, identity, "skip")
    return resolutions


def validate_resolutions(files: Sequence[Mapping[str, Any]], resolutions: Mapping[str, str]) -> None:
    units = {
        unit["id"]: unit
        for file_plan in files
        for unit in file_plan.get("units", [])
    }
    unknown = sorted(set(resolutions) - set(units))
    array_ids = _package_array_ids()
    per_package_paths = {
        file_plan.get("path")
        for file_plan in files
        if file_plan.get("packages_fallback") is None
    }
    blocked = [
        identity
        for identity in unknown
        if identity in array_ids and array_ids[identity] in per_package_paths
    ]
    if blocked:
        raise SyncError(
            "packages 已改为逐包差异块，禁止整数组 local/remote/union 决策: "
            f"{', '.join(blocked)}；请按包逐项决策（settings.json:pkg:<包标识>）"
        )
    if unknown:
        raise SyncError(f"决策含未知差异 ID: {', '.join(unknown)}")
    unresolved = sorted(
        identity
        for identity, unit in units.items()
        if unit.get("auto") is None and identity not in resolutions
    )
    if unresolved:
        raise ConflictError(f"仍有未解决差异，拒绝 apply: {', '.join(unresolved)}")
    for identity, choice in resolutions.items():
        _reject_choice(units[identity], identity, choice)


def normalize_base_url(base_url: str) -> str:
    """验证 HTTPS、移除 userinfo 风险，并逐段规范化 URL path。"""
    try:
        parsed = urlsplit(base_url)
        _port = parsed.port
    except ValueError:
        raise SyncError("云端 base URL 无效") from None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise SyncError("WebDAV base URL 必须使用 HTTPS 并包含主机名")
    if parsed.username is not None or parsed.password is not None:
        raise SyncError("禁止在 WebDAV URL 中放置凭据")
    if parsed.query or parsed.fragment:
        raise SyncError("WebDAV base URL 不得包含 query 或 fragment")
    encoded_path = "/".join(quote(unquote(part), safe="") for part in parsed.path.split("/"))
    if not encoded_path.endswith("/"):
        encoded_path += "/"
    return urlunsplit(("https", parsed.netloc, encoded_path, "", ""))


def remote_file_url(base_url: str, path: str) -> str:
    # 允许白名单文件本身及其祖先目录（MKCOL 建目录用）、SYNC_DIRS 目录及其子树，
    # 其余路径一律拒绝。动态路径先过路径安全检查。
    allowed = _allowed_plan_path(path) or path in SYNC_DIRS or any(
        f.startswith(path + "/") for f in FILES
    )
    if not allowed:
        raise SyncError(f"拒绝白名单外远端路径: {path}")
    encoded = "/".join(quote(part, safe="") for part in path.split("/"))
    return base_url + encoded


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class WebDAVClient:
    def __init__(self, base_url: str, credentials: Credentials):
        self.base_url = normalize_base_url(base_url)
        raw = f"{credentials.user}:{credentials.password}".encode("utf-8")
        self._authorization = "Basic " + base64.b64encode(raw).decode("ascii")
        self._opener = build_opener(HTTPSHandler(), NoRedirectHandler())

    def _request(self, method: str, path: str, data: bytes | None = None, headers: Mapping[str, str] | None = None) -> tuple[int, Any]:
        request_headers = {"Authorization": self._authorization}
        if headers:
            request_headers.update(headers)
        request = Request(
            remote_file_url(self.base_url, path),
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            response = self._opener.open(request, timeout=TIMEOUT_SECONDS)
            return response.status, response
        except HTTPError as error:
            error.close()
            # 不读取或展示错误正文，也不展示请求头。
            return error.code, None
        except (URLError, TimeoutError, OSError):
            raise SyncError(f"远端 {method} 网络失败: {path}") from None

    def get(self, path: str) -> Source:
        status, response = self._request("GET", path)
        if status == 404:
            return Source(None, None)
        if status != 200 or response is None:
            raise SyncError(f"远端 GET {path} 返回 HTTP {status}；重定向也会被拒绝")
        try:
            data = response.read()
            etag = response.headers.get("ETag")
        except OSError:
            raise SyncError(f"远端 GET 读取失败: {path}") from None
        finally:
            response.close()
        if not etag:
            raise SyncError(f"远端 {path} 未提供 ETag，无法安全同步")
        return Source(data, etag)

    def propfind(self, directory: str) -> list[tuple[str, bool]]:
        """Depth:1 列举目录直接子项；404 视为空目录。只读 resourcetype。"""
        headers = {
            "Content-Type": "application/xml; charset=utf-8",
            "Depth": "1",
        }
        status, response = self._request("PROPFIND", directory, PROPFIND_BODY, headers)
        if status == 404:
            return []
        if status != 207 or response is None:
            if response is not None:
                response.close()
            raise SyncError(
                f"远端 PROPFIND {directory} 返回 HTTP {status}；重定向也会被拒绝"
            )
        try:
            data = response.read(PROPFIND_MAX_BYTES)
            overflowed = response.read(1)
        except OSError:
            raise SyncError(f"远端 PROPFIND 读取失败: {directory}") from None
        finally:
            response.close()
        if overflowed:
            raise SyncError(f"远端 PROPFIND {directory} 返回内容过大")
        return parse_propfind(data, self.base_url, directory)

    def _ensure_parents(self, path: str) -> None:
        """新建远端文件前逐级 MKCOL 父目录；405 表示目录已存在。"""
        parts = path.split("/")[:-1]
        for index in range(1, len(parts) + 1):
            directory = "/".join(parts[:index])
            status, response = self._request("MKCOL", directory)
            if response is not None:
                response.close()
            if status not in (201, 405):
                raise SyncError(f"远端 MKCOL {directory} 返回 HTTP {status}，无法创建目录")

    def put(self, path: str, data: bytes, original: Source) -> None:
        headers = {"Content-Type": "application/octet-stream"}
        if original.exists:
            if not original.etag:
                raise SyncError(f"远端 {path} 缺少原计划 ETag，拒绝 PUT")
            headers["If-Match"] = original.etag
        else:
            # 原资源不存在时没有可匹配的 ETag；用标准创建条件防止竞态覆盖。
            headers["If-None-Match"] = "*"
            self._ensure_parents(path)
        status, response = self._request("PUT", path, data, headers)
        if response is not None:
            response.close()
        if status not in (200, 201, 204):
            raise SyncError(f"远端 PUT {path} 返回 HTTP {status}；前提失败或重定向均未写入")


def credentials_from_agents(data: bytes | None) -> Credentials:
    if data is None:
        raise SyncError("环境变量未提供完整 WebDAV 凭据，且本地 AGENTS.md 不存在")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SyncError("无法从非 UTF-8 AGENTS.md 读取 WebDAV 凭据") from None
    user_match = re.search(r"WebDAV 账户：`([^`\r\n]+)`", text)
    password_match = re.search(r"WebDAV 密码（应用专用密码）：`([^`\r\n]+)`", text)
    if not user_match or not password_match:
        raise SyncError("未在 AGENTS.md 找到规定格式的 WebDAV 账户和应用专用密码")
    return Credentials(user_match.group(1), password_match.group(1))


DEFAULT_WEBDAV_USER = "13097801374@163.com"


def load_credentials(_agents_data: bytes | None) -> Credentials:
    # 密码绝不从 AGENTS.md 回退读取；每次运行必须由用户临时提供。
    user = os.environ.get("PI_SYNC_WEBDAV_USER", DEFAULT_WEBDAV_USER)
    password = os.environ.get("PI_SYNC_WEBDAV_PASSWORD")
    if not password:
        raise SyncError(
            "未提供 WebDAV 密码；本次运行前请临时设置 PI_SYNC_WEBDAV_PASSWORD，"
            "同步结束后清除该环境变量"
        )
    return Credentials(user, password)


def _is_sync_dir_path(path: str) -> bool:
    """path 是否位于某个 SYNC_DIRS 目录之下（不含目录自身）。"""
    return any(path.startswith(directory + "/") for directory in SYNC_DIRS)


def _validate_relative_path(path: str) -> None:
    """校验同步用相对路径：无绝对路径、空段、..、反斜杠、控制字符。"""
    if not isinstance(path, str) or not path:
        raise SyncError("拒绝空路径或非字符串路径")
    if "\\" in path or any(ord(character) < 0x20 or ord(character) == 0x7F for character in path):
        raise SyncError("拒绝含反斜杠或控制字符的路径")
    if path.startswith("/"):
        raise SyncError(f"拒绝绝对路径: {path}")
    for segment in path.split("/"):
        if not segment:
            raise SyncError(f"拒绝含空路径段的路径: {path}")
        if segment == "..":
            raise SyncError(f"拒绝含 .. 的路径: {path}")


def _allowed_plan_path(path: str) -> bool:
    """计划/写入可接受的路径：白名单文件或 SYNC_DIRS 子树内且路径安全。"""
    if path in FILES:
        return True
    if not _is_sync_dir_path(path):
        return False
    _validate_relative_path(path)
    return True


def discover_local_dir(root: Path, directory: str) -> list[str]:
    """递归枚举 root/directory 下的普通文件；跳过符号链接与目录本身。"""
    _validate_relative_path(directory)
    stack: list[tuple[Path, tuple[str, ...]]] = [(root / Path(*directory.split("/")), ())]
    found: list[str] = []
    while stack:
        current, parts = stack.pop()
        try:
            entries = list(os.scandir(current))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            raise SyncError(f"本地目录读取失败: {directory}") from None
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append((Path(entry.path), parts + (entry.name,)))
                elif entry.is_file(follow_symlinks=False):
                    relative = "/".join((directory, *parts, entry.name))
                    _validate_relative_path(relative)
                    found.append(relative)
            except OSError:
                continue
    return sorted(found)


def _local_name(tag: Any) -> str:
    """去掉 XML 命名空间前缀：{DAV:}response -> response。"""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _relative_from_href(href: str, base_url: str) -> str:
    """把 PROPFIND 的 href（绝对路径或完整 URL）转成相对 base_url 的路径。

    先 unquote 再剥离 base path，避免不同百分号编码风格导致误判。
    不属于同一站点或同一根目录的 href 一律拒绝，不静默忽略。
    """
    try:
        parsed = urlsplit(href)
        base = urlsplit(base_url)
    except ValueError:
        raise SyncError("远端 PROPFIND 的 href 无法解析") from None
    if parsed.scheme or parsed.netloc:
        if parsed.scheme and base.scheme and parsed.scheme.lower() != base.scheme.lower():
            raise SyncError("远端 PROPFIND 的 href 指向其他协议")
        if (parsed.hostname or "").lower() != (base.hostname or "").lower():
            raise SyncError("远端 PROPFIND 的 href 指向其他站点")
    path = unquote(parsed.path)
    base_path = unquote(base.path)
    if not path.startswith(base_path):
        raise SyncError("远端 PROPFIND 的 href 不属于同步根")
    relative = path[len(base_path) :]
    # 目录 href 通常以 / 结尾；去掉尾部分隔符。
    return relative.rstrip("/")


def parse_propfind(data: bytes, base_url: str, directory: str) -> list[tuple[str, bool]]:
    """解析 DAV multistatus：返回 (相对路径, 是否集合)，仅限 directory 子树。"""
    _validate_relative_path(directory)
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise SyncError(f"远端 PROPFIND {directory} 返回无法解析的 DAV 响应") from None
    entries: dict[str, bool] = {}
    prefix = directory + "/"
    for response in root.iter():
        if _local_name(response.tag) != "response":
            continue
        href: str | None = None
        collection = False
        for element in response.iter():
            name = _local_name(element.tag)
            if name == "href" and href is None:
                text = (element.text or "").strip()
                if text:
                    href = text
            elif name == "collection":
                collection = True
        if href is None:
            raise SyncError(f"远端 PROPFIND {directory} 的响应条目缺少 href")
        relative = _relative_from_href(href, base_url)
        # 目录自身（或同步根本身）不代表任何文件。
        if relative in ("", directory):
            continue
        if not relative.startswith(prefix):
            raise SyncError(f"远端 PROPFIND {directory} 返回了目录外的路径")
        _validate_relative_path(relative)
        entries[relative] = entries.get(relative, False) or collection
    return sorted(entries.items())


def discover_remote_dir(client: WebDAVClient, directory: str) -> list[str]:
    """用 PROPFIND Depth:1 递归枚举远端 directory 下的文件相对路径。"""
    _validate_relative_path(directory)
    files: dict[str, None] = {}
    seen_dirs: set[str] = set()
    stack: list[tuple[str, int]] = [(directory, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > MAX_SYNC_DIR_DEPTH:
            raise SyncError(f"远端目录递归超过 {MAX_SYNC_DIR_DEPTH} 层: {directory}")
        for path, is_collection in client.propfind(current):
            if is_collection:
                if path in seen_dirs:
                    continue
                seen_dirs.add(path)
                stack.append((path, depth + 1))
            else:
                files[path] = None
    return sorted(files)


def discover_paths(local_root: Path, client: WebDAVClient | None = None) -> list[str]:
    """SYNC_DIRS 两端发现结果的并集（排序）；client 为 None 时只查本地。"""
    paths: dict[str, None] = {}
    for directory in SYNC_DIRS:
        for path in discover_local_dir(local_root, directory):
            paths[path] = None
        if client is not None:
            for path in discover_remote_dir(client, directory):
                paths[path] = None
    return sorted(paths)


def sync_paths(local_root: Path, client: WebDAVClient | None = None) -> list[str]:
    """本次运行的完整文件列表：FILES 原顺序 + 排序后的 SYNC_DIRS 动态路径。"""
    return list(FILES) + discover_paths(local_root, client)


def verify_sync_dirs(
    files: Sequence[Mapping[str, Any]],
    local_root: Path,
    client: WebDAVClient,
) -> None:
    """apply 前重新发现两端目录集合；新增/删除/改名一律拒绝写入。

    按端分别比对：计划里记录了每个路径在本地/云端是否存在，单侧新增或单侧
    删除都会改变计划语义，所以不能只比并集。
    """
    planned_local: set[str] = set()
    planned_remote: set[str] = set()
    for item in files:
        path = str(item.get("path"))
        if not _is_sync_dir_path(path):
            continue
        if (item.get("local") or {}).get("exists"):
            planned_local.add(path)
        if (item.get("remote") or {}).get("exists"):
            planned_remote.add(path)
    current_local: set[str] = set()
    current_remote: set[str] = set()
    for directory in SYNC_DIRS:
        current_local.update(discover_local_dir(local_root, directory))
        current_remote.update(discover_remote_dir(client, directory))
    if current_local != planned_local or current_remote != planned_remote:
        raise SyncError(
            "prompts 目录内容与计划不一致（新增/删除/改名），拒绝 apply；请重新 plan"
        )


def read_local(root: Path, path: str) -> Source:
    try:
        data = (root / Path(*path.split("/"))).read_bytes()
    except FileNotFoundError:
        return Source()
    except OSError:
        raise SyncError(f"本地读取失败: {path}") from None
    return Source(data)


def read_all_local(root: Path, paths: Sequence[str] = FILES) -> dict[str, Source]:
    return {path: read_local(root, path) for path in paths}


def read_all_remote(client: WebDAVClient, paths: Sequence[str] = FILES) -> dict[str, Source]:
    return {path: client.get(path) for path in paths}


def atomic_write(path: Path, data: bytes) -> None:
    """同目录临时文件 + os.replace；失败时清理临时文件。"""
    temporary: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


class LocalLock:
    def __init__(self, root: Path):
        self.path = root / ".pi-config-sync" / "sync.lock"
        self.acquired = False

    def __enter__(self) -> LocalLock:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise SyncError(f"另一个同步进程可能正在运行；锁存在: {self.path}") from None
        except OSError:
            raise SyncError("无法创建本地同步锁") from None
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            handle.write(f"pid={os.getpid()}\n")
        self.acquired = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self.acquired:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.acquired = False


def build_plan(local_root: Path, base_url: str, local: Mapping[str, Source], remote: Mapping[str, Source]) -> dict[str, Any]:
    if list(local) != list(remote):
        raise SyncError("本地与云端快照路径不一致，无法生成计划")
    return {
        "version": PLAN_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "local_root": str(local_root),
        "base_url": base_url,
        # 键序即动态列表：FILES 原顺序 + 排序后的 SYNC_DIRS 路径。
        "files": [plan_file(path, local[path], remote[path]) for path in local],
    }


def plan_json_bytes(plan: Mapping[str, Any]) -> bytes:
    return canonical_json(plan)


CHANGE_LABELS = {
    "modified": "两端不同",
    "local_only": "仅本地有",
    "remote_only": "仅云端有",
}
AUTO_LABELS = {
    "update_remote": "建议 local（用本地覆盖云端）",
    "update_local": "建议 remote（用云端覆盖本地）",
}


def _short_digest(digest: str | None) -> str:
    return digest[:12] if digest else "无"


def _mask(value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return f"…(len={len(value)}, sha={digest})"


def _sensitive_segments(segments: Sequence[str]) -> bool:
    return any(SENSITIVE_KEY_PATTERN.search(str(part)) for part in segments)


def _looks_like_token(value: str) -> bool:
    if TOKEN_SHAPE_PATTERN.match(value):
        return True
    return len(value) >= 32 and any(ch.isdigit() for ch in value) and any(ch.isalpha() for ch in value)


def _redact_userinfo(text: str) -> str:
    """URL 里的 user:pass@ 部分只保留长度与指纹。"""
    return URL_USERINFO_PATTERN.sub(lambda m: f"{m.group(1)}{_mask(m.group(2))}@", text)


def _redact_line(text: str) -> str:
    """文本差异也要脱敏：疑似密钥赋值与长令牌片段。"""
    redacted = INLINE_SECRET_PATTERN.sub(lambda m: m.group(1) + _mask(m.group(2)), text)
    redacted = TOKEN_INLINE_PATTERN.sub(
        lambda m: _mask(m.group(0)) if _looks_like_token(m.group(0)) else m.group(0),
        redacted,
    )
    return _redact_userinfo(redacted)


def _iso_from_milliseconds(value: Any) -> str | None:
    milliseconds = _expires_milliseconds(value)
    if milliseconds is None:
        return None
    try:
        return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _render_scalar(value: Any, segments: tuple[str, ...], string_limit: int = 160) -> str:
    if isinstance(value, str):
        if _sensitive_segments(segments) or _looks_like_token(value):
            return json.dumps(_mask(value), ensure_ascii=False)
        if len(value) > string_limit:
            return json.dumps(value[:string_limit], ensure_ascii=False) + f" …(共 {len(value)} 字符)"
        return _redact_userinfo(json.dumps(value, ensure_ascii=False))
    if isinstance(value, bool) or value is None:
        return json.dumps(value)
    if isinstance(value, (int, float)):
        if segments and str(segments[-1]).lower() == "expires":
            stamp = _iso_from_milliseconds(value)
            if stamp is not None:
                return f"{value} ({stamp})"
        return repr(value) if isinstance(value, float) else str(value)
    return json.dumps(repr(value), ensure_ascii=False)


def _render_value(value: Any, segments: tuple[str, ...], limit: int) -> str:
    if isinstance(value, dict):
        if _sensitive_segments(segments):
            return f"{{… {len(value)} 个字段，已脱敏}}"
        parts: list[str] = []
        size = 2
        for key in sorted(value, key=str):
            piece = f"{json.dumps(str(key), ensure_ascii=False)}: "
            piece += _render_value(value[key], segments + (str(key),), limit)
            size += len(piece) + 2
            if size > limit:
                names = ", ".join(json.dumps(str(k), ensure_ascii=False) for k in sorted(value, key=str))
                return f"{{… 共 {len(value)} 个字段: {names}}}"
            parts.append(piece)
        return "{" + ", ".join(parts) + "}"
    if isinstance(value, list):
        if _sensitive_segments(segments):
            return f"[… {len(value)} 项，已脱敏]"
        parts = []
        size = 2
        for item in value:
            piece = _render_value(item, segments, limit)
            size += len(piece) + 2
            if size > limit:
                return f"[… 共 {len(value)} 项]"
            parts.append(piece)
        return "[" + ", ".join(parts) + "]"
    return _render_scalar(value, segments)


def render_value(value: Any, segments: Sequence[str] = (), limit: int = VALUE_LIMIT) -> str:
    """展示用渲染：默认脱敏，超过 limit 截断。"""
    text = _render_value(value, tuple(segments), limit)
    if len(text) > limit:
        text = text[: max(limit - 1, 0)] + "…"
    return text


def _inline_render(value: Any, segments: tuple[str, ...], width: int) -> str | None:
    """单行渲染；容器超宽返回 None，交给多行展开。"""
    if isinstance(value, dict):
        if _sensitive_segments(segments):
            return f"{{… {len(value)} 个字段，已脱敏}}"
        parts: list[str] = []
        for key in sorted(value, key=str):
            piece = _inline_render(value[key], segments + (str(key),), width)
            if piece is None:
                return None
            parts.append(f"{json.dumps(str(key), ensure_ascii=False)}: {piece}")
        text = "{" + ", ".join(parts) + "}"
        return text if len(text) <= width else None
    if isinstance(value, list):
        if _sensitive_segments(segments):
            return f"[… {len(value)} 项，已脱敏]"
        parts = []
        for item in value:
            piece = _inline_render(item, segments, width)
            if piece is None:
                return None
            parts.append(piece)
        text = "[" + ", ".join(parts) + "]"
        return text if len(text) <= width else None
    return _render_scalar(value, segments, string_limit=300)


def render_value_block(
    value: Any,
    segments: Sequence[str] = (),
    indent: str = "        ",
    width: int = 160,
) -> list[str]:
    """展示差异内容用的多行渲染：容器逐项展开，仍做脱敏与令牌掩码。"""
    seg = tuple(segments)
    inline = _inline_render(value, seg, width)
    if inline is not None:
        return [f"{indent}{inline}"]
    result: list[str] = []

    def render_into(v: Any, s: tuple[str, ...], pad: str) -> list[str]:
        """返回该值的展示行（首行以 pad 开头，后续行也含 pad 缩进）。"""
        inline_text = _inline_render(v, s, width)
        if inline_text is not None:
            return [f"{pad}{inline_text}"]
        if isinstance(v, dict):
            if _sensitive_segments(s):
                return [f"{pad}{{… {len(v)} 个字段，已脱敏}}"]
            if not v:
                return [f"{pad}{{}}"]
            lines = [f"{pad}{{"]
            keys = sorted(v, key=str)
            for position, key in enumerate(keys):
                child = v[key]
                child_seg = s + (str(key),)
                name = json.dumps(str(key), ensure_ascii=False)
                if _inline_render(child, child_seg, width) is not None:
                    lines.append(f"{pad}  {name}: {_inline_render(child, child_seg, width)}")
                else:
                    lines.append(f"{pad}  {name}:")
                    lines.extend(render_into(child, child_seg, pad + "    "))
                if position < len(keys) - 1:
                    lines[-1] += ","
            lines.append(f"{pad}}}")
            return lines
        if isinstance(v, list):
            if _sensitive_segments(s):
                return [f"{pad}[… {len(v)} 项，已脱敏]"]
            if not v:
                return [f"{pad}[]"]
            lines = [f"{pad}["]
            for position, item in enumerate(v):
                item_pad = pad + "  "
                item_lines = render_into(item, s, item_pad)
                first = item_lines[0]
                item_lines[0] = first[: len(item_pad)] + "- " + first[len(item_pad) :]
                lines.extend(item_lines)
                if position < len(v) - 1:
                    lines[-1] += ","
            lines.append(f"{pad}]")
            return lines
        return [f"{pad}{_render_scalar(v, s, string_limit=300)}"]

    result.extend(render_into(value, seg, indent))
    return result


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(value)


def render_list_diff(
    local: Sequence[Any],
    remote: Sequence[Any],
    segments: Sequence[str] = (),
    indent: str = "        ",
) -> list[str]:
    """两个列表按内容比较，列出各自独有项（去重、保序，仍脱敏）。"""
    local_keys = {_canonical_json(item) for item in local}
    remote_keys = {_canonical_json(item) for item in remote}
    local_only: list[Any] = []
    seen: set[str] = set()
    for item in local:
        key = _canonical_json(item)
        if key not in remote_keys and key not in seen:
            seen.add(key)
            local_only.append(item)
    remote_only: list[Any] = []
    seen = set()
    for item in remote:
        key = _canonical_json(item)
        if key not in local_keys and key not in seen:
            seen.add(key)
            remote_only.append(item)
    shared = len(local_keys & remote_keys)
    result: list[str] = []
    if not local_only and not remote_only:
        result.append(f"{indent}（条目相同，仅顺序不同；共同 {shared} 项）")
        return result
    for label, items in (("仅本地有", local_only), ("仅云端有", remote_only)):
        if not items:
            continue
        result.append(f"{indent}{label}（{len(items)} 项）:")
        for item in items:
            lines = render_value_block(item, segments, indent + "  ", width=140)
            lines[0] = lines[0][: len(indent) + 2] + "- " + lines[0][len(indent) + 2 :]
            result.extend(lines)
    result.append(f"{indent}共同项: {shared}")
    return result


def _render_side(label: str, lines: Sequence[str], span: Any, sign: str, max_lines: int) -> list[str]:
    if not span:
        return [f"      {label}: （无对应行）"]
    start, end = span
    block = list(lines[start - 1 : end])
    result = [f"      {label}:"]
    for text in block[:max_lines]:
        body = _redact_line(text.rstrip("\r\n"))
        if len(body) > 300:
            body = body[:299] + "…"
        result.append(f"      {sign} {body}")
    if len(block) > max_lines:
        result.append(f"      … 另有 {len(block) - max_lines} 行未显示（--max-lines 可调）")
    return result


def _package_view_entries(
    path: str,
    local: Source | None,
    remote: Source | None,
) -> dict[str, tuple[str, bool, Any, bool, Any]]:
    """当前快照里逐包 ID -> (标识, 本地有, 本地值, 云端有, 云端值)；仅用于展示。"""
    local_obj = _package_projection(path, _parse_or_empty(local, path)) if local is not None else {}
    remote_obj = _package_projection(path, _parse_or_empty(remote, path)) if remote is not None else {}
    result: dict[str, tuple[str, bool, Any, bool, Any]] = {}
    for name in PACKAGE_FIELDS.get(path, ()):
        local_index, _ = _package_index(local_obj.get(name, []))
        remote_index, _ = _package_index(remote_obj.get(name, []))
        if local_index is None or remote_index is None:
            continue
        for identity in list(local_index) + [item for item in remote_index if item not in local_index]:
            result[_package_unit_id(path, name, identity)] = (
                identity,
                identity in local_index,
                local_index.get(identity),
                identity in remote_index,
                remote_index.get(identity),
            )
    return result


def _render_unit(
    index: int,
    unit: Mapping[str, Any],
    path: str,
    local: Source | None,
    remote: Source | None,
    show_values: bool,
    max_lines: int,
) -> list[str]:
    details = [CHANGE_LABELS.get(str(unit.get("change")), str(unit.get("change")))]
    if unit.get("kind") == "json":
        details.append(f"类型 local={unit.get('local_type')} remote={unit.get('remote_type')}")
    elif unit.get("kind") == "pkg":
        details.append("包差异块（无自动建议；任何选择都会安装或卸载该包）")
    elif unit.get("kind") == "text":
        lr, rr = unit.get("local_lines"), unit.get("remote_lines")
        details.append(f"本地行 {lr[0]}-{lr[1]}" if lr else "本地行 无")
        details.append(f"云端行 {rr[0]}-{rr[1]}" if rr else "云端行 无")
    result = [f"  [{index}] {unit['id']}  " + "；".join(details)]
    suggestion = AUTO_LABELS.get(str(unit.get("auto")), "需你决定")
    allowed = ", ".join(unit.get("allowed", []))
    if unit.get("reason"):
        suggestion += f"（{unit['reason']}）"
    result.append(f"      允许: {allowed}；{suggestion}")
    if not show_values:
        return result
    kind = unit.get("kind")
    if kind == "json":
        segments = unpointer(str(unit.get("locator", "/")))
        local_obj = _package_projection(path, _parse_or_empty(local, path)) if local is not None else {}
        remote_obj = _package_projection(path, _parse_or_empty(remote, path)) if remote is not None else {}
        local_present, local_value = _get_pointer(local_obj, segments)
        remote_present, remote_value = _get_pointer(remote_obj, segments)

        def append_side(label: str, present: bool, value: Any) -> None:
            if not present:
                result.append(f"      {label}: （不存在）")
                return
            block = render_value_block(value, segments, indent="        ")
            if len(block) == 1:
                result.append(f"      {label}: {block[0].strip()}")
            else:
                result.append(f"      {label}:")
                result.extend(block)

        if (
            local_present
            and remote_present
            and isinstance(local_value, list)
            and isinstance(remote_value, list)
        ):
            result.append(f"      本地: [共 {len(local_value)} 项]")
            result.append(f"      云端: [共 {len(remote_value)} 项]")
            result.append("      差异内容（按条目内容比较）:")
            result.extend(render_list_diff(local_value, remote_value, segments))
        else:
            append_side("本地", local_present, local_value)
            append_side("云端", remote_present, remote_value)
            if local_present and remote_present and isinstance(local_value, dict) and isinstance(remote_value, dict):
                changed = [
                    key
                    for key in sorted(set(local_value) | set(remote_value), key=str)
                    if _canonical_json(local_value.get(key)) != _canonical_json(remote_value.get(key))
                    or (key in local_value) != (key in remote_value)
                ]
                if changed:
                    result.append(
                        "      差异字段: " + ", ".join(json.dumps(str(key), ensure_ascii=False) for key in changed)
                    )
    elif kind == "pkg":
        entry = _package_view_entries(path, local, remote).get(str(unit["id"]))
        if entry is None:
            result.append("      （计划与当前快照不一致，无法展示该包条目）")
        else:
            identity, local_present, local_item, remote_present, remote_item = entry
            segments = (str(unit.get("locator", "/packages")).strip("/") or "packages",)
            result.append(f"      包标识: {render_value(identity, segments)}")
            result.append(
                f"      本地: {render_value(local_item, segments) if local_present else '（不存在）'}"
            )
            result.append(
                f"      云端: {render_value(remote_item, segments) if remote_present else '（不存在）'}"
            )
    elif kind == "text":
        local_lines = _text_parts(path, local.data) if local is not None and local.exists else []
        remote_lines = _text_parts(path, remote.data) if remote is not None and remote.exists else []
        result.extend(_render_side("本地", local_lines, unit.get("local_lines"), "-", max_lines))
        result.extend(_render_side("云端", remote_lines, unit.get("remote_lines"), "+", max_lines))
    else:
        result.append("      整文件级差异：不展开文件内容，只按文件成败选择。")
    return result


def format_plan(
    plan: Mapping[str, Any],
    local: Mapping[str, Source] | None = None,
    remote: Mapping[str, Source] | None = None,
    *,
    show_values: bool = True,
    max_lines: int = DEFAULT_MAX_LINES,
    max_units: int = DEFAULT_MAX_UNITS,
) -> str:
    lines = [
        "Pi 配置同步计划（计划文件不含配置值，包差异块 ID 内的包标识除外；以下为脱敏差异视图）",
        f"本地根: {plan['local_root']}",
        f"云端: {plan['base_url']}",
        "决策: local=两端都用本地值；remote=两端都用云端值；union=列表合并；skip=保持差异",
        "packages: 按包标识逐块（settings.json:pkg:<包标识>），无自动建议，必须逐包显式决策；"
        "union 对包块无效；整数组 settings.json:json:/packages 决策被拒绝",
        "脱敏: 敏感字段与类似令牌的字符串只显示长度和 SHA256 前 8 位",
    ]
    pending = 0
    for file_plan in plan["files"]:
        path = file_plan["path"]
        local_meta = file_plan["local"]
        remote_meta = file_plan["remote"]
        source_local = local.get(path) if local else None
        source_remote = remote.get(path) if remote else None
        local_state = f"SHA256 {_short_digest(local_meta['sha256'])}" if local_meta["exists"] else "缺失"
        if source_local is not None and source_local.exists:
            local_state += f"；{len(source_local.data or b'')} 字节"
        remote_state = (
            f"SHA256 {_short_digest(remote_meta['sha256'])}；ETag {remote_meta['etag']}"
            if remote_meta["exists"]
            else "缺失"
        )
        if source_remote is not None and source_remote.exists:
            remote_state += f"；{len(source_remote.data or b'')} 字节"
        units = file_plan.get("units", [])
        lines.append(f"\n【{path}】{file_plan['action']}：{len(units)} 块差异")
        lines.append(f"  本地: {local_state}")
        lines.append(f"  云端: {remote_state}")
        excluded = file_plan.get("excluded") or []
        if excluded:
            lines.append(f"  固定排除（不参与同步，两端各自保留）: {', '.join(str(name) for name in excluded)}")
        fallback = file_plan.get("packages_fallback")
        if fallback:
            lines.append("  包块回退: " + PACKAGE_FALLBACK_NOTES.get(str(fallback), str(fallback)))
        for index, unit in enumerate(units[:max_units], 1):
            if unit.get("auto") is None:
                pending += 1
            lines.extend(_render_unit(index, unit, path, source_local, source_remote, show_values, max_lines))
        if len(units) > max_units:
            lines.append(f"  … 另有 {len(units) - max_units} 块未显示（--max-units 可调，计划文件包含全部）")
    lines.append(f"\n需你决定且未自动建议的差异块总数: {pending}")
    if pending:
        lines.append(
            "这些块必须用 --resolve ID=... / --skip ID / --resolve-file FILE 明确决定后，apply 才会写入。"
        )
    lines.append("带建议的块按建议执行；想推翻建议同样用 --resolve ID=... 指定。")
    lines.append("包差异块没有建议：任何选择都会安装或卸载该包，必须逐包显式决策。")
    return "\n".join(lines)


def write_plan(path: Path, plan: Mapping[str, Any]) -> None:
    try:
        atomic_write(path, plan_json_bytes(plan))
    except OSError:
        raise SyncError("无法写入计划文件") from None


def load_plan(path: Path) -> dict[str, Any]:
    try:
        data = path.read_bytes()
    except OSError:
        raise SyncError(f"无法读取计划文件: {path}") from None
    value = parse_json(data, "计划文件")
    if not isinstance(value, dict) or value.get("version") != PLAN_VERSION:
        raise SyncError("计划版本或结构无效")
    if not isinstance(value.get("local_root"), str) or not isinstance(value.get("base_url"), str):
        raise SyncError("计划缺少本地根或云端地址")
    files = value.get("files")
    if not isinstance(files, list) or len(files) < len(FILES):
        raise SyncError("计划必须包含白名单七文件，以及 prompts 目录下的动态路径")
    paths = [item.get("path") if isinstance(item, dict) else None for item in files]
    if paths[: len(FILES)] != list(FILES):
        raise SyncError("计划文件路径或顺序无效")
    previous: str | None = None
    for path in paths[len(FILES) :]:
        if not isinstance(path, str) or not _is_sync_dir_path(path):
            raise SyncError("计划含白名单与 prompts 目录之外的动态路径")
        _validate_relative_path(path)
        if previous is not None and path <= previous:
            raise SyncError("计划 prompts 路径未严格递增或存在重复")
        previous = path
    for item in files:
        if not isinstance(item.get("units"), list):
            raise SyncError("计划缺少差异单元列表")
    return value


def _validate_snapshots(
    stored_files: Sequence[Mapping[str, Any]],
    local: Mapping[str, Source],
    remote: Mapping[str, Source],
) -> None:
    for stored in stored_files:
        path = stored["path"]
        # prompts 文件在 plan 后被删除时，重新发现的快照映射里会缺该键；按不存在处理。
        local_source = local.get(path, Source())
        remote_source = remote.get(path, Source())
        if _is_sync_dir_path(path):
            # prompts/ 不参与内容比较：只校验两端存在状态；内容变化不阻塞 apply。
            # 新增/删除/改名由 verify_sync_dirs 在语义校验后兜底拒绝。
            if bool((stored.get("local") or {}).get("exists")) != local_source.exists:
                raise SyncError(f"{path} 本地存在状态已变化，拒绝 apply；未写入")
            if bool((stored.get("remote") or {}).get("exists")) != remote_source.exists:
                raise SyncError(f"{path} 云端存在状态已变化，拒绝 apply；未写入")
            continue
        if stored.get("local") != local_source.metadata():
            raise SyncError(f"{path} 本地 SHA256/存在状态已变化，拒绝 apply；未写入")
        if stored.get("remote") != remote_source.metadata(remote=True):
            raise SyncError(f"{path} 云端 SHA256/ETag/存在状态已变化，拒绝 apply；未写入")
        current_semantics = plan_file(path, local_source, remote_source)
        if current_semantics != stored:
            raise SyncError(f"{path} 当前语义与计划不一致，拒绝 apply；未写入")


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def create_backups(
    local_root: Path,
    changes: Sequence[tuple[str, bytes | None, bytes | None]],
    local: Mapping[str, Source],
    remote: Mapping[str, Source],
) -> Path:
    backup_root = local_root / "backups" / "pi-config-sync" / _timestamp()
    try:
        for path, local_out, remote_out in changes:
            relative = Path(*path.split("/"))
            if local_out != local[path].data and local[path].exists:
                atomic_write(backup_root / "local" / relative, local[path].data)
            if remote_out != remote[path].data and remote[path].exists:
                atomic_write(backup_root / "remote" / relative, remote[path].data)
    except OSError:
        raise SyncError(f"备份失败，未开始配置写入: {backup_root}") from None
    return backup_root


def apply_plan(
    plan: Mapping[str, Any],
    local_root: Path,
    base_url: str,
    resolutions: Mapping[str, str],
    local: Mapping[str, Source],
    remote: Mapping[str, Source],
    client: WebDAVClient,
) -> tuple[list[str], Path | None]:
    files = plan["files"]
    _validate_snapshots(files, local, remote)
    validate_resolutions(files, resolutions)
    # 两端 prompts 文件集合必须仍与计划一致：新增/删除/改名都会改变计划语义。
    verify_sync_dirs(files, local_root, client)
    changes: list[tuple[str, bytes | None, bytes | None]] = []
    for file_plan in files:
        path = file_plan["path"]
        local_out, remote_out = compute_file_outputs(path, local[path], remote[path], file_plan, resolutions)
        if local_out != local[path].data or remote_out != remote[path].data:
            changes.append((path, local_out, remote_out))
    if not changes:
        return [], None

    # 所有原文件备份完成后，才进行第一笔配置写入。
    backup_root = create_backups(local_root, changes, local, remote)
    completed: list[str] = []
    try:
        for path, local_out, remote_out in changes:
            if local_out != local[path].data:
                if local_out is None:
                    raise SyncError(f"内部安全检查拒绝删除本地文件: {path}")
                try:
                    atomic_write(local_root / Path(*path.split("/")), local_out)
                except OSError:
                    raise SyncError(f"本地原子写入失败: {path}") from None
                completed.append(f"local:{path}")
            if remote_out != remote[path].data:
                if remote_out is None:
                    raise SyncError(f"内部安全检查拒绝删除远端文件: {path}")
                client.put(path, remote_out, remote[path])
                verified = client.get(path)
                if not verified.exists or verified.sha256 != sha256(remote_out):
                    raise SyncError(f"远端 PUT 后 GET 哈希验证失败: {path}")
                completed.append(f"remote:{path}")
    except SyncError as error:
        raise ApplyFailure(str(error), tuple(completed), backup_root) from None
    except Exception:
        raise ApplyFailure("发生未预期错误；写入已停止", tuple(completed), backup_root) from None
    return completed, backup_root


def _default_root() -> Path:
    return Path.home() / ".pi" / "agent"


def _selected_root(argument: str | None, plan: Mapping[str, Any] | None = None) -> Path:
    planned = str(plan["local_root"]) if plan is not None else None
    selected = argument or planned or str(_default_root())
    if argument and planned:
        planned_path = Path(planned).expanduser().resolve()
        if Path(argument).expanduser().resolve() != planned_path:
            raise SyncError("--local-root 与计划中的本地根不一致")
    return Path(selected).expanduser().resolve()


def _selected_base(argument: str | None, plan: Mapping[str, Any] | None = None) -> str:
    planned = str(plan["base_url"]) if plan is not None else None
    selected = argument or planned or DEFAULT_BASE_URL
    normalized = normalize_base_url(selected)
    if argument and planned and normalized != normalize_base_url(planned):
        raise SyncError("--base-url 与计划中的云端地址不一致")
    return normalized


def _decision_lines(
    files: Sequence[Mapping[str, Any]],
    resolutions: Mapping[str, str],
) -> list[str]:
    lines: list[str] = []
    for file_plan in files:
        for unit in file_plan.get("units", []):
            identity = unit["id"]
            if identity in resolutions:
                choice, origin = resolutions[identity], "显式"
            else:
                choice = {"update_remote": "local", "update_local": "remote"}.get(
                    str(unit.get("auto")), "skip"
                )
                origin = "建议" if unit.get("auto") else "未决策"
            if choice != "skip":
                lines.append(f"  {identity} -> {choice}（{origin}）")
    return lines


def _decision_template(plan: Mapping[str, Any]) -> dict[str, str]:
    template: dict[str, str] = {}
    for file_plan in plan["files"]:
        for unit in file_plan.get("units", []):
            auto = unit.get("auto")
            if auto == "update_remote":
                template[unit["id"]] = "local"
            elif auto == "update_local":
                template[unit["id"]] = "remote"
            else:
                template[unit["id"]] = "skip"
    return template


def command_plan(args: argparse.Namespace) -> int:
    local_root = _selected_root(args.local_root)
    base_url = _selected_base(args.base_url)
    with LocalLock(local_root):
        bootstrap = read_all_local(local_root)
        credentials = load_credentials(bootstrap["AGENTS.md"].data)
        client = WebDAVClient(base_url, credentials)
        paths = sync_paths(local_root, client)
        local = read_all_local(local_root, paths)
        remote = read_all_remote(client, paths)
        plan = build_plan(local_root, base_url, local, remote)
        plan_path = Path(args.plan_file).expanduser().resolve() if args.plan_file else local_root / ".pi-config-sync" / "plan.json"
        write_plan(plan_path, plan)
        summary = format_plan(
            plan,
            local,
            remote,
            show_values=not (args.no_values or args.no_diff),
            max_lines=args.max_lines,
            max_units=args.max_units,
        )
        report = None
        if args.diff_out:
            report = Path(args.diff_out).expanduser().resolve()
            full = format_plan(
                plan,
                local,
                remote,
                show_values=not (args.no_values or args.no_diff),
                max_lines=args.max_lines,
                max_units=10**6,
            )
        template_path = None
        if args.decisions_out:
            template_path = Path(args.decisions_out).expanduser().resolve()
            payload = canonical_json(_decision_template(plan))
            try:
                atomic_write(template_path, payload)
            except OSError:
                raise SyncError("无法写入决策模板文件") from None
    print(summary)
    print(f"\n计划文件: {plan_path}")
    if report is not None:
        try:
            atomic_write(report, (full + "\n").encode("utf-8"))
        except OSError:
            raise SyncError("无法写入差异报告文件") from None
        print(f"完整脱敏差异报告: {report}")
    if template_path is not None:
        print(f"决策模板: {template_path}（把 skip 改成 local/remote/union，再 --resolve-file 传回）")
    print("请在审查并明确确认后才执行 apply PLAN --yes；初始同步请求不等于写入确认。")
    return 0


def command_apply(args: argparse.Namespace) -> int:
    if not args.yes:
        raise SyncError("apply 必须显式提供 --yes；未进行任何读取或写入")
    plan_path = Path(args.plan).expanduser().resolve()
    plan = load_plan(plan_path)
    resolutions = collect_resolutions(args.resolve, args.skip, args.resolve_file)
    # 未解决差异在网络访问和备份之前即拒绝。
    validate_resolutions(plan["files"], resolutions)
    decisions = _decision_lines(plan["files"], resolutions)
    local_root = _selected_root(args.local_root, plan)
    base_url = _selected_base(args.base_url, plan)
    print("本次将执行的决策:" if decisions else "本次没有需要执行的决策。")
    for line in decisions:
        print(line)
    with LocalLock(local_root):
        bootstrap = read_all_local(local_root)
        credentials = load_credentials(bootstrap["AGENTS.md"].data)
        client = WebDAVClient(base_url, credentials)
        paths = sync_paths(local_root, client)
        local = read_all_local(local_root, paths)
        remote = read_all_remote(client, paths)
        completed, backup_root = apply_plan(
            plan,
            local_root,
            base_url,
            resolutions,
            local,
            remote,
            client,
        )
    if not completed:
        print("apply 完成：白名单文件与 prompts 目录无需写入。")
        return 0
    print("apply 完成（不是事务；以下为已完成写入）:")
    for item in completed:
        print(f"  {item}")
    if backup_root is not None:
        print(f"本地原文件备份: {backup_root}")
    print("所有已执行的远端 PUT 均已通过后续 GET SHA256 验证。")
    return 0


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="白名单七文件与 prompts 目录的 Pi 配置 WebDAV 同步；默认命令为 plan。",
        epilog="方向：local=本地覆盖云端，remote=云端覆盖本地。mcp.json、skills 与 packages 安装不在范围内。",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan = subparsers.add_parser(
        "plan", help="读取白名单文件与 prompts 目录、生成脱敏计划与细粒度差异视图（默认）"
    )
    plan.add_argument("--local-root", help="覆盖本地根（默认 ~/.pi/agent）")
    plan.add_argument("--base-url", help="覆盖 HTTPS WebDAV 根 URL")
    plan.add_argument("--plan-file", help="覆盖计划输出路径")
    plan.add_argument("--no-values", action="store_true", help="只显示差异位置与类型，不显示任何值")
    plan.add_argument("--no-diff", action="store_true", help="等同 --no-values（兼容旧用法）")
    plan.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES, help=f"每块文本差异最多显示行数（默认 {DEFAULT_MAX_LINES}）")
    plan.add_argument("--max-units", type=int, default=DEFAULT_MAX_UNITS, help=f"屏幕最多显示差异块数（默认 {DEFAULT_MAX_UNITS}）")
    plan.add_argument("--diff-out", help="把完整脱敏差异报告写到此文件")
    plan.add_argument("--decisions-out", help="生成决策模板 JSON（建议已预填，其余为 skip）")
    plan.set_defaults(handler=command_plan)

    apply_parser = subparsers.add_parser("apply", help="重新校验并应用已确认计划")
    apply_parser.add_argument("plan", help="plan 生成的 JSON 文件")
    apply_parser.add_argument("--yes", action="store_true", help="必需：明确确认写入")
    apply_parser.add_argument("--resolve", action="append", default=[], metavar="ID=CHOICE", help="local|remote|skip|union；可重复")
    apply_parser.add_argument("--skip", action="append", default=[], metavar="ID", help="保持该差异块不变；可重复")
    apply_parser.add_argument("--resolve-file", action="append", default=[], metavar="FILE", help="JSON 文件 {差异ID: 决策}；可重复")
    apply_parser.add_argument("--local-root", help="若提供，必须与计划一致")
    apply_parser.add_argument("--base-url", help="若提供，必须与计划一致")
    apply_parser.set_defaults(handler=command_apply)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        arguments.insert(0, "plan")
    elif arguments[0] not in ("plan", "apply", "-h", "--help"):
        arguments.insert(0, "plan")
    parser = make_parser()
    args = parser.parse_args(arguments)
    try:
        return int(args.handler(args))
    except ApplyFailure as error:
        print(f"apply 失败: {error}", file=sys.stderr)
        print("这不是事务，可能已部分写入。已完成:", file=sys.stderr)
        if error.completed:
            for item in error.completed:
                print(f"  {item}", file=sys.stderr)
        else:
            print("  （无）", file=sys.stderr)
        print(f"写入前本地备份: {error.backup_root}", file=sys.stderr)
        return 2
    except SyncError as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("错误: 用户中止；无法声称未发生部分写入", file=sys.stderr)
        return 130
    except Exception as error:
        # 不展示原始异常消息，避免意外泄露文件内容或凭据。
        print(f"错误: 未预期的 {type(error).__name__}；详细内容已脱敏", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
