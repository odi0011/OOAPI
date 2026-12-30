"""Reconcile relay cost only, without changing the customer ledger."""
import asyncio
import hashlib
import json
import logging
import re
import time
from decimal import Decimal

from . import db

STEP = Decimal('0.00000001')


def ref(headers):
    for name in ('x-tokenrouter-request-id','x-new-api-request-id','x-request-id','request-id'):
        rid = headers.get(name)
        if isinstance(rid,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{6,150}',rid):
            return rid
    return None


def origin(secret):
    return hashlib.sha256(str(secret.get('credential',{}).get('base_url') or '').rstrip('/').encode()).hexdigest()


def attach(bill, secret):
    rid = secret.get('_receipt')
    meter = (bill.get('price_snapshot') or {}).get('meter')
    if not rid and secret.get('app')=='sub2api':
        import uuid
        rid='local-'+uuid.uuid4().hex
    if rid and meter and secret.get('app') in (*db.NEWAPI_FAMILY_APPS,'sub2api') and meter['basis'] == 'tokens':
        meter.update(request_id=rid, origin=origin(secret), reconciliation='pending')


def init():
    if db.pg.configured():
        return
    with db.db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS usage_receipts(
            log_id INTEGER PRIMARY KEY REFERENCES gateway_usage_logs(id) ON DELETE CASCADE,
            origin TEXT NOT NULL, request_id TEXT NOT NULL, due INTEGER NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 0, UNIQUE(origin,request_id))""")
        c.execute('CREATE INDEX IF NOT EXISTS receipt_due ON usage_receipts(due) WHERE due>0')


def enqueue(c, log_id, snapshot):
    m = (snapshot or {}).get('meter') or {}
    if m.get('reconciliation') == 'pending':
        c.execute('INSERT OR IGNORE INTO usage_receipts(log_id,origin,request_id,due) VALUES(?,?,?,?)',
                  (log_id,m['origin'],m['request_id'],int(time.time())+4))


def amount(row, items, unit=None):
    # Never allocate aggregate spend or impute charges by time/amount alone.
    matches = [x for x in items if isinstance(x,dict) and x.get('request_id') == row['request_id']]
    if len(matches) != 1:
        return None
    item = matches[0]
    sub = row['native_app']=='sub2api'
    if item.get('model' if sub else 'model_name') != row['native_model']:
        return None
    if not sub and item.get('type') != 2:
        return None
    if item.get('output_tokens' if sub else 'completion_tokens') != row['completion_tokens']:
        return None
    value = item.get('actual_cost' if sub else 'quota')
    if not sub and (type(unit) not in (int,float) or not 0 < unit < 1e15):
        return None
    if type(value) not in (int,float) or not 0 <= value < 1e12:
        return None
    cost = (Decimal(str(value))/Decimal(str(1 if sub else unit))).quantize(STEP)
    if not sub and value and not cost:
        return None
    return cost, dict(raw=value, unit='USD' if sub else 'quota', divisor=1 if sub else unit)


def fetch(secret):
    from . import chat, providers
    app,cred = secret['app'],secret['credential']
    base = cred['base_url'].rstrip('/')
    sub = app=='sub2api'
    session = providers.relay_has_session(app,cred)
    if sub and not session:
        return [], None, 'no_session'
    if sub:
        path,headers='/api/v1/usage?page=1&page_size=100',providers._sub2api_headers(cred)
    elif session:
        path,headers='/api/log/self?type=2&p=1&page_size=100',providers._newapi_headers(cred,app)
    else:
        candidates=chat._relay_candidates(app,cred,secret['id'])
        if len(candidates)!=1:
            return [],None,'no_session'
        _,headers=chat._relay_request_base(cred,candidates[0])
        path='/api/log/token'
    with chat._client(6,chat._proxy_for(app,secret['profile']),relay=True,target=base) as client:
        res=client.get(base+path,headers=headers)
        if res.status_code!=200:
            return [],None,'http_'+str(res.status_code)
        data=res.json().get('data')
        items=data.get('items') if isinstance(data,dict) else data
        if not isinstance(items,list):
            return [],None,'unsupported'
        unit=secret['profile'].get('quota_per_unit')
        if not sub and not unit and items:
            status=client.get(base+'/api/status')
            if status.status_code==200:
                unit=(status.json().get('data') or {}).get('quota_per_unit')
        return items,unit,None


def _safe_decimal(value, default=Decimal(0)):
    if value is None or isinstance(value, bool):
        return default
    try:
        number = Decimal(str(value))
    except Exception:
        return default
    return number if number.is_finite() else default


def settle(c,row,result,state,now):
    snap=json.loads(row['price_snapshot'])
    meter=snap['meter']
    cost=_safe_decimal(row['upstream_cost_od'])
    if cost < 0:
        cost = Decimal(0)
    due=0
    if result:
        cost,receipt=result
        if snap.get("version") == 2:
            meter.update(upstream_units=str(cost))
            if meter.get("mode") == "balance":
                amount=_safe_decimal(meter.get("amount"), default=Decimal(-1))
                units=_safe_decimal(meter.get("units"))
                if amount >= 0 and units > 0:
                    cost=(cost*amount/units).quantize(STEP)
                    meter["known"]=True
                else:
                    logging.getLogger(__name__).warning(
                        "reconciliation: invalid billing meter config; upstream cost unknown"
                    )
                    cost=Decimal(0)
                    meter["known"]=False
                    meter["meter_error"]="invalid_amount_or_units"
            else:
                cost=Decimal(0)
        meter.update(basis='receipt',receipt=receipt,reconciliation='matched',
                     estimated_od=row['upstream_cost_od'],checked_at=now)
    elif row['attempt']<3 and state not in ('http_401','http_403','no_session','unsupported','account_changed'):
        due=now+(15,60,180)[row['attempt']]
    else:
        meter['reconciliation']=state or 'unmatched'
    changed=c.execute('UPDATE usage_receipts SET due=?,attempt=attempt+1 WHERE log_id=? AND due>0 AND attempt=?',
                      (due,row['log_id'],row['attempt']))
    if changed.rowcount and not due:
        profit=(Decimal(str(row['cost_od']))-cost).quantize(STEP)
        if snap.get("version")==2 and not meter.get("known"):
            profit=Decimal(0)
        c.execute('UPDATE gateway_usage_logs SET upstream_cost_od=?,profit_od=?,price_snapshot=? WHERE id=?',
                  (float(cost),float(profit),json.dumps(snap),row['log_id']))


_cooldown={}
_totals={}


def counter_delta(row, before, after):
    # Only accept an isolated, complete single-call interval, including cache counts.
    try:
        delta={k:Decimal(str(after[k]))-Decimal(str(before[k])) for k in (
            'requests','actual_cost','input_tokens','output_tokens','cache_read_tokens','cache_creation_tokens')}
        if delta['requests']!=1 or not 0 <= delta['actual_cost'] < 1e9:
            return None
        if delta['output_tokens']!=row['completion_tokens'] or delta['cache_read_tokens']!=row['cache_read_tokens']:
            return None
        if delta['cache_creation_tokens']!=row['cache_write_tokens'] or row['prompt_tokens']<=0:
            return None
        if delta['input_tokens'] + row['cache_read_tokens'] + row['cache_write_tokens'] != row['prompt_tokens']:
            return None
        cost=delta['actual_cost'].quantize(STEP)
        return cost,dict(raw=str(cost),unit='USD',divisor=1,method='single_delta')
    except (KeyError,ArithmeticError,ValueError,TypeError):
        return None


def sample(secret,rows):
    from . import chat,relay_keys
    cred=secret['credential']
    keys=relay_keys.sorted_candidates(cred)
    if len(keys)!=1:
        return None
    base,headers=chat._relay_request_base(cred,keys[0])
    aid=secret['id']
    fingerprint=hashlib.sha256((base+keys[0]['key']).encode()).digest()
    with chat._client(6,chat._proxy_for(secret['app'],secret['profile']),relay=True,target=base) as client:
        res=client.get(base+'/v1/usage',headers=headers)
        if res.status_code!=200:
            return None
        data=res.json()
        if data.get('unit','USD')!='USD':
            return None
        counts=data['usage']['total']
    previous=_totals.get(aid)
    with db.db() as c:
        last=c.execute('SELECT max(id) FROM gateway_usage_logs WHERE account_id=?',(aid,)).fetchone()[0]
        if not last:
            return None
        if previous and previous[0]==fingerprint and last>previous[1]:
            n=c.execute('SELECT count(*) FROM gateway_usage_logs WHERE account_id=? AND id>?',(aid,previous[1])).fetchone()[0]
            if n==1 and len(rows)==1 and rows[0]['log_id']==last:
                if counts['requests']==previous[2]['requests']:
                    return None
                result=counter_delta(rows[0],previous[2],counts)
                _totals[aid]=(fingerprint,last,counts)
                return result
    _totals[aid]=(fingerprint,last,counts)
    return None


def process():
    now=int(time.time())
    with db.db() as c:
        rows=c.execute("""SELECT q.*,l.account_id,l.native_app,l.native_model,l.completion_tokens,
            l.prompt_tokens,l.cache_read_tokens,l.cache_write_tokens,l.cost_od,l.upstream_cost_od,l.price_snapshot FROM usage_receipts q
            JOIN gateway_usage_logs l ON l.id=q.log_id WHERE q.due>0 AND q.due<=?
            ORDER BY q.due LIMIT 150""",(now,)).fetchall()
    for aid in {r['account_id'] for r in rows}:
        secret=db.get_account_secret(aid) if aid else None
        items,unit,state=[],None,'account_changed'
        if secret and secret['app'] in (*db.NEWAPI_FAMILY_APPS,'sub2api'):
            until,state=_cooldown.get(aid,(0,None))
            if now>=until:
                try:
                    items,unit,state=fetch(secret)
                except Exception:
                    state='unavailable'
                if state:
                    _cooldown[aid]=(now+(300 if state in ('http_401','http_403','no_session') else 14),state)
        isolated=None
        if secret and secret['app']=='sub2api' and not items:
            try:
                isolated=sample(secret,[r for r in rows if r['account_id']==aid])
            except Exception:
                pass
        with db.db() as c:
            for row in rows:
                if row['account_id']!=aid:
                    continue
                valid=secret and secret['app']==row['native_app'] and origin(secret)==row['origin']
                result=(amount(row,items,unit) or isolated) if valid else None
                settle(c,row,result,state if valid else 'account_changed',now)


async def worker():
    while True:
        await asyncio.sleep(8)
        try:
            await asyncio.to_thread(process)
        except Exception as exc:
            logging.warning('Receipt reconciliation deferred (%s)',type(exc).__name__)

