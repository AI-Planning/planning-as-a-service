"""Classify planner task outcomes from the stored result JSON.

Fills meta_basic.outcome (and meta_basic.package for old rows that lack it)
by reading the result JSON in meta_advanced. Outcomes:

  plan_found   a plan was produced
  unsolvable   the planner reported the task unsolvable
  no_plan      the planner finished without a plan (no clearer reason found)
  input_error  syntax/parse error, unsupported PDDL feature, translator abort
  timeout      hit the time limit (status, "Request Time Out", or inferred for old rows)
  crash        planner crashed or ran out of memory (segfault, signal, OOM)
  infra_error  the service could not run the planner (e.g. apptainer failure)
  error        the worker itself raised an exception (meta_basic.status = 'error')
  validation   a validator package (pddl, val) - not a planning attempt
  unknown      no stored result to classify

Usage (inside a worker container, which has the MySQL settings):
  python3 analytics.py                  # incremental: recent unclassified rows (cron)
  python3 analytics.py --backfill       # one-off: rows logged before usage tracking
  python3 analytics.py --sample 2000    # dry run on a sample, prints the distribution
"""
import argparse
import collections
import json
import re
import sys
import time

from db import MetaDB

VALIDATORS = {"pddl", "val"}
# Old rows have no status; a run this long with no plan almost certainly hit the
# time limit (TIME_LIMIT has been 20-30s, plus planutils overhead).
INFERRED_TIMEOUT_SECONDS = 19.5
TEXT_CAP = 100_000  # chars kept from the start and the end of each text field

CALL_PACKAGE = re.compile(r"planutils run (\S+)")
PLAN_STEP = re.compile(r"^\s*\d+(?:\.\d+)?\s*:\s*\(.+\)", re.M)  # "0.000: (move a b) [1.000]"
PLAN_SUCCESS = re.compile(r"Problem Solved|Found Plan|;;;; Solution Found|Solution found", re.I)
FD_CODE = re.compile(r"(?:translate|search) exit code: (\d+)")

INFRA = re.compile(r"FATAL:\s+container creation failed|FATAL:\s+.*(?:apptainer|singularity|image)"
                   r"|executable file not found in \$PATH|Package \S+ (?:is not installed|not found)", re.I)
CRASH = re.compile(r"Segmentation fault|core dumped|caught signal|std::bad_alloc|MemoryError"
                   r"|OutOfMemoryError|out of memory|Killed\b", re.I)
INPUT = re.compile(r"domain definition expected|'define' expected|syntax error|Grammar is violated"
                   r"|mismatched input|no viable alternative|extraneous input|Undeclared"
                   r"|Problem in domain definition|Unreadable structure|Driver aborting after translate"
                   r"|AssertionError|not supported|unsupported|parse error|Error: .*expected"
                   r"|check input files|type errors|type-checking|too (?:few|many) parameters"
                   r"|extend the planner to meet your needs", re.I)
# Java stack traces (ENHSP) - checked after INPUT, since syntax errors also print traces.
JAVA_CRASH = re.compile(r"Exception in thread|java\.lang\.\w+(?:Exception|Error)|^\s*\.\.\. \d+ more", re.M)
UNSOLVABLE = re.compile(r"goal can be simplified to FALSE|Problem unsolvable|Detected as Unsolvable"
                        r"|proven? unsolvable|Completely explored state space -- no solution", re.I)


def _cap(text):
    text = text if isinstance(text, str) else ("" if text is None else str(text))
    return text if len(text) <= 2 * TEXT_CAP else text[:TEXT_CAP] + "\n" + text[-TEXT_CAP:]


def package_from(result):
    m = CALL_PACKAGE.search((result or {}).get("call") or "")
    return m.group(1) if m else None


def classify(result, package=None, status=None, duration=None, legacy=False):
    """Return the outcome label for one task. result is the parsed JSON dict (or None)."""
    if status == "error":
        return "error"
    if result is None:
        return "unknown"
    package = package or package_from(result)
    stdout, stderr = _cap(result.get("stdout")), _cap(result.get("stderr"))
    output = result.get("output") or {}
    if status == "timeout" or stdout.strip() == "Request Time Out":
        return "timeout"
    if package in VALIDATORS:
        return "validation"

    files_text = "\n".join(_cap(json.dumps(v) if not isinstance(v, str) else v) for v in output.values())
    is_log = result.get("output_type") == "log"
    text = "\n".join([stdout, stderr, files_text])

    if INFRA.search(stderr) or INFRA.search(stdout):
        return "infra_error"

    # Plan detection: "generic" packages only write their plan file on success;
    # "log" packages pipe stdout into the plan file, so look for a plan in the text.
    if is_log:
        if PLAN_SUCCESS.search(text) or PLAN_STEP.search(files_text):
            return "plan_found"
    elif any(v for v in output.values()):
        return "plan_found"

    codes = {int(c) for c in FD_CODE.findall(stdout)}
    if codes & {10, 11} or UNSOLVABLE.search(text):
        return "unsolvable"
    if codes & {22, 24} or CRASH.search(text):
        return "crash"
    if 23 in codes:
        return "timeout"
    if any(30 <= c <= 37 for c in codes) or INPUT.search(text):
        return "input_error"
    if JAVA_CRASH.search(stderr):
        return "crash"
    if legacy and duration is not None and float(duration) >= INFERRED_TIMEOUT_SECONDS:
        return "timeout"
    return "no_plan"


def parse(blob):
    if blob is None:
        return None
    try:
        return json.loads(bytes(blob).decode("utf-8", "replace"))
    except Exception:
        return None


def fetch_results(cur, task_ids):
    if not task_ids:
        return {}
    marks = ",".join(["%s"] * len(task_ids))
    cur.execute(f"SELECT task_id, result FROM meta_advanced WHERE task_id IN ({marks})", list(task_ids))
    results = {}
    for task_id, blob in cur.fetchall():
        results.setdefault(task_id, blob)  # first row wins if a task was stored twice
    return results


def classify_rows(cur, rows, legacy):
    results = fetch_results(cur, {r[0] for r in rows})
    updates, counts = [], collections.Counter()
    for task_id, package, status, duration in rows:
        result = parse(results.get(task_id))
        pkg = package or package_from(result)
        outcome = classify(result, pkg, status, duration, legacy=legacy)
        counts[(pkg or "unknown", outcome)] += 1
        updates.append((outcome, pkg, task_id))
    return updates, counts


def write(conn, cur, updates):
    if updates:
        cur.executemany("UPDATE meta_basic SET outcome=%s, package=COALESCE(package, %s) WHERE task_id=%s",
                        updates)
        conn.commit()


def run_incremental(conn, cur, days=3, batch=2000):
    total = 0
    while True:
        # Rows from the last minute may not have their result stored yet.
        cur.execute("SELECT task_id, package, status, duration FROM meta_basic "
                    "WHERE started_at >= UTC_TIMESTAMP() - INTERVAL %s DAY "
                    "AND started_at < UTC_TIMESTAMP() - INTERVAL 1 MINUTE AND outcome IS NULL "
                    "LIMIT %s", (days, batch))
        rows = cur.fetchall()
        if not rows:
            break
        updates, _ = classify_rows(cur, rows, legacy=False)
        write(conn, cur, updates)
        total += len(updates)
        if len(rows) < batch:
            break
    if total:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} classified {total} new task(s)", flush=True)


def run_backfill(conn, cur, batch=2000):
    """One sequential pass over meta_advanced (random lookups into ~10 GB of blobs are
    far too slow); updates go through a second connection."""
    import MySQLdb.cursors

    started = time.time()
    cur.execute("SELECT task_id, package, status, duration FROM meta_basic "
                "WHERE started_at IS NULL AND outcome IS NULL")
    todo = {task_id: (package, status, duration) for task_id, package, status, duration in cur.fetchall()}
    print(f"{time.strftime('%H:%M:%S')} {len(todo):,} rows to classify", flush=True)

    stream_conn = MetaDB().engine.raw_connection()
    counts, updates, scanned, done = collections.Counter(), [], 0, 0
    try:
        scur = stream_conn.cursor(MySQLdb.cursors.SSCursor)
        scur.execute("SELECT task_id, result FROM meta_advanced")
        for task_id, blob in scur:
            scanned += 1
            meta = todo.pop(task_id, None)  # first stored result wins
            if meta is not None:
                package, status, duration = meta
                result = parse(blob)
                pkg = package or package_from(result)
                outcome = classify(result, pkg, status, duration, legacy=True)
                counts[outcome] += 1
                updates.append((outcome, pkg, task_id))
                if len(updates) >= batch:
                    write(conn, cur, updates)
                    done += len(updates)
                    updates = []
            if scanned % 100_000 == 0:
                rate = scanned / max(time.time() - started, 1)
                print(f"{time.strftime('%H:%M:%S')} scanned {scanned:,} results ({rate:,.0f}/s), "
                      f"classified {done + len(updates):,}", flush=True)
        scur.close()
    finally:
        stream_conn.close()
    # Rows whose result was never stored.
    for task_id, (package, status, duration) in todo.items():
        outcome = classify(None, package, status, duration, legacy=True)
        counts[outcome] += 1
        updates.append((outcome, package, task_id))
    for i in range(0, len(updates), batch):
        write(conn, cur, updates[i:i + batch])
    done += len(updates)
    print(f"backfill done: {done:,} rows classified, {scanned:,} results scanned, "
          f"{time.time() - started:,.0f}s", flush=True)
    for outcome, n in counts.most_common():
        print(f"  {outcome:12} {n:>10,}")


def run_sample(cur, n):
    per = max(n // 16, 1)
    rows = []
    for p in "0123456789abcdef":
        cur.execute("SELECT task_id, package, status, duration FROM meta_basic "
                    "WHERE task_id >= %s ORDER BY task_id LIMIT %s", (p, per))
        rows += cur.fetchall()
    _, counts = classify_rows(cur, rows, legacy=True)
    by_pkg = collections.defaultdict(collections.Counter)
    for (pkg, outcome), c in counts.items():
        by_pkg[pkg][outcome] += c
    for pkg, c in sorted(by_pkg.items(), key=lambda kv: -sum(kv[1].values())):
        print(f"{pkg:28} {sum(c.values()):5}  " + "  ".join(f"{o}={v}" for o, v in c.most_common()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backfill", action="store_true", help="classify rows from before usage tracking")
    ap.add_argument("--sample", type=int, metavar="N", help="dry run on ~N sampled rows; writes nothing")
    ap.add_argument("--days", type=int, default=3, help="incremental look-back window (default 3)")
    args = ap.parse_args()

    conn = MetaDB().engine.raw_connection()
    try:
        cur = conn.cursor()
        if args.sample:
            run_sample(cur, args.sample)
        elif args.backfill:
            run_backfill(conn, cur)
        else:
            run_incremental(conn, cur, days=args.days)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
