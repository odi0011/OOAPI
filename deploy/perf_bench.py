#!/usr/bin/env python3
"""Local API performance benchmark on a throwaway SQLite database.

The benchmark seeds a temporary database (default: 50,000 gateway usage logs
across multiple users/accounts/groups) and drives the real FastAPI app through
a local uvicorn server with concurrent httpx clients.  The only mocked piece is
the IDE upstream stream used by the non-streaming gateway call, so the measured
gateway latency covers local auth, routing, quota/budget reservation, billing,
settlement and logging overhead.

Typical usage:
    .venv/bin/python deploy/perf_bench.py
    .venv/bin/python deploy/perf_bench.py --concurrency 8 --requests 80 --json

Safety: the script only writes inside a temporary directory and removes it on
exit.  It never reads deployment secrets or touches a production database.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Keep timing deterministic: the production slow-query wrapper is optional and
# the benchmark measures the raw local path explicitly.
os.environ["ODAI_SLOW_QUERY_MS"] = "0"

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from app import (  # noqa: E402
    auth,
    chat,
    db,
    gateway_api,
    gateway_db,
    gateway_router,
    main as app_main,
    notices,
    platform_db,
    pricing,
    sharing,
)


# ---------------------------------------------------------------------------
# SQLite lock/busy instrumentation
# ---------------------------------------------------------------------------

_DB_STATS_LOCK = threading.Lock()
_DB_STATS = {"queries": 0, "busy_errors": 0}


def _reset_db_stats() -> None:
    with _DB_STATS_LOCK:
        _DB_STATS["queries"] = 0
        _DB_STATS["busy_errors"] = 0


def _db_stats() -> dict[str, int]:
    with _DB_STATS_LOCK:
        return dict(_DB_STATS)


def _record_query(count: int = 1) -> None:
    with _DB_STATS_LOCK:
        _DB_STATS["queries"] += count


def _record_db_error(exc: BaseException) -> None:
    message = str(exc).lower()
    if "locked" in message or "busy" in message:
        with _DB_STATS_LOCK:
            _DB_STATS["busy_errors"] += 1


class _CountingCursor(sqlite3.Cursor):
    def __init__(self, connection):
        super().__init__(connection)
        self.row_factory = connection.row_factory

    def execute(self, *args, **kwargs):
        _record_query()
        try:
            return super().execute(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            _record_db_error(exc)
            raise

    def executemany(self, *args, **kwargs):
        _record_query()
        try:
            return super().executemany(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            _record_db_error(exc)
            raise

    def executescript(self, *args, **kwargs):
        _record_query()
        try:
            return super().executescript(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            _record_db_error(exc)
            raise


class _CountingConnection(sqlite3.Connection):
    def cursor(self, factory=None):
        if factory is None:
            return _CountingCursor(self)
        return super().cursor(factory)

    def execute(self, *args, **kwargs):
        return _CountingCursor(self).execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return _CountingCursor(self).executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        return _CountingCursor(self).executescript(*args, **kwargs)


def _install_db_counters() -> None:
    if getattr(db, "_perf_counter_patched", False):
        return

    def counted_connect(database, *args, **kwargs):
        kwargs.pop("factory", None)
        return sqlite3.connect(database, *args, factory=_CountingConnection, **kwargs)

    db.sqlite_connect = counted_connect
    db._perf_counter_patched = True  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Seed data
# ---------------------------------------------------------------------------


def _seed_database(
    root: Path,
    *,
    logs_count: int,
    users_count: int,
    accounts_count: int,
    audit_count: int,
) -> dict[str, Any]:
    users_count = max(4, users_count)
    accounts_count = max(12, accounts_count)
    db.DATA_DIR = root
    db.DB_PATH = root / "panel.db"
    db.init_db()
    notices.init()
    gateway_db.ensure_tables()
    platform_db.ensure_tables()
    db.save_settings({
        "gateway": {
            "enabled": True,
            "max_failover_attempts": 3,
            "request_timeout_sec": 120,
            "circuit_breaker_threshold": 3,
            "circuit_breaker_cooldown_sec": 60,
        },
    })
    gateway_db.upsert_model_price_override(
        "deepseek-flash", {"input_per_m": 500, "output_per_m": 500}
    )

    now_cn = db.now_cn()
    now = now_cn.strftime("%Y-%m-%d %H:%M:%S")
    today = now_cn.strftime("%Y-%m-%d")
    viewer_ids: list[int] = []
    admin_id = 1
    consumer_id = 3

    with db.db() as conn:
        conn.execute(
            "INSERT INTO users(id,username,role,permissions,password_hash,created_at,updated_at,balance_od) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (admin_id, "perf-admin", "superadmin", json.dumps(list(auth.ALL_PERMISSIONS)),
             "", now, now, 100000.0),
        )
        for uid in range(2, users_count + 1):
            viewer_ids.append(uid)
            conn.execute(
                "INSERT INTO users(id,username,role,permissions,password_hash,created_at,updated_at,balance_od) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (uid, f"perf-user-{uid:02d}", "viewer",
                 json.dumps(["accounts:read", "keys:manage"]), "", now, now, 100000.0),
            )

        apps = ("workbuddy_ai", "workbuddy", "codebuddy_ai", "trae", "qoder")
        account_ids: list[int] = []
        gateway_account_ids: list[int] = []
        for idx in range(accounts_count):
            app = "workbuddy_ai" if idx < 10 else apps[idx % len(apps)]
            owner = viewer_ids[idx % len(viewer_ids)]
            name = f"perf-{app}-{idx:03d}"
            credential = json.dumps({"token": f"perf-token-{idx}"})
            profile = json.dumps({
                "uid": f"perf-uid-{idx}",
                "email": f"perf{idx}@example.test",
                "nickname": f"Perf {idx}",
            })
            pending_by = None
            if idx >= 10 and idx % 11 == 3:
                pending_by = owner
            cur = conn.execute(
                """INSERT INTO accounts(
                       app, name, credential, profile, enabled_checkin, enabled_test,
                       created_at, updated_at, pending_by, rules
                   ) VALUES(?,?,?,?,1,1,?,?,?, '{}')""",
                (app, name, credential, profile, now, now, pending_by),
            )
            aid = int(cur.lastrowid)
            account_ids.append(aid)
            if idx < 10:
                gateway_account_ids.append(aid)
            shared = 0 if idx >= 10 and idx % 13 == 0 else 1
            stopped = 1 if idx >= 10 and idx % 17 == 5 else 0
            paused = 1 if idx >= 10 and idx % 19 == 7 else 0
            conn.execute(
                """INSERT INTO hosting(
                       aid, owner, shared, requested, stopped, paused, percent,
                       total, calls, tokens, images
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (aid, owner, shared, None, stopped, paused, 80, 1000, 0, 0, 0),
            )
            if stopped:
                state = "suspended"
            elif paused:
                state = "paused"
            elif idx >= 10 and idx % 11 == 0:
                state = "degraded"
            elif pending_by is not None:
                state = "pending"
            else:
                state = "active"
            budget_kind = "percent" if idx % 4 == 0 else "od"
            budget_value = 40 if budget_kind == "percent" else 10000
            conn.execute(
                """INSERT INTO hosting_accounts(
                       aid, owner, state, daily_budget_kind, daily_budget_value,
                       concurrency_limit, allow_self_use, image_daily_limit,
                       submitted_at, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (aid, owner, state, budget_kind, budget_value,
                 100, 1, 50, now, now, now),
            )
            conn.execute(
                """INSERT INTO hosting_daily_usage(aid, day, used_od, calls, tokens, images)
                   VALUES(?,?,?,?,?,?)""",
                (aid, today, round(5 + (idx % 20), 4), 10 + idx, 1000 * (idx + 1), 0),
            )
            if budget_kind == "percent":
                conn.execute(
                    """INSERT INTO hosting_quota_snapshots(
                           aid, captured_at, kind, amount, unit, raw_json
                       ) VALUES(?,?,?,?,?,?)""",
                    (aid, now, "amount", 1000.0, "积分", json.dumps({"kind": "amount", "amount": 1000.0})),
                )
            if state == "degraded":
                conn.execute(
                    """INSERT INTO hosting_transitions(
                           aid, from_state, to_state, actor, reason, created_at
                       ) VALUES(?,?,?,?,?,?)""",
                    (aid, "active", "degraded", "system", "upstream probe failed", now),
                )
            if idx % 5 == 0:
                conn.execute(
                    """INSERT INTO hosting_prechecks(aid, checked_at, passed, detail_json)
                       VALUES(?,?,?,?)""",
                    (aid, now, 1, json.dumps({"checks": {"credential": {"passed": True}}})),
                )

    # Groups: one heavy group backing the gateway benchmark, plus additional
    # groups so the seed resembles a multi-group deployment.
    group_ids: list[int] = []
    main_group = gateway_db.create_group({
        "name": "perf-gateway-group",
        "description": "benchmark group",
        "visibility": "public",
        "strategy": "smart",
        "allowed_models": ["deepseek-flash"],
        "members": [
            {
                "account_id": aid,
                "enabled": True,
                "weight": 100,
                "priority": 0,
                "model_routes": {"deepseek-flash": "deepseek-v4.1-flash"},
            }
            for aid in gateway_account_ids
        ],
    })
    group_ids.append(main_group["id"])
    for idx in range(3):
        payload: dict[str, Any] = {
            "name": f"perf-extra-group-{idx + 1}",
            "description": "extra seed group",
            "visibility": "public",
            "strategy": "smart",
        }
        if idx == 0:
            extra_members = [
                aid for idx2, aid in enumerate(account_ids)
                if idx2 >= 10 and idx2 % 11 != 3 and idx2 % 17 != 5 and idx2 % 19 != 7
            ][:10]
            payload["members"] = [
                {"account_id": aid, "enabled": True, "weight": 100, "priority": 0}
                for aid in extra_members
            ]
        group_ids.append(gateway_db.create_group(payload)["id"])

    key_item, raw_key = gateway_db.create_gateway_key(
        consumer_id,
        {
            "group_id": group_ids[0],
            "name": "perf-key",
            "rpm_limit": 100000,
            "smart_adapt": False,
        },
    )
    key_id = int(key_item["id"])

    # 50k usage logs spread over the last ~45 days, cycling through users,
    # accounts and groups so daily/weekly/user/group scans exercise real indexes.
    total_seconds = 45 * 86400
    step = total_seconds / max(1, logs_count)
    base_dt = now_cn - timedelta(seconds=total_seconds)
    models = [
        "deepseek-flash", "deepseek-v4.1-flash", "gpt-4o-mini", "gpt-4.1",
        "claude-sonnet-4", "qwen3-coder", "gemini-2.5-flash",
    ]
    log_rows = []
    for i in range(logs_count):
        account_id = account_ids[i % accounts_count]
        group_id = group_ids[0] if (i % accounts_count) < 10 else group_ids[1 + (i % 3)]
        user_id = viewer_ids[i % len(viewer_ids)]
        log_key_id = key_id if user_id == consumer_id else 1000 + user_id
        created = (base_dt + timedelta(seconds=i * step)).strftime("%Y-%m-%d %H:%M:%S")
        status = 429 if i % 97 == 0 else 500 if i % 149 == 0 else 200
        model = models[i % len(models)]
        username = f"perf-user-{user_id:02d}"
        archive = json.dumps({
            "username": username,
            "avatar": "",
            "group_name": "perf-gateway-group" if group_id == group_ids[0] else f"perf-extra-group-{group_id - 1}",
            "account_name": f"perf-account-{account_id}",
            "key_name": "perf-key",
            "key_prefix": "sk-od-perf...",
            "user": username,
            "native_label": "workbuddy",
        }, ensure_ascii=False)
        snapshot = json.dumps({
            "version": 2,
            "factor": 1,
            "meter": {"known": True},
        })
        log_rows.append((
            f"perf-req-{i}",
            log_key_id,
            user_id,
            group_id,
            account_id,
            "openai",
            model,
            200 + (i % 400),
            50 + (i % 150),
            i % 20,
            0,
            round(0.001 + (i % 100) * 0.0001, 8),
            round(0.0005 + (i % 100) * 0.00005, 8),
            round(0.0005 + (i % 100) * 0.00005, 8),
            "optimal",
            "standard",
            100 + (i % 900),
            40 + (i % 300),
            status,
            "" if status == 200 else "synthetic benchmark failure",
            "127.0.0.1",
            created,
            "/v1/chat/completions",
            0,
            "",
            model,
            "workbuddy_ai",
            snapshot,
            archive,
        ))
    with db.db() as conn:
        conn.executemany(
            """INSERT INTO gateway_usage_logs(
                   request_id, key_id, user_id, group_id, account_id, protocol, model,
                   prompt_tokens, completion_tokens, cache_read_tokens, cache_write_tokens,
                   cost_od, upstream_cost_od, profit_od, pricing_source, billing_mode,
                   latency_ms, ttft_ms, status_code, error, client_ip, created_at,
                   endpoint, is_stream, reasoning_effort, native_model, native_app,
                   price_snapshot, archive_json
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            log_rows,
        )
        audit_rows = []
        audit_users = [admin_id] + viewer_ids
        for i in range(audit_count):
            uid = audit_users[i % len(audit_users)]
            cat = ("auth", "access", "redeem", "mutate", "usage")[i % 5]
            created = (
                base_dt + timedelta(seconds=i * (total_seconds / max(1, audit_count)))
            ).strftime("%Y-%m-%d %H:%M:%S")
            audit_rows.append((
                uid,
                f"perf-user-{uid:02d}",
                cat,
                "benchmark event",
                "account",
                str(account_ids[i % accounts_count]),
                f"synthetic audit row {i}",
                json.dumps({"index": i}),
                "127.0.0.1",
                created,
                '{"avatar":""}',
            ))
        conn.executemany(
            """INSERT INTO audit_logs(
                   user_id, username, category, action, target_type, target_id,
                   summary, details_json, ip, created_at, archive_json
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            audit_rows,
        )
    # Start load generation from a steady-state WAL, not the bulk-seed WAL.
    with db.db() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    admin_token = auth.create_session(admin_id)
    viewer_token = auth.create_session(consumer_id)
    return {
        "admin_token": admin_token,
        "viewer_token": viewer_token,
        "gateway_key": raw_key,
        "key_id": key_id,
        "group_id": group_ids[0],
        "users": users_count,
        "accounts": accounts_count,
        "usage_logs": logs_count,
        "audit_logs": audit_count,
        "groups": len(group_ids),
    }


# ---------------------------------------------------------------------------
# Mock upstream + server helpers
# ---------------------------------------------------------------------------


async def _fake_upstream_stream(account_id: int, req):
    yield {"type": "delta", "text": "benchmark ok"}
    yield {"type": "finish", "reason": "stop"}
    yield {
        "type": "usage",
        "usage": {
            "prompt_tokens": 24,
            "completion_tokens": 12,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
        },
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LocalServer:
    def __init__(self) -> None:
        self.port = _free_port()
        config = uvicorn.Config(
            app_main.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
            lifespan="off",
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(
            target=self.server.run, name="perf-bench-uvicorn", daemon=True
        )

    def __enter__(self) -> "_LocalServer":
        self.thread.start()
        deadline = time.time() + 15.0
        while not self.server.started:
            if not self.thread.is_alive():
                raise RuntimeError("uvicorn server exited before startup")
            if time.time() > deadline:
                raise RuntimeError("uvicorn server startup timed out")
            time.sleep(0.01)
        return self

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10.0)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return ordered[low] * (1.0 - frac) + ordered[high] * frac


async def _run_phase(
    client: httpx.AsyncClient,
    *,
    method: str,
    path: str,
    headers: dict[str, str] | None,
    json_body: dict[str, Any] | None,
    concurrency: int,
    total: int,
    timeout: float,
) -> dict[str, Any]:
    errors = 0
    error_samples: list[str] = []
    bytes_total = 0
    statuses: dict[str, int] = {}

    base = total // concurrency
    extra = total % concurrency
    counts = [base + (1 if i < extra else 0) for i in range(concurrency)]
    started = time.perf_counter()
    results = await asyncio.gather(*[
        _worker_collect(
            client, worker_index, count, method, path, headers, json_body, timeout
        )
        for worker_index, count in enumerate(counts) if count
    ])
    elapsed = time.perf_counter() - started
    latencies_ms: list[float] = []
    for local_lat, local_errors, local_samples, local_bytes, local_statuses in results:
        latencies_ms.extend(local_lat)
        errors += local_errors
        error_samples.extend(local_samples)
        bytes_total += local_bytes
        for status, count in local_statuses.items():
            statuses[status] = statuses.get(status, 0) + count
    return {
        "latencies_ms": latencies_ms,
        "elapsed_sec": elapsed,
        "errors": errors,
        "error_samples": error_samples[:3],
        "statuses": statuses,
        "bytes_total": bytes_total,
    }


async def _worker_collect(
    client: httpx.AsyncClient,
    worker_index: int,
    count: int,
    method: str,
    path: str,
    headers: dict[str, str] | None,
    json_body: dict[str, Any] | None,
    timeout: float,
):
    latencies: list[float] = []
    errors = 0
    error_samples: list[str] = []
    bytes_total = 0
    statuses: dict[str, int] = {}
    for _ in range(count):
        started = time.perf_counter()
        try:
            response = await client.request(
                method, path, headers=headers, json=json_body, timeout=timeout
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            latencies.append(elapsed_ms)
            status = str(response.status_code)
            statuses[status] = statuses.get(status, 0) + 1
            bytes_total += len(response.content)
            if response.status_code >= 400:
                errors += 1
                if len(error_samples) < 3:
                    error_samples.append(
                        f"{response.status_code}: {response.text[:180]}"
                    )
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            latencies.append(elapsed_ms)
            errors += 1
            if len(error_samples) < 3:
                error_samples.append(f"{type(exc).__name__}: {exc}")
    return latencies, errors, error_samples, bytes_total, statuses


async def _benchmark_endpoint(
    *,
    base_url: str,
    name: str,
    method: str,
    path: str,
    headers: dict[str, str] | None,
    json_body: dict[str, Any] | None,
    concurrency: int,
    requests: int,
    warmup: int,
) -> dict[str, Any]:
    limits = httpx.Limits(
        max_connections=concurrency + 2,
        max_keepalive_connections=concurrency + 2,
    )
    async with httpx.AsyncClient(
        base_url=base_url, limits=limits, timeout=120.0, trust_env=False
    ) as client:
        for _ in range(max(0, warmup)):
            response = await client.request(method, path, headers=headers, json=json_body)
            if response.status_code >= 400:
                raise RuntimeError(
                    f"warmup failed for {name}: {response.status_code} {response.text[:300]}"
                )
        _reset_db_stats()
        phase = await _run_phase(
            client,
            method=method,
            path=path,
            headers=headers,
            json_body=json_body,
            concurrency=concurrency,
            total=requests,
            timeout=120.0,
        )
        db_stats = _db_stats()
    latencies = phase["latencies_ms"]
    elapsed = max(phase["elapsed_sec"], 1e-9)
    return {
        "name": name,
        "requests": requests,
        "concurrency": concurrency,
        "elapsed_sec": round(elapsed, 4),
        "rps": round(requests / elapsed, 2),
        "p50_ms": round(_percentile(latencies, 0.50), 2),
        "p95_ms": round(_percentile(latencies, 0.95), 2),
        "p99_ms": round(_percentile(latencies, 0.99), 2),
        "max_ms": round(max(latencies) if latencies else 0.0, 2),
        "error_rate": round(phase["errors"] / max(1, requests), 4),
        "errors": phase["errors"],
        "error_samples": phase["error_samples"],
        "statuses": phase["statuses"],
        "avg_bytes": round(phase["bytes_total"] / max(1, requests), 1),
        "db_queries": db_stats["queries"],
        "db_busy_or_locked": db_stats["busy_errors"],
        "db_queries_per_request": round(db_stats["queries"] / max(1, requests), 2),
    }


def _endpoint_specs(seed: dict[str, Any]) -> list[dict[str, Any]]:
    admin_headers = {"Authorization": f"Bearer {seed['admin_token']}"}
    viewer_headers = {"Authorization": f"Bearer {seed['viewer_token']}"}
    gateway_headers = {"Authorization": f"Bearer {seed['gateway_key']}"}
    return [
        {
            "key": "index",
            "name": "GET /",
            "method": "GET",
            "path": "/",
            "headers": None,
            "json": None,
        },
        {
            "key": "overview",
            "name": "GET /api/overview",
            "method": "GET",
            "path": "/api/overview",
            "headers": viewer_headers,
            "json": None,
        },
        {
            "key": "hosting",
            "name": "GET /api/hosting?manage=1",
            "method": "GET",
            "path": "/api/hosting?manage=1",
            "headers": admin_headers,
            "json": None,
        },
        {
            "key": "logs",
            "name": "GET /api/logs/my",
            "method": "GET",
            "path": "/api/logs/my",
            "headers": viewer_headers,
            "json": None,
        },
        {
            "key": "gateway",
            "name": "POST /v1/chat/completions (mock upstream)",
            "method": "POST",
            "path": "/v1/chat/completions",
            "headers": gateway_headers,
            "json": {
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "benchmark ping"}],
                "stream": False,
            },
        },
    ]


def _print_report(results: list[dict[str, Any]], seed: dict[str, Any], args) -> None:
    print("ODAI local performance benchmark")
    print(
        "seed: "
        f"users={seed['users']} accounts={seed['accounts']} groups={seed['groups']} "
        f"usage_logs={seed['usage_logs']} audit_logs={seed['audit_logs']}"
    )
    print(
        f"load: concurrency={args.concurrency} requests/endpoint={args.requests} "
        f"warmup={args.warmup} transport=local uvicorn+httpx"
    )
    print()
    header = (
        f"{'endpoint':<42} {'p50':>8} {'p95':>8} {'p99':>8} {'max':>8} "
        f"{'rps':>8} {'err':>6} {'q/req':>7} {'busy':>5} {'avgKB':>7}"
    )
    print(header)
    print("-" * len(header))
    for item in results:
        print(
            f"{item['name']:<42} "
            f"{item['p50_ms']:>7.2f}m {item['p95_ms']:>7.2f}m {item['p99_ms']:>7.2f}m "
            f"{item['max_ms']:>7.2f}m "
            f"{item['rps']:>8.1f} {item['error_rate'] * 100:>5.2f}% "
            f"{item['db_queries_per_request']:>7.2f} {item['db_busy_or_locked']:>5} "
            f"{item['avg_bytes'] / 1024:>7.1f}"
        )
    if any(item["error_samples"] for item in results):
        print()
        for item in results:
            if item["error_samples"]:
                print(f"errors [{item['name']}]: {item['error_samples']}")


async def _async_main(args, seed: dict[str, Any]) -> list[dict[str, Any]]:
    specs = _endpoint_specs(seed)
    selected = set(args.endpoints.split(",")) if args.endpoints else None
    results: list[dict[str, Any]] = []
    with _LocalServer() as server:
        base_url = f"http://127.0.0.1:{server.port}"
        for spec in specs:
            if selected and spec["key"] not in selected:
                continue
            result = await _benchmark_endpoint(
                base_url=base_url,
                name=spec["name"],
                method=spec["method"],
                path=spec["path"],
                headers=spec["headers"],
                json_body=spec["json"],
                concurrency=args.concurrency,
                requests=args.requests,
                warmup=args.warmup,
            )
            results.append(result)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--requests", type=int, default=60, help="requests per endpoint")
    parser.add_argument("--warmup", type=int, default=3, help="warmup requests per endpoint")
    parser.add_argument("--seed-logs", type=int, default=50_000)
    parser.add_argument("--seed-users", type=int, default=30)
    parser.add_argument("--seed-accounts", type=int, default=60)
    parser.add_argument("--seed-audit", type=int, default=3_000)
    parser.add_argument(
        "--endpoints",
        default="",
        help="comma-separated keys: index,overview,hosting,logs,gateway",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    parser.add_argument("--json-out", default="", help="also write JSON results to this file")
    parser.add_argument("--keep-db", action="store_true", help="keep the temp DB and print its path")
    args = parser.parse_args(argv)
    args.concurrency = max(1, args.concurrency)
    args.requests = max(1, args.requests)
    args.seed_logs = max(1, args.seed_logs)

    _install_db_counters()
    original_upstream = gateway_api._stream_ide_bridge
    gateway_api._stream_ide_bridge = _fake_upstream_stream
    temp_dir = None
    try:
        if args.keep_db:
            root = Path(tempfile.mkdtemp(prefix="odai-perf-"))
        else:
            temp_dir = tempfile.TemporaryDirectory(prefix="odai-perf-")
            root = Path(temp_dir.name)
        seed = _seed_database(
            root,
            logs_count=args.seed_logs,
            users_count=args.seed_users,
            accounts_count=args.seed_accounts,
            audit_count=args.seed_audit,
        )
        if args.keep_db:
            print(f"temporary DB: {root / 'panel.db'}", file=sys.stderr)
        results = asyncio.run(_async_main(args, seed))
        if not args.json:
            _print_report(results, seed, args)
        payload = {
            "seed": {
                "users": seed["users"],
                "accounts": seed["accounts"],
                "groups": seed["groups"],
                "usage_logs": seed["usage_logs"],
                "audit_logs": seed["audit_logs"],
            },
            "config": {
                "concurrency": args.concurrency,
                "requests": args.requests,
                "warmup": args.warmup,
                "transport": "local uvicorn+httpx",
            },
            "results": results,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
        gateway_api._stream_ide_bridge = original_upstream
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
