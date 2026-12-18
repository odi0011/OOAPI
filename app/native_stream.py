"""Native SSE for explicitly verified relay endpoints, using the common settlement pipeline."""
import json
from datetime import timedelta

from . import db, gateway_router as router, usage as usage_meter

PATHS = {'openai_responses':'/v1/responses', 'claude':'/v1/messages'}
SCENARIOS = {'openai_responses':'原生 Responses','claude':'原生 Messages'}


def verified(aid, req):
    if not req.stream or req.protocol not in PATHS or not req.native_input:
        return False
    with db.db() as conn:
        row = conn.execute("""SELECT result FROM route_checks
            WHERE aid=? AND native=? AND scenario=? AND checked>=?""",
            (aid, req.model, SCENARIOS[req.protocol],
             (db.now_cn()-timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S'))).fetchone()
    return bool(row and row[0]=='已通过')


def payload(req):
    data = dict(req.native_input,model=req.model,stream=True)
    if req.max_tokens is not None:
        field = 'max_output_tokens' if req.protocol == 'openai_responses' else 'max_tokens'
        data[field] = req.max_tokens
    if req.protocol=='openai_responses':
        data['store'] = False
    return data


def safe_fields(protocol, body):
    # No forwarded credentials, user-specified remote tools or provider session references.
    if protocol not in PATHS:
        return {}
    if protocol=='openai_responses':
        if any(not isinstance(t,dict) or t.get('type')!='function' for t in body.get('tools') or []):
            return {}
        inp = body.get('input')
        if isinstance(inp,list) and any(not isinstance(x,dict) or x.get('type','message') not in
                ('message','function_call','function_call_output') for x in inp):
            return {}
        fields = ('input','instructions','max_output_tokens','reasoning','text','parallel_tool_calls')
    else:
        if any(not isinstance(t,dict) or t.get('type','custom')!='custom' for t in body.get('tools') or []):
            return {}
        fields = ('messages','system','max_tokens','stop_sequences','thinking','output_config')
    return {k:body[k] for k in (*fields,'tools','tool_choice','temperature','top_p') if k in body}


class Decoder:
    def __init__(self, protocol):
        self.protocol = protocol
        self.ended = False
        self.usage = {}
        self.blocks = {}
        self.finish = 'stop'
        self.seen = set()
        self.text = False

    def events(self, frame):
        kind = frame.get('type')
        if kind in ('response.failed','response.incomplete','error'):
            raise router.GatewayError('原生响应未完整结束',status_code=502,code='incomplete_response')
        if self.protocol=='openai_responses':
            if kind=='response.output_text.delta' and frame.get('delta'):
                self.text = True
                yield dict(type='delta',text=frame['delta'])
            if kind=='response.output_item.done':
                yield from self.item(frame.get('item') or {})
            if kind=='response.completed':
                resp = frame.get('response') or {}
                if resp.get('status') not in (None,'completed') or resp.get('error'):
                    raise router.GatewayError('原生响应未完成',status_code=502)
                usage_meter.merge(self.usage, resp.get('usage') or {})
                for item in resp.get('output') or []:
                    yield from self.item(item)
                    if item.get('type')=='message' and not self.text:
                        for part in item.get('content') or []:
                            if part.get('type')=='output_text' and part.get('text'):
                                yield dict(type='delta',text=part['text'])
                self.ended = True
            return

        idx = frame.get('index',0)
        if kind=='message_start':
            usage_meter.merge(self.usage, (frame.get('message') or {}).get('usage') or {})
        elif kind=='content_block_start':
            b = frame['content_block']
            if b['type']=='tool_use':
                self.blocks[idx] = [b,'']
            elif b.get('text'):
                yield dict(type='delta',text=b['text'])
        elif kind=='content_block_delta':
            delta = frame['delta']
            if delta['type']=='text_delta' and delta.get('text'):
                yield dict(type='delta',text=delta['text'])
            elif delta['type']=='input_json_delta':
                self.blocks[idx][1] += delta['partial_json']
        elif kind=='content_block_stop' and idx in self.blocks:
            b,args = self.blocks.pop(idx)
            yield from self.item(dict(type='function_call',call_id=b['id'],name=b['name'],
                                      arguments=args or json.dumps(b.get('input') or {})))
        elif kind=='message_delta':
            usage_meter.merge(self.usage, frame.get('usage') or {})
            if (frame.get('delta') or {}).get('stop_reason')=='max_tokens':
                self.finish = 'length'
        elif kind=='message_stop':
            if self.blocks:
                raise router.GatewayError('工具块未结束',status_code=502)
            self.ended = True

    def item(self, item):
        if item.get('type')!='function_call' or item['call_id'] in self.seen:
            return
        self.seen.add(item['call_id'])
        self.finish = 'tool_calls'
        yield dict(type='tool_calls',calls=[dict(index=len(self.seen)-1,id=item['call_id'],type='function',
            function=dict(name=item['name'],arguments=item['arguments']))])
