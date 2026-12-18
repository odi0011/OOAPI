"""Normalize cumulative usage before pricing or rendering a downstream protocol."""


def count(value):
    try:
        return max(0,int(value))
    except (ValueError,TypeError,OverflowError):
        return 0


def extract(raw):
    u = raw if isinstance(raw,dict) else {}
    pt = count(u.get("prompt_tokens",u.get("input_tokens")))
    ct = count(u.get("completion_tokens",u.get("output_tokens")))
    read = count(u.get("prompt_cache_hit_tokens") or u.get("cache_read_input_tokens")
                 or u.get("cache_read_tokens") or u.get("cached_tokens"))
    for key in ("prompt_tokens_details","input_tokens_details"):
        details = u.get(key)
        if isinstance(details,dict) and not read:
            read = count(details.get("cached_tokens"))
    written = count(u.get("cache_creation_input_tokens") or u.get("cache_write_tokens"))
    if "prompt_tokens" not in u and ("cache_read_input_tokens" in u or "cache_creation_input_tokens" in u):
        pt += read + written
    elif not pt and "prompt_cache_miss_tokens" in u:
        pt = read + count(u.get("prompt_cache_miss_tokens"))
    return dict(prompt_tokens=pt,completion_tokens=ct,cache_read_tokens=min(pt,read),
                cache_write_tokens=min(max(0,pt-read),written))


def merge(previous, update):
    # Providers sometimes split prompt details and completion totals between frames.
    for k,v in update.items():
        if isinstance(v,dict):
            if not isinstance(previous.get(k),dict):
                previous[k] = {}
            merge(previous[k],v)
        elif v is not None:
            previous[k] = v
    return previous
