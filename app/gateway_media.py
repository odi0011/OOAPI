"""Media semantics shared by gateway protocols, model catalogues and billing."""
from __future__ import annotations

FIELDS = {"image": "supports_images", "video": "supports_video", "audio": "supports_audio",
          "pdf": "supports_pdf", "file": "supports_files"}
TYPES = {
    "image": "image", "input_image": "image", "image_url": "image",
    "audio": "audio", "input_audio": "audio", "audio_url": "audio",
    "video": "video", "input_video": "video", "input_video_reference": "video", "video_url": "video",
    "file": "file", "input_file": "file", "document": "file",
}


class UnsupportedMedia(ValueError):
    pass


def sniff_header(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    elif len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"mp41", b"mp42", b"isom", b"iso2"):
        return "video/mp4"
    elif data.startswith(b"%PDF-"):
        return "application/pdf"
    else:
        return ""


def declarations(row):
    """Missing, malformed and explicitly false are three different cases."""
    architecture = row.get("architecture")
    inputs = row.get("input_modalities")
    if inputs is None and isinstance(architecture, dict):
        inputs = architecture.get("input_modalities")
    flags = {}
    if isinstance(inputs, list) and inputs and all(isinstance(x, str) for x in inputs):
        inputs = {x.lower().strip() for x in inputs}
        if inputs.intersection({"text", *FIELDS}):
            for kind, name in FIELDS.items():
                if kind == "pdf" and "file" in inputs and "pdf" not in inputs:
                    continue  # generic files do not prove PDF support
                flags[name] = kind in inputs
    for kind, name in FIELDS.items():
        for field in (name, "supports" + name[9:].title(), "supports_" + kind):
            if type(row.get(field)) is bool:
                flags[name] = row[field]
                break
    return flags


def supports(row, kinds):
    return all(row.get(FIELDS[k]) is not False for k in kinds)


def confirmed(row, kinds):
    return all(row.get(FIELDS[k]) is True for k in kinds)


def kind(part):
    if not isinstance(part, dict):
        return None
    t = part.get("type")
    if not isinstance(t, str):
        return None
    if t not in ("file", "input_file", "document"):
        return TYPES.get(t)
    file = part.get("file") if isinstance(part.get("file"), dict) else part
    data = file.get("file_data")
    if isinstance(data, str) and data[:21].lower().startswith("data:application/pdf;"):
        return "pdf"
    return "file"


def required(messages):
    found = set()
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for part in msg["content"]:
            media = kind(part)
            if media:
                found.add(media)
    return frozenset(found)


def has_nested(value):
    if isinstance(value, dict):
        value = [value]
    return isinstance(value, list) and any(kind(p) or any(k in p for k in (
            "inlineData", "inline_data", "fileData", "file_data", "image_url", "video_url"))
            for p in value if isinstance(p, dict))


def reject_nested(value, where):
    if has_nested(value):
        raise UnsupportedMedia(f"{where}中的附件无法无损转发，请单独作为用户输入发送")


def available(app, meta):
    """Modalities both advertised by a variant and carried by this adapter."""
    from . import db
    limit = FIELDS if app in db.RELAY_APPS else (
        ("image",) if app in ("workbuddy", "workbuddy_ai", "codebuddy_ai") else ())
    return {k for v in meta.get("_variants") or [meta] for k in limit if v.get(FIELDS[k]) is True}


def trace_copy(value, depth=0):
    """Strip binary data before queueing a trace. Never mutate the original body."""
    if depth > 48:
        return "[depth limit]"
    if isinstance(value, list):
        return [trace_copy(v, depth+1) for v in value]
    if isinstance(value, dict):
        t = value.get("type")
        if isinstance(t, str) and t in TYPES:
            return {"type": t, "media": kind(value), "omitted": True}
        if t == "base64" and "data" in value:
            return {"type": "base64", "omitted": True}
        return {key: ({"omitted": True} if key in (
            "inlineData", "inline_data", "fileData", "file_data", "input_audio",
            "image_url", "audio_url", "video_url") else trace_copy(v, depth+1))
            for key, v in value.items()}
    if isinstance(value, str) and value[:5].lower() == "data:" and ";base64," in value[:150].lower():
        return "[media omitted]"
    return value
