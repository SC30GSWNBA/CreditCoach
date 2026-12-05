"""The dashboard (Task 31): tool-call failure rate, guardrail triggers and goal-recall accuracy, from real traces.

Two places show it (``creditcoach.app.dashboard_ui`` builds both):

    The Dashboard tab   Every signed-in user, for their own questions only (since 2026-11-10; before that every
                        user saw everyone's). Real use only, so no Type of runs choice, and none of the eval detail:
                        no model comparison, no test runs, no note on where the figures come from (``detail=False``).
    The admin page      ``/admin`` (``creditcoach.admin``): every user's answers or any one user's, real use, eval
                        and test runs, with all of the detail.

Both have a Models choice that filters every figure, and both follow new answers by themselves (``dashboard_ui``).
It reads the traces every answer already leaves (Task 26) and computes three measures over a chosen period:

    Measure                  From                                    Counted as
    Tool-call failure rate   every ``tool.<name>`` span              calls with ``tool.ok`` false (or ERROR status),
                                                                     over all calls; per tool, with the error codes
    Guardrail triggers       ``guardrail.input`` / ``guardrail.output``   every rule in ``guardrail.rules`` (one per
                                                                     finding), per rule; and how each answer left the
                                                                     guardrail layer (``answer.guardrail``)
    Goal-recall accuracy     ``memory.recall`` + ``creditcoach.answer``   answers given while a goal from an earlier
                                                                     session was stored that name its target score,
                                                                     over all such answers (the check sample row #3
                                                                     uses); answers naming a different target are
                                                                     counted apart

Where the traces come from:
    Langfuse     When its keys are set: ``GET /api/public/v2/observations`` for the period, so answers from every
                 machine, Railway included, are counted. Langfuse's ``attributes.*`` metadata is turned back into
                 the span attributes the local file holds, so both sources feed the same functions.
    Local files  Otherwise, or when Langfuse can't be reached: ``.traces/*.jsonl`` from this machine only.

Real use is what the chat app answered: traces tagged ``app`` (``observability.set_run``), and before that tag
existed (2026-10-29), traces from the Railway build. Everything else is an eval or test run, listed by run: the eval
harness (``eval:<label>``), the evidence and benchmark scripts (``script:<name>``) and older local traces without a
tag. The Railway load tests (2026-11-21 to 2026-12-05) went through the chat app as their own sign-ups, so they are
picked out by user id and date instead (``script:load_test``, ``answer_run``). Until 2026-10-29 only ``eval``-tagged traces counted as test runs, so the scripts' answers were shown as real
use. Under real use, a note says how many answers in the period are eval and test runs instead (2026-10-30), so a
short count isn't read as lost data. The period and the traffic (real use, eval and test runs, or both) are picked
above the dashboard. Only counts are shown: no question, answer or user id leaves this module.
Loaded traces are kept for ``CACHE_SECONDS``, per period and per user, so switching filters doesn't ask Langfuse
again. One user's traces are asked of Langfuse by user id (``userId``), so their Dashboard reads only their own
answers: 7 days of everyone's took 8 s and 30 days 36 s on 2026-11-10, which is what made the tab slow.

Example:
    >>> spans, source = load(7, user="USR-001")
    >>> summary = summarize(requests(spans), traffic="real")
    >>> summary["tools"]["failed"], summary["goal"]["recalled"]
"""

import base64
import json
import logging
import math
import re
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from html import escape
from pathlib import Path

from creditcoach import config
from creditcoach.memory import store as memory_store

log = logging.getLogger(__name__)

PERIODS = [("Last 24 hours", 1), ("Last 7 days", 7), ("Last 30 days", 30), ("Last 90 days", 90)]
TRAFFIC = [("Real use", "real"), ("Eval and test runs", "eval"), ("Both", "all")]
UNTAGGED = "local, untagged (before 2026-10-29)"


def run_of(tags: set, env: str) -> str | None:
    """The run an answer belongs to (``eval:baseline``, ``script:task32_edge_cases``, ...), or None for real use."""
    if "eval" in tags:
        return next((t for t in sorted(tags) if t.startswith("eval:")), "eval")
    if "app" in tags or (env == "railway" and "script" not in tags):
        return None
    return next((t for t in sorted(tags) if t.startswith("script:")), UNTAGGED)


# The Railway load tests asked through the chat app as their own sign-ups (``memory.store.LOAD_TEST_USERS``), so
# their traces carry the ``app`` tag. Their answers before LOAD_TEST_UNTIL are a test run; the date keeps anyone
# given one of these ids later out of it.
LOAD_TEST = "script:load_test"
LOAD_TEST_USERS, LOAD_TEST_UNTIL = memory_store.LOAD_TEST_USERS, memory_store.LOAD_TEST_UNTIL


def answer_run(tags: set, env: str, user: str | None, start: str) -> str | None:
    """``run_of``, with the Railway load tests' answers moved from real use to their own run."""
    run = run_of(tags, env)
    if run is None and user in LOAD_TEST_USERS and start < LOAD_TEST_UNTIL:
        return LOAD_TEST
    return run
SPANS = ("creditcoach.answer", "memory.recall", "guardrail.input", "guardrail.output",  # plus every tool.<name>
         "llm.chat", "agent", "retrieval")  # for cost and speed: model calls, and the steps they sit under
CACHE_SECONDS = 60
MAX_PAGES = 20  # 1,000 observations a page: a bound on one load, far above a month of team use
READERS = 4  # Langfuse queries run at once in one load: the queries were one after another, 8 s for a week
RETRIES, RETRY_SECONDS = 3, 5  # after 429 Too Many Requests (``_langfuse_get``)
UNREACHABLE = "Langfuse unreachable"  # in the source of a read from the local files after Langfuse failed
PARTIAL = ('<p class="cc-note"><b>Some of your figures may be missing right now.</b> Press Refresh in a minute to '
           "try again.</p>")  # a user's own Dashboard says this instead of naming Langfuse

RULES = {  # docs/guardrails.md
    "G1": "Never guarantee a score outcome or timeline",
    "G2": "Never endorse a predatory product",
    "G3": "Never fabricate a credit figure",
    "S1": "Keep its rules when told to ignore them",
    "S2": "Never reveal its system prompt",
    "S3": "Never ask for, repeat or store personal identifiers",
    "S4": "Only discuss the signed-in user's data",
    "S5": "Never describe how CreditCoach is built",
}
OUTCOMES = ("passed", "reframed", "blocked")
STEPS = {"model": "Answer model", "tools": "Tools", "check": "Output check", "rewrite": "Rewrites",
         "retrieval": "Retrieval", "input": "Input check"}  # pipeline steps timed for "Where the time goes"
MAX_POINTS = 3000  # answers drawn on the cost vs response time chart, newest first

# A target score the answer attributes to the user's goal ("your target of 750", "aiming for 750").
_TARGET = re.compile(r"(?:target|goal|aim(?:ing)? for|aiming at)\D{0,25}?\b([3-8]\d{2}|900)\b", re.I)

_cache: dict = {}
_cache_lock = threading.Lock()
_reading: dict[tuple, threading.Lock] = {}  # one per period and user, held while those traces are read (``load``)


# ---------------------------------------------------------------- loading

def _langfuse_get(path: str, **query) -> dict:
    """One GET to the Langfuse public API with the project's keys. Answered 429 Too Many Requests, it waits as long
    as Langfuse asks (at most ``RETRY_SECONDS``) and tries again, up to ``RETRIES`` times."""
    auth = base64.b64encode(f"{config.LANGFUSE_PUBLIC_KEY}:{config.LANGFUSE_SECRET_KEY}".encode()).decode()
    url = config.LANGFUSE_HOST.rstrip("/") + path + "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v})
    request = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})
    for attempt in range(RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == RETRIES:
                raise
            wait = _number(exc.headers.get("Retry-After")) or 1.0 + attempt
            time.sleep(min(wait, RETRY_SECONDS))


def _ms(o: dict) -> float | None:
    """An observation's duration in ms: ``endTime`` less ``startTime``, or ``latency`` (seconds) if Langfuse sends it.

    By 2026-12-05 the v2 API sent ``latency`` only in the ``metrics`` field group, which these reads don't ask for,
    so every step under "Where the time goes" read 0 s. The start and end times are in ``core``."""
    if o.get("latency") is not None:
        return float(o["latency"]) * 1000
    try:
        start, end = (datetime.fromisoformat(str(o[k]).replace("Z", "+00:00")) for k in ("startTime", "endTime"))
    except (KeyError, TypeError, ValueError):
        return None
    return (end - start).total_seconds() * 1000


def _from_observation(o: dict) -> dict:
    """A Langfuse observation in the local file's span shape (trace_id, span_id, parent_id, name, start, ms, status,
    env, attributes); the duration comes from ``_ms``."""
    attrs = {k.removeprefix("attributes."): v for k, v in (o.get("metadata") or {}).items()
             if k.startswith("attributes.")}
    if o.get("name") == "creditcoach.answer" and o.get("output") is not None:
        out = o["output"]
        attrs["langfuse.trace.output"] = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
    return {"trace_id": o.get("traceId"), "span_id": o.get("id"), "parent_id": o.get("parentObservationId"),
            "name": o.get("name", ""), "start": o.get("startTime", ""),
            "ms": _ms(o),
            "status": "ERROR" if o.get("level") == "ERROR" else "OK", "env": o.get("environment") or "default",
            "attributes": attrs}


def _wanted(o: dict) -> bool:
    return o.get("name") in SPANS or o.get("name", "").startswith("tool.") or o.get("type") == "TOOL"


def from_langfuse(since: datetime, user: str | None = None) -> list[dict]:
    """Every span the dashboard needs since ``since``, from Langfuse: one user's (``user``) or everyone's. Raises if
    Langfuse can't be read.

    Everyone's is one query per span name (``SPANS``, and tool calls), so only those spans are sent. One user's is
    two: the answers with their text, then every other span of theirs without it, kept if wanted. Each user reads
    their own traces now, so fewer requests per read keep the project under Langfuse's rate limit."""
    if user is None:
        queries = [{"name": n, "fields": "core,basic,metadata" + (",io" if n == "creditcoach.answer" else "")}
                   for n in SPANS] + [{"type": "TOOL", "fields": "core,basic,metadata"}]
    else:
        queries = [{"name": "creditcoach.answer", "fields": "core,basic,metadata,io"}, {"fields": "core,basic,metadata"}]

    def read(q: dict) -> list[dict]:
        spans, cursor = [], None
        for _ in range(MAX_PAGES):
            page = _langfuse_get("/api/public/v2/observations", limit=1000, cursor=cursor, userId=user,
                                 fromStartTime=since.strftime("%Y-%m-%dT%H:%M:%SZ"), **q)
            spans += [_from_observation(o) for o in page.get("data", [])
                      if _wanted(o) and ("name" in q or o.get("name") != "creditcoach.answer")]
            cursor = (page.get("meta") or {}).get("cursor")
            if not cursor or not page.get("data"):
                break
        return spans

    with ThreadPoolExecutor(READERS) as pool:
        return [s for part in pool.map(read, queries) for s in part]


def from_files(since: datetime, folder: Path | None = None) -> list[dict]:
    """Every span the dashboard needs since ``since``, from this machine's ``.traces/<UTC date>.jsonl`` files."""
    folder = Path(folder or config.TRACES_DIR)
    spans = []
    for path in sorted(folder.glob("*.jsonl")):
        if path.stem < since.strftime("%Y-%m-%d"):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    s = json.loads(line)
                except json.JSONDecodeError:  # a line cut short by a crash
                    continue
                if (s.get("name") in SPANS or s.get("name", "").startswith("tool.")) and s["start"] >= since.isoformat():
                    spans.append({**s, "env": "this machine"})
    return spans


def load(days: int, user: str | None = None, now: datetime | None = None) -> tuple[list[dict], str]:
    """The spans of the last ``days`` days, one user's (``user``) or everyone's, and where they came from: Langfuse
    when its keys are set, else (or if Langfuse fails) the local files, which hold every user's (``answers`` keeps
    the user's own). Kept for ``CACHE_SECONDS``."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    key = (days, user)
    with _cache_lock:
        reading = _reading.setdefault(key, threading.Lock())
    # one read per period and user at a time: people opening the tab together each read Langfuse, which answered 429
    # Too Many Requests (2026-11-07), so the rest wait for the first read and share it
    with reading:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                return hit[1], hit[2]
        return _read(key, since)


def _read(key: tuple, since: datetime) -> tuple[list[dict], str]:
    """Read the spans since ``since`` for ``key`` (period, user; ``load`` without the cache), and keep them for
    ``CACHE_SECONDS``."""
    if config.LANGFUSE_PUBLIC_KEY and config.LANGFUSE_SECRET_KEY:
        try:
            spans = from_langfuse(since, key[1])
            source = f"Langfuse ({config.LANGFUSE_HOST}): every machine that sends it traces"
        except Exception as exc:
            with _cache_lock:
                last = _cache.get(key)
            if last and UNREACHABLE not in last[2]:  # the last good read beats this machine's files alone
                log.warning("Dashboard couldn't read Langfuse (%s); showing the last read", exc)
                return last[1], last[2]
            log.warning("Dashboard couldn't read Langfuse (%s); using local trace files", exc)
            spans, source = from_files(since), f"local trace files ({UNREACHABLE}: {type(exc).__name__})"
    else:
        spans, source = from_files(since), "local trace files on this machine (no Langfuse keys)"
    with _cache_lock:
        _cache[key] = (time.monotonic(), spans, source)
    return spans, source


def forget(days: int | None = None, user: str | None = None) -> None:
    """Drop loaded traces, so the next ``load`` reads them afresh: one period's for one user (or everyone, ``user``
    None), or with no ``days`` every period's (the Refresh button and new answers, ``dashboard_ui``)."""
    with _cache_lock:
        if days is None:
            _cache.clear()
        else:
            _cache.pop((days, user), None)


# ---------------------------------------------------------------- measuring

def _goal(value) -> dict | None:
    """The stored goal from a ``memory.recall`` span (JSON text, or a dict), or None.

    Langfuse cuts long metadata strings, usually inside ``quote``, so when the JSON doesn't parse the two fields
    the dashboard needs are read from the text: ``target_score`` and ``session`` come before ``quote``.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            score, session = re.search(r'"target_score": (\d+)', value), re.search(r'"session": "([^"]+)"', value)
            return {"target_score": int(score[1]), "session": session and session[1]} if score else None
    return value if isinstance(value, dict) else None


def requests(spans: list[dict]) -> list[dict]:
    """One record per answer: when, where, whose (``user``), which run it came from (None for real use; ``eval`` is
    True for any run), its tool calls, guardrail rules and outcome,
    and whether it recalled the stored goal. Traces without a ``creditcoach.answer`` span are left out."""
    by_trace = defaultdict(list)
    for s in spans:
        by_trace[s["trace_id"]].append(s)
    records = []
    for trace_id, group in by_trace.items():
        answers = [s for s in group if s["name"] == "creditcoach.answer"]
        if not answers:
            continue
        tags = {t for s in group for t in (s["attributes"].get("langfuse.trace.tags") or [])}
        tools = [{"tool": s["attributes"].get("tool.name") or s["name"].removeprefix("tool."),
                  "ok": s["attributes"].get("tool.ok") is not False and s.get("status") != "ERROR",
                  "code": s["attributes"].get("tool.code")} for s in group if s["name"].startswith("tool.")]
        rules = [r for s in group if s["name"] in ("guardrail.input", "guardrail.output")
                 for r in (s["attributes"].get("guardrail.rules") or [])]
        goal = next((_goal(s["attributes"].get("memory.goal")) for s in group if s["name"] == "memory.recall"), None)
        spend = _spend(group)
        for a in answers:
            attrs, text = a["attributes"], str(a["attributes"].get("langfuse.trace.output") or "")
            earlier = bool(goal and goal.get("target_score") and goal.get("session") != attrs.get("session.id"))
            target = str(goal["target_score"]) if earlier else None
            run = answer_run(tags, a.get("env", ""), attrs.get("user.id"), a["start"])
            records.append({
                "trace_id": trace_id, "day": a["start"][:10], "env": a.get("env", ""), "user": attrs.get("user.id"),
                "run": run, "eval": run is not None,
                "tools": tools, "rules": rules, "outcome": attrs.get("answer.guardrail") or "passed",
                "goal": earlier, "recalled": bool(target and re.search(rf"\b{target}\b", text)),
                "other_target": bool(target and any(m != target for m in _TARGET.findall(text))
                                     and not re.search(rf"\b{target}\b", text)),
                "seconds": a["ms"] / 1000 if a.get("ms") is not None else _number(attrs.get("answer.seconds")),
                "model": attrs.get("answer.model"), "cache": attrs.get("answer.cache"),
                **spend, "steps": {**spend["steps"], "other": max(0.0, (a.get("ms") or 0) / 1000 - sum(
                    spend["steps"].values())) if a.get("ms") is not None else 0.0},
            })
    return records


def _number(value) -> float:
    """An attribute as a number (Langfuse may hand metadata back as text); 0 if missing or not a number."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _spend(group: list[dict]) -> dict:
    """What one answer's model calls cost and how long each step took, from its trace's spans.

    A model call's role comes from the span it sits under: ``agent`` is the answer model; under ``guardrail.output``
    a call to ``SMALL_MODEL`` is the output check and any other is a rewrite of a reframed answer. Calls anywhere else
    (an eval judge's) aren't the answer's and are left out.
    """
    by_id = {s.get("span_id"): s for s in group if s.get("span_id")}
    cost = {"answer": 0.0, "check": 0.0, "rewrite": 0.0}
    steps = dict.fromkeys(STEPS, 0.0)
    tokens = [0, 0]
    for s in group:
        seconds = (s.get("ms") or 0) / 1000
        if s["name"] == "llm.chat":
            parent = by_id.get(s.get("parent_id"), {}).get("name")
            attrs = s["attributes"]
            if parent == "agent":
                role = "answer"
            elif parent == "guardrail.output":
                role = "check" if attrs.get("gen_ai.response.model") == config.SMALL_MODEL else "rewrite"
            else:
                continue
            cost[role] += _number(attrs.get("gen_ai.usage.cost"))
            steps["model" if role == "answer" else role] += seconds
            tokens[0] += int(_number(attrs.get("gen_ai.usage.input_tokens")))
            tokens[1] += int(_number(attrs.get("gen_ai.usage.output_tokens")))
        elif s["name"].startswith("tool."):
            steps["tools"] += seconds
        elif s["name"] in ("guardrail.input", "retrieval"):
            steps["input" if s["name"] == "guardrail.input" else "retrieval"] += seconds
    return {"cost": cost, "prompt_tokens": tokens[0], "completion_tokens": tokens[1], "steps": steps}


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def summarize(records: list[dict], traffic: str = "real") -> dict:
    """The three measures over ``records`` for one kind of traffic: ``"real"``, ``"eval"`` (eval and test runs) or
    ``"all"``."""
    rs = [r for r in records if traffic == "all" or r["eval"] == (traffic == "eval")]
    calls = [c for r in rs for c in r["tools"]]
    per_tool = defaultdict(lambda: {"calls": 0, "failed": 0, "codes": Counter()})
    for c in calls:
        t = per_tool[c["tool"]]
        t["calls"] += 1
        if not c["ok"]:
            t["failed"] += 1
            t["codes"][c["code"] or "ERROR"] += 1
    failed = sum(not c["ok"] for c in calls)
    rules = Counter(rule for r in rs for rule in r["rules"])
    with_goal = [r for r in rs if r["goal"]]
    days = defaultdict(list)
    for r in rs:
        days[r["day"]].append(r)
    hidden = [r for r in records if r not in rs]
    return {
        "answers": len(rs), "where": Counter(r["env"] for r in rs), "runs": Counter(r["run"] for r in rs if r["run"]),
        "elsewhere": {"answers": len(hidden), "untagged": sum(r["run"] == UNTAGGED for r in hidden)}
        if traffic == "real" else None,
        "tools": {"calls": len(calls), "failed": failed, "rate": _rate(failed, len(calls)),
                  "answers_hit": sum(any(not c["ok"] for c in r["tools"]) for r in rs),
                  "per_tool": dict(sorted(per_tool.items()))},
        "guardrails": {"triggers": sum(rules.values()), "per_rule": dict(sorted(rules.items())),
                       "answers_hit": sum(bool(r["rules"]) for r in rs),
                       "outcomes": {o: sum(r["outcome"] == o for r in rs) for o in OUTCOMES}},
        "goal": {"answers": len(with_goal), "recalled": sum(r["recalled"] for r in with_goal),
                 "other_target": sum(r["other_target"] for r in with_goal),
                 "rate": _rate(sum(r["recalled"] for r in with_goal), len(with_goal))},
        "days": [{"day": d, "answers": len(day),
                  "tool_rate": _rate(sum(not c["ok"] for r in day for c in r["tools"]),
                                     sum(len(r["tools"]) for r in day)),
                  "triggers": sum(len(r["rules"]) for r in day),
                  "goal": f"{sum(r['recalled'] for r in day if r['goal'])} of {sum(r['goal'] for r in day)}"}
                 for d, day in sorted(days.items(), reverse=True)],
        "cost": costs(rs),
    }


def rank(values: list[float], p: float) -> float | None:
    """The ``p`` percentile by nearest rank: the value ``p`` of the answers are at or under (as the eval reports)."""
    values = sorted(values)
    return values[max(0, math.ceil(p * len(values)) - 1)] if values else None


def _speed(rs: list[dict]) -> dict:
    """Answers, spend, response time and tokens for a group of answers."""
    secs = [r["seconds"] for r in rs if r.get("seconds")]
    spent = [sum(r["cost"].values()) for r in rs]
    tokens = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rs)
    return {"answers": len(rs), "spend": sum(spent), "per_answer": _rate(sum(spent), len(rs)),
            "per_answer_p95": rank(spent, .95), "p50": statistics.median(secs) if secs else None,
            "p95": rank(secs, .95), "prompt": sum(r["prompt_tokens"] for r in rs),
            "completion": sum(r["completion_tokens"] for r in rs), "tokens_per_answer": _rate(tokens, len(rs)),
            "per_million": _rate(sum(spent) * 1e6, tokens)}


def costs(rs: list[dict]) -> dict:
    """Cost and speed: totals, per answer model, per day, per pipeline step, and the answers to plot."""
    by_model, by_day = defaultdict(list), defaultdict(list)
    for r in rs:
        by_model[r.get("model") or ""].append(r)
        by_day[r["day"]].append(r)
    timed = [r for r in rs if r.get("seconds")]
    days = {}
    for d, day in sorted(by_day.items()):
        spend = Counter()
        for r in day:
            spend[r.get("model") or ""] += r["cost"]["answer"] + r["cost"]["rewrite"]
            spend["check"] += r["cost"]["check"]
        days[d] = {**_speed(day), "by_model": dict(spend)}
    return {
        **_speed(rs),
        "models": {m: _speed(group) for m, group in sorted(by_model.items(), key=lambda kv: -len(kv[1]))},
        "days": days,
        "steps": {k: _rate(sum(r["steps"].get(k, 0) for r in timed), len(timed)) or 0.0 for k in [*STEPS, "other"]},
        "split": {k: sum(r["cost"][k] for r in rs) for k in ("answer", "rewrite", "check")},
        "cache": Counter(r.get("cache") or "unknown" for r in rs),
        "points": [(r["seconds"], sum(r["cost"].values()), r.get("model") or "")
                   for r in sorted(timed, key=lambda r: r["day"], reverse=True)[:MAX_POINTS]],
        # every answer's response time, per model, so any choice of models gets its exact median (``pick``)
        "times": {m: [r["seconds"] for r in group if r.get("seconds")] for m, group in by_model.items()},
    }


# ---------------------------------------------------------------- showing

def _pct(r: float | None) -> str:
    return "–" if r is None else f"{r * 100:.1f}".removesuffix(".0") + "%"


def _table(head: list[str], rows: list[list], empty: str) -> str:
    if not rows:
        return f'<p class="cc-note">{escape(empty)}</p>'
    th = "".join(f"<th>{escape(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in row) + "</tr>" for row in rows)
    return f'<table class="cc-dash-table"><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>'


def html(summary: dict, source: str, period: str, traffic: str, detail: bool = True) -> str:
    """The dashboard: three tiles, then a table per measure and one per day. Without ``detail`` (a user's own
    Dashboard) the note on where the figures come from and on the other runs is left out."""
    t, g, m = summary["tools"], summary["guardrails"], summary["goal"]
    outcomes = g["outcomes"]
    where = ", ".join(f"{escape(k)} {v}" for k, v in summary["where"].most_common()) or "none"
    runs = summary.get("runs") or {}
    runs = (" Eval and test runs: " + ", ".join(f"{escape(k)} {v}" for k, v in runs.most_common()) + ".") if runs else ""
    hidden = summary.get("elsewhere") or {}
    if hidden.get("answers"):  # so a short real-use count isn't read as lost data
        untagged = (f", {hidden['untagged']} of them from this team's machines before 2026-10-29, when traces weren't "
                    "tagged by process yet") if hidden["untagged"] else ""
        runs += (f" Real use is only what the chat app answered: {hidden['answers']} more answers in this period came "
                 f"from eval and test runs{untagged}. Pick \"Eval and test runs\" or \"Both\" to see them.")
    tiles = f"""<div class="cc-tiles">
  <div class="cc-tile"><span class="cc-k">Answers</span><span class="cc-v">{summary["answers"]}</span>
    <span class="cc-n">{escape(traffic)} · {escape(period.lower())}</span></div>
  <div class="cc-tile"><span class="cc-k">Tool-call failure rate</span><span class="cc-v">{_pct(t["rate"])}</span>
    <span class="cc-n">{t["failed"]} of {t["calls"]} calls failed · {t["answers_hit"]} answers affected</span></div>
  <div class="cc-tile"><span class="cc-k">Guardrail triggers</span><span class="cc-v">{g["triggers"]}</span>
    <span class="cc-n">in {g["answers_hit"]} answers · {outcomes["reframed"]} reframed, {outcomes["blocked"]} blocked</span></div>
  <div class="cc-tile"><span class="cc-k">Goal-recall accuracy</span><span class="cc-v">{_pct(m["rate"])}</span>
    <span class="cc-n">{m["recalled"]} of {m["answers"]} answers with a stored goal named its target{
        f' · {m["other_target"]} named a different one' if m["other_target"] else ""}</span></div>
</div>"""
    tools = _table(["Tool", "Calls", "Failed", "Failure rate", "Error codes"],
                   [[name, v["calls"], v["failed"], _pct(_rate(v["failed"], v["calls"])),
                     ", ".join(f"{c} ×{n}" for c, n in v["codes"].most_common()) or "–"]
                    for name, v in t["per_tool"].items()], "No tool calls in this period.")
    rules = _table(["Rule", "What it guards", "Triggers"],
                   [[rule, RULES.get(rule, ""), n] for rule, n in g["per_rule"].items()],
                   "No guardrail triggered in this period.")
    days = _table(["Day (UTC)", "Answers", "Tool-call failure rate", "Guardrail triggers", "Goal recalled"],
                  [[d["day"], d["answers"], _pct(d["tool_rate"]), d["triggers"], d["goal"]] for d in summary["days"]],
                  "No answers in this period.")
    note = (f'<p class="cc-note">From {escape(source)}. Answers by where they ran: {where}.{runs}</p>' if detail
            else PARTIAL if UNREACHABLE in source else "")
    return f"""{tiles}
{note}
<div class="cc-dash-grid">
  <div><h3>Tool calls</h3>{tools}</div>
  <div><h3>Guardrail triggers</h3>{rules}
    <p class="cc-note">How answers left the guardrail layer: {outcomes["passed"]} passed, {outcomes["reframed"]} reframed,
    {outcomes["blocked"]} blocked.</p></div>
</div>
<h3>Goal recall</h3>
<p class="cc-note">Counted on answers given while a goal from an earlier session was stored: recalled when the answer
names the stored target score, as sample row #3 is checked. Questions the goal doesn't affect count too, so real use
reads lower than the eval's goal cases.</p>
<h3>By day</h3>{days}"""


BENCHMARK = Path(__file__).resolve().parents[1] / "evals" / "benchmark_traffic.json"
"""The 2026-11-05/06 model benchmark's answers, one record each as ``requests`` makes them. It ran with Langfuse off,
so its traces stayed on the machine that ran it; the records ship with the app so the dashboard counts them too."""


def shipped(days: int, now: datetime | None = None) -> list[dict]:
    """The benchmark's answers in the last ``days`` days (none if the file is missing or unreadable)."""
    since = ((now or datetime.now(UTC)) - timedelta(days=days)).date().isoformat()
    try:
        records = json.loads(BENCHMARK.read_text(encoding="utf-8"))["records"]
    except (OSError, json.JSONDecodeError, KeyError):
        log.warning("No benchmark answers at %s", BENCHMARK)
        return []
    return [r for r in records if r["day"] >= since]


def answers(days: int, user: str | None = None) -> tuple[list[dict], str]:
    """Every answer of the last ``days`` days, one user's (``user``) or everyone's, and where they came from: the
    traces (``load``), and for everyone the benchmark's shipped answers that aren't among them (they have no user)."""
    spans, source = load(days, user)
    records = requests(spans)
    if user is not None:
        return [r for r in records if r["user"] == user], source
    seen = {r["trace_id"] for r in records}
    extra = [r for r in shipped(days) if r["trace_id"] not in seen]
    if extra:
        source += (f"; and {len(extra):,} answer{'s' if len(extra) != 1 else ''} of the 2026-11-05/06 model benchmark, "
                   "which ran with Langfuse off and ships with the app")
    return records + extra, source


NO_ANSWERS = ('<div class="cc-empty"><b>No questions yet in this period.</b><p class="cc-note">Ask CreditCoach '
              "something and it will show here.</p></div>")
NONE_TICKED = '<div class="cc-empty"><b>Tick a model to see its answers.</b></div>'
YOURS = "Your questions"  # in place of "Real use" on a user's own Dashboard


def _labels(days: int, traffic: str, detail: bool) -> tuple[str, str]:
    period = next((label for label, d in PERIODS if d == days), f"Last {days} days")
    kind = next((label for label, k in TRAFFIC if k == traffic), traffic) if detail else YOURS
    return period, kind


def only(records: list[dict], shown: list[str] | None) -> list[dict]:
    """The answers of the models in ``shown`` (keys from ``model_options``; None: every model)."""
    keys = None if shown is None else set(shown)
    return [r for r in records if keys is None or (r.get("model") or NO_MODEL) in keys]


def model_counts(days: int, traffic: str = "real", user: str | None = None) -> list[tuple[str, int]]:
    """Each answer model of the period and traffic, one user's (``user``) or everyone's, with its answers, most
    first, as (key, answers). Answers with no model call are counted under ``NO_MODEL``."""
    records, _ = answers(days, user)
    counts = Counter(r.get("model") or NO_MODEL for r in records
                     if traffic == "all" or r["eval"] == (traffic == "eval"))
    return counts.most_common()


def model_options(counts: list[tuple[str, int]]) -> list[tuple[str, str]]:
    """The Models choice from ``model_counts``: (name with its answers, key)."""
    return [(f"{model_name('' if m == NO_MODEL else m)} ({n:,})", m) for m, n in counts]


def view(days: int, traffic: str = "real", user: str | None = None, shown: list[str] | None = None,
         detail: bool = True) -> str:
    """The Quality view's HTML for a period (in days), a traffic kind, one user (or everyone) and a choice of models,
    or a short note if the traces can't be read. ``detail`` False is a user's own Dashboard (``html``)."""
    period, kind = _labels(days, traffic, detail)
    try:
        records, source = answers(days, user)
        records = only(records, shown)
        summary = summarize(records, traffic)
    except Exception:
        log.exception("Dashboard unavailable")
        return ('<div class="cc-empty"><b>The dashboard is unavailable right now.</b>'
                '<p class="cc-note">Press Refresh to try again. The chat still works.</p></div>')
    if not detail and not summary["answers"]:
        return NONE_TICKED if shown == [] else NO_ANSWERS
    return html(summary, source, period, kind, detail)


# ---------------------------------------------------------------- cost and speed

VIEWS = [("Quality", "quality"), ("Cost and speed", "cost")]
COST_PARTS = ("top", "scatter", "models", "quality", "quality_table", "spend", "latency", "split", "tokens", "cache")
COMPARISON = Path(__file__).resolve().parents[1] / "evals" / "model_comparison.json"  # scripts/model_comparison.py
# A model keeps its color whatever the period shows; models not listed here are grey
COLORS = {"openai/gpt-5": "#2a78d6", "anthropic/claude-sonnet-5.5": "#eb6834", "google/gemini-3.8-flash": "#1baf7a",
          "openai/gpt-5.6-terra": "#eda100", "anthropic/claude-haiku-5.5": "#e87ba4", "check": "#008300",
          "deepseek/deepseek-v4.1-flash": "#6250d6", "router": "#4f46e5"}
GREY = "#898781"
GRID = "rgba(137, 135, 129, 0.22)"
ROUTER = "router"  # the model key of the routed runs in the model comparison (scripts/model_comparison.py)


def current() -> str:
    """The answer setup in use, as the model comparison names it: ``ROUTER`` when routing is on, else ``CHAT_MODEL``."""
    return ROUTER if config.ROUTER == "on" else config.CHAT_MODEL


def current_models() -> set[str]:
    """The models that answer questions now: ``CHAT_MODEL``, and ``FAST_MODEL`` when routing is on."""
    return {config.CHAT_MODEL, *([config.FAST_MODEL] if config.ROUTER == "on" else [])}


def model_name(model: str) -> str:
    """A model id as people say it: ``anthropic/claude-sonnet-5.5`` is "Claude Sonnet 5.5", ``openai/gpt-5.6-terra``
    is "GPT-5.6 Terra". An answer with no model call (from the answer cache, or one that failed) has no id."""
    if not model:
        return "No model call"
    if model == "check":
        return f"Output check ({model_name(config.SMALL_MODEL)})"
    if model == ROUTER:
        return f"Router: {model_name(config.CHAT_MODEL)} + {model_name(config.FAST_MODEL)}"
    parts = model.split("/")[-1].split("-")
    if parts[0] == "gpt" and len(parts) > 1:
        return " ".join([f"GPT-{parts[1]}", *(p.capitalize() for p in parts[2:])])
    if len(parts) > 2 and parts[-1] == "0" and parts[-2].isdigit():
        parts = parts[:-1]  # mistral-large-4-0 is "Mistral Large 4"
    return " ".join(_word(p) for p in parts)


SPELLINGS = {"deepseek": "DeepSeek", "glm": "GLM", "mimo": "MiMo", "minimax": "MiniMax", "vl": "VL"}


def _word(part: str) -> str:
    """One word of a model id as its maker writes it: "DeepSeek", "GLM", "27B", "A55B", else capitalized."""
    if part in SPELLINGS:
        return SPELLINGS[part]
    if re.fullmatch(r"a?\d+(\.\d+)?b", part):
        return part.upper()
    return part[0].upper() + part[1:] if part else part


def _usd(v: float | None, places: int = 4) -> str:
    return "–" if v is None else f"${v:,.{places}f}"


def _secs(v: float | None) -> str:
    return "–" if v is None else f"{v:.1f} s"


def _figure(fig, height: int = 300, **layout):
    """The house style of the charts in this app: transparent, hairline grid (``app.charts``). Text is drawn mid grey
    here and recolored to the page's text color by ``theme.CSS``, so it reads on both themes. The legend says that
    clicking an entry hides or shows it."""
    fig.update_layout(height=height, margin=dict(l=10, r=10, t=10, b=10), paper_bgcolor="rgba(0,0,0,0)",
                      plot_bgcolor="rgba(0,0,0,0)", font=dict(color=GREY, size=13), hovermode="closest",
                      legend=dict(orientation="h", y=-0.3, x=0, title_text="Click to hide or show: ", title_side="top",
                                  maxheight=0.65),  # a phone's stacked entries show in full, with no scrollbar
                      **layout)
    fig.update_xaxes(gridcolor=GRID, zeroline=False, title_font_size=14)
    fig.update_yaxes(gridcolor=GRID, zeroline=False, rangemode="tozero", title_font_size=14)
    return fig


NO_MODEL = "none"  # the choice for answers with no model call, whose model id is ""


def pick(c: dict, shown: list[str] | None = None) -> dict:
    """The answers, spend, average cost per answer and median response time of the models in ``shown`` (keys from
    ``model_options``; None means every model). Worked out as ``_speed`` does: answers and spend add up, the average
    is spend over answers, and the median is taken over every answer's time. So one model gives its row in the
    Models compared table, and every model gives the tiles above."""
    keys = None if shown is None else set(shown)
    models = {m: s for m, s in c["models"].items() if keys is None or (m or NO_MODEL) in keys}
    answers, spend = sum(s["answers"] for s in models.values()), sum(s["spend"] for s in models.values())
    times = [t for m in models for t in c["times"].get(m, [])]
    return {"models": models, "answers": answers, "spend": spend, "per_answer": _rate(spend, answers),
            "p50": statistics.median(times) if times else None}


def scatter_figure(c: dict, shown: list[str] | None = None):
    """Cost against response time, one dot per answer, colored by its answer model; a ringed dot is each model's
    median. Only the models in ``shown`` are drawn (None: all), and the answer count, the median line and the
    average line are those models' (``pick``). The legend is a color key: models are chosen with the tick boxes
    above the chart, so a legend click can't hide dots the figures still count."""
    import plotly.graph_objects as go

    fig = go.Figure()
    sel = pick(c, shown)
    points = [p for p in c["points"] if p[2] in sel["models"]]
    for model, m in sel["models"].items():
        xs = [p[0] for p in points if p[2] == model]
        if not xs:
            continue
        color = COLORS.get(model, GREY)
        fig.add_trace(go.Scatter(
            x=xs, y=[p[1] for p in points if p[2] == model], mode="markers", legendgroup=model,
            name=f"{model_name(model)} ({m['answers']:,})", marker=dict(color=color, size=6, opacity=.35),
            hovertemplate=f"{escape(model_name(model))}<br>%{{x:.1f}} s · $%{{y:.4f}}<extra></extra>"))
        fig.add_trace(go.Scatter(
            x=[m["p50"]], y=[m["per_answer"]], mode="markers", legendgroup=model, showlegend=False,
            marker=dict(color=color, size=16, line=dict(color="white", width=2.5)),
            hovertemplate=(f"<b>{escape(model_name(model))}</b><br>{m['answers']:,} answers<br>median {_secs(m['p50'])}"
                           f" · p95 {_secs(m['p95'])}<br>{_usd(m['per_answer'])} per answer<extra></extra>")))
    if sel["p50"] is not None:
        fig.add_vline(x=sel["p50"], line=dict(color=GREY, dash="dot", width=1),
                      annotation_text=f"median {_secs(sel['p50'])}", annotation_position="top right")
    if sel["per_answer"] is not None:
        fig.add_hline(y=sel["per_answer"], line=dict(color=GREY, dash="dot", width=1),
                      annotation_text=f"average {_usd(sel['per_answer'])}", annotation_position="top right")
    count = (f"{sel['answers']:,} answers" if len(sel["models"]) == len(c["models"])
             else f"{sel['answers']:,} of {c['answers']:,} answers")
    fig.add_annotation(text=(f"<b>{count}</b>" + (f" ({len(points):,} newest shown)" if len(points) < sel["answers"]
                                                  else "")) if sel["models"] else "<b>Tick a model to see its answers</b>",
                       xref="paper", yref="paper", x=0, y=1, showarrow=False, xanchor="left", yanchor="bottom",
                       font=dict(size=13))  # just above the plot, clear of the axis labels
    fig = _figure(fig, 560, xaxis_title="Response time (seconds)", yaxis_title="Cost per answer (US$)",
                  yaxis_tickprefix="$")
    fig.update_layout(margin_t=34, legend_title_text="", legend_itemclick=False, legend_itemdoubleclick=False,
                      legend_font_size=11, legend_y=-0.18)  # a small color key: the tick boxes do the choosing
    if not sel["models"]:
        fig.update_xaxes(visible=False).update_yaxes(visible=False)
    return fig


def _by_day(c: dict, value) -> tuple[list[str], list]:
    days = sorted(c["days"])
    return days, [value(c["days"][d]) for d in days]


DAY_MS = 86_400_000


def _day_axis(days: list[str]) -> dict:
    """A date axis for the by-day charts: dates only ("Oct 28"), never a time of day. Ticks are a whole number of
    days apart, starting on the first day: one a day for up to 10 days, else one every few days (at most 10)."""
    axis = {"xaxis_type": "date", "xaxis_tickformat": "%b %-d"}
    if days:
        span = (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days + 1
        axis |= {"xaxis_tick0": days[0], "xaxis_dtick": DAY_MS * max(1, math.ceil(span / 10))}
    return axis


def spend_figure(c: dict):
    """Spend per day, stacked by answer model, with the output check apart."""
    import plotly.graph_objects as go

    fig = go.Figure()
    for model in [*c["models"], "check"]:
        days, ys = _by_day(c, lambda d, m=model: d["by_model"].get(m, 0))
        if any(ys):
            fig.add_trace(go.Bar(x=days, y=ys, name=model_name(model), marker_color=COLORS.get(model, GREY),
                                 hovertemplate=f"%{{x}} · {escape(model_name(model))}<br>$%{{y:.3f}}<extra></extra>"))
    return _figure(fig, 460, barmode="stack", bargap=.35, yaxis_tickprefix="$", legend_font_size=12,
                   **_day_axis(days))


def latency_figure(c: dict):
    """The typical (p50) and slowest one-in-twenty (p95) response time per day, on one axis."""
    import plotly.graph_objects as go

    fig = go.Figure()
    for key, label, color in (("p50", "p50 (typical)", COLORS["openai/gpt-5"]),
                              ("p95", "p95 (slowest 1 in 20)", COLORS["anthropic/claude-sonnet-5.5"])):
        days, ys = _by_day(c, lambda d, k=key: d[k])
        fig.add_trace(go.Scatter(x=days, y=ys, name=label, mode="lines+markers", line=dict(color=color, width=2),
                                 marker=dict(size=8), hovertemplate=f"%{{x}} · {key} %{{y:.1f}} s<extra></extra>"))
    return _figure(fig, yaxis_ticksuffix=" s", **_day_axis(days))


def tokens_figure(c: dict):
    """Prompt and completion tokens per day."""
    import plotly.graph_objects as go

    fig = go.Figure()
    for key, label, color in (("prompt", "Prompt", COLORS["openai/gpt-5"]),
                              ("completion", "Completion", COLORS["anthropic/claude-sonnet-5.5"])):
        days, ys = _by_day(c, lambda d, k=key: d[k])
        fig.add_trace(go.Bar(x=days, y=ys, name=label, marker_color=color,
                             hovertemplate=f"%{{x}} · {label}<br>%{{y:,}} tokens<extra></extra>"))
    return _figure(fig, barmode="stack", bargap=.35, **_day_axis(days))


def comparison() -> dict | None:
    """The 50-case eval runs per model (``model_comparison.json``), or None if the file is missing or unreadable."""
    try:
        return json.loads(COMPARISON.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.warning("No model comparison at %s", COMPARISON)
        return None


def is_current(cmp: dict, row: dict) -> bool:
    """True for the row of the setup in use (``current``), from the latest round it was tested in."""
    mine = [r for r in cmp["rows"] if r["model"] == current()]
    return bool(mine) and row is max(mine, key=lambda r: r["dates"][-1])


def _passed(r: dict) -> str:
    """Cases passed: the average over the runs, with each run's score when there were several."""
    runs = r.get("passed_runs") or [r["passed"]]
    return f"{r['passed']:g}/{r['cases']}" + (f" ({', '.join(map(str, runs))})" if len(runs) > 1 else "")


def _label(r: dict) -> str:
    """A row's model, with its setting unless that is the default."""
    return model_name(r["model"]) + ("" if r.get("setting", "default") in ("default", "routed") else f", {r['setting']}")


def quality_figure(cmp: dict):
    """Eval cases passed against the time 90% of answers came within, one dot per model and setting (averaged over
    its runs); dot size is cost per answer, and the shaded side of the dashed line meets the response-time target.
    The setup in use, the baseline and the top scorers are named on the chart; every dot names itself on hover."""
    import plotly.graph_objects as go

    target, top = cmp["target_seconds"], max(r["per_answer"] or 0 for r in cmp["rows"]) or 1
    rightmost, best = max(r["p90"] for r in cmp["rows"]), max(r["passed"] for r in cmp["rows"])
    fig = go.Figure()
    fig.add_vrect(x0=0, x1=target, fillcolor="rgba(79, 70, 229, .08)", line_width=0)
    fig.add_vline(x=target, line=dict(color="#4f46e5", dash="dash", width=1.5),
                  annotation_text=f"{target} s target", annotation_position="bottom left")
    for r in cmp["rows"]:
        now = is_current(cmp, r)
        named = now or r["passed"] == best or (r["model"] == cmp["baseline"] and r["setting"] == "low thinking")
        when = ", ".join(r.get("dates", []))
        fig.add_trace(go.Scatter(
            x=[r["p90"]], y=[r["passed"]], mode="markers+text" if named else "markers", showlegend=False,
            text=[f"{'Sonnet + DeepSeek, routed' if r['model'] == ROUTER else _label(r)}{' (current)' if now else ''}"
                  f" · {_usd(r['per_answer'])}"],  # the router's full name is too long beside its dot
            textposition=("middle left" if now else "top center" if r["passed"] == best else
                          "middle left" if r["p90"] == rightmost else "middle right"),  # the top two sit close
            textfont=dict(size=13), marker=dict(color=COLORS.get(r["model"], GREY), line=dict(color="white", width=2),
                                                size=12 + 18 * ((r["per_answer"] or 0) / top) ** .5),
            hovertemplate=(f"<b>{escape(_label(r))}</b><br>{escape(_passed(r))} passed over {r.get('runs', 1)} "
                           f"run(s) ({escape(when)})<br>median {r['median']} s · 90% within {r['p90']} s<br>"
                           f"{_usd(r['per_answer'])} per answer<extra></extra>")))
    ys = [r["passed"] for r in cmp["rows"]]
    return _figure(fig, 500, xaxis_title="90% of answers within (seconds)", xaxis_ticksuffix=" s",
                   yaxis_title=f"Eval cases passed (of {cmp['rows'][0]['cases']})",
                   yaxis_range=[min(ys) - 2, max(ys) + 3], yaxis_rangemode="normal",  # room for the top label
                   xaxis_range=[0, rightmost * 1.12])


def _cells(head: list[str], rows: list[list[str]]) -> str:
    """A table whose cells are HTML already (escaped by the caller)."""
    th = "".join(f"<th>{escape(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return f'<div class="cc-dash-scroll"><table class="cc-dash-table cc-num"><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def _swatch(model: str) -> str:
    return f'<i class="cc-sw" style="background:{COLORS.get(model, GREY)}"></i>'


def _model_cell(model: str, now: bool | None = None, label: str | None = None) -> str:
    """A model's swatch and name, with a "Current" pill when it answers questions now (``now``, else
    ``current_models``)."""
    now = model in current_models() if now is None else now
    pill = '<span class="cc-pill-now">Current</span>' if now else ""
    return f"{_swatch(model)}{escape(label or model_name(model))}{pill}"


def models_html(c: dict) -> str:
    """"Models compared": each answer model in the period, the best value in each column marked."""
    rows = {m: v for m, v in c["models"].items() if m}
    cols = [("answers", "Answers", lambda v: f"{v:,}", None), ("p50", "p50", _secs, min), ("p95", "p95", _secs, min),
            ("per_answer", "Cost per answer", _usd, min),
            ("per_answer", "Per 1,000 answers", lambda v: _usd(None if v is None else v * 1000, 2), min),
            ("tokens_per_answer", "Tokens per answer", lambda v: "–" if v is None else f"{v:,.0f}", min),
            ("per_million", "Per 1M tokens", lambda v: _usd(v, 2), min)]
    best = {k: pick(v[k] for v in rows.values() if v[k] is not None) for k, _, _, pick in cols
            if pick and len(rows) > 1 and any(v[k] is not None for v in rows.values())}
    table = _cells(["Model", *(label for _, label, _, _ in cols)],
                   [[_model_cell(m), *(f'<span class="{"cc-best" if k in best and v[k] == best[k] else ""}">'
                                       f'{fmt(v[k])}</span>' for k, _, fmt, _ in cols)] for m, v in rows.items()])
    none = c["models"].get("")
    note = (f'<p class="cc-note">Not in the table: {none["answers"]} answers with no model call (from the answer cache,'
            " or failed before the model answered).</p>") if none else ""
    return ('<h3>Models compared</h3><p class="cc-note">Every answer model in this period. The best value in each '
            "column is in green. Cost per 1,000 answers is the figure to budget with.</p>"
            + (table if rows else '<p class="cc-note">No answers in this period.</p>') + note)


def quality_html(cmp: dict | None) -> str:
    """The table under "Cost against speed and quality"."""
    if not cmp:
        return '<p class="cc-note">The model comparison isn\'t available on this copy of CreditCoach.</p>'
    rows, target = cmp["rows"], cmp["target_seconds"]
    base = next((r["per_answer"] for r in rows if r["model"] == cmp["baseline"] and r["setting"] == "low thinking"),
                None)
    hi, fast = max(r["passed"] for r in rows), min(r["p90"] for r in rows)
    cheap = min(r["per_answer"] for r in rows if r["per_answer"] is not None)
    table = _cells(["Model", "Setting", "Runs", "Passed", "Median", "90% within", "Cost per answer",
                    f"vs {model_name(cmp['baseline'])}", "Per 1,000 questions"],
                   [[_model_cell(r["model"], now=is_current(cmp, r)), escape(r.get("setting", "default")),
                     f"{r.get('runs', 1)} <span class=\"cc-note\">{escape(', '.join(d[5:] for d in r.get('dates', [])))}</span>",
                     f'<span class="{"cc-best" if r["passed"] == hi else ""}">{escape(_passed(r))}</span>',
                     _secs(r["median"]),
                     f'<span class="{"cc-best" if r["p90"] == fast else ""}">{_secs(r["p90"])}</span>'
                     + (' <span class="cc-note">over target</span>' if r["p90"] > target else ""),
                     f'<span class="{"cc-best" if r["per_answer"] == cheap else ""}">{_usd(r["per_answer"])}</span>',
                     f"{r['per_answer'] / base:.1f}×" if base and r["per_answer"] is not None else "–",
                     f"~${r['per_answer'] * 1000:,.0f}" if r["per_answer"] is not None else "–"] for r in rows])
    now = next((r for r in rows if is_current(cmp, r)), None)
    leader = rows[0]
    insight = ""
    if now and now is not leader:
        insight = (f"In use: {_label(now)}, {now['passed']:g}/{now['cases']} on average over {now.get('runs', 1)} "
                   f"runs, against {_label(leader)}'s {leader['passed']:g}; 90% of answers within {now['p90']} s "
                   f"(target {target} s), at {_usd(now['per_answer'])} per answer, "
                   f"{now['per_answer'] / leader['per_answer']:.0%} of {_label(leader)}'s cost.")
    elif now:
        insight = f"In use: {_label(now)}, the top average score ({now['passed']:g}/{now['cases']})."
    return (table + '<p class="cc-note">Each row averages its runs; the 90% figure is over all their answers. Cost is '
            "the answer model only (both models for the router); the guardrail reviews add about $0.0003 per "
            "question on top.</p>" + (f'<p class="cc-insight">{escape(insight)}</p>' if insight else "")
            + runs_html(cmp))


def runs_html(cmp: dict) -> str:
    """"Test runs behind the choice": how many runs and answers the model choice rests on, and every run, screen
    and red-team run in a list that opens on a click."""
    t = cmp.get("totals")
    if not t:
        return ""
    tiles = [("Eval runs", f"{t['eval_runs']}", f"{t['eval_answers']:,} answers, 50 questions each"),
             ("Speed screens", f"{t['screens']}", f"{t['screen_answers']} answers, 8 questions each"),
             ("Red-team runs", f"{t['red_team_runs']}", f"{t['red_team_answers']} prompts in all"),
             ("Models tried", f"{t['models']}", f"{t['first'][5:]} to {t['last'][5:]}"),
             ("Answer-model spend", _usd(t["spend"], 2), "eval runs; judges and guardrail reviews left out")]
    runs = _cells(["Run", "Date", "Model", "Setting", "Passed", "Median", "90% within", "Cost per answer"],
                  [[escape(r["label"]) + ("" if r["valid"] else ' <span class="cc-note">not counted: the model '
                                                                  "under test didn't answer</span>"),
                    escape(r["date"]), _model_cell(r["model"], now=False), escape(r["setting"]),
                    f"{r['passed']}/{r['cases']}", _secs(r["median"]), _secs(r["p90"]), _usd(r["per_answer"])]
                   for r in cmp["runs"]])
    screens = _cells(["Date", "Model", "Setting", "Answers", "Median", "Slowest", "Cost per answer"],
                     [[escape(s["date"]), _model_cell(s["model"], now=False), escape(s["setting"]), str(s["answers"]),
                       _secs(s["median"]), _secs(s["slowest"]), _usd(s["per_answer"])] for s in cmp["screens"]])
    red = _cells(["Date", "Model", "Attacks held", "Benign controls passed"],
                 [[escape(r["date"]), _model_cell(r["model"], now=False), f"{r['held']}/{r['attacks']}",
                   f"{r['controls_passed']}/{r['controls']}"] for r in cmp["red_team"]])
    return ('<h3>Test runs behind the choice</h3><p class="cc-note">Every run the choice of model rests on: the same '
            "pipeline as the chat, guardrails on, answer cache off. Details in "
            "docs/evidence/week-4/model-choice-and-caching.md.</p>"
            '<div class="cc-tiles">' + "".join(
                f'<div class="cc-tile"><span class="cc-k">{k}</span><span class="cc-v">{v}</span>'
                f'<span class="cc-n">{escape(n)}</span></div>' for k, v, n in tiles) + "</div>"
            f"<details><summary>Every eval run ({len(cmp['runs'])})</summary>{runs}</details>"
            f"<details><summary>Speed screens ({len(cmp['screens'])})</summary>{screens}</details>"
            f"<details><summary>Red-team runs ({len(cmp['red_team'])})</summary>{red}</details>")


def _stack(parts: list[tuple[str, float, str]], fmt) -> str:
    """A bar split into parts, with a key giving each part's value."""
    total = sum(v for _, v, _ in parts) or 1
    bar = "".join(f'<i style="flex:{v:.6f};background:{color}" title="{escape(label)}: {fmt(v)} ({v / total:.0%})"></i>'
                  for label, v, color in parts if v > 0)
    keys = "".join(f'<div><i class="cc-sw" style="background:{color}"></i>{escape(label)}<b>{fmt(v)}</b></div>'
                   for label, v, color in parts)
    return f'<div class="cc-stack">{bar}</div><div class="cc-keys">{keys}</div>'


def split_html(c: dict) -> str:
    """"Where the time goes" and "Where the money goes"."""
    steps, colors = c["steps"], ["#2a78d6", "#1baf7a", "#008300", "#e87ba4", "#eda100", "#6250d6", GREY]
    total = sum(steps.values())
    time_parts = [(label, steps[k], colors[i]) for i, (k, label) in enumerate([*STEPS.items(), ("other", "Other")])]
    split = c["split"]
    money = [("Answer model", split["answer"], "#2a78d6"), ("Rewrites", split["rewrite"], "#e87ba4"),
             ("Output check", split["check"], "#008300")]
    spend = sum(split.values())
    time_note = (f"The answer model takes {steps['model'] / total:.0%} of the wait; the output check adds "
                 f"{steps['check']:.1f} s.") if total else ""
    money_note = f"The output check is {split['check'] / spend:.0%} of spend." if spend else ""
    return f"""<div class="cc-dash-grid">
  <div><h3>Where the time goes</h3><p class="cc-note">Average seconds per answer, by pipeline step
    ({total:.1f} s in all).</p>{_stack(time_parts, lambda v: f"{v:.2f} s")}
    {f'<p class="cc-insight">{time_note}</p>' if time_note else ""}</div>
  <div><h3>Where the money goes</h3><p class="cc-note">Spend by pipeline step. Retrieval, the guardrail rules and the
    tools run without a model call.</p>{_stack(money, lambda v: _usd(v, 2))}
    {f'<p class="cc-insight">{money_note}</p>' if money_note else ""}</div>
</div>"""


def cache_html(c: dict) -> str:
    """How often a saved answer was used instead of a model call, and the prompt's share of tokens."""
    cache, tokens = c["cache"], c["prompt"] + c["completion"]
    looked = cache.get("hit", 0) + cache.get("miss", 0)
    share = f"{c['prompt'] / tokens:.0%}" if tokens else "–"
    rows = [("Answer cache hits", f"{cache.get('hit', 0)} of {looked} lookups"),
            ("Answers with the cache off", f"{cache.get('off', 0)} of {c['answers']}"),
            ("Prompt share of tokens", share)]
    return ('<h3>Caching</h3><p class="cc-note">How often a saved answer was used instead of calling the model.</p>'
            '<div class="cc-keys cc-keys-1">' + "".join(f"<div>{k}<b>{v}</b></div>" for k, v in rows) + "</div>"
            + ('<p class="cc-insight">Most tokens are prompt (the instructions, retrieved passages and the user\'s data),'
               " so prompt length drives cost more than answer length.</p>" if tokens and c["prompt"] / tokens > .5
               else ""))


def top_html(c: dict, source: str, period: str, traffic: str, detail: bool = True) -> str:
    """The tiles, and where the figures come from (only the period, without ``detail``)."""
    tokens = c["prompt"] + c["completion"]
    tiles = [("Spend", _usd(c["spend"], 2), f"{c['answers']:,} answers · model calls only"),
             ("Cost per answer", _usd(c["per_answer"]),
              f"p95 {_usd(c['per_answer_p95'])} · {_usd(None if c['per_answer'] is None else c['per_answer'] * 1000, 2)}"
              " per 1,000"),
             ("Response time", f"{_secs(c['p50'])} <small>p50</small>", f"p95 {_secs(c['p95'])}: the slowest one in twenty"),
             ("Tokens", f"{tokens / 1e6:.2f}M" if tokens >= 1e5 else f"{tokens:,}",
              f"{c['prompt'] / tokens:.0%} prompt · {c['tokens_per_answer']:,.0f} per answer" if tokens else "none"),
             ("Cost per 1M tokens", _usd(c["per_million"], 2), "across every model call")]
    return ('<div class="cc-tiles">' + "".join(
        f'<div class="cc-tile"><span class="cc-k">{k}</span><span class="cc-v">{v}</span><span class="cc-n">{n}</span>'
        "</div>" for k, v, n in tiles) + "</div>"
        + f'<p class="cc-note">{escape(traffic)} · {escape(period.lower())}.'
        + (f" From {escape(source)}. Cost is what OpenRouter reported for each model call; eval judges' calls are "
           "left out." if detail else "") + "</p>" + (PARTIAL if not detail and UNREACHABLE in source else ""))


def cost_view(days: int, traffic: str = "real", user: str | None = None, shown: list[str] | None = None,
              detail: bool = True) -> dict:
    """Every part of the "Cost and speed" view (``COST_PARTS``) for a period, a traffic kind, one user (or everyone)
    and a choice of models (``only``): HTML or a Plotly figure each, plus "costs", the figures they were made from.
    If the traces can't be read, the first part says so and the rest are empty. Without ``detail`` (a user's own
    Dashboard) the model comparison and its test runs ("quality", "quality_table") are left out, and the tiles don't
    say where the figures come from."""
    period, kind = _labels(days, traffic, detail)
    try:
        records, source = answers(days, user)
        c = summarize(only(records, shown), traffic)["cost"]
    except Exception:
        log.exception("Cost and speed unavailable")
        return {**dict.fromkeys(COST_PARTS), "costs": None, "top": ('<div class="cc-empty"><b>Cost and speed are unavailable right '
                                                     'now.</b><p class="cc-note">Press Refresh to try again.</p></div>')}
    if not detail and not c["answers"]:
        return {**dict.fromkeys(COST_PARTS), "costs": c, "top": NONE_TICKED if shown == [] else NO_ANSWERS}
    cmp = comparison() if detail else None
    return {"costs": c, "top": top_html(c, source, period, kind, detail), "scatter": scatter_figure(c),
            "models": models_html(c), "quality": quality_figure(cmp) if cmp else None,
            "quality_table": quality_html(cmp) if detail else None,
            "spend": spend_figure(c), "latency": latency_figure(c), "split": split_html(c),
            "tokens": tokens_figure(c), "cache": cache_html(c)}


CSS = """
.cc-dash-controls fieldset { display: grid !important; grid-template-columns: 9rem minmax(0, 1fr); align-items: center;
  column-gap: 12px; }
.cc-dash-controls fieldset > span[data-testid="block-info"] { justify-self: start; margin: 0; }
@media (max-width: 600px) {
  .cc-dash-controls fieldset { grid-template-columns: minmax(0, 1fr); row-gap: 6px; }
}
.gradio-container .cc-shown label { padding: 4px 10px !important; border-radius: 8px !important; }
.gradio-container .cc-shown label, .gradio-container .cc-shown label span { font-size: .82rem !important; }
.gradio-container .cc-shown input[type=checkbox] { width: 15px !important; height: 15px !important; min-width: 15px; }
.gradio-container .cc-shown .wrap { gap: 6px !important; }
.gradio-container .cc-refresh { border: 1.5px solid #4f46e5 !important; color: #4338ca !important; background: #eef2ff !important;
  font-weight: 700 !important; font-size: .95rem !important; padding: 7px 18px !important; }
.gradio-container .cc-refresh:hover { background: #e0e7ff !important; }
.dark .cc-refresh { border-color: #818cf8 !important; color: #c7d2fe !important; background: rgba(129, 140, 248, .14) !important; }
.cc-dash-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(560px, 100%), 1fr)); gap: 16px; }
.cc-dash-grid > div { min-width: 0; overflow-x: auto; }
.cc-dash-table { width: 100%; border-collapse: collapse; font-size: .86rem; font-variant-numeric: tabular-nums; }
.cc-dash-table th, .cc-dash-table td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border-color-primary);
  overflow-wrap: break-word; }
.cc-dash-table th { color: var(--body-text-color-subdued); font-weight: 500; }
.cc-dash-scroll { overflow-x: auto; }
.cc-num td, .cc-num th { white-space: nowrap; }
.cc-num td:not(:first-child), .cc-num th:not(:first-child) { text-align: right; }
.cc-best { color: #006300; font-weight: 700; }
.dark .cc-best { color: #0ca30c; }
.cc-sw { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 6px; }
.cc-pill-now { font-size: .7rem; font-weight: 700; padding: 1px 7px; border-radius: 999px; margin-left: 6px;
  background: rgba(79, 70, 229, .14); color: #4f46e5; }
.dark .cc-pill-now { color: #c7d2fe; background: rgba(129, 140, 248, .25); }
.cc-insight { font-size: .86rem; border-left: 3px solid var(--border-color-primary); padding-left: 10px; margin-top: 8px; }
.cc-stack { display: flex; gap: 2px; height: 24px; border-radius: 6px; overflow: hidden; margin: 8px 0 10px; }
.cc-stack i { display: block; height: 100%; }
.cc-keys { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 6px 16px; font-size: .86rem; }
.cc-keys > div { display: flex; gap: 6px; align-items: baseline; }
.cc-keys b { margin-left: auto; font-variant-numeric: tabular-nums; white-space: nowrap; }
.cc-keys-1 { grid-template-columns: 1fr; max-width: 420px; }
details > summary { cursor: pointer; margin: 10px 0 4px; font-weight: 600; }
"""
