"""Scoped short-lived virtual Files API for gateway smart_adapt clients (e.g. DeepSeek Harness).

Never persists uploaded bytes to disk or shares file IDs across users, keys, or groups.
Hydrates ``file_id`` references back into inline base64/text before upstream dispatch so
upstreams that lack a Files API (WorkBuddy, CodeBuddy, etc.) work transparently.
"""
from __future__ import annotations

import base64
import datetime as dt
import re
import secrets
import threading
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from .gateway_router import GatewayError

_MAX_TOTAL_BYTES = 128 * 1024 * 1024  # 128 MiB global in-memory cap
_MAX_TOTAL_ENTRIES = 1024
_MAX_SCOPE_ENTRIES = 128
_MAX_FILE_BYTES = 20 * 1024 * 1024  # 20 MiB per uploaded file
_MAX_MULTIPART_BODY = _MAX_FILE_BYTES + 2 * 1024 * 1024
_MAX_MULTIPART_PARTS = 32
_MIN_TTL_SECONDS = 300
_DEFAULT_TTL_SECONDS = 3600
_MAX_TTL_SECONDS = 7200

_IMAGE_MIMES = frozenset(("image/png", "image/jpeg", "image/webp", "image/gif"))
_DOC_MIMES = frozenset(("application/pdf", "application/json", "video/mp4"))
_TEXT_EXTENSIONS = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".xml": "text/xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".yaml": "text/plain",
    ".yml": "text/plain",
    ".log": "text/plain",
    ".py": "text/plain",
    ".js": "text/plain",
    ".ts": "text/plain",
    ".tsx": "text/plain",
    ".jsx": "text/plain",
    ".sql": "text/plain",
    ".sh": "text/plain",
}
_EXT_BY_MIME = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "application/pdf": "pdf",
    "video/mp4": "mp4",
    "application/json": "json",
    "text/plain": "txt",
    "text/markdown": "md",
    "text/csv": "csv",
}

_FILES_PATH_RE = re.compile(r"^/files(?:/([^/]+))?$")
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
_BOUNDARY_RE = re.compile(r'(?i)(?:^|;)\s*boundary\s*=\s*(?:"([^"]+)"|([^;\s]+))')
_DISP_PARAM_RE = re.compile(r'(?i)(?:^|;)\s*([a-z0-9_*.-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;\s]+))')


@dataclass
class _StoredFile:
    file_id: str
    scope: tuple[int, int, int]
    filename: str
    mime_type: str
    purpose: str
    data: bytes
    created_ts: int
    expires_mono: float


_lock = threading.Lock()
_cache: OrderedDict[tuple[tuple[int, int, int], str], _StoredFile] = OrderedDict()
_used_bytes = 0


def clear() -> None:
    """Reset the in-memory store (used by unit tests)."""
    global _used_bytes
    with _lock:
        _cache.clear()
        _used_bytes = 0


def match_files_path(subpath: str) -> tuple[bool, str | None]:
    """Return ``(matched, file_id_or_None)`` for ``/files`` and ``/files/{file_id}``."""
    m = _FILES_PATH_RE.match(subpath or "")
    if not m:
        return False, None
    raw_id = m.group(1)
    return True, urllib.parse.unquote(raw_id) if raw_id is not None else None


def is_anthropic_files_request(request: Request) -> bool:
    """Detect Anthropic / DeepSeek Messages Files API callers by standard headers."""
    if request.headers.get("anthropic-version"):
        return True
    beta = (request.headers.get("anthropic-beta") or "").lower()
    if "files-api" in beta:
        return True
    ua = (request.headers.get("user-agent") or "").lower()
    return "deepseek-harness" in ua or "anthropic" in ua


def _scope(key: dict[str, Any]) -> tuple[int, int, int]:
    return int(key["user_id"]), int(key["id"]), int(key["group_id"])


def _trim_locked(now: float) -> None:
    global _used_bytes
    expired = [k for k, entry in _cache.items() if entry.expires_mono <= now]
    for k in expired:
        entry = _cache.pop(k, None)
        if entry is not None:
            _used_bytes -= len(entry.data)
    while _cache and (_used_bytes > _MAX_TOTAL_BYTES or len(_cache) > _MAX_TOTAL_ENTRIES):
        _, entry = _cache.popitem(last=False)
        _used_bytes -= len(entry.data)
    if _used_bytes < 0:
        _used_bytes = 0


def _evict_scope_overflow_locked(scope: tuple[int, int, int]) -> None:
    global _used_bytes
    keys = [k for k in _cache if k[0] == scope]
    while len(keys) >= _MAX_SCOPE_ENTRIES:
        oldest = keys.pop(0)
        entry = _cache.pop(oldest, None)
        if entry is not None:
            _used_bytes -= len(entry.data)


def _sniff_mime(data: bytes, filename: str, declared: str) -> str:
    mime = (declared or "").split(";", 1)[0].strip().lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        sniffed = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        sniffed = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        sniffed = "image/gif"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        sniffed = "image/webp"
    elif len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"mp41", b"mp42", b"isom", b"iso2"):
        return "video/mp4"
    elif data.startswith(b"%PDF-"):
        sniffed = "application/pdf"
    else:
        sniffed = ""
    if not mime or mime == "application/octet-stream":
        if sniffed:
            return sniffed
        lower_name = (filename or "").lower()
        for ext, mapped in _TEXT_EXTENSIONS.items():
            if lower_name.endswith(ext):
                return mapped
        return "application/octet-stream"
    return mime


def _is_allowed_mime(mime: str) -> bool:
    if mime in _IMAGE_MIMES or mime in _DOC_MIMES:
        return True
    return mime.startswith("text/")


def _sanitize_filename(name: str, mime: str) -> str:
    cleaned = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", cleaned).strip()
    if cleaned in ("", ".", ".."):
        ext = _EXT_BY_MIME.get(mime, "bin")
        return f"upload.{ext}"
    return cleaned[:180]


def _parse_disposition(header_value: str) -> tuple[str, str]:
    name = ""
    filename = ""
    filename_star = ""
    for m in _DISP_PARAM_RE.finditer(header_value or ""):
        k = m.group(1).lower()
        v = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        v = v.replace('\\"', '"').replace("\\\\", "\\")
        if k == "name":
            name = v
        elif k == "filename":
            filename = v
        elif k == "filename*":
            parts = v.split("''", 1)
            filename_star = urllib.parse.unquote(parts[1] if len(parts) == 2 else v)
    return name, filename_star or filename


def parse_multipart(content_type: str, raw_body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, str, bytes]]]:
    """Zero-dependency RFC 7578 multipart/form-data parser.

    Returns ``(fields, files)`` where ``files[field_name] = (filename, content_type, data)``.
    """
    ct = (content_type or "").strip()
    if not ct.lower().startswith("multipart/form-data"):
        raise GatewayError("上传文件必须使用 multipart/form-data 表单", status_code=400, code="invalid_request")
    bm = _BOUNDARY_RE.search(ct)
    boundary = (bm.group(1) or bm.group(2) or "").strip() if bm else ""
    if not boundary or len(boundary) > 200:
        raise GatewayError("multipart/form-data 缺少有效 boundary", status_code=400, code="invalid_request")
    try:
        delim = b"--" + boundary.encode("latin-1")
    except UnicodeEncodeError:
        raise GatewayError("multipart/form-data boundary 包含非法字符", status_code=400, code="invalid_request") from None

    start = raw_body.find(delim)
    if start < 0:
        raise GatewayError("multipart/form-data 表单格式无效", status_code=400, code="invalid_request")

    fields: dict[str, str] = {}
    files: dict[str, tuple[str, str, bytes]] = {}
    pos = start + len(delim)
    part_count = 0

    while pos < len(raw_body):
        if raw_body[pos:pos + 2] == b"--":
            break
        if raw_body[pos:pos + 2] == b"\r\n":
            pos += 2
        elif raw_body[pos:pos + 1] == b"\n":
            pos += 1
        else:
            raise GatewayError("multipart/form-data 分隔符格式无效", status_code=400, code="invalid_request")

        part_count += 1
        if part_count > _MAX_MULTIPART_PARTS:
            raise GatewayError("multipart/form-data 字段数量超出限制", status_code=400, code="invalid_request")

        next_delim = raw_body.find(delim, pos)
        if next_delim < 0:
            raise GatewayError("multipart/form-data 缺少结束分隔符", status_code=400, code="invalid_request")

        chunk = raw_body[pos:next_delim]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        elif chunk.endswith(b"\n"):
            chunk = chunk[:-1]
        pos = next_delim + len(delim)

        sep_idx = chunk.find(b"\r\n\r\n")
        sep_len = 4
        if sep_idx < 0:
            sep_idx = chunk.find(b"\n\n")
            sep_len = 2
        if sep_idx < 0:
            raise GatewayError("multipart/form-data 分片缺少头部", status_code=400, code="invalid_request")

        header_blob = chunk[:sep_idx].decode("utf-8", errors="replace")
        payload = chunk[sep_idx + sep_len:]
        headers: dict[str, str] = {}
        for line in header_blob.splitlines():
            if ":" in line:
                hk, hv = line.split(":", 1)
                headers[hk.strip().lower()] = hv.strip()

        name, filename = _parse_disposition(headers.get("content-disposition", ""))
        if not name:
            continue
        if filename or "content-type" in headers or name == "file":
            files[name] = (filename, headers.get("content-type", ""), payload)
        else:
            fields[name] = payload.decode("utf-8", errors="replace").strip()

    return fields, files


def _parse_ttl(fields: dict[str, str]) -> int:
    raw = fields.get("expires_after[seconds]") or fields.get("expires_after_seconds") or ""
    if not raw:
        return _DEFAULT_TTL_SECONDS
    try:
        secs = int(raw)
    except ValueError:
        return _DEFAULT_TTL_SECONDS
    return max(_MIN_TTL_SECONDS, min(_MAX_TTL_SECONDS, secs))


def _format_file_object(entry: _StoredFile, *, anthropic: bool) -> dict[str, Any]:
    if anthropic:
        created_iso = dt.datetime.fromtimestamp(entry.created_ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "id": entry.file_id,
            "type": "file",
            "mime_type": entry.mime_type,
            "size_bytes": len(entry.data),
            "created_at": created_iso,
            "filename": entry.filename,
            "downloadable": False,
        }
    return {
        "id": entry.file_id,
        "object": "file",
        "bytes": len(entry.data),
        "created_at": entry.created_ts,
        "filename": entry.filename,
        "purpose": entry.purpose,
        "status": "processed",
    }


def store_upload(
    key: dict[str, Any],
    *,
    filename: str,
    declared_mime: str,
    data: bytes,
    purpose: str = "user_data",
    ttl_seconds: int = _DEFAULT_TTL_SECONDS,
) -> _StoredFile:
    """Validate and store a single uploaded file in the caller's key scope."""
    global _used_bytes
    if not data:
        raise GatewayError("上传的文件内容为空", status_code=400, code="invalid_request")
    if len(data) > _MAX_FILE_BYTES:
        raise GatewayError("上传文件超过 20 MiB 上限", status_code=413, code="request_too_large")
    mime = _sniff_mime(data, filename, declared_mime)
    if not _is_allowed_mime(mime):
        raise GatewayError(f"不支持的文件类型: {mime}", status_code=400, code="invalid_request")
    safe_name = _sanitize_filename(filename, mime)
    safe_purpose = (purpose or "user_data")[:64]
    ttl = max(_MIN_TTL_SECONDS, min(_MAX_TTL_SECONDS, int(ttl_seconds)))
    scope = _scope(key)
    file_id = f"file_{secrets.token_hex(16)}"
    now_mono = time.monotonic()
    entry = _StoredFile(
        file_id=file_id,
        scope=scope,
        filename=safe_name,
        mime_type=mime,
        purpose=safe_purpose,
        data=bytes(data),
        created_ts=int(time.time()),
        expires_mono=now_mono + ttl,
    )
    with _lock:
        _trim_locked(now_mono)
        _evict_scope_overflow_locked(scope)
        _cache[(scope, file_id)] = entry
        _used_bytes += len(entry.data)
        _trim_locked(now_mono)
    return entry


def get_file(key: dict[str, Any], file_id: str) -> _StoredFile | None:
    if not isinstance(file_id, str) or not _FILE_ID_RE.match(file_id):
        return None
    scope = _scope(key)
    now_mono = time.monotonic()
    with _lock:
        _trim_locked(now_mono)
        entry = _cache.get((scope, file_id))
        if entry is None:
            return None
        _cache.move_to_end((scope, file_id))
        return entry


def list_files(
    key: dict[str, Any],
    *,
    after_id: str | None = None,
    limit: int = 100,
) -> tuple[list[_StoredFile], bool]:
    scope = _scope(key)
    limit = max(1, min(1000, int(limit or 100)))
    now_mono = time.monotonic()
    with _lock:
        _trim_locked(now_mono)
        entries = [entry for k, entry in reversed(_cache.items()) if k[0] == scope]
    if after_id:
        idx = next((i for i, e in enumerate(entries) if e.file_id == after_id), None)
        entries = entries[idx + 1:] if idx is not None else []
    has_more = len(entries) > limit
    return entries[:limit], has_more


def delete_file(key: dict[str, Any], file_id: str) -> bool:
    global _used_bytes
    if not isinstance(file_id, str) or not _FILE_ID_RE.match(file_id):
        return False
    scope = _scope(key)
    now_mono = time.monotonic()
    with _lock:
        _trim_locked(now_mono)
        entry = _cache.pop((scope, file_id), None)
        if entry is None:
            return False
        _used_bytes = max(0, _used_bytes - len(entry.data))
        return True


async def handle_request(
    request: Request,
    key_info: dict[str, Any],
    method: str,
    file_id: str | None,
    rid: str,
) -> JSONResponse:
    """Handle POST/GET/DELETE on /files and /files/{file_id} for smart_adapt keys."""
    if key_info.get("smart_adapt") is not True:
        raise GatewayError("未开启智能适配，不支持虚拟文件接口", status_code=404, code="not_found")

    anthropic = is_anthropic_files_request(request)
    headers = {"Cache-Control": "no-store", "X-Request-ID": rid}

    if method == "POST" and file_id is None:
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > _MAX_MULTIPART_BODY:
            raise GatewayError("上传文件超过 20 MiB 上限", status_code=413, code="request_too_large")
        raw_body = bytearray()
        try:
            async for chunk in request.stream():
                raw_body.extend(chunk)
                if len(raw_body) > _MAX_MULTIPART_BODY:
                    raise GatewayError("上传文件超过 20 MiB 上限", status_code=413, code="request_too_large")
        except ClientDisconnect:
            raise
        fields, files = parse_multipart(request.headers.get("content-type", ""), bytes(raw_body))
        file_part = files.get("file")
        if file_part is None:
            raise GatewayError("表单缺少 file 文件字段", status_code=400, code="invalid_request")
        filename, declared_mime, data = file_part
        entry = store_upload(
            key_info,
            filename=filename,
            declared_mime=declared_mime,
            data=data,
            purpose=fields.get("purpose") or "user_data",
            ttl_seconds=_parse_ttl(fields),
        )
        return JSONResponse(_format_file_object(entry, anthropic=anthropic), status_code=200, headers=headers)

    if method == "GET" and file_id is None:
        after_id = request.query_params.get("after_id") or request.query_params.get("after") or None
        raw_limit = request.query_params.get("limit")
        try:
            limit = int(raw_limit) if raw_limit is not None else 100
        except ValueError:
            raise GatewayError("limit 必须为整数", status_code=400, code="invalid_request") from None
        entries, has_more = list_files(key_info, after_id=after_id, limit=limit)
        data_list = [_format_file_object(e, anthropic=anthropic) for e in entries]
        if anthropic:
            payload: dict[str, Any] = {"data": data_list, "has_more": has_more}
            if entries:
                payload["first_id"] = entries[0].file_id
                payload["last_id"] = entries[-1].file_id
        else:
            payload = {"object": "list", "data": data_list, "has_more": has_more}
        return JSONResponse(payload, status_code=200, headers=headers)

    if method == "GET" and file_id is not None:
        entry = get_file(key_info, file_id)
        if entry is None:
            raise GatewayError("文件不存在或已过期，请重新上传", status_code=404, code="file_not_found")
        return JSONResponse(_format_file_object(entry, anthropic=anthropic), status_code=200, headers=headers)

    if method == "DELETE" and file_id is not None:
        if not delete_file(key_info, file_id):
            raise GatewayError("文件不存在或已过期，请重新上传", status_code=404, code="file_not_found")
        if anthropic:
            return JSONResponse({"id": file_id, "type": "file_deleted"}, status_code=200, headers=headers)
        return JSONResponse({"id": file_id, "object": "file", "deleted": True}, status_code=200, headers=headers)

    raise GatewayError("端点不存在", status_code=404, code="not_found")


def _require_file(key_info: dict[str, Any], file_id: Any) -> _StoredFile:
    if not isinstance(file_id, str) or not file_id.strip():
        raise GatewayError("文件不存在或已过期，请重新上传", status_code=404, code="file_not_found")
    entry = get_file(key_info, file_id.strip())
    if entry is None:
        raise GatewayError("文件不存在或已过期，请重新上传", status_code=404, code="file_not_found")
    return entry


def _as_data_uri(entry: _StoredFile) -> str:
    b64 = base64.b64encode(entry.data).decode("ascii")
    return f"data:{entry.mime_type};base64,{b64}"


def _as_text_content(entry: _StoredFile) -> str:
    decoded = entry.data.decode("utf-8", errors="replace")
    return f"[File: {entry.filename}]\n{decoded}"


def _is_text_like(entry: _StoredFile) -> bool:
    return entry.mime_type.startswith("text/") or entry.mime_type == "application/json"


def _hydrate_claude_blocks(key_info: dict[str, Any], blocks: list[Any]) -> tuple[list[Any], bool]:
    changed = False
    out: list[Any] = []
    for blk in blocks:
        if not isinstance(blk, dict):
            out.append(blk)
            continue
        btype = blk.get("type")
        if btype == "tool_result" and isinstance(blk.get("content"), list):
            sub, sub_changed = _hydrate_claude_blocks(key_info, blk["content"])
            if sub_changed:
                changed = True
                out.append({**blk, "content": sub})
            else:
                out.append(blk)
            continue
        src = blk.get("source")
        if btype in ("image", "document", "video", "audio") and isinstance(src, dict) and src.get("type") == "file":
            entry = _require_file(key_info, src.get("file_id"))
            changed = True
            if btype in ("video", "audio") and not entry.mime_type.startswith(btype + "/"):
                raise GatewayError("文件与媒体类型不符", status_code=400, code="unsupported_media")
            if btype == "image" and entry.mime_type not in _IMAGE_MIMES:
                raise GatewayError("图像字段需要图片", status_code=400, code="unsupported_media")
            if btype == "document" and _is_text_like(entry):
                out.append({"type": "text", "text": _as_text_content(entry)})
            else:
                b64 = base64.b64encode(entry.data).decode("ascii")
                new_src = {"type": "base64", "media_type": entry.mime_type, "data": b64}
                out.append({**blk, "source": new_src})
            continue
        out.append(blk)
    return (out if changed else blocks), changed


def _hydrate_responses_parts(key_info: dict[str, Any], items: list[Any]) -> tuple[list[Any], bool]:
    changed = False
    out: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            out.append(item)
            continue
        kind = item.get("type")
        if kind == "input_image" and item.get("file_id") and not item.get("image_url"):
            entry = _require_file(key_info, item.get("file_id"))
            if entry.mime_type not in _IMAGE_MIMES:
                raise GatewayError("图像字段需要图片", status_code=400, code="unsupported_media")
            changed = True
            rewritten = {k: v for k, v in item.items() if k != "file_id"}
            rewritten["image_url"] = _as_data_uri(entry)
            out.append(rewritten)
            continue
        if kind in ("input_video", "input_video_reference") and item.get("file_id"):
            entry = _require_file(key_info, item["file_id"])
            if not entry.mime_type.startswith("video/"):
                raise GatewayError("视频字段需要视频文件", status_code=400, code="unsupported_media")
            out.append({"type": "input_video", "video_url": _as_data_uri(entry)})
            changed = True
            continue
        if kind == "input_file" and item.get("file_id") and not item.get("file_data"):
            entry = _require_file(key_info, item.get("file_id"))
            changed = True
            if entry.mime_type in _IMAGE_MIMES:
                out.append({"type": "input_image", "image_url": _as_data_uri(entry)})
            elif _is_text_like(entry):
                out.append({"type": "input_text", "text": _as_text_content(entry)})
            else:
                rewritten = {k: v for k, v in item.items() if k != "file_id"}
                rewritten["file_data"] = _as_data_uri(entry)
                rewritten.setdefault("filename", entry.filename)
                out.append(rewritten)
            continue
        field = "output" if kind == "function_call_output" else "content"
        if isinstance(item.get(field), list):
            sub, sub_changed = _hydrate_responses_parts(key_info, item[field])
            if sub_changed:
                changed = True
                out.append({**item, field: sub})
                continue
        out.append(item)
    return (out if changed else items), changed


def _hydrate_openai_chat_parts(key_info: dict[str, Any], parts: list[Any]) -> tuple[list[Any], bool]:
    changed = False
    out: list[Any] = []
    for part in parts:
        if not isinstance(part, dict):
            out.append(part)
            continue
        ptype = part.get("type")
        if ptype == "file" and isinstance(part.get("file"), dict):
            fobj = part["file"]
            if fobj.get("file_id") and not fobj.get("file_data"):
                entry = _require_file(key_info, fobj.get("file_id"))
                changed = True
                if entry.mime_type in _IMAGE_MIMES:
                    out.append({"type": "image_url", "image_url": {"url": _as_data_uri(entry)}})
                elif _is_text_like(entry):
                    out.append({"type": "text", "text": _as_text_content(entry)})
                else:
                    new_file = {k: v for k, v in fobj.items() if k != "file_id"}
                    new_file["file_data"] = _as_data_uri(entry)
                    new_file.setdefault("filename", entry.filename)
                    out.append({**part, "file": new_file})
                continue
        if ptype == "image_url" and isinstance(part.get("image_url"), dict):
            img = part["image_url"]
            if img.get("file_id") and not img.get("url"):
                entry = _require_file(key_info, img.get("file_id"))
                if entry.mime_type not in _IMAGE_MIMES:
                    raise GatewayError("图像字段需要图片", status_code=400, code="unsupported_media")
                changed = True
                new_img = {k: v for k, v in img.items() if k != "file_id"}
                new_img["url"] = _as_data_uri(entry)
                out.append({**part, "image_url": new_img})
                continue
        out.append(part)
    return (out if changed else parts), changed


def hydrate_body(key_info: dict[str, Any], body: dict[str, Any], subpath: str) -> dict[str, Any]:
    """Resolve virtual ``file_id`` references in gateway request bodies when smart_adapt is enabled."""
    if key_info.get("smart_adapt") is not True or not isinstance(body, dict):
        return body

    if subpath == "/messages" and isinstance(body.get("messages"), list):
        changed = False
        new_messages = []
        for msg in body["messages"]:
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                new_content, c = _hydrate_claude_blocks(key_info, msg["content"])
                if c:
                    changed = True
                    new_messages.append({**msg, "content": new_content})
                    continue
            new_messages.append(msg)
        return {**body, "messages": new_messages} if changed else body

    if subpath in ("/responses", "/responses/compact") and isinstance(body.get("input"), list):
        new_input, changed = _hydrate_responses_parts(key_info, body["input"])
        return {**body, "input": new_input} if changed else body

    if subpath == "/chat" and not body.get("messages"):
        for field in ("prompt", "message", "input"):
            if isinstance(body.get(field), list):
                items = body[field]
                if items and all(isinstance(m, dict) and "role" in m for m in items):
                    hydrated = hydrate_body(key_info, {"messages": items}, "/chat/completions")
                    return {**body, field: hydrated["messages"]}
                parts, _ = _hydrate_openai_chat_parts(key_info, items)
                parts, _ = _hydrate_responses_parts(key_info, parts)
                return {**body, field: parts}
    if subpath in ("/chat/completions", "/chat") and isinstance(body.get("messages"), list):
        changed = False
        new_messages = []
        for msg in body["messages"]:
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                new_content, c = _hydrate_openai_chat_parts(key_info, msg["content"])
                new_content, resp_changed = _hydrate_responses_parts(key_info, new_content)
                if c or resp_changed:
                    changed = True
                    new_messages.append({**msg, "content": new_content})
                    continue
            new_messages.append(msg)
        return {**body, "messages": new_messages} if changed else body

    return body
