"""Smart Key compatibility. Never default content, tools, billing caps or permissions."""
import json
import math

from .model_registry import _KNOWN_EFFORTS

KNOWN_EFFORTS = _KNOWN_EFFORTS | {"none"}


def _note(steps, fields, reason, *, retry=False):
    if fields:
        steps.append({"account": "—", "reason": reason + " · " + "、".join(sorted(fields)),
                      "adapted_fields": sorted(fields), "parameter_retry": retry})


def _valid_number(value, maximum):
    return type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value)


def normalize(body, path, steps):
    if steps is None:
        return body
    data = dict(body)
    defaults, aliases = set(), set()

    def discard(target, field):
        if field in target:
            defaults.add(field)
            del target[field]

    def sampling(obj, max_temp):
        for name, maximum in (("temperature", max_temp), ("top_p", 1), ("topP", 1)):
            if name in obj and not _valid_number(obj[name], maximum):
                discard(obj, name)
        if "seed" in obj and type(obj["seed"]) is not int:
            discard(obj, "seed")

    sampling(data, 1 if path == "/messages" else 2)
    for name in ("generationConfig", "generation_config"):
        if isinstance(data.get(name), dict):
            data[name] = dict(data[name])
            sampling(data[name], 2)

    for name in ("user", "reasoning", "response_format", "text", "thinking", "stop", "stream_options",
                 "output_config", "parallel_tool_calls", "metadata", "frequency_penalty", "presence_penalty"):
        if data.get(name) is None:
            discard(data, name)
    if type(data.get("parallel_tool_calls")) is not bool:
        discard(data, "parallel_tool_calls")
    if data.get("response_format") == {"type": "text"}:
        discard(data, "response_format")
    if data.get("text") in ({}, {"format": {"type": "text"}}):
        discard(data, "text")
    if data.get("stop") in ("", []):
        discard(data, "stop")
    if "thinking" in data and (not isinstance(data["thinking"], dict)
                               or data["thinking"].get("type") not in ("adaptive","disabled","enabled")):
        discard(data, "thinking")
    if "reasoning" in data and not isinstance(data["reasoning"], dict):
        discard(data, "reasoning")
    for name in ("reasoning", "output_config"):
        if isinstance(data.get(name), dict):
            data[name] = dict(data[name])
            if not data[name]:
                discard(data, name)

    if path in ("/responses", "/responses/compact", "/chat/completions"):
        resp = path != "/chat/completions"
        alias = "max_completion_tokens" if resp else "max_output_tokens"
        target = "max_output_tokens" if resp else "max_completion_tokens"
        if alias in data and data[alias] is not None:
            caps = [data[k] for k in (alias, target, "max_tokens") if data.get(k) is not None]
            if not all(type(x) is int and x > 0 for x in caps):
                raise ValueError("输出 Token 上限应为正整数")
            data.pop(alias)
            data[target] = min(caps)
            aliases.add(alias)
        if resp and "reasoning_effort" in data:
            data.setdefault("reasoning", {}).setdefault("effort", data.pop("reasoning_effort"))
            aliases.add("reasoning_effort")
        if not resp and set(data.get("reasoning") or {}) == {"effort"}:
            data.setdefault("reasoning_effort", data.pop("reasoning")["effort"])
            aliases.add("reasoning")

    def effort(obj, field, parent):
        if field not in obj:
            return
        raw = obj[field]
        if not isinstance(raw, str) or raw.strip().lower() not in KNOWN_EFFORTS:
            del obj[field]
            defaults.add(parent + field)
        else:
            obj[field] = raw.strip().lower()

    effort(data, "reasoning_effort", "")
    for name in ("reasoning", "output_config"):
        if isinstance(data.get(name), dict):
            effort(data[name], "effort", name + ".")
            if not data[name]:
                del data[name]
    for name in ("generationConfig", "generation_config"):
        gen = data.get(name)
        if isinstance(gen, dict):
            for section, field in (("thinkingConfig","thinkingLevel"), ("thinking_config","thinking_level")):
                if isinstance(gen.get(section), dict):
                    gen[section] = dict(gen[section])
                    effort(gen[section], field, section + ".")
    _note(steps, defaults, "可选参数使用上游默认值")
    _note(steps, aliases, "已转换同义参数")
    return data


def official_options(body, *, oauth):
    # These fields cannot be sent by this adapter. Keep the original for other routes.
    unsupported = {"seed", "frequency_penalty", "presence_penalty", "top_k"}
    if oauth:
        unsupported.update(("temperature", "top_p"))
    fields = unsupported.intersection(body)
    return {k: v for k, v in body.items() if k not in fields}, sorted(fields)


def retry_payload(data, status, raw, steps):
    """One explicit parameter rejection before any successful response, never a blind 400 retry."""
    if (steps is None or status not in (400, 422) or len(raw) > 16384
            or any(s.get("parameter_retry") for s in steps)):
        return None
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(obj, dict):
        return None
    error = obj.get("error", obj)
    if not isinstance(error, dict) or error.get("retryable") is False or obj.get("retryable") is False:
        return None
    field = error.get("param")
    if error.get("code") not in ("unsupported_parameter", "unsupported_value", "invalid_parameter",
                                  "invalid_value", "parameter_not_supported"):
        return None
    if field not in ("temperature", "top_p", "seed", "reasoning_effort", "reasoning.effort",
                     "output_config.effort", "parallel_tool_calls"):
        return None
    result = dict(data)
    parent, _, key = field.rpartition(".")
    target = result
    if parent:
        if not isinstance(result.get(parent), dict):
            return None
        target = result[parent] = dict(result[parent])
    if key not in target or (field == "parallel_tool_calls" and target[key] is not True):
        return None
    del target[key]
    if not target and parent:
        del result[parent]
    _note(steps, [field], "上游拒绝可选参数，按默认值重试一次", retry=True)
    return result
