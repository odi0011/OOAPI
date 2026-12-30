"""Synchronous image delivery. Authorization and rate checks precede dispatch."""
import base64
import time
import uuid

from . import chat, db, gateway_db, openai_provider as provider, platform_db, pricing
from .gateway_router import GatewayError


def needs_warmup(member):
    if member["app"] != "openai" or not member["enabled"]:
        return False
    aid = member["account_id"]
    if pricing.official_catalog_fresh(aid):
        return False
    account = db.get_account_secret(aid)
    try:
        return bool(account and account["credential"].get("auth_mode") == "chatgpt_oauth"
                    and chat._official_proxy(account))
    except chat.ChatError:
        return False


def validate(body):
    model = body.get("model")
    prompt = body.get("prompt")
    if not isinstance(model, str) or not model.strip() or not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 1000:
        raise GatewayError("请提供生图模型和 1 至 1000 字的提示词")
    if set(body) - {"model","prompt","size","quality","response_format","output_format","n","stream","user"}:
        raise GatewayError("包含暂不支持的生图参数")
    if (body.get("stream", False) is not False or type(body.get("n",1)) is not int or body.get("n",1)!=1
        or body.get("response_format","b64_json")!="b64_json" or body.get("output_format","png")!="png"):
        raise GatewayError("仅支持非流式单张 PNG，返回 b64_json")
    if body.get("size","auto") not in ("auto","1024x1024","1536x1024","1024x1536") or body.get("quality","auto") not in ("auto","low","medium","high"):
        raise GatewayError("不支持的尺寸或画质")
    return model.strip()


def execute(body, key, path, ip):
    model = body["model"].strip()
    t = time.monotonic()
    rid = key.get("_trace_id") or uuid.uuid4().hex
    log = dict(request_id=rid, key_id=key["id"], user_id=key["user_id"], group_id=key["group_id"],
               protocol="openai_images", model=model, endpoint=path, client_ip=ip, is_stream=False,
               captured=key.get("_history"), client=key.get("_client"), account_id=None,
               prompt_tokens=0, completion_tokens=0, pricing_source="image", billing_mode="image")
    snapshot = {"kind":"image","size":body.get("size","auto"),"quality":body.get("quality","auto")}
    error = None
    encoded = None
    try:
        group = gateway_db.get_group(key["group_id"], include_spend=False)
        if not group or not group["enabled"] or not db.official_keys_enabled():
            raise GatewayError("生图渠道未启用",status_code=503)
        snapshot.update(pricing.tariff(model,group.get("price_factor",1),image=True))
        pool = []
        from . import sharing
        for m in sharing.candidates(group["members"],key["user_id"],True):
            if not m["enabled"] or m["app"] != db.OPENAI_APP:
                continue
            aid = m["account_id"]
            catalog = pricing.official_member_catalog(m)
            meta = catalog and catalog[1].get(model)
            if not meta or meta.get("kind") != "image":
                continue
            native = meta["_native"]
            if native in m.get("_holds",{}) or (db.get_cooldown(aid) or {}).get("until_ts",0)>time.time():
                continue
            pool.append((-m["priority"], snapshot["unit_price_od"], aid, native, catalog[0]))
        if not pool:
            raise GatewayError("分组没有可用的生图渠道，请检查模型、代理和冷却状态",status_code=503,code="image_unavailable")
        for _, price, aid, native, revision in sorted(pool):
            account = db.get_account_secret(aid)
            if not account or account.get("_official_revision") != revision:
                continue
            try:
                proxy = chat._official_proxy(account)
            except chat.ChatError:
                continue
            if proxy and account["credential"].get("auth_mode") == "chatgpt_oauth":
                try:
                    gateway_db.reserve_charge(rid,key,price,aid,True)
                except gateway_db.SettlementError as exc:
                    if exc.status_code==503:
                        continue
                    raise
                break
        else:
            raise GatewayError("没有可用的生图代理",status_code=503)
        log.update(account_id=aid,native_app="openai",native_model=native,billing_mode="per_call")
        snapshot["meter"]=dict(known=False,mode=platform_db.get_account_billing(aid)["mode"])
        snapshot.update(mode="per_call",unit_price_od=price,quantity=0,requested_model=native)
        account = chat.ensure_official_credential(aid)
        if not account or not chat._official_proxy(account) or not db.official_keys_enabled():
            raise GatewayError("账户代理或授权状态已变更",status_code=503)
        plan = str(account["profile"].get("plan_type") or account["credential"].get("plan_type") or "").lower()
        prompt = body["prompt"].strip()
        size,quality = snapshot["size"],snapshot["quality"]
        if plan=="free":
            log["native_model"]="auto"
            if size!="auto":
                prompt += "\n画幅偏好：" + size
            if quality!="auto":
                prompt += "\n画质偏好：" + quality
        trace = {}
        encoded = provider.generate_test_image(account["credential"],prompt,chat._official_proxy(account),
                model=native, plan_type=plan, diagnostics=trace,
                size="1024x1024" if size=="auto" else size,quality="low" if quality=="auto" else quality)
        if not isinstance(encoded,str) or not encoded or len(encoded) > 40 * 1024 * 1024:
            raise GatewayError("上游图片响应过大或为空",status_code=502)
        try:
            png = base64.b64decode(encoded,validate=True)
        except Exception:
            raise GatewayError("上游图片数据不完整",status_code=502) from None
        if (len(png) > 28 * 1024 * 1024
                or not png.startswith(b"\x89PNG\r\n\x1a\n")
                or not png.endswith(b"IEND\xaeB\x60\x82")):
            raise GatewayError("上游图片数据不完整",status_code=502)
        snapshot.update(quantity=1,amount_od=price)
        log.update(cost_od=price,native_model=trace.get("image_model",log["native_model"]))
    except GatewayError as exc:
        error = exc
    except gateway_db.SettlementError as exc:
        error = GatewayError(str(exc),status_code=exc.status_code)
    except (provider.OpenAIError,chat.ChatError) as exc:
        error = GatewayError(str(exc),status_code=getattr(exc,"status_code",None) or 502,code="image_upstream_error")
        db.cool_on_error(aid,native,exc)
    except Exception:
        error = GatewayError("图片生成失败",status_code=502)
    finally:
        try:
            key["_log_id"] = gateway_db.record_usage(**log,latency_ms=int((time.monotonic()-t)*1000),price_snapshot=snapshot,
                                    status_code=error.status_code if error else 200,error=str(error or ""))
        except gateway_db.SettlementError as exc:
            raise GatewayError(str(exc),status_code=exc.status_code) from None
        except Exception:
            gateway_db.release_charge(rid)
            raise
    if error:
        raise error
    return {"created":int(time.time()),"data":[{"b64_json":encoded}]}
