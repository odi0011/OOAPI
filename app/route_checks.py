"""Superadmin diagnostics. No user prompts, supplied URLs or executable tools."""
import asyncio
from datetime import datetime,timedelta
import json
import time
from dataclasses import replace

from . import db, gateway_api as api, gateway_router as router, gateway_protocols as proto, providers

ADVANCED = set(db.RELAY_APPS) | {'workbuddy','workbuddy_ai','codebuddy_ai'}
CASES = ['普通','流式','多轮','工具','工具结果','并行工具','推理','长上下文','Responses','Compact','Messages','Gemini','原生 Responses','原生 Messages']
_busy = set()


def init():
    with db.db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS route_checks(
          aid INTEGER, native TEXT, scenario TEXT, result TEXT, checked TEXT, elapsed INTEGER,
          PRIMARY KEY(aid,native,scenario))""")


def restore():
    now = db.now_cn()
    cutoff = (now-timedelta(seconds=900)).strftime("%Y-%m-%d %H:%M:%S")
    with db.db() as c:
        recent = (now-timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
        for row in reversed(c.execute("""SELECT account_id,price_snapshot,latency_ms,ttft_ms
                FROM gateway_usage_logs WHERE status_code=200 AND account_id IS NOT NULL
                AND created_at>=? AND price_snapshot IS NOT NULL ORDER BY id DESC LIMIT 1000""",(recent,)).fetchall()):
            try:
                snap = json.loads(row["price_snapshot"])
                scope = snap["route"]["scope"]
                if len(scope)!=9 or not (scope[3] or scope[4]):
                    continue
                router.health_tracker.outcome(row["account_id"],tuple(scope),ok=True,
                    latency=row["latency_ms"],first=row["ttft_ms"])
            except (TypeError,ValueError,KeyError):
                continue
        for row in c.execute("""SELECT account_id,price_snapshot,created_at FROM gateway_usage_logs
                WHERE created_at>=? AND account_id IS NOT NULL AND error LIKE '%11128%'
                ORDER BY id LIMIT 4096""",(cutoff,)):
            try:
                scope = json.loads(row['price_snapshot'] or '{}')['route']['scope']
                if len(scope)==6:
                    scope.extend([False,None,None])
                until = 900-(now-datetime.fromisoformat(row['created_at']).replace(tzinfo=db.TZ)).total_seconds()
                if 0 < until <= 900:
                    router.health_tracker.route(row['account_id'],tuple(scope)).denied_until = time.monotonic()+until
            except (ValueError,KeyError,TypeError,AttributeError):
                continue


def matrix(items):
    rows = {}
    for item in items:
        for a in item['aliases']:
            rows[a['account_id'],a['native_id']] = {
                **a,'model':item['model_id'],'checks':{},'observed':{}}
    for a in db.list_accounts():
        if not any(k[0]==a['id'] for k in rows):
            rows[a['id'],''] = dict(account_id=a['id'],account_name=a['name'],app=a['app'],checks={},observed={})
    with db.db() as c:
        for r in c.execute('SELECT * FROM route_checks'):
            row = rows.get((r['aid'],r['native']))
            if row:
                row['checks'][r['scenario']] = dict(result=r['result'],time=r['checked'],ms=r['elapsed'])
        for r in c.execute("""SELECT account_id,native_model,protocol,is_stream,reasoning_effort,
                status_code,created_at,latency_ms,price_snapshot,instr(error,'11128') AS denied
                FROM gateway_usage_logs ORDER BY id DESC LIMIT 3000"""):
            row = rows.get((r['account_id'],r['native_model']))
            if not row:
                continue
            snap = json.loads(r['price_snapshot'] or '{}')
            scope = (snap.get('route') or {}).get('scope') or []
            label = r['protocol'] + (' · 流式' if r['is_stream'] else ' · 同步')
            if len(scope)>=6:
                label += ' · 工具结果' if scope[5] else ' · 工具' if scope[3] else ''
            if r['reasoning_effort']:
                label += ' · ' + r['reasoning_effort']
            result = '授权拒绝 11128' if r['denied'] else str(r['status_code'])
            if (snap.get('output') or {}).get('tool_calls'):
                result += ' · 返回工具调用'
            row['observed'].setdefault(label,dict(result=result,time=r['created_at'],ms=r['latency_ms']))
    for app in providers.APPS:
        if not any(r['app']==app for r in rows.values()):
            rows[None,app] = dict(app=app,checks={},observed={})
    for r in rows.values():
        r['relay'] = r['app'] in db.RELAY_APPS
        r['advanced'] = r['app'] in ADVANCED
    return dict(items=list(rows.values()), cases=CASES)


def sample(name, model):
    prompt = 'Reply only with ORBIT71.'
    msgs = [dict(role='user',content=prompt)]
    if name in ('长上下文','多轮'):
        msgs = [dict(role='user',content='Remember ORBIT71. '+('plain text. '*1800 if name=='长上下文' else '')),
                dict(role='assistant',content='OK'),dict(role='user',content='Repeat the remembered code only.')]
    body = dict(model=model,messages=msgs,stream=name!='普通',max_tokens=256)
    if name.startswith('原生'):
        if name=='原生 Responses':
            body = dict(model=model,input=prompt,stream=True,max_output_tokens=256)
            req = proto.parse_openai_responses(body)
        else:
            req = proto.parse_claude_messages(body)
        return replace(req,native_input=api.native_stream.safe_fields(req.protocol,body),use_native=True)
    if name=='Responses' or name=='Compact':
        parse = proto.parse_openai_responses if name=='Responses' else proto.parse_openai_responses_compact
        return parse(dict(model=model,input=prompt,stream=name=='Responses',max_output_tokens=256))
    if name=='Messages':
        return proto.parse_claude_messages(body)
    if name=='Gemini':
        return proto.parse_gemini_generate(model,dict(contents=[dict(role='user',parts=[dict(text=prompt)])]),stream=True)
    if name in ('工具','工具结果','并行工具'):
        body['tools'] = [dict(type='function',function=dict(name='lookup',parameters=dict(
            type='object',properties=dict(n=dict(type='integer')),required=['n'])))]
        msgs[0]['content'] = 'Call lookup with n=1'+(' and n=2 in parallel.' if name=='并行工具' else '.')
        if name=='工具结果':
            msgs.extend([dict(role='assistant',content='',tool_calls=[dict(id='call_a',type='function',
                function=dict(name='lookup',arguments='{"n":1}'))]),dict(role='tool',tool_call_id='call_a',content='ORBIT71')])
            msgs[0]['content'] += ' Return only the lookup result.'
    req = proto.parse_openai_chat(body)
    if name=='推理':
        req.extra = api.registry.reasoning_options(model,{'reasoning_effort':'high'})
    return req


async def run(aid, app, native, model, name):
    if name not in CASES or not native or app=='meoo':
        raise ValueError('请选择有效测试项')
    if aid in _busy:
        raise ValueError('该账户正在测试')
    if app not in ADVANCED and name in ('工具','并行工具','工具结果','推理'):
        raise ValueError('当前适配器无法传递这些选项')
    if name.startswith("原生") and app not in db.RELAY_APPS:
        raise ValueError("仅限 API 中转账户")
    req = sample(name,model)
    scope = api._scope(req)
    if router.health_tracker.route(aid,scope).denied_until > time.monotonic():
        raise ValueError('该请求类型处于授权拒绝暂停期')
    _busy.add(aid)
    start = time.monotonic()
    try:
        upstream = replace(req,model=native)
        if app in api.chat.WB_APPS:
            upstream.extra = api.chat.wb_options(req.extra, api.chat.wb_cached_meta(aid,native))
        text, calls = [], {}
        if app in db.RELAY_APPS and app!='sub2api' and not req.stream:
            out, tools, *_ = await api._call_relay_nonstream(db.get_account_secret(aid),upstream,db.load_settings(),60)
            text.append(out)
            calls = dict(enumerate(tools or []))
        else:
            source = (api._stream_relay(db.get_account_secret(aid),upstream,db.load_settings(),60)
                      if app in db.RELAY_APPS and (app!='sub2api' or req.use_native) else api._stream_ide_bridge(aid,upstream))
            async with asyncio.timeout(90):
                async for ev in api._with_keepalive(source,60):
                    if ev['type']=='delta':
                        text.append(ev['text'])
                    elif ev['type']=='tool_calls':
                        proto.merge_tool_deltas(calls,ev['calls'])
        api._check_tools(calls.values())
        ok = 'ORBIT71' in ''.join(text)
        if name in ('工具','并行工具'):
            values = [json.loads(c['function']['arguments']).get('n') for c in calls.values()
                      if c['function']['name']=='lookup']
            ok = 1 in values and (name=='工具' or 2 in values)
        result = '已通过' if ok else '结果不符'
    except router.GatewayError as exc:
        api._note_rejection(aid,req,exc)
        result = '授权拒绝 11128' if '11128' in exc.message else f'{exc.status_code} · {exc.code}'
    except (TimeoutError,api.httpx.HTTPError):
        result = '连接异常'
    finally:
        _busy.discard(aid)
    elapsed = int((time.monotonic()-start)*1000)
    with db.db() as c:
        c.execute('INSERT OR REPLACE INTO route_checks VALUES(?,?,?,?,?,?)',
                  (aid,native,name,result,db.now_str(),elapsed))
    return dict(result=result,ms=elapsed)
