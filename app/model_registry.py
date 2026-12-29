"""Public model identifiers. Native IDs stay on the provider side of the gateway."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any


# Only collapse known equivalents. In particular, a release number, preview,
# distillation, or a different size can be a different model and price.
_FAMILIES = [
    ('DeepSeek', r'deepseek(?:-ai)?/(?:deepseek-)?|deepseek-'),
    ('OpenAI', r'gpt-|o[1-9](?:-|$)|codex-|chatgpt-|text-embedding-'),
    ('Anthropic', r'claude-'), ('Google', r'gemini-|gemma-'),
    ('智谱', r'glm-?|chatglm-|cogview-'), ('阿里云', r'qwen|qwq-|qvq-'),
    ('MiniMax', r'minimax-'), ('月之暗面', r'kimi-|moonshot-'),
    ('腾讯混元', r'hunyuan-|hy\d'), ('字节跳动', r'doubao-|seed-'),
    ('小米', r'mimo-'), ('阶跃星辰', r'step-'), ('xAI', r'grok-'),
    ('Meta', r'llama-?'), ('Mistral', r'mistral-|mixtral-|codestral-|magistral-'),
    ('Cohere', r'command-|embed-'), ('百度', r'ernie-'), ('Microsoft', r'phi-'),
    ('Amazon', r'nova-'), ('Perplexity', r'sonar-'), ('BAAI', r'bge-'),
    ('NVIDIA', r'nemotron-'), ('百川', r'baichuan-'),
    ('讯飞', r'spark-'), ('零一万物', r'yi-'), ('上海人工智能实验室', r'internlm-'),
    ('美团', r'longcat-'), ('蚂蚁', r'ling-'), ('商汤', r'sensenova-'),
]
_VENDORS = [(vendor, re.compile('^(?:' + expr + ')')) for vendor, expr in _FAMILIES]
_NAMESPACE = re.compile(r'^(?:nvidia|openai|anthropic|google|deepseek(?:-ai)?|qwen|z-ai|zhipuai|minimax|moonshotai|x-ai|xiaomi|stepfun|meta-llama|mistralai)/')
_FLASH = re.compile(r'deepseek-(?:v4(?:\.?1)?-)?flash(?:-vision-exp)?(?:-\d{4})?(?:-sg)?')
_PRO = re.compile(r'deepseek-(?:v4-)?pro(?:-\d{4})?(?:-sg)?')
_QODER = {
    'dfmodel': 'deepseek-flash', 'dmodel': 'deepseek-v4-pro', 'qmodel-38max': 'qwen3.8-max',
    'qfmodel': 'qwen3.8-flash', 'gmodel': 'glm-5.3', 'gfmodel': 'glm-5.3-flash',
    'mmodel': 'minimax-m3.1-flash', 'jmodel': 'step-5',
}
_ROUTER_TIERS = {'auto', 'ultimate', 'efficient', 'performance', 'fast', 'max-model', 'default', 'smart'}


def _key(value: str) -> str:
    key = re.sub(r'[\s_]+', '-', value.strip().lower())
    return _NAMESPACE.sub('', key, count=1)


# Exact aliases observed in provider directories. Never remove free/preview
# suffixes generically: they may identify a distinct model or channel.
_PUBLIC_ALIASES = {
    'deepseek-v4.1-flash-1214-free': 'deepseek-flash',
    'deepseek-v4-flash-official': 'deepseek-flash',
    'deepseek-v4-pro-official': 'deepseek-v4-pro',
    'glm-5.3-flash-free': 'glm-5.3-flash',
    'hy4flash-free': 'hy4flash',
    'nemotron-3-nano-omni-30b-a3b-reasoning:free': 'nemotron-3-nano-omni-30b-a3b-reasoning',
    'aws-claude-4.6-sonnet': 'claude-sonnet-4-6',
    'aws-claude-4.7-opus': 'claude-opus-4-7',
}
_DUMATE = {
    'glm-54': 'glm-5.4', 'glm-53': 'glm-5.3', 'glm-53-flash': 'glm-5.3-flash',
    'kimi-k31': 'kimi-k3.1', 'qwen38-flash': 'qwen3.8-flash',
    'doubao-seed-2-0-pro': 'doubao-seed-2.0-pro',
}


def channel(app: str, native: str) -> dict[str, Any]:
    key = _key(native)
    return {
        'free_variant': key.endswith(('-free', ':free')),
        'region': 'SG' if key.endswith('-sg') else ('intl' if app.endswith(('_global','_ai')) else ''),
        'version': re.sub(r'(-free|:free|-sg|-official)$', '', key),
    }


@lru_cache(maxsize=8192)
def canonical(model: str, app: str = '', name: str = '') -> str:
    native = model.strip()
    key = _key(native)
    if key in _PUBLIC_ALIASES:
        return _PUBLIC_ALIASES[key]
    if app == 'dumate' and key in _DUMATE:
        return _DUMATE[key]
    if key in _ROUTER_TIERS:
        return native
    if app in ('qoder', 'qoder_global'):
        # In particular, *_latest must follow the label in the live directory.
        label = _key(name)
        if label and any(regex.match(label) for _, regex in _VENDORS):
            key = label
        else:
            key = _QODER.get(key, key)
    if app in ('trae', 'trae_global') and key == 'seed-m8' and _key(name) == 'doubao-1.5-pro':
        key = 'doubao-1.5-pro'
    if app in ('workbuddy', 'codebuddy_ai', 'workbuddy_ai') and key == 'kimi-k3-1' and _key(name) == 'kimi-k3':
        key = 'kimi-k3'
    if _FLASH.fullmatch(key):
        return 'deepseek-flash'
    if _PRO.fullmatch(key):
        return 'deepseek-v4-pro'
    if key.startswith('deepseek-'):
        return key
    if key.startswith('minimax-m'):
        rest = re.sub(r'-(flash|highspeed)(?=-|$)', lambda m: '-' + m.group(1).capitalize(), key[len('minimax-m'):])
        return 'MiniMax-M' + rest
    if re.fullmatch(r'claude-(?:opus|sonnet|haiku)-\d+\.\d+', key):
        return key.replace('.', '-')
    if re.fullmatch(r'(?:glm-?|qwen-?)\d+(?:\.\d+)?(?:-[a-z0-9]+)*', key):
        return re.sub(r'^glm(\d)', r'glm-\1', key)
    if any(regex.match(key) for _, regex in _VENDORS):
        return key
    return native


def is_tier(model: str) -> bool:
    return _key(model) in _ROUTER_TIERS


def vendor(model: str) -> str:
    key = _key(model)
    if key == 'dot':
        return 'OpenAI'
    return next((name for name, regex in _VENDORS if regex.match(key)), '')


def public_routes(routes: dict[str, str]) -> dict[str, str]:
    # Explicit routes only expose the administrator's public IDs.
    return {canonical(mid).lower(): native for mid, native in routes.items()}


def catalog(app: str, rows: list[dict[str, Any]], routes: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Merge aliases using the cheapest known multiplier, including zero, while keeping ordered variants."""
    index = {m['id']: m for m in rows if m.get('id')}
    pairs = routes.items() if routes else (
        (canonical(native, app, str(m.get('name') or '')), native)
        for native, m in index.items() if not is_tier(native)
    )
    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for public, native in pairs:
        public = canonical(public)
        meta = index.get(native, {})
        mult = meta.get('multiplier')
        rank = (mult if isinstance(mult, (int, float)) else float('inf'), native != public, native)
        entry = {**meta, 'id': public, 'name': public, '_native': native, '_channel': channel(app, native), '_rank': rank}
        by_native = grouped.setdefault(public, {})
        if native not in by_native or rank < by_native[native]['_rank']:
            by_native[native] = entry
    out = {}
    for public, by_native in grouped.items():
        ordered = sorted(by_native.values(), key=lambda item: item['_rank'])
        best = dict(ordered[0])
        best['_variants'] = ordered
        out[public] = best
    return out


def directory(accounts: list[dict[str, Any]], cached: dict[int, list[dict[str, Any]]],
              routes: dict[int, dict[str, str]] | None = None) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    routes = routes or {}

    def add(account: dict[str, Any], public: str, native: str, meta: dict[str, Any] | None) -> None:
        meta = meta or {}
        entry = out.setdefault(public, {
            'model_id': public, 'vendor': vendor(public) or account['app'],
            'capability': capability(public), 'aliases': [],
        })
        if any(a['account_id'] == account['id'] and a['native_id'] == native for a in entry['aliases']):
            return
        entry['aliases'].append({
            'account_id': account['id'], 'account_name': account['name'], 'app': account['app'],
            'native_id': native, 'context_length': meta.get('context_length'), 'max_output': meta.get('max_output_tokens'), **channel(account['app'],native), 'display_name': meta.get('name') or native,
            'multiplier': meta.get('multiplier'), 'capability': meta.get('wb_reasoning') or capability(public, account['app']),
        })

    for account in accounts:
        aid = int(account['id'])
        rows = [row for row in cached.get(aid, []) if isinstance(row, dict) and row.get('id')]
        by_native = {str(row['id']).strip(): row for row in rows if str(row['id']).strip()}
        route_map = routes.get(aid) or {}
        routed = {str(native).strip() for native in route_map.values() if str(native).strip()}
        for native, row in by_native.items():
            if is_tier(native) or native in routed or (account['app'] == 'openai' and route_map):
                continue
            public = canonical(native, account['app'], str(row.get('name') or ''))
            add(account, public, native, row)
        for public_key, native in route_map.items():
            native = str(native or '').strip()
            if not native or is_tier(native) or (account['app'] == 'openai' and native not in by_native):
                continue
            add(account, canonical(str(public_key)), native, by_native.get(native))
    for entry in out.values():
        entry['aliases'].sort(key=lambda a: (a['app'], a['account_id'], a['native_id']))
    return sorted(out.values(), key=lambda e: (e['vendor'], e['model_id']))


_DEEPSEEK = 'https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/'
_ZAI = 'https://docs.z.ai/guides/capabilities/thinking'
_QODER_DOC = 'https://docs.qoder.com/cli/model'
_MINIMAX = 'https://platform.minimax.io/docs/guides/text-generation'


def capability(mid: str, app: str = '') -> dict[str, Any]:
    key = canonical(mid, app).lower()
    if key in ('deepseek-flash', 'deepseek-v4-pro'):
        if app in ('qoder', 'qoder_global'):
            levels = ['high', 'max'] if key.endswith('pro') else ['low', 'high', 'max']
            return {'levels': levels, 'switch': True, 'source': _QODER_DOC}
        return {'levels': ['low', 'high', 'max'], 'switch': True, 'default': 'high', 'source': _DEEPSEEK}
    if key in ('glm-5.4', 'glm-5.3', 'glm-5.3-flash'):
        return {'levels': ['low', 'high', 'max'], 'switch': False, 'default': 'max', 'source': _ZAI}
    if key == 'glm-5.2':
        return {'levels': ['high', 'max'], 'switch': True, 'default': 'max', 'source': _ZAI}
    if app in ('qoder', 'qoder_global') and key == 'qwen3.8-max':
        return {'levels': ['low', 'medium', 'xhigh'], 'switch': True, 'source': _QODER_DOC}
    if app in ('qoder', 'qoder_global') and key == 'kimi-k3':
        return {'levels': ['low', 'high', 'max'], 'source': _QODER_DOC}
    if key in ('minimax-m4', 'minimax-m4-highspeed', 'minimax-m3.1-flash'):
        return {'switch': False, 'default': 'max', 'source': _MINIMAX}
    return {}


_KNOWN_EFFORTS = frozenset(('minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'adaptive', 'auto'))


def reasoning_options(mid: str, body: dict[str, Any], *, smart_adapt: bool = False) -> dict[str, Any]:
    options = {}
    thinking = body.get('thinking')
    effort = body.get('reasoning_effort')
    for section in ('reasoning', 'output_config'):
        value = body.get(section)
        if effort is None and isinstance(value, dict):
            effort = value.get('effort')
    if thinking is not None:
        if not isinstance(thinking, dict) or thinking.get('type') not in ('enabled', 'disabled', 'adaptive'):
            raise ValueError('thinking 应为 {"type":"enabled"|"disabled"|"adaptive"}')
        options['thinking'] = {'type': 'enabled' if thinking['type']=='adaptive' else thinking['type']}
    model = canonical(mid).lower()
    caps = capability(model)
    if effort is not None:
        if not isinstance(effort, str):
            raise ValueError('思考档位必须是字符串')
        level = effort.strip().lower()
        if model in ('deepseek-flash', 'deepseek-v4-pro'):
            aliases = {'minimal': 'low', 'medium': 'high', 'xhigh': 'high', 'ultra': 'max'}
            if level == 'none':
                options.pop('reasoning_effort', None)
                options['thinking'] = {'type': 'disabled'}
                level = None
            elif level in aliases:
                level = aliases[level]
        elif smart_adapt and level == 'none':
            options.pop('reasoning_effort', None)
            options['thinking'] = {'type': 'disabled'}
            level = None
        if level is not None:
            if caps.get('levels') and level not in caps['levels']:
                if not smart_adapt or level not in _KNOWN_EFFORTS:
                    raise ValueError(f"{model} 的思考档位支持 {' / '.join(caps['levels'])}")
            options['reasoning_effort'] = level
    if options.get('thinking', {}).get('type') == 'disabled':
        if caps.get('switch') is False and not smart_adapt:
            raise ValueError(f'{model} 不支持关闭思考')
        options.pop('reasoning_effort', None)
    return options
