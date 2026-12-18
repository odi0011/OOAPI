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
    if rid and meter and secret.get('app') in (*db.NEWAPI_FAMILY_APPS,'sub2api') and meter['basis'] == 'tokens':
        meter.update(request_id=rid, origin=origin(secret), reconciliation='pending')


def init():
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


def settle(c,row,result,state,now):
    snap=json.loads(row['price_snapshot'])
    meter=snap['meter']
    cost=Decimal(str(row['upstream_cost_od']))
    due=0
    if result:
        cost,receipt=result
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
        c.execute('UPDATE gateway_usage_logs SET upstream_cost_od=?,profit_od=?,price_snapshot=? WHERE id=?',
                  (float(cost),float(profit),json.dumps(snap),row['log_id']))


_cooldown={}
def process():
    now=int(time.time())
    with db.db() as c:
        rows=c.execute("""SELECT q.*,l.account_id,l.native_app,l.native_model,l.completion_tokens,
            l.cost_od,l.upstream_cost_od,l.price_snapshot FROM usage_receipts q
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
        with db.db() as c:
            for row in rows:
                if row['account_id']!=aid:
                    continue
                valid=secret and secret['app']==row['native_app'] and origin(secret)==row['origin']
                result=amount(row,items,unit) if valid else None
                settle(c,row,result,state if valid else 'account_changed',now)


async def worker():
    while True:
        await asyncio.sleep(8)
        try:
            await asyncio.to_thread(process)
        except Exception as exc:
            logging.warning('Receipt reconciliation deferred (%s)',type(exc).__name__)

