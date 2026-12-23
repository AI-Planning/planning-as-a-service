"""Usage dashboard for planning-as-a-service: /stats (page) and /stats/data (JSON).

Reads meta_basic, where celery-queue/tasks.py logs every task and
celery-queue/analytics.py fills in `outcome`. Protected by HTTP basic auth
taken from STATS_BASIC_AUTH ("user:password"); disabled when that is unset.
"""
import datetime
import functools
import hmac
import os
import threading
import time

from flask import Blueprint, Response, jsonify, request, send_file
from sqlalchemy import create_engine, text

stats_bp = Blueprint("stats", __name__)

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "stats.html")

# Outcome groups shown in charts, in stacking order. Raw outcomes come from analytics.py.
GROUPS = [
    ("plan_found", "Plan found", ("plan_found",)),
    ("no_plan", "No plan", ("no_plan", "unsolvable")),
    ("input_error", "Input error", ("input_error",)),
    ("timeout", "Timeout", ("timeout",)),
    ("failure", "Failure", ("crash", "infra_error", "error")),
]
GROUP_OF = {raw: key for key, _, raws in GROUPS for raw in raws}
RAW_OUTCOMES = ["plan_found", "unsolvable", "no_plan", "input_error", "timeout",
                "crash", "infra_error", "error", "validation", "unknown", "pending"]

RANGES = {
    "24h": (datetime.timedelta(hours=24), "hour"),
    "7d": (datetime.timedelta(days=7), "day"),
    "30d": (datetime.timedelta(days=30), "day"),
    "90d": (datetime.timedelta(days=90), "day"),
}
RANGE_TTL, ALLTIME_TTL = 60, 900  # seconds

_engine = None
_cache = {}
_lock = threading.Lock()


def engine():
    global _engine
    if _engine is None:
        user = os.environ.get("MYSQL_USER", "user")
        password = os.environ.get("MYSQL_PASSWORD", "")
        host = os.environ.get("MYSQL_HOST", "mysql")
        _engine = create_engine(f"mysql://{user}:{password}@{host}:3306/db", pool_recycle=600, pool_size=2)
    return _engine


def requires_auth(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        expected = os.environ.get("STATS_BASIC_AUTH", "")
        if ":" not in expected:
            return Response("Stats dashboard is disabled (STATS_BASIC_AUTH is not set).\n", 503,
                            mimetype="text/plain")
        auth = request.authorization
        given = f"{auth.username}:{auth.password}" if auth else ""
        if not hmac.compare_digest(given.encode(), expected.encode()):
            return Response("Authentication required.\n", 401,
                            {"WWW-Authenticate": 'Basic realm="planning-as-a-service stats"'},
                            mimetype="text/plain")
        return view(*args, **kwargs)
    return wrapped


def cached(key, ttl, compute):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = compute()
    with _lock:
        _cache[key] = (now, value)
    return value


def percentile(sorted_values, q):
    if not sorted_values:
        return None
    i = min(len(sorted_values) - 1, max(0, round(q * (len(sorted_values) - 1))))
    return round(float(sorted_values[i]), 2)


def empty_groups():
    return {key: 0 for key, _, _ in GROUPS}


def range_stats(range_key):
    delta, bin_unit = RANGES[range_key]
    now = datetime.datetime.utcnow().replace(microsecond=0)
    if bin_unit == "hour":
        end = now.replace(minute=0, second=0)
        bins = [end - datetime.timedelta(hours=i) for i in range(int(delta.total_seconds() // 3600) - 1, -1, -1)]
    else:
        end = datetime.datetime.combine(now.date(), datetime.time())
        bins = [end - datetime.timedelta(days=i) for i in range(delta.days - 1, -1, -1)]
    start = bins[0]
    index = {b: i for i, b in enumerate(bins)}

    series = {key: [0] * len(bins) for key, _, _ in GROUPS}
    pending = [0] * len(bins)
    kpi = {raw: 0 for raw in RAW_OUTCOMES}
    packages = {}
    durations = {}

    with engine().connect() as conn:
        hour_expr = "HOUR(started_at)" if bin_unit == "hour" else "0"
        rows = conn.execute(text(
            f"SELECT DATE(started_at), {hour_expr}, COALESCE(outcome, 'pending'), COUNT(*) "
            "FROM meta_basic WHERE started_at >= :start GROUP BY 1, 2, 3"), {"start": start})
        for day, hour, outcome, n in rows:
            b = datetime.datetime.combine(day, datetime.time(int(hour)))
            i = index.get(b)
            if i is None:
                continue
            group = GROUP_OF.get(outcome)
            if group:
                series[group][i] += n
            elif outcome in ("pending", "unknown"):
                pending[i] += n

        rows = conn.execute(text(
            "SELECT COALESCE(package, 'unknown'), COALESCE(outcome, 'pending'), COUNT(*) "
            "FROM meta_basic WHERE started_at >= :start GROUP BY 1, 2"), {"start": start})
        for package, outcome, n in rows:
            kpi[outcome if outcome in kpi else "unknown"] += n
            p = packages.setdefault(package, {"package": package, "total": 0,
                                              "groups": empty_groups(), "raw": {}})
            p["total"] += n
            p["raw"][outcome] = p["raw"].get(outcome, 0) + n
            if outcome in GROUP_OF:
                p["groups"][GROUP_OF[outcome]] += n

        rows = conn.execute(text(
            "SELECT COALESCE(package, 'unknown'), duration FROM meta_basic "
            "WHERE started_at >= :start AND outcome = 'plan_found'"), {"start": start})
        for package, duration in rows:
            if duration is not None:
                durations.setdefault(package, []).append(float(duration))

    calls = sum(kpi.values())
    groups_total = empty_groups()
    for raw, n in kpi.items():
        if raw in GROUP_OF:
            groups_total[GROUP_OF[raw]] += n
    duration_rows = []
    for package, values in durations.items():
        values.sort()
        duration_rows.append({"package": package, "n": len(values), "p50": percentile(values, 0.5),
                              "p90": percentile(values, 0.9), "p99": percentile(values, 0.99),
                              "max": round(values[-1], 2)})
    duration_rows.sort(key=lambda r: -r["n"])

    fmt = "%Y-%m-%dT%H:00Z" if bin_unit == "hour" else "%Y-%m-%d"
    return {
        "range": range_key,
        "bin": bin_unit,
        "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bins": [b.strftime(fmt) for b in bins],
        "series": series,
        "pending_series": pending,
        "kpi": {"calls": calls, "groups": groups_total, "raw": kpi,
                "planning_calls": sum(groups_total.values())},
        "packages": sorted(packages.values(), key=lambda p: -p["total"]),
        "durations": duration_rows,
    }


def alltime_stats():
    raw_totals = {raw: 0 for raw in RAW_OUTCOMES}
    packages = {}
    untimed = 0
    with engine().connect() as conn:
        rows = conn.execute(text(
            "SELECT COALESCE(package, 'unknown'), COALESCE(outcome, 'pending'), COUNT(*), "
            "SUM(started_at IS NULL) FROM meta_basic GROUP BY 1, 2"))
        for package, outcome, n, n_untimed in rows:
            outcome = outcome if outcome in raw_totals else "unknown"
            raw_totals[outcome] += n
            untimed += int(n_untimed or 0)
            p = packages.setdefault(package, {"package": package, "total": 0, "raw": {}})
            p["total"] += n
            p["raw"][outcome] = p["raw"].get(outcome, 0) + n
        tracking_since = conn.execute(text("SELECT MIN(started_at) FROM meta_basic")).scalar()
    groups = empty_groups()
    for raw, n in raw_totals.items():
        if raw in GROUP_OF:
            groups[GROUP_OF[raw]] += n
    return {
        "total": sum(raw_totals.values()),
        "untimed": untimed,
        "tracking_since": tracking_since.strftime("%Y-%m-%d %H:%M UTC") if tracking_since else None,
        "groups": groups,
        "raw": raw_totals,
        "packages": sorted(packages.values(), key=lambda p: -p["total"]),
    }


@stats_bp.route("/stats")
@requires_auth
def stats_page():
    resp = send_file(PAGE, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@stats_bp.route("/stats/data")
@requires_auth
def stats_data():
    range_key = request.args.get("range", "7d")
    if range_key not in RANGES:
        return jsonify({"error": f"range must be one of {sorted(RANGES)}"}), 400
    data = {
        "generated_at": datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
        "groups": [{"key": key, "label": label, "outcomes": list(raws)} for key, label, raws in GROUPS],
        "window": cached(("range", range_key), RANGE_TTL, lambda: range_stats(range_key)),
        "alltime": cached("alltime", ALLTIME_TTL, alltime_stats),
    }
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store"
    return resp
