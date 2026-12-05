"""The dashboard (Task 31): tool-call failure rate, guardrail triggers and goal-recall accuracy from traces.

No API key or network needed: traces are built here in the local file's shape and in Langfuse's, and Langfuse is
replaced by a stand-in.

Run:
    uv run pytest tests/test_dashboard.py -v
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from creditcoach import config
from creditcoach.app import dashboard as D
from creditcoach.app import dashboard_ui, main

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
GOAL = {"target_score": 720, "target_date": "2027", "purpose": "saving for a car", "session": "S1",
        "quote": "Remember that I'm saving for a car and want to hit a 720 score by next year."}


@pytest.fixture(autouse=True)
def no_langfuse(monkeypatch, tmp_path):
    """No test reads the developer's Langfuse project, every test starts with nothing loaded, and the shipped
    benchmark answers stay out unless a test puts them back."""
    monkeypatch.setattr(config, "LANGFUSE_PUBLIC_KEY", "")
    monkeypatch.setattr(config, "LANGFUSE_SECRET_KEY", "")
    monkeypatch.setattr(D, "BENCHMARK", tmp_path / "no-benchmark.json")
    D.forget()


def span(trace, name, start="2026-10-27T10:00:00+00:00", status="OK", **attrs):
    return {"trace_id": trace, "name": name, "start": start, "status": status, "attributes": attrs}


def answer(trace, text="An answer.", session="S2", guardrail="passed", tags=("app",), start="2026-10-27T10:00:00+00:00",
           user="USR-001"):
    """An answer span; by default from the chat app (tagged ``app``), so real use."""
    return span(trace, "creditcoach.answer", start, **{"session.id": session, "answer.guardrail": guardrail,
                                                       "langfuse.trace.output": text, "question": "a question",
                                                       "user.id": user,
                                                       **({"langfuse.trace.tags": list(tags)} if tags else {})})


def tool(trace, name, ok=True, code=None):
    return span(trace, f"tool.{name}", status="OK" if ok else "ERROR",
                **{"tool.name": name, "tool.ok": ok, **({"tool.code": code} if code else {})})


def traces():
    """Four real answers and one eval answer, covering every measure."""
    return [
        # t1: two tools, one failed; a G2 input trigger; goal from an earlier session, recalled
        answer("t1", "You're aiming for 720 by 2027 to buy a car."), tool("t1", "get_score_history"),
        tool("t1", "get_account_summary", ok=False, code="DATA_UNAVAILABLE"),
        span("t1", "guardrail.input", **{"guardrail.rules": ["G2"]}),
        span("t1", "memory.recall", **{"memory.goal": json.dumps(GOAL)}),
        # t2: reframed for G3; goal stored, but the answer names another target
        answer("t2", "With a target of 750 you would need...", guardrail="reframed"), tool("t2", "get_score_history"),
        span("t2", "guardrail.output", **{"guardrail.rules": ["G3"]}),
        span("t2", "memory.recall", **{"memory.goal": json.dumps(GOAL)}),
        # t3: goal set in this same session: not a recall
        answer("t3", "Saved: 720 by 2027.", session="S1"),
        span("t3", "memory.recall", **{"memory.goal": json.dumps(GOAL)}),
        # t4: blocked for G1 and S1, no goal
        answer("t4", guardrail="blocked", start="2026-10-26T09:00:00+00:00"),
        span("t4", "guardrail.output", **{"guardrail.rules": ["G1", "S1"]}),
        # t5: an eval run, with its own failed tool
        answer("t5", tags=["eval", "eval:baseline"]), tool("t5", "get_score_history", ok=False, code="TIMEOUT"),
        # t6: a trace with no answer (an eval judge call) is left out
        span("t6", "llm.chat"),
    ]


def test_tool_failure_rate_counts_every_call_and_names_the_codes():
    t = D.summarize(D.requests(traces()), "real")["tools"]
    assert (t["calls"], t["failed"], t["answers_hit"]) == (3, 1, 1)
    assert t["rate"] == pytest.approx(1 / 3)
    assert t["per_tool"]["get_account_summary"]["codes"] == {"DATA_UNAVAILABLE": 1}
    assert t["per_tool"]["get_score_history"] == {"calls": 2, "failed": 0, "codes": {}}


def test_a_tool_span_with_error_status_counts_as_failed_even_without_tool_ok():
    rs = D.requests([answer("t"), span("t", "tool.save_goal", status="ERROR", **{"tool.name": "save_goal"})])
    assert D.summarize(rs, "real")["tools"]["failed"] == 1


def test_guardrail_triggers_are_counted_per_rule_with_each_answers_outcome():
    g = D.summarize(D.requests(traces()), "real")["guardrails"]
    assert g["per_rule"] == {"G1": 1, "G2": 1, "G3": 1, "S1": 1}
    assert (g["triggers"], g["answers_hit"]) == (4, 3)
    assert g["outcomes"] == {"passed": 2, "reframed": 1, "blocked": 1}


def test_goal_recall_counts_only_goals_from_an_earlier_session():
    m = D.summarize(D.requests(traces()), "real")["goal"]
    assert (m["answers"], m["recalled"], m["other_target"]) == (2, 1, 1)  # t3 set the goal in the same session
    assert m["rate"] == 0.5


def test_real_use_and_eval_runs_are_kept_apart():
    rs = D.requests(traces())
    assert [D.summarize(rs, k)["answers"] for k in ("real", "eval", "all")] == [4, 1, 5]
    assert D.summarize(rs, "eval")["tools"]["per_tool"]["get_score_history"]["codes"] == {"TIMEOUT": 1}


def test_days_are_listed_newest_first():
    days = D.summarize(D.requests(traces()), "real")["days"]
    assert [(d["day"], d["answers"], d["triggers"], d["goal"]) for d in days] == \
        [("2026-10-27", 3, 2, "1 of 2"), ("2026-10-26", 1, 2, "0 of 0")]


def test_only_the_chat_app_is_real_use_everything_else_is_a_listed_run():
    """29 Oct: the evidence scripts' answers had been counted as real use; only eval-tagged traces were test runs."""
    assert D.run_of({"app"}, "local") is None
    assert D.run_of(set(), "railway") is None                                   # Railway, before the app tag
    assert D.run_of({"eval", "eval:baseline"}, "local") == "eval:baseline"
    assert D.run_of({"script", "script:task32_edge_cases"}, "local") == "script:task32_edge_cases"
    assert D.run_of({"script", "script:task31_dashboard"}, "railway") == "script:task31_dashboard"
    assert D.run_of(set(), "local") == D.UNTAGGED                               # old local traces


def test_railway_load_tests_are_a_test_run_though_tagged_app():
    """5 Dec: the load tests asked through the chat app as their own sign-ups (USR-036 to USR-060)."""
    rs = D.requests([answer("l1", user="USR-036", start="2026-11-21T14:00:00+00:00"),
                     answer("l2", user="USR-060", start="2026-12-05T13:40:00+00:00"),
                     answer("l3", user="USR-060", start="2026-12-06T09:00:00+00:00"),   # after the last test
                     answer("r1", user="USR-035", start="2026-12-05T13:40:00+00:00")])
    assert {r["trace_id"]: r["run"] for r in rs} == {"l1": D.LOAD_TEST, "l2": D.LOAD_TEST, "l3": None, "r1": None}
    assert D.summarize(rs, "eval")["runs"] == {D.LOAD_TEST: 2}


def test_eval_and_test_runs_are_listed_by_run():
    rs = D.requests([answer("e1", tags=["eval", "eval:after-fixes"]), answer("e2", tags=["eval", "eval:after-fixes"]),
                     answer("s1", tags=["script", "script:task32_edge_cases"]), answer("o1", tags=None),
                     answer("r1")])
    s = D.summarize(rs, "eval")
    assert s["answers"] == 4 and s["runs"] == {"eval:after-fixes": 2, "script:task32_edge_cases": 1, D.UNTAGGED: 1}
    assert D.summarize(rs, "real")["answers"] == 1 and not D.summarize(rs, "real")["runs"]
    assert "eval:after-fixes 2" in D.html(s, "local trace files", "Last 7 days", "Eval and test runs")



def test_real_use_says_how_many_answers_are_under_the_other_runs():
    """30 Oct: "Real use" over 30 days showed 6 answers, and the older local ones looked lost (they're test runs)."""
    rs = D.requests([answer("e1", tags=["eval", "eval:baseline"]), answer("o1", tags=None), answer("o2", tags=None),
                     answer("r1")])
    real = D.summarize(rs, "real")
    assert real["answers"] == 1 and real["elsewhere"] == {"answers": 3, "untagged": 2}
    page = D.html(real, "local trace files", "Last 30 days", "Real use")
    assert "3 more answers in this period came from eval and test runs, 2 of them" in page
    assert D.summarize(rs, "eval")["elsewhere"] is None
    assert "more answers" not in D.html(D.summarize(rs, "all"), "local trace files", "Last 30 days", "Both")
    assert "more answers" not in D.html(D.summarize(D.requests([answer("r2")]), "real"), "x", "Last 30 days", "Real use")

def observation(s):
    """A local span as Langfuse returns it: attributes under ``metadata``, the answer as ``output``, a level."""
    attrs = dict(s["attributes"])
    out = attrs.pop("langfuse.trace.output", None)
    return {"traceId": s["trace_id"], "name": s["name"], "startTime": s["start"].replace("+00:00", "Z"),
            "level": "ERROR" if s["status"] == "ERROR" else "DEFAULT", "environment": "railway", "output": out,
            "metadata": {"scope.name": "creditcoach", **{f"attributes.{k}": v for k, v in attrs.items()}}}


def test_langfuse_observations_give_the_same_measures_as_the_local_files():
    local = D.summarize(D.requests(traces()), "all")
    remote = D.summarize(D.requests([D._from_observation(observation(s)) for s in traces()]), "all")
    assert {k: v for k, v in remote.items() if k != "where"} == {k: v for k, v in local.items() if k != "where"}
    assert remote["where"] == {"railway": 5}


def test_a_goal_cut_short_by_langfuse_still_gives_its_target_and_session():
    cut = json.dumps(GOAL)[:150]  # Langfuse cuts long metadata strings, here inside "quote"
    assert D._goal(cut) == {"target_score": 720, "session": "S1"}
    assert D._goal("not json") is None and D._goal(None) is None


def test_langfuse_pages_are_followed_until_there_is_no_cursor(monkeypatch):
    calls = []

    def fake_get(path, **q):
        calls.append(q)
        if q.get("name") == "creditcoach.answer" and not q.get("cursor"):
            return {"data": [observation(answer("a"))], "meta": {"cursor": "next"}}
        if q.get("name") == "creditcoach.answer":
            return {"data": [observation(answer("b"))], "meta": {}}
        return {"data": [], "meta": {}}

    monkeypatch.setattr(D, "_langfuse_get", fake_get)
    spans = D.from_langfuse(NOW - timedelta(days=7))
    assert [s["trace_id"] for s in spans] == ["a", "b"]
    assert {q.get("type") for q in calls} == {None, "TOOL"}  # every tool span, whatever its name
    assert all(q["fromStartTime"] == "2026-10-21T12:00:00Z" for q in calls)
    assert "io" in calls[0]["fields"] and all("io" not in q["fields"] for q in calls if q.get("name") != calls[0]["name"])


def write_traces(folder, day, spans):
    with open(folder / f"{day}.jsonl", "a", encoding="utf-8") as f:
        for s in spans:
            f.write(json.dumps(s) + "\n")


def test_local_files_are_read_for_the_period_only(tmp_path):
    write_traces(tmp_path, "2026-10-01", [answer("old", start="2026-10-01T10:00:00+00:00")])
    write_traces(tmp_path, "2026-10-27", [answer("new"), span("new", "context.build")])
    with open(tmp_path / "2026-10-27.jsonl", "a") as f:
        f.write('{"trace_id": "cut sh')  # a line cut short by a crash
    spans = D.from_files(NOW - timedelta(days=7), tmp_path)
    assert [(s["trace_id"], s["name"], s["env"]) for s in spans] == [("new", "creditcoach.answer", "this machine")]


def test_load_falls_back_to_the_local_files_when_langfuse_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setattr(config, "LANGFUSE_SECRET_KEY", "sk")
    monkeypatch.setattr(config, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(D, "from_langfuse", lambda since, user=None: 1 / 0)
    write_traces(tmp_path, "2026-10-27", [answer("t")])
    spans, source = D.load(7, now=NOW)
    assert len(spans) == 1 and "Langfuse unreachable" in source


def test_when_langfuse_fails_the_last_good_read_is_shown(monkeypatch, tmp_path):
    """Each user reads Langfuse now, so a 429 must not swap their figures for this machine's few trace files."""
    monkeypatch.setattr(config, "LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setattr(config, "LANGFUSE_SECRET_KEY", "sk")
    monkeypatch.setattr(config, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(D, "from_langfuse", lambda since, user=None: [answer("good")])
    D.load(7, "USR-001")
    monkeypatch.setattr(D, "from_langfuse", lambda since, user=None: 1 / 0)
    D._cache[(7, "USR-001")] = (0.0, *D._cache[(7, "USR-001")][1:])  # out of date: read again
    spans, source = D.load(7, "USR-001")
    assert [s_["trace_id"] for s_ in spans] == ["good"] and "Langfuse (" in source


def test_a_user_is_told_when_figures_may_be_missing_without_naming_langfuse(monkeypatch, tmp_path):
    monkeypatch.setattr(D, "load", lambda days, user=None: (two_users(), "local trace files (Langfuse unreachable: "
                                                                         "HTTPError)"))
    page = D.view(7, user="USR-001", detail=False)
    assert "Some of your figures may be missing" in page and "Langfuse" not in page
    assert "Some of your figures may be missing" in D.cost_view(7, user="USR-001", detail=False)["top"]


def test_people_opening_the_tab_together_share_one_read_of_langfuse(monkeypatch):
    """Since 2026-11-07: each of them read Langfuse at once, and it answered 429 Too Many Requests."""
    import threading
    import time

    monkeypatch.setattr(config, "LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setattr(config, "LANGFUSE_SECRET_KEY", "sk")
    reads = []
    monkeypatch.setattr(D, "from_langfuse", lambda since, user=None: reads.append(since) or time.sleep(0.2) or [])
    D.forget()
    threads = [threading.Thread(target=D.load, args=(7,)) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    D.forget()
    assert len(reads) == 1


def test_load_keeps_what_it_read_until_refresh(monkeypatch):
    reads = []
    monkeypatch.setattr(D, "from_files", lambda since: reads.append(since) or [])
    D.load(7)
    D.load(7)
    assert len(reads) == 1
    D.forget()
    D.load(7)
    assert len(reads) == 2


def test_the_page_shows_counts_and_never_a_question_answer_or_user():
    page = D.html(D.summarize(D.requests(traces()), "real"), "local trace files", "Last 7 days", "Real use")
    assert "33.3%" in page and "50%" in page and "DATA_UNAVAILABLE ×1" in page
    assert "Never guarantee a score outcome or timeline" in page
    assert not any(secret in page for secret in ("a question", "USR-001", "aiming for 720", "S2"))


def test_an_empty_period_shows_dashes_not_errors():
    page = D.html(D.summarize([], "real"), "local trace files", "Last 24 hours", "Real use")
    assert page.count("–") >= 2 and "No tool calls in this period." in page


def test_view_says_so_when_the_traces_cant_be_read(monkeypatch):
    monkeypatch.setattr(D, "load", lambda days, user=None: 1 / 0)
    assert "unavailable" in D.view(7, "real")
    assert "unavailable" in D.view(7, user="USR-001", detail=False)


def request(username):
    return SimpleNamespace(username=username, session_hash="test")


@pytest.fixture
def signed_up(monkeypatch):
    """creditcoach_user19 is someone who signed up (a login in Neon, not in logins.json)."""
    from creditcoach import auth

    entry = auth.make_entry("USR-002", "a-password")
    monkeypatch.setattr(auth, "signup_logins", lambda reload=False: {"creditcoach_user19": entry})


def dash(who=main.dashboard_user, admin=False):
    """The Dashboard as ``dashboard_ui.build`` lays it out, in a page of its own, for calling its handlers."""
    with main.gr.Blocks():
        return dashboard_ui.build(who, admin=admin)


def args(view="quality", user="", days=7, traffic="real", shown=None, known=None, seen=None):
    """The handlers' inputs, in ``dashboard_ui``'s order: user, days, traffic, view, shown, known, seen."""
    return user, days, traffic, view, shown, known, seen


OUT = {"quality": 0, "cost_top": 1, "shown": 11, "known": 12, "seen": 13, "status": 14}  # positions in ``outputs``


def two_users():
    """USR-001 asked two questions, USR-002 (creditcoach_user19) one, with another model."""
    return [*costed("u1a"), *costed("u1b", day="2026-10-28"),
            *[{**s_, "attributes": {**s_["attributes"], "user.id": "USR-002"}} if s_["name"] == "creditcoach.answer"
              else s_ for s_ in costed("u2", model="openai/gpt-5")]]


def test_each_user_sees_only_their_own_questions(monkeypatch, signed_up):
    """2026-11-10: every user saw everyone's answers; now the tab counts the signed-in user's own."""
    monkeypatch.setattr(D, "load", lambda days, user=None: (two_users(), "local trace files"))
    d = dash()
    mine = d.fill(*args(), request("creditcoach_user19"))  # USR-002
    assert 'cc-v">1</span>' in mine[OUT["quality"]]
    assert mine[OUT["shown"]]["choices"] == [("GPT-5 (1)", GPT5)]
    theirs = d.fill(*args(), request("creditcoach_user1"))  # USR-001
    assert 'cc-v">2</span>' in theirs[OUT["quality"]] and theirs[OUT["shown"]]["choices"] == [("Claude Sonnet 5.5 (2)",
                                                                                               SONNET)]


def test_a_users_dashboard_reads_only_their_traces_from_langfuse(monkeypatch):
    """Langfuse is asked by user id, so a user's tab doesn't download everyone's traces (8 s a week, 36 s a month)."""
    asked = []
    monkeypatch.setattr(D, "_langfuse_get", lambda path, **q: asked.append(q) or {"data": [], "meta": {}})
    D.from_langfuse(NOW, "USR-002")
    assert asked and all(q["userId"] == "USR-002" for q in asked)
    asked.clear()
    D.from_langfuse(NOW)
    assert asked and all(q["userId"] is None for q in asked)  # everyone's: _langfuse_get leaves out empty values


def test_a_users_read_is_two_requests_and_keeps_only_the_spans_the_dashboard_needs(monkeypatch):
    """Each user reads their own traces, so each read must ask Langfuse little: 429 Too Many Requests on 2026-11-10."""
    def get(path, **q):
        if q.get("name") == "creditcoach.answer":
            return {"data": [{"name": "creditcoach.answer", "traceId": "t", "id": "a"}], "meta": {}}
        return {"data": [{"name": n, "traceId": "t", "id": n} for n in
                         ("creditcoach.answer", "llm.chat", "tool.get_score_history", "context.build")], "meta": {}}
    asked = []
    monkeypatch.setattr(D, "_langfuse_get", lambda path, **q: asked.append(q) or get(path, **q))
    spans = D.from_langfuse(NOW, "USR-002")
    assert len(asked) == 2
    assert sorted(s_["name"] for s_ in spans) == ["creditcoach.answer", "llm.chat", "tool.get_score_history"]


def test_langfuse_is_asked_again_after_too_many_requests(monkeypatch):
    import io
    import urllib.error

    calls = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        if len(calls) < 3:
            raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {"Retry-After": "0"}, None)
        return io.BytesIO(b'{"data": []}')

    monkeypatch.setattr(D.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(D.time, "sleep", lambda s_: None)
    assert D._langfuse_get("/api/public/v2/observations") == {"data": []} and len(calls) == 3
    calls.clear()
    monkeypatch.setattr(D, "RETRIES", 1)
    with pytest.raises(urllib.error.HTTPError):
        D._langfuse_get("/api/public/v2/observations")


def test_a_users_answers_leave_out_other_users_and_the_benchmark(monkeypatch, tmp_path):
    import json
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps({"records": [{**D.requests(costed("b"))[0], "trace_id": "b0", "user": None}]}))
    monkeypatch.setattr(D, "BENCHMARK", path)
    monkeypatch.setattr(D, "shipped", lambda days: json.loads(path.read_text())["records"])
    monkeypatch.setattr(D, "load", lambda days, user=None: (two_users(), "local trace files"))
    assert [r["trace_id"] for r in D.answers(7, "USR-002")[0]] == ["u2"]
    assert {r["trace_id"] for r in D.answers(7)[0]} == {"u1a", "u1b", "u2", "b0"}


def test_traces_are_kept_per_period_and_user(monkeypatch):
    reads = []
    monkeypatch.setattr(D, "from_files", lambda since: reads.append(since) or [])
    D.load(7, "USR-001"), D.load(7, "USR-001"), D.load(7, "USR-002"), D.load(7)
    assert len(reads) == 3
    D.forget(7, "USR-001")
    D.load(7, "USR-001"), D.load(7, "USR-002")
    assert len(reads) == 4


def test_the_handlers_check_the_session_too_not_only_the_hidden_tab(monkeypatch, signed_up):
    monkeypatch.setattr(D, "view", lambda *a, **k: pytest.fail("read the traces for a stale session"))
    d = dash()
    for who in (None, "nobody"):
        drawn = d.fill(*args(), request(who))
        assert drawn[OUT["quality"]] == drawn[OUT["cost_top"]] == dashboard_ui.SIGNED_OUT


def test_a_user_cant_pick_another_users_dashboard(monkeypatch, signed_up):
    """The user comes from the session: a user's tab ignores any user the page sends."""
    whose = []
    monkeypatch.setattr(D, "model_counts", lambda days, traffic, user: whose.append(user) or [])
    monkeypatch.setattr(D, "view", lambda days, traffic, user, shown, detail: "page")
    dash().fill(*args(user="USR-001"), request("creditcoach_user19"))
    assert whose == ["USR-002"]


def test_the_tab_shows_before_the_traces_are_read(monkeypatch, signed_up):
    """Showing the tab must not wait on Langfuse (it took 4-6 s on a cold cache); the content follows when it's opened."""
    monkeypatch.setattr(D, "view", lambda *a, **k: pytest.fail("the tab waited on the traces"))
    tab, page = main.show_dashboard_tab(request("creditcoach_user19"))
    assert tab.visible is True and page == dashboard_ui.LOADING
    tab, page = main.show_dashboard_tab(request("nobody"))
    assert tab.visible is False and page == ""


def test_the_traces_are_read_when_the_tab_is_first_opened_not_at_every_page_load(monkeypatch, signed_up):
    """Since 2026-11-07: 20 people opening the app together waited 12.6 s for a tab most never looked at."""
    reads = []
    monkeypatch.setattr(D, "model_counts", lambda *a: [])
    monkeypatch.setattr(D, "view", lambda days, *a, **k: reads.append(days) or "dashboard")
    d = dash()
    filled, active, page, *_ = d.open(False, *args(), request("creditcoach_user19"))
    assert (filled, active, page, reads) == (True, True, "dashboard", [7])
    filled, active, page, *_ = d.open(True, *args(), request("creditcoach_user19"))  # opened again
    assert (filled, active, reads) == (True, True, [7]) and not isinstance(page, str)


def test_page_steps_and_answers_run_for_several_people_at_once():
    """Gradio's default is one person at a time per step, which queued people opening the app together."""
    demo = main.build()
    assert demo._queue.default_concurrency_limit == main.PAGE_CONCURRENCY > 1
    assert main.ANSWER_CONCURRENCY > 2


def choices(page):
    return [(b.label, [c[0] for c in b.choices] if isinstance(b, main.gr.Radio) else None)
            for b in page.blocks.values() if isinstance(b, (main.gr.Radio, main.gr.CheckboxGroup, main.gr.Dropdown))
            and b.label in ("User", "Timeline", "Type of runs", "Performance", "Models")]


def test_a_users_dashboard_offers_timeline_performance_and_models():
    """2026-11-10: users only see real use, so there's no Type of runs choice; Models filters every figure."""
    assert choices(main.build()) == [("Timeline", ["Last 24 hours", "Last 7 days", "Last 30 days", "Last 90 days"]),
                                     ("Performance", ["Quality", "Cost and speed"]), ("Models", None)]


def test_the_admin_dashboard_offers_user_timeline_type_of_runs_performance_and_models():
    from creditcoach.app import admin_page

    assert choices(admin_page.dashboard()) == [
        ("User", None), ("Timeline", ["Last 24 hours", "Last 7 days", "Last 30 days", "Last 90 days"]),
        ("Type of runs", ["Real use", "Eval and test runs", "Both"]), ("Performance", ["Quality", "Cost and speed"]),
        ("Models", None)]


# ---- Cost and speed (2026-11-01) ----

def costed(trace, model="anthropic/claude-sonnet-5.5", ms=10_000, tags=("app",), cost=0.02, check=0.0003,
           rewrite=0.0, day="2026-10-27"):
    """One answer with its spans as the pipeline leaves them: the answer model under ``agent``, the output check
    (and any rewrite) under ``guardrail.output``, a tool call and retrieval; plus an eval judge's call, which isn't
    the answer's."""
    start = f"{day}T10:00:00+00:00"

    def s(sid, name, parent, ms_, **attrs):
        return {**span(trace, name, start, **attrs), "span_id": f"{trace}-{sid}",
                "parent_id": parent and f"{trace}-{parent}", "ms": ms_}

    def call(sid, parent, ms_, model_, cost_, tokens):
        return s(sid, "llm.chat", parent, ms_, **{"gen_ai.response.model": model_, "gen_ai.usage.cost": cost_,
                                                  "gen_ai.usage.input_tokens": tokens[0],
                                                  "gen_ai.usage.output_tokens": tokens[1]})

    spans_ = [{**answer(trace, tags=tags, start=start), "span_id": f"{trace}-a", "parent_id": None, "ms": ms},
              s("i", "guardrail.input", "a", 20), s("r", "retrieval", "a", 600), s("g", "agent", "a", 7_000),
              call("m", "g", 6_000, model, cost, (9_000, 600)),
              {**tool(trace, "get_score_history"), "span_id": f"{trace}-t", "parent_id": f"{trace}-g", "ms": 800},
              s("o", "guardrail.output", "a", 1_500), call("c", "o", 1_200, config.SMALL_MODEL, check, (2_000, 50)),
              call("j", None, 3_000, config.SMALL_MODEL, 0.5, (1, 1))]  # the judge: not under the answer
    spans_[0]["attributes"]["answer.model"] = model
    if rewrite:
        spans_.append(call("w", "o", 2_000, model, rewrite, (9_000, 500)))
    return spans_


def cost_traces():
    return [*costed("c1"), *costed("c2", ms=20_000, cost=0.03, rewrite=0.01, day="2026-10-28"),
            *costed("c3", model="openai/gpt-5", ms=16_000, cost=0.01),
            *costed("c4", tags=["eval", "eval:baseline"], cost=0.5)]


def test_each_model_call_is_costed_by_the_step_it_sits_under_and_judges_are_left_out():
    rs = {r["trace_id"]: r for r in D.requests(cost_traces())}
    assert rs["c1"]["cost"] == {"answer": 0.02, "check": 0.0003, "rewrite": 0.0}
    assert rs["c2"]["cost"] == {"answer": 0.03, "check": 0.0003, "rewrite": 0.01}
    assert rs["c1"]["prompt_tokens"] == 11_000 and rs["c1"]["completion_tokens"] == 650
    assert rs["c1"]["seconds"] == 10 and rs["c1"]["model"] == "anthropic/claude-sonnet-5.5"
    steps = rs["c1"]["steps"]
    assert (steps["model"], steps["check"], steps["tools"], steps["retrieval"]) == (6, 1.2, .8, .6)
    assert steps["other"] == pytest.approx(10 - 6 - 1.2 - .8 - .6 - .02)


def test_cost_and_speed_are_summed_per_model_and_day_for_the_traffic_picked():
    c = D.summarize(D.requests(cost_traces()), "real")["cost"]
    assert c["answers"] == 3 and c["spend"] == pytest.approx(0.02 + 0.04 + 0.01 + 3 * 0.0003)
    assert c["p50"] == 16 and c["p95"] == 20  # nearest rank
    assert list(c["models"]) == ["anthropic/claude-sonnet-5.5", "openai/gpt-5"]  # most answers first
    assert c["models"]["anthropic/claude-sonnet-5.5"]["answers"] == 2
    assert c["days"]["2026-10-28"]["by_model"] == {"anthropic/claude-sonnet-5.5": pytest.approx(0.04),
                                                   "check": pytest.approx(0.0003)}
    assert c["split"]["rewrite"] == pytest.approx(0.01) and len(c["points"]) == 3
    assert D.summarize(D.requests(cost_traces()), "eval")["cost"]["spend"] == pytest.approx(0.5003)


def test_langfuse_observations_give_the_same_cost_and_speed_as_the_local_files():
    def observed(s):
        o = observation(s)
        return {**o, "id": s["span_id"], "parentObservationId": s["parent_id"], "latency": s["ms"] / 1000}

    local = D.summarize(D.requests(cost_traces()), "all")["cost"]
    remote = D.summarize(D.requests([D._from_observation(observed(s)) for s in cost_traces()]), "all")["cost"]
    assert remote["spend"] == pytest.approx(local["spend"]) and remote["p50"] == pytest.approx(local["p50"])
    assert remote["steps"] == pytest.approx(local["steps"])


def test_step_times_come_from_start_and_end_when_langfuse_sends_no_latency():
    """5 Dec: Langfuse's v2 API moved ``latency`` to the ``metrics`` fields, and every step read 0 s."""
    def observed(s):
        end = datetime.fromisoformat(s["start"]) + timedelta(milliseconds=s["ms"] or 0)
        return {**observation(s), "id": s["span_id"], "parentObservationId": s["parent_id"],
                "endTime": end.isoformat().replace("+00:00", "Z")}

    local = D.summarize(D.requests(cost_traces()), "all")["cost"]
    remote = D.summarize(D.requests([D._from_observation(observed(s)) for s in cost_traces()]), "all")["cost"]
    assert remote["steps"] == pytest.approx(local["steps"]) and sum(remote["steps"].values()) > 0
    assert D._ms({"startTime": "2026-12-05T15:04:59.524Z"}) is None  # still running: no end time yet


def test_percentiles_are_by_nearest_rank_as_the_eval_reports_give_them():
    assert D.rank(list(range(1, 51)), .9) == 45 and D.rank([3.0], .95) == 3.0 and D.rank([], .5) is None


def test_model_ids_are_named_as_people_say_them():
    assert D.model_name("anthropic/claude-sonnet-5.5") == "Claude Sonnet 5.5"
    assert D.model_name("openai/gpt-5.6-terra") == "GPT-5.6 Terra"
    assert D.model_name("openai/gpt-5") == "GPT-5" and D.model_name("") == "No model call"
    assert D.model_name("deepseek/deepseek-v4.1-flash") == "DeepSeek V4.1 Flash"
    assert D.model_name("qwen/qwen3.8-27b") == "Qwen3.8 27B" and D.model_name("z-ai/glm-5.3-flash") == "GLM 5.3 Flash"
    assert D.model_name("nvidia/nemotron-3-ultra-550b-a55b") == "Nemotron 3 Ultra 550B A55B"
    assert D.model_name("mistralai/mistral-large-4-0") == "Mistral Large 4"


def test_the_cost_view_has_every_part_and_never_a_question_answer_or_user(monkeypatch):
    monkeypatch.setattr(D, "load", lambda days, user=None: (cost_traces(), "local trace files"))
    parts = D.cost_view(7, "real")
    assert set(parts) == {*D.COST_PARTS, "costs"} and all(parts[k] is not None for k in D.COST_PARTS)
    page = "".join(v for v in parts.values() if isinstance(v, str))
    assert "Models compared" in page and "Claude Sonnet 5.5" in page
    assert not any(secret in page for secret in ("a question", "USR-001", "An answer."))
    assert {t.name for t in parts["scatter"].data if t.showlegend is not False} == {"Claude Sonnet 5.5 (2)",
                                                                                     "GPT-5 (1)"}


def test_the_cost_view_says_so_when_the_traces_cant_be_read(monkeypatch):
    monkeypatch.setattr(D, "load", lambda days: 1 / 0)
    parts = D.cost_view(7, "real")
    assert "unavailable" in parts["top"] and parts["scatter"] is None


def test_the_model_comparison_ships_with_the_app_and_marks_the_setup_in_use(monkeypatch):
    cmp = D.comparison()
    assert cmp and cmp["target_seconds"] == 15 and len(cmp["rows"]) >= 5
    assert all(r["cases"] == 50 and r["per_answer"] for r in cmp["rows"])
    monkeypatch.setattr(config, "CHAT_MODEL", "anthropic/claude-sonnet-5.5")
    monkeypatch.setattr(config, "FAST_MODEL", "deepseek/deepseek-v4.1-flash")
    monkeypatch.setattr(config, "ROUTER", "on")
    page = D.quality_html(cmp)
    assert page.count("Current") == 1 and "over target" in page
    assert "In use: Router: Claude Sonnet 5.5 + DeepSeek V4.1 Flash, 44.3/50 on average over 3 runs" in page
    monkeypatch.setattr(config, "ROUTER", "off")  # Sonnet alone: its latest round is the one marked
    sonnet = [r for r in cmp["rows"] if r["model"] == "anthropic/claude-sonnet-5.5"]
    assert [D.is_current(cmp, r) for r in sonnet] == [r["dates"][-1] >= "2026-11" for r in sonnet]
    assert "isn't available" in D.quality_html(None)


def test_the_test_runs_behind_the_choice_are_listed_with_their_totals():
    cmp = D.comparison()
    t = cmp["totals"]
    assert t["eval_runs"] == len(cmp["runs"]) >= 37 and t["eval_answers"] == 50 * t["eval_runs"]
    assert t["red_team_runs"] == len(cmp["red_team"]) and t["screens"] == len(cmp["screens"])
    page = D.runs_html(cmp)
    assert f"Every eval run ({t['eval_runs']})" in page and "not counted" in page  # the run that fell back
    assert all(r["held"] <= r["attacks"] for r in cmp["red_team"])


def test_only_the_picked_view_is_built(monkeypatch, signed_up):
    monkeypatch.setattr(D, "model_counts", lambda *a: [])
    monkeypatch.setattr(D, "cost_view", lambda *a, **k: {k: k for k in D.COST_PARTS} | {"costs": None})
    monkeypatch.setattr(D, "view", lambda *a, **k: "quality page")
    d = dash()
    cost = d.fill(*args(view="cost"), request("creditcoach_user19"))
    assert cost[1:1 + len(D.COST_PARTS)] == D.COST_PARTS and not isinstance(cost[0], str)
    quality = d.fill(*args(view="quality"), request("creditcoach_user19"))
    assert quality[0] == "quality page" and not any(isinstance(p, str) for p in quality[1:1 + len(D.COST_PARTS)])


def test_a_users_dashboard_leaves_out_the_eval_detail_and_where_the_figures_come_from(monkeypatch):
    """2026-11-10 (B to E): no model comparison, its table or test runs, and no Langfuse or OpenRouter note."""
    monkeypatch.setattr(D, "load", lambda days, user=None: (two_users(), "Langfuse (https://jp.cloud.langfuse.com)"))
    parts = D.cost_view(7, user="USR-001", detail=False)
    assert parts["quality"] is None and parts["quality_table"] is None
    page = D.view(7, user="USR-001", detail=False) + "".join(v for v in parts.values() if isinstance(v, str))
    assert "Your questions · last 7 days" in page and "Models compared" in page
    assert not any(word in page for word in ("Langfuse", "OpenRouter", "where they ran", "Real use is only",
                                              "Test runs behind the choice", "Every eval run", "Red-team"))
    full = D.cost_view(7)
    assert full["quality_table"] and "OpenRouter" in full["top"]  # the admin's keep all of it


def test_a_user_with_no_questions_is_told_how_to_start(monkeypatch):
    monkeypatch.setattr(D, "load", lambda days, user=None: (two_users(), "local trace files"))
    assert D.view(7, user="USR-009", detail=False) == D.NO_ANSWERS
    assert D.cost_view(7, user="USR-009", detail=False)["top"] == D.NO_ANSWERS
    assert D.view(7, user="USR-001", shown=[], detail=False) == D.NONE_TICKED


def test_the_models_choice_filters_both_views(monkeypatch):
    monkeypatch.setattr(D, "load", lambda days, user=None: (cost_traces(), "local trace files"))
    page = D.view(7, shown=[GPT5])
    assert 'cc-v">1</span>' in page  # one GPT-5 answer of the three
    c = D.cost_view(7, shown=[GPT5])["costs"]
    assert c["answers"] == 1 and set(c["models"]) == {GPT5}


def test_a_model_that_turns_up_later_is_ticked_and_an_unticked_one_stays_unticked():
    assert dashboard_ui.ticked([SONNET, GPT5], None, None) == [SONNET, GPT5]  # the first time: every model
    assert dashboard_ui.ticked([SONNET, GPT5], [GPT5], [SONNET, GPT5]) == [GPT5]
    assert dashboard_ui.ticked([SONNET, GPT5, "x/new"], [GPT5], [SONNET, GPT5]) == [GPT5, "x/new"]


# ---------------------------------------------------------------- the chart's figures follow the ticked models

SONNET, GPT5 = "anthropic/claude-sonnet-5.5", "openai/gpt-5"


def real_costs():
    """Sonnet: 10 s and 20 s; GPT-5: 16 s. Medians of the models are 15 and 16, but of all three answers, 16."""
    rs = D.requests(cost_traces())
    return D.summarize(rs, "real")["cost"], [r for r in rs if not r["eval"]]


@pytest.mark.parametrize("shown", [[SONNET], [GPT5], [SONNET, GPT5]])
def test_a_choice_of_models_gets_the_figures_of_exactly_those_answers(shown):
    c, rs = real_costs()
    truth = D._speed([r for r in rs if r["model"] in shown])  # worked out afresh from the answers themselves
    got = D.pick(c, shown)
    assert got["answers"] == truth["answers"]
    assert got["per_answer"] == pytest.approx(truth["per_answer"]) and got["p50"] == truth["p50"]


def test_one_model_gets_its_row_in_the_models_compared_table_and_every_model_the_tiles():
    c, _ = real_costs()
    for model, row in c["models"].items():
        got = D.pick(c, [model])
        assert (got["answers"], got["per_answer"], got["p50"]) == (row["answers"], row["per_answer"], row["p50"])
    every = D.pick(c)
    assert every["answers"] == c["answers"] and every["p50"] == c["p50"] == 16  # not 15.5, the medians' mean
    assert every["per_answer"] == pytest.approx(c["per_answer"])


def test_the_chart_draws_only_the_ticked_models_with_their_count_median_and_average():
    c, _ = real_costs()
    fig = D.scatter_figure(c, [GPT5])
    gpt5 = c["models"][GPT5]
    assert {t.legendgroup for t in fig.data} == {GPT5}
    texts = [a.text for a in fig.layout.annotations]
    assert "<b>1 of 3 answers</b>" in texts
    assert f"median {D._secs(gpt5['p50'])}" in texts and f"average {D._usd(gpt5['per_answer'])}" in texts
    assert any(sh.x0 == sh.x1 == gpt5["p50"] for sh in fig.layout.shapes)  # the median line
    assert any(sh.y0 == sh.y1 == gpt5["per_answer"] for sh in fig.layout.shapes)  # the average line
    assert fig.layout.legend.itemclick is False and fig.layout.legend.itemdoubleclick is False
    assert "<b>3 answers</b>" in [a.text for a in D.scatter_figure(c).layout.annotations]


def test_with_no_model_ticked_the_chart_says_to_tick_one():
    c, _ = real_costs()
    fig = D.scatter_figure(c, [])
    assert not fig.data and not fig.layout.shapes
    assert [a.text for a in fig.layout.annotations] == ["<b>Tick a model to see its answers</b>"]
    assert fig.layout.xaxis.visible is False and fig.layout.yaxis.visible is False


def test_the_tick_boxes_name_each_model_with_its_answers_and_answers_with_no_model_call_too(monkeypatch):
    monkeypatch.setattr(D, "load", lambda days, user=None: (cost_traces(), "local trace files"))
    counts = D.model_counts(7)
    assert counts == [(SONNET, 2), (GPT5, 1)]
    assert D.model_options([*counts, (D.NO_MODEL, 4)]) == [("Claude Sonnet 5.5 (2)", SONNET), ("GPT-5 (1)", GPT5),
                                                           ("No model call (4)", D.NO_MODEL)]
    c, _ = real_costs()
    c["models"][""], c["times"][""] = {**c["models"][GPT5], "answers": 4, "spend": 0.0}, [1.0, 2.0, 3.0, 4.0]
    assert D.pick(c, [D.NO_MODEL]) == {"models": {"": c["models"][""]}, "answers": 4, "spend": 0.0,
                                       "per_answer": 0.0, "p50": 2.5}


def test_the_page_builds_with_the_models_choice():
    demo = main.build()  # fails if a handler's name is shadowed by a component's, as it once was
    assert any(getattr(b, "label", None) == "Models" for b in demo.blocks.values())


# ---------------------------------------------------------------- live updates (2026-11-10)

def live(monkeypatch, counts):
    """A user's Dashboard whose Neon answer count goes through ``counts``, and a list of the draws it made."""
    draws, counts = [], iter(counts)
    monkeypatch.setattr(dashboard_ui, "answered", lambda user: next(counts))
    monkeypatch.setattr(D, "model_counts", lambda days, traffic, user: [(SONNET, len(draws))])
    monkeypatch.setattr(D, "view", lambda *a, **k: draws.append(a) or "page")
    return dash(), draws


def test_a_new_answer_is_drawn_without_pressing_refresh(monkeypatch, signed_up):
    d, draws = live(monkeypatch, [5, 5, 6, 6, 6])
    seen = d.fill(*args(), request("creditcoach_user19"))[OUT["seen"]]
    out = d.tick(*args(seen=seen), True, request("creditcoach_user19"))  # the first tick learns the count
    out = d.tick(*args(seen=out[OUT["seen"]]), True, request("creditcoach_user19"))
    assert len(draws) == 1  # nothing new yet
    out = d.tick(*args(seen=out[OUT["seen"]]), True, request("creditcoach_user19"))  # the count moves: draw again
    assert len(draws) == 2 and out[OUT["quality"]] == "page"
    out = d.tick(*args(seen=out[OUT["seen"]]), True, request("creditcoach_user19"))  # the new answer was in: stop
    assert len(draws) == 2


def test_a_new_answer_is_read_again_until_langfuse_has_it(monkeypatch, signed_up):
    """Langfuse takes a few seconds to record a trace, so the first read after the count moves may not have it."""
    d, draws = live(monkeypatch, [5, 6, 6, 6])
    monkeypatch.setattr(D, "model_counts", lambda days, traffic, user: [(SONNET, 1 if len(draws) < 3 else 2)])
    seen = d.fill(*args(), request("creditcoach_user19"))[OUT["seen"]]
    out = d.tick(*args(seen=seen), True, request("creditcoach_user19"))
    for _ in range(3):
        out = d.tick(*args(seen=out[OUT["seen"]]), True, request("creditcoach_user19"))
    assert len(draws) == 4  # the first page, then at the change and each tick until the answer was in


def test_nothing_is_read_while_the_dashboard_is_off_screen(monkeypatch, signed_up):
    d, draws = live(monkeypatch, [1, 2, 3])
    seen = d.fill(*args(), request("creditcoach_user19"))[OUT["seen"]]
    out = d.tick(*args(seen=seen), False, request("creditcoach_user19"))
    assert len(draws) == 1 and not isinstance(out[OUT["quality"]], str)
    out = d.tick(*args(seen=seen), True, request("nobody"))
    assert len(draws) == 1


def test_eval_and_test_runs_are_read_again_every_minute(monkeypatch):
    d = dash(who=lambda request: "admin", admin=True)
    draws = []
    monkeypatch.setattr(dashboard_ui, "answered", lambda user: pytest.fail("eval runs aren't in the chat's count"))
    monkeypatch.setattr(D, "model_counts", lambda *a: [])
    monkeypatch.setattr(D, "view", lambda *a, **k: draws.append(a) or "page")
    seen = d.fill(*args(traffic="eval"), request("admin"))[OUT["seen"]]
    d.tick(*args(traffic="eval", seen=seen), True, request("admin"))
    assert len(draws) == 1
    d.tick(*args(traffic="eval", seen={**seen, "read": seen["read"] - dashboard_ui.EVAL_SECONDS}), True,
           request("admin"))
    assert len(draws) == 2


def test_the_admin_sees_everyone_or_the_user_picked(monkeypatch):
    whose = []
    monkeypatch.setattr(D, "model_counts", lambda days, traffic, user: whose.append(user) or [])
    monkeypatch.setattr(D, "view", lambda *a, **k: "page")
    d = dash(who=lambda request: "admin", admin=True)
    d.fill(*args(), request("admin"))
    d.fill(*args(user="USR-002"), request("admin"))
    assert whose == [None, "USR-002"]


def test_the_cost_charts_are_large_with_spend_and_response_time_one_above_the_other():
    """2026-11-07: the charts get the space, not the tick boxes; Spend by day's key has a line per model, so it and
    Response time by day are full width, one above the other; Refresh stands out."""
    c, _ = real_costs()
    assert D.scatter_figure(c).layout.height == 560 and D.spend_figure(c).layout.height == 460
    assert D.quality_figure(D.comparison()).layout.height == 500
    assert ".cc-shown label" in D.CSS and ".cc-refresh" in D.CSS
    demo = main.build()
    heads = {str(b.value).split("\n")[0]: b for b in demo.blocks.values() if isinstance(b, main.gr.Markdown)}
    spend, latency, scatter = (heads[f"### {t}"] for t in ("Spend by day", "Response time by day",
                                                            "Cost vs response time, per answer"))
    assert spend.parent is latency.parent is scatter.parent  # full width, like the scatter chart: not in a Row
    refresh = next(b for b in demo.blocks.values() if isinstance(b, main.gr.Button) and "Refresh" in str(b.value))
    assert "cc-refresh" in refresh.elem_classes


@pytest.mark.parametrize("days, step", [(["2026-10-28", "2026-11-01"], 1), (["2026-10-28"], 1),
                                        ([f"2026-10-{d:02}" for d in range(2, 32)], 3), ([f"2026-10-{d:02}" for d in range(22, 32)], 1)])
def test_the_by_day_charts_show_dates_and_never_a_time_of_day(days, step):
    axis = D._day_axis(days)
    assert axis["xaxis_tickformat"] == "%b %-d"  # no %H or %M: never a time of day
    assert axis["xaxis_dtick"] == step * D.DAY_MS and axis["xaxis_tick0"] == days[0]  # whole days only
    c, _ = real_costs()
    for fig in (D.spend_figure(c), D.latency_figure(c), D.tokens_figure(c)):
        assert fig.layout.xaxis.tickformat == "%b %-d" and fig.layout.xaxis.dtick % D.DAY_MS == 0


def test_the_benchmark_answers_ship_with_the_app_and_cover_every_run():
    """2026-11-06: the 5-6 Nov benchmark ran with Langfuse off, so the dashboard showed none of its answers."""
    import json
    from pathlib import Path
    records = json.loads((Path(D.__file__).resolve().parents[1] / "evals" / "benchmark_traffic.json")
                         .read_text(encoding="utf-8"))["records"]
    runs = {r["run"] for r in records}
    cmp = D.comparison()
    assert {f"eval:{r['label']}" for r in cmp["runs"] if r["date"] >= "2026-11-05"} <= runs
    assert len(records) == 50 * sum(r.startswith("eval:") for r in runs) + 38 * sum("red-team" in r for r in runs) \
        + 8 * sum("screen" in r for r in runs)
    assert all(r["eval"] and r["model"] and "question" not in r for r in records)


def test_the_benchmark_answers_are_counted_by_period_once_each(monkeypatch, tmp_path):
    import json
    bench = [{**rec, "trace_id": f"b{i}", "run": "eval:router-1", "eval": True, "day": day}
             for i, (rec, day) in enumerate([(D.requests(costed("x"))[0], "2026-10-27"),
                                             (D.requests(costed("y"))[0], "2026-10-01")])]
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps({"records": bench}))
    monkeypatch.setattr(D, "BENCHMARK", path)
    monkeypatch.setattr(D, "load", lambda days, user=None: (cost_traces(), "local trace files"))
    assert [r["trace_id"] for r in D.shipped(7, NOW)] == ["b0"]  # the October 1 answer is outside the week
    monkeypatch.setattr(D, "shipped", lambda days: D.requests(costed("c4", tags=["eval", "eval:baseline"])) + bench[:1])
    records, source = D.answers(7)
    assert [r["trace_id"] for r in records].count("c4") == 1 and "b0" in {r["trace_id"] for r in records}
    assert "1 answer of the 2026-11-05/06 model benchmark" in source
    page = D.view(7, "eval")
    assert "eval:router-1 1" in page
