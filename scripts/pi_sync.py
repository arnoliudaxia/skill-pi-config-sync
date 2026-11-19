#!/usr/bin/env python3
"""审计优先、无第三方依赖的 Pi 配置 WebDAV 同步器。"""

from __future__ import annotations

import argparse
import base64
import copy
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

FILES: tuple[str, ...] = (
    "AGENTS.md",
    "auth.json",
    "models.json",
    "settings.json",
    "presets-plus/config.json",
    "web-search.json",
    "mcp-catalog.md",
)
DEFAULT_BASE_URL = "https://dav.jianguoyun.com/dav/配置同步/pi/"
SETTINGS_FIELDS: tuple[str, ...] = (
    "defaultProvider",
    "defaultModel",
    "packages",
    "enabledModels",
    "defaultThinkingLevel",
)
SETTINGS_LIST_FIELDS = frozenset(("packages", "enabledModels"))
EXPIRES_SENTINEL = 9007199254740991
PLAN_VERSION = 1
TIMEOUT_SECONDS = 30


class SyncError(Exception):
    """其消息可安全展示给用户的错误。"""


class ConflictError(SyncError):
    pass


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


def normalized_markdown(data: bytes, path: str) -> bytes:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise SyncError(f"{path} 不是有效 UTF-8 Markdown") from None
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _auto(path: str, scope: str, name: str | None, action: str, **extra: Any) -> dict[str, Any]:
    identity = f"{path}:auto:{scope}" if name is None else f"{path}:auto:{scope}:{name}"
    result: dict[str, Any] = {"id": identity, "action": action, "scope": scope}
    if name is not None:
        result["name"] = name
    result.update(extra)
    return result


def _conflict(
    path: str,
    scope: str,
    name: str | None = None,
    allowed: Sequence[str] = ("local", "remote", "skip"),
    **extra: Any,
) -> dict[str, Any]:
    identity = f"{path}:{scope}" if name is None else f"{path}:{scope}:{name}"
    result: dict[str, Any] = {
        "id": identity,
        "scope": scope,
        "allowed": list(allowed),
    }
    if name is not None:
        result["name"] = name
    result.update(extra)
    return result


def _file_plan(
    path: str,
    local: Source,
    remote: Source,
    automatic: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
) -> dict[str, Any]:
    if conflicts:
        action = "conflict"
    else:
        directions = {item["action"] for item in automatic}
        if directions == {"update_local"}:
            action = "update_local"
        elif directions == {"update_remote"}:
            action = "update_remote"
        elif directions:
            action = "update_both"
        else:
            action = "unchanged"
    return {
        "path": path,
        "action": action,
        "local": local.metadata(),
        "remote": remote.metadata(remote=True),
        "automatic": automatic,
        "conflicts": conflicts,
    }


def _single_file_plan(path: str, local: Source, remote: Source) -> dict[str, Any]:
    automatic: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    if local.exists and not remote.exists:
        automatic.append(_auto(path, "file", None, "update_remote"))
    elif remote.exists and not local.exists:
        automatic.append(_auto(path, "file", None, "update_local"))
    elif local.exists and remote.exists:
        conflicts.append(_conflict(path, "file"))
    return _file_plan(path, local, remote, automatic, conflicts)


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


def _entry_plan(
    path: str,
    local: Source,
    remote: Source,
    scope: str,
    auth_expires: bool = False,
    include_types: bool = False,
) -> dict[str, Any]:
    local_obj = parse_object(local.data, path) if local.exists else None
    remote_obj = parse_object(remote.data, path) if remote.exists else None
    if local_obj is None or remote_obj is None:
        return _single_file_plan(path, local, remote)

    automatic: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for name in sorted(set(local_obj) | set(remote_obj)):
        in_local = name in local_obj
        in_remote = name in remote_obj
        types = {}
        if include_types:
            types = {
                "local_type": json_type(local_obj.get(name), not in_local),
                "remote_type": json_type(remote_obj.get(name), not in_remote),
            }
        if in_local and not in_remote:
            automatic.append(_auto(path, scope, name, "update_remote", **types))
        elif in_remote and not in_local:
            automatic.append(_auto(path, scope, name, "update_local", **types))
        elif canonical_token(local_obj[name]) == canonical_token(remote_obj[name]):
            continue
        elif auth_expires:
            local_expiry = _expires_milliseconds(local_obj[name].get("expires")) if isinstance(local_obj[name], dict) else None
            remote_expiry = _expires_milliseconds(remote_obj[name].get("expires")) if isinstance(remote_obj[name], dict) else None
            if local_expiry is not None and remote_expiry is not None and local_expiry != remote_expiry:
                action = "update_remote" if local_expiry > remote_expiry else "update_local"
                automatic.append(_auto(path, scope, name, action, reason="newer_expires", **types))
            else:
                conflicts.append(_conflict(path, scope, name, **types))
        else:
            conflicts.append(_conflict(path, scope, name, **types))
    return _file_plan(path, local, remote, automatic, conflicts)


def _settings_plan(path: str, local: Source, remote: Source) -> dict[str, Any]:
    # 缺失端的 settings.json 按文件整体复制；否则只处理五个允许字段。
    if local.exists != remote.exists:
        return _single_file_plan(path, local, remote)
    local_obj = parse_object(local.data, path) if local.exists else {}
    remote_obj = parse_object(remote.data, path) if remote.exists else {}
    conflicts: list[dict[str, Any]] = []
    for name in SETTINGS_FIELDS:
        in_local = name in local_obj
        in_remote = name in remote_obj
        if not in_local and not in_remote:
            continue
        if in_local and in_remote and canonical_token(local_obj[name]) == canonical_token(remote_obj[name]):
            continue
        kind = "list" if name in SETTINGS_LIST_FIELDS else "scalar"
        allowed = ["local", "remote", "skip"]
        local_list = local_obj.get(name, [])
        remote_list = remote_obj.get(name, [])
        if kind == "list" and isinstance(local_list, list) and isinstance(remote_list, list):
            allowed.insert(0, "union")
        conflicts.append(
            _conflict(
                path,
                "field",
                name,
                allowed,
                kind=kind,
                local_type=json_type(local_obj.get(name), not in_local),
                remote_type=json_type(remote_obj.get(name), not in_remote),
            )
        )
    # 非白名单字段完全不参与差异与自动动作。
    return _file_plan(path, local, remote, [], conflicts)


def plan_file(path: str, local: Source, remote: Source) -> dict[str, Any]:
    """根据两份当前快照生成只含元数据的单文件计划。"""
    if path not in FILES:
        raise SyncError(f"拒绝白名单外路径: {path}")
    if local.exists and remote.exists:
        if path == "AGENTS.md" and local.data == remote.data:
            return _file_plan(path, local, remote, [], [])
        if path == "mcp-catalog.md" and normalized_markdown(local.data, path) == normalized_markdown(remote.data, path):
            return _file_plan(path, local, remote, [], [])
        if path in ("auth.json", "models.json", "settings.json", "web-search.json", "presets-plus/config.json"):
            # 即使内容语义相同，也先验证 JSON 是否严格有效。
            local_value = parse_json(local.data, path)
            remote_value = parse_json(remote.data, path)
            if canonical_json(local_value) == canonical_json(remote_value):
                return _file_plan(path, local, remote, [], [])
    if path == "AGENTS.md" or path == "presets-plus/config.json" or path == "mcp-catalog.md":
        return _single_file_plan(path, local, remote)
    if path == "auth.json":
        return _entry_plan(path, local, remote, "entry", auth_expires=True)
    if path == "models.json":
        return _entry_plan(path, local, remote, "provider")
    if path == "settings.json":
        return _settings_plan(path, local, remote)
    if path == "web-search.json":
        return _entry_plan(path, local, remote, "key", include_types=True)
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


def compute_file_outputs(
    path: str,
    local: Source,
    remote: Source,
    file_plan: Mapping[str, Any],
    resolutions: Mapping[str, str],
) -> tuple[bytes | None, bytes | None]:
    """从当前内容和计划重新计算最终字节，不从计划读取任何配置值。"""
    if file_plan.get("path") != path or path not in FILES:
        raise SyncError("计划文件结构无效")
    for conflict in file_plan.get("conflicts", []):
        identity = conflict.get("id")
        if identity not in resolutions:
            raise ConflictError(f"冲突未解决: {identity}")

    automatic = file_plan.get("automatic", [])
    conflicts = file_plan.get("conflicts", [])
    is_file_level = all(item.get("scope") == "file" for item in automatic + conflicts)
    if is_file_level:
        local_out, remote_out = local.data, remote.data
        for item in automatic:
            if item.get("action") == "update_remote":
                remote_out = local.data
            elif item.get("action") == "update_local":
                local_out = remote.data
        for item in conflicts:
            choice = resolutions[item["id"]]
            if choice == "local":
                remote_out = local.data
            elif choice == "remote":
                local_out = remote.data
        return local_out, remote_out

    local_obj = parse_object(local.data, path) if local.exists else {}
    remote_obj = parse_object(remote.data, path) if remote.exists else {}
    # 所有操作基于原始快照，避免操作顺序影响来源。
    original_local = copy.deepcopy(local_obj)
    original_remote = copy.deepcopy(remote_obj)

    for item in automatic:
        name = item["name"]
        if item["action"] == "update_remote":
            remote_obj[name] = copy.deepcopy(original_local[name])
        elif item["action"] == "update_local":
            local_obj[name] = copy.deepcopy(original_remote[name])
        else:
            raise SyncError(f"计划含未知自动动作: {path}")

    for item in conflicts:
        name = item["name"]
        choice = resolutions[item["id"]]
        if choice == "skip":
            continue
        if path == "settings.json":
            if choice == "union":
                if name not in SETTINGS_LIST_FIELDS:
                    raise SyncError(f"union 仅支持列表字段: {item['id']}")
                local_list = original_local.get(name, [])
                remote_list = original_remote.get(name, [])
                if not isinstance(local_list, list) or not isinstance(remote_list, list):
                    raise SyncError(f"union 要求两端均为列表: {item['id']}")
                merged = _merge_list(local_list, remote_list)
                local_obj[name] = copy.deepcopy(merged)
                remote_obj[name] = copy.deepcopy(merged)
            elif choice == "local":
                if name in original_local:
                    remote_obj[name] = copy.deepcopy(original_local[name])
                else:
                    remote_obj.pop(name, None)
            elif choice == "remote":
                if name in original_remote:
                    local_obj[name] = copy.deepcopy(original_remote[name])
                else:
                    local_obj.pop(name, None)
            else:
                raise SyncError(f"未知冲突解决方案: {item['id']}")
        else:
            if choice == "local":
                remote_obj[name] = copy.deepcopy(original_local[name])
            elif choice == "remote":
                local_obj[name] = copy.deepcopy(original_remote[name])
            else:
                raise SyncError(f"未知冲突解决方案: {item['id']}")

    return (
        _serialized_object(local, local_obj, path),
        _serialized_object(remote, remote_obj, path),
    )


def collect_resolutions(resolve_args: Sequence[str], skip_args: Sequence[str]) -> dict[str, str]:
    resolutions: dict[str, str] = {}
    for argument in resolve_args:
        identity, separator, choice = argument.rpartition("=")
        if not separator or not identity or choice not in ("local", "remote", "skip", "union"):
            raise SyncError("--resolve 格式必须为 ID=local|remote|skip|union")
        if identity in resolutions:
            raise SyncError(f"重复冲突解决方案: {identity}")
        resolutions[identity] = choice
    for identity in skip_args:
        if not identity:
            raise SyncError("--skip 需要非空冲突 ID")
        if identity in resolutions:
            raise SyncError(f"重复冲突解决方案: {identity}")
        resolutions[identity] = "skip"
    return resolutions


def validate_resolutions(files: Sequence[Mapping[str, Any]], resolutions: Mapping[str, str]) -> None:
    conflicts = {
        item["id"]: item
        for file_plan in files
        for item in file_plan.get("conflicts", [])
    }
    unknown = sorted(set(resolutions) - set(conflicts))
    if unknown:
        raise SyncError(f"解决方案含未知冲突 ID: {', '.join(unknown)}")
    unresolved = sorted(set(conflicts) - set(resolutions))
    if unresolved:
        raise ConflictError(f"仍有未解决冲突，拒绝 apply: {', '.join(unresolved)}")
    for identity, choice in resolutions.items():
        if choice not in conflicts[identity].get("allowed", []):
            raise SyncError(f"冲突 {identity} 不允许解决方案 {choice}")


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
    if path not in FILES:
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

    def put(self, path: str, data: bytes, original: Source) -> None:
        headers = {"Content-Type": "application/octet-stream"}
        if original.exists:
            if not original.etag:
                raise SyncError(f"远端 {path} 缺少原计划 ETag，拒绝 PUT")
            headers["If-Match"] = original.etag
        else:
            # 原资源不存在时没有可匹配的 ETag；用标准创建条件防止竞态覆盖。
            headers["If-None-Match"] = "*"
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


def read_local(root: Path, path: str) -> Source:
    try:
        data = (root / Path(*path.split("/"))).read_bytes()
    except FileNotFoundError:
        return Source()
    except OSError:
        raise SyncError(f"本地读取失败: {path}") from None
    return Source(data)


def read_all_local(root: Path) -> dict[str, Source]:
    return {path: read_local(root, path) for path in FILES}


def read_all_remote(client: WebDAVClient) -> dict[str, Source]:
    return {path: client.get(path) for path in FILES}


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
    return {
        "version": PLAN_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "local_root": str(local_root),
        "base_url": base_url,
        "files": [plan_file(path, local[path], remote[path]) for path in FILES],
    }


def plan_json_bytes(plan: Mapping[str, Any]) -> bytes:
    return canonical_json(plan)


def format_plan(plan: Mapping[str, Any]) -> str:
    lines = [
        "Pi 配置同步计划（只含元数据，不含配置值）",
        f"本地根: {plan['local_root']}",
        f"云端: {plan['base_url']}",
        "方向: local=本地覆盖云端；remote=云端覆盖本地",
    ]
    conflict_count = 0
    for file_plan in plan["files"]:
        lines.append(f"\n{file_plan['path']}: {file_plan['action']}")
        local = file_plan["local"]
        remote = file_plan["remote"]
        local_state = f"SHA256 {local['sha256']}" if local["exists"] else "缺失"
        remote_state = (
            f"SHA256 {remote['sha256']}；ETag {remote['etag']}"
            if remote["exists"]
            else "缺失"
        )
        lines.append(f"  本地: {local_state}")
        lines.append(f"  云端: {remote_state}")
        for item in file_plan["automatic"]:
            detail = f"  自动: {item['id']} -> {item['action']}"
            if "local_type" in item:
                detail += f"；类型 local={item['local_type']}, remote={item['remote_type']}"
            lines.append(detail)
        for item in file_plan["conflicts"]:
            conflict_count += 1
            detail = f"  冲突: {item['id']}；允许 {', '.join(item['allowed'])}"
            if "local_type" in item:
                detail += f"；类型 local={item['local_type']}, remote={item['remote_type']}"
            lines.append(detail)
    lines.append(f"\n冲突总数: {conflict_count}")
    if conflict_count:
        lines.append("冲突全部用 --resolve ID=... 或 --skip ID 解决前，apply 会拒绝写入。")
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
    if not isinstance(files, list) or len(files) != len(FILES):
        raise SyncError("计划必须恰好包含七文件")
    if [item.get("path") if isinstance(item, dict) else None for item in files] != list(FILES):
        raise SyncError("计划文件路径或顺序无效")
    return value


def _validate_snapshots(
    stored_files: Sequence[Mapping[str, Any]],
    local: Mapping[str, Source],
    remote: Mapping[str, Source],
) -> None:
    for stored in stored_files:
        path = stored["path"]
        if stored.get("local") != local[path].metadata():
            raise SyncError(f"{path} 本地 SHA256/存在状态已变化，拒绝 apply；未写入")
        if stored.get("remote") != remote[path].metadata(remote=True):
            raise SyncError(f"{path} 云端 SHA256/ETag/存在状态已变化，拒绝 apply；未写入")
        current_semantics = plan_file(path, local[path], remote[path])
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


def command_plan(args: argparse.Namespace) -> int:
    local_root = _selected_root(args.local_root)
    base_url = _selected_base(args.base_url)
    with LocalLock(local_root):
        local = read_all_local(local_root)
        credentials = load_credentials(local["AGENTS.md"].data)
        client = WebDAVClient(base_url, credentials)
        remote = read_all_remote(client)
        plan = build_plan(local_root, base_url, local, remote)
        plan_path = Path(args.plan_file).expanduser().resolve() if args.plan_file else local_root / ".pi-config-sync" / "plan.json"
        write_plan(plan_path, plan)
    print(format_plan(plan))
    print(f"\n计划文件: {plan_path}")
    print("请在审查并明确确认后才执行 apply PLAN --yes；初始同步请求不等于写入确认。")
    return 0


def command_apply(args: argparse.Namespace) -> int:
    if not args.yes:
        raise SyncError("apply 必须显式提供 --yes；未进行任何读取或写入")
    plan_path = Path(args.plan).expanduser().resolve()
    plan = load_plan(plan_path)
    resolutions = collect_resolutions(args.resolve, args.skip)
    # 未解决冲突在网络访问和备份之前即拒绝。
    validate_resolutions(plan["files"], resolutions)
    local_root = _selected_root(args.local_root, plan)
    base_url = _selected_base(args.base_url, plan)
    with LocalLock(local_root):
        local = read_all_local(local_root)
        credentials = load_credentials(local["AGENTS.md"].data)
        client = WebDAVClient(base_url, credentials)
        remote = read_all_remote(client)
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
        print("apply 完成：七文件无需写入。")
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
        description="七文件 Pi 配置 WebDAV 同步；默认命令为 plan。",
        epilog="方向：local=本地覆盖云端，remote=云端覆盖本地。mcp.json、skills 与 packages 安装不在范围内。",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan = subparsers.add_parser("plan", help="读取七文件并生成脱敏计划（默认）")
    plan.add_argument("--local-root", help="覆盖本地根（默认 ~/.pi/agent）")
    plan.add_argument("--base-url", help="覆盖 HTTPS WebDAV 根 URL")
    plan.add_argument("--plan-file", help="覆盖计划输出路径")
    plan.set_defaults(handler=command_plan)

    apply_parser = subparsers.add_parser("apply", help="重新校验并应用已确认计划")
    apply_parser.add_argument("plan", help="plan 生成的 JSON 文件")
    apply_parser.add_argument("--yes", action="store_true", help="必需：明确确认写入")
    apply_parser.add_argument("--resolve", action="append", default=[], metavar="ID=CHOICE", help="local|remote|skip|union；可重复")
    apply_parser.add_argument("--skip", action="append", default=[], metavar="ID", help="跳过冲突；可重复")
    apply_parser.add_argument("--local-root", help="若提供，必须与计划一致")
    apply_parser.add_argument("--base-url", help="若提供，必须与计划一致")
    apply_parser.set_defaults(handler=command_apply)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] not in ("plan", "apply"):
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
