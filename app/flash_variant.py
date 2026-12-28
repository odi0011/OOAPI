"""Group-scoped DeepSeek style variant. Only the public boundary sees the alias."""
from hashlib import sha256

BASE = "deepseek-flash"
ALIAS = "fuck-deepseek"
DEFAULT = "请使用用户的语言作答，先给结论，再给必要步骤。编程问题优先提供可运行的示例和验证方式。遵循用户指定的输出格式。"


def available(group):
    from .gateway_router import model_matches_rules
    return bool(group.get("flash_variant") and model_matches_rules(BASE, group.get("allowed_models")))


def visible(mid, key):
    from .gateway_router import model_matches_rules
    return (model_matches_rules(BASE, key.get("group_allowed_models"))
            and model_matches_rules(mid, key.get("allowed_models")))


def resolve(req, key):
    if req.model.lower() != ALIAS:
        return
    from .gateway_router import GatewayError
    if not key.get("flash_variant") or not visible(ALIAS, key):
        raise GatewayError("分组或 Key 未启用此模型", status_code=403, code="model_not_allowed")
    req.public_alias = ALIAS
    req.model = BASE
    prompt = key.get("flash_style") or DEFAULT
    key["_variant"] = dict(alias=ALIAS, base=BASE, version=sha256(prompt.encode()).hexdigest()[:16])
    prefs = key.get("model_price_prefs") or {}
    if ALIAS in prefs:
        key["model_price_prefs"] = {**prefs, BASE: prefs[ALIAS]}
    req.messages = [{"role":"system","content":prompt}, *req.messages]
    if req.native_input:
        field = "system" if req.protocol == "claude" else "instructions"
        prior = req.native_input.get(field)
        if isinstance(prior, list):
            value = [{"type":"text","text":prompt}, *prior]
        else:
            value = prompt + ("\n\n" + prior if isinstance(prior, str) and prior else "")
        req.native_input = {**req.native_input, field:value}


def public(req):
    return getattr(req, "public_alias", "") or req.model
