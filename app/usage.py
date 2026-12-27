"""Normalize cumulative usage before pricing or rendering a downstream protocol."""

MAX_COUNT = 2_000_000


def count(value):
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (ValueError,TypeError,OverflowError):
        return 0
    return max(0,min(MAX_COUNT,number))


def _first_count(*values):
    for value in values:
        if value is None:
            continue
        n = count(value)
        if n:
            return n
    return 0


def extract(raw):
    u = raw if isinstance(raw,dict) else {}
    pt = count(u.get("prompt_tokens",u.get("input_tokens",u.get("promptTokenCount"))))
    ct = count(u.get("completion_tokens",u.get("output_tokens",u.get("candidatesTokenCount"))))
    read = _first_count(
        u.get("prompt_cache_hit_tokens"), u.get("cache_read_input_tokens"),
        u.get("cache_read_tokens"), u.get("cached_tokens"), u.get("cachedContentTokenCount"),
    )
    written = _first_count(
        u.get("cache_creation_input_tokens"), u.get("cache_write_tokens"),
        u.get("cache_creation_tokens"),
    )
    for key in ("prompt_tokens_details","input_tokens_details"):
        details = u.get(key)
        if not isinstance(details,dict):
            continue
        if not read:
            read = _first_count(details.get("cached_tokens"), details.get("cache_read_tokens"))
        if not written:
            written = _first_count(details.get("cache_creation_tokens"), details.get("cache_write_tokens"))
    if "prompt_tokens" not in u and ("cache_read_input_tokens" in u or "cache_creation_input_tokens" in u):
        pt += read + written
    elif not pt and ("prompt_cache_miss_tokens" in u or "prompt_cache_hit_tokens" in u):
        pt = read + count(u.get("prompt_cache_miss_tokens"))
    elif not pt and written:
        pt = read + written
    pt = min(MAX_COUNT,max(0,pt))
    return dict(prompt_tokens=pt,completion_tokens=ct,cache_read_tokens=min(pt,read),
                cache_write_tokens=min(max(0,pt-read),written))


def merge(previous, update):
    # Providers sometimes split prompt details and completion totals between frames.
    # Once a cumulative counter is positive, a later zero placeholder must not erase it.
    for k,v in update.items():
        if isinstance(v,dict):
            if not isinstance(previous.get(k),dict):
                previous[k] = {}
            merge(previous[k],v)
        elif v is not None:
            old = previous.get(k)
            if (isinstance(v,(int,float)) and not isinstance(v,bool) and v == 0
                    and isinstance(old,(int,float)) and not isinstance(old,bool) and old > 0):
                continue
            previous[k] = v
    return previous
