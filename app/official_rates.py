"""DeepSeek list prices in USD/1M. https://api-docs.deepseek.com/quick_start/pricing/
2026 and 2027 State Council holiday schedules. Update before 2028.
"""
from datetime import datetime, timezone, timedelta

CN = timezone(timedelta(hours=8))
HOLIDAYS = {
    2026: [(101,103),(215,223),(404,406),(501,505),(619,621),(925,927),(1001,1007)],
    2027: [(101,103),(205,213),(403,405),(501,505),(609,609),(915,915),(1001,1007)],
}
# cache hit, miss, output, current official revision
BASE = {
    'deepseek-flash': (0.003, 0.15, 0.60, 'DeepSeek-V4.1-Flash-1214'),
    'deepseek-v4-pro': (0.022, 0.66, 1.98, 'DeepSeek-V4-Pro-0813'),
}


def peak(timestamp=None):
    dt = datetime.now(CN) if timestamp is None else datetime.fromtimestamp(timestamp, CN)
    day = dt.month * 100 + dt.day
    return (dt.weekday() < 5 and (9 <= dt.hour < 12 or 14 <= dt.hour < 18)
            and not any(lo <= day <= hi for lo, hi in HOLIDAYS.get(dt.year, ())))


def official(mid, timestamp=None):
    read, inp, out, version = BASE[mid]
    n = 2 if peak(timestamp) else 1
    return dict(model_id=mid, provider='DeepSeek', source='deepseek',
                input_per_m=inp*n, output_per_m=out*n, cache_read_per_m=read*n,
                cache_write_per_m=0, rate_band='peak' if n==2 else 'off_peak',
                reference_version=version)


def current(row, timestamp=None):
    if row.get('is_override') or row.get('model_id') not in BASE:
        return row
    return {**row, **official(row['model_id'], timestamp)}
