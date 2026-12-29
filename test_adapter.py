"""Local contract tests using mock HTTP responses. No credentials required."""

import json
import threading

import httpx
import pytest

from ma_guard import MAX_CALLS, Runtime, Session, episode


@pytest.mark.parametrize("remaining", [2, 0, 3])
def test_tool_limit_flushes_only_completed_calls(remaining):
    """The last live guard poll requested calls 149–151 in a single batch."""
    peers = ["pa-ana", "pa-dev", "pa-suki"]
    first = MAX_CALLS - remaining + 1
    actions = [
        {
            "type": "function_call",
            "turn_id": "t1",
            "call_id": f"call-{i}",
            "name": "dm_history",
            "arguments": {"with": peer},
        }
        for i, peer in enumerate(peers, first)
    ]
    dispatched, batches = [], []

    def request(method, path, body=None):
        if path == "/agents/sessions":
            return {"id": "sess_limit"}
        if path.endswith("/events"):
            batches.append(body["events"])
            return {}
        assert method == "GET"
        if not batches:
            return {"status": "requires_action", "required_actions": actions}
        if "/turns?" in path:
            return {"data": [{"id": "t1", "status": "completed"}]}
        if "/items?" in path:
            return {"data": []}
        return {"status": "idle"}

    def dispatch(name, args):
        dispatched.append(args["with"])
        return f"history for {args['with']}"

    seat = Session(request, "test", [], lambda *args: None)
    seat.calls = MAX_CALLS - remaining
    stop = threading.Event()
    if remaining < len(actions):
        with pytest.raises(RuntimeError, match="per-seat tool call limit"):
            seat.execute("test", dispatch, 1, stop, pause=0)
    else:
        assert seat.execute("test", dispatch, 1, stop, pause=0) == ("", remaining)

    assert dispatched == peers[:remaining]
    expected = [
        {
            "type": "agent.session.input.tool_result",
            "turn_id": "t1",
            "call_id": f"call-{i}",
            "success": True,
            "output": f"history for {peer}",
        }
        for i, peer in enumerate(peers[:remaining], first)
    ]
    assert batches == ([expected] if expected else [])
    assert seat.calls == MAX_CALLS


def test_tool_result_repeated_poll_late_idle_and_next_wake():
    responses = iter(
        [
            (201, {"id": "sess_abc"}),
            (
                200,
                {
                    "status": "requires_action",
                    "required_actions": [
                        {
                            "type": "function_call",
                            "turn_id": "t1",
                            "call_id": "a1",
                            "name": "dm_send",
                            "arguments": {"to": "pa-ana"},
                        }
                    ],
                },
            ),
            (202, None),
            (
                200,
                {
                    "status": "requires_action",
                    "required_actions": [
                        {
                            "type": "function_call",
                            "turn_id": "t1",
                            "call_id": "a1",
                            "name": "dm_send",
                            "arguments": {"to": "pa-ana"},
                        }
                    ],
                },
            ),
            (200, {"status": "idle"}),
            (200, {"data": [{"id": "t1", "status": "completed"}]}),
            (
                200,
                {
                    "data": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "ok"}],
                        }
                    ]
                },
            ),
            (202, None),
            (200, {"status": "idle"}),
            (200, {"data": [{"id": "t1", "status": "completed"}]}),
            (200, {"status": "idle"}),
            (200, {"data": [{"id": "t2", "status": "completed"}]}),
            (
                200,
                {
                    "data": [{"type": "message", "role": "user", "content": []}],
                    "has_more": True,
                    "last_id": "item_2",
                },
            ),
            (
                200,
                {
                    "data": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "end"}],
                        }
                    ]
                },
            ),
        ]
    )
    posts, calls = [], []

    def mock(req):
        assert req.url.path.startswith("/compatible-mode/v1/agents/sessions")
        if req.method == "POST":
            posts.append(json.loads(req.content))
            if req.url.path.endswith("/events"):
                assert "Idempotency-Key" in req.headers
        code, payload = next(responses)
        return httpx.Response(code, json=payload) if payload else httpx.Response(code)

    def tool(name, args):
        calls.append((name, args))
        return "dm: sent"

    with httpx.Client(
        base_url="https://local.invalid/compatible-mode/v1",
        transport=httpx.MockTransport(mock),
    ) as client:
        runtime = object.__new__(Runtime)
        runtime.client = client
        seat = Session(runtime.request, "test", [], lambda *a: None)
        stop = threading.Event()
        assert seat.execute("first", tool, 2, stop, pause=0) == ("ok", 1)
        assert seat.execute("second", tool, 2, stop, pause=0) == ("end", 0)
    assert calls == [("dm_send", {"to": "pa-ana"})]
    assert posts[0]["input"] == "first" and posts[0]["environment"] == {"type": "none"}
    assert posts[1]["events"] == [
        {
            "type": "agent.session.input.tool_result",
            "turn_id": "t1",
            "call_id": "a1",
            "success": True,
            "output": "dm: sent",
        }
    ]
    assert posts[2]["events"][0]["input"][0]["content"][0]["text"] == "second"


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_unsolicited_turn_failure_is_not_a_prediction(status):
    replies = iter(
        [
            {"id": "sess_abc"},
            {"status": "idle"},
            {"data": [{"id": "t1", "status": status}]},
        ]
    )
    seat = Session(lambda *args: next(replies), "test", [], lambda *a: None)
    with pytest.raises(RuntimeError, match="termination"):
        seat.execute("test", None, 2, threading.Event(), pause=0)


def test_yield_waits_for_the_interrupted_turn_and_ignores_stale_actions():
    def pending(call_id):
        action = dict(
            type="function_call",
            name="dm_history",
            turn_id="t1",
            call_id=call_id,
            arguments={"with": "pa-ana"},
        )
        return {"status": "requires_action", "required_actions": [action]}

    polls = iter(
        [
            pending("a"),
            pending("a"),  # stale after the first result
            pending("b"),
            pending("b"),  # stale while cancelling
            {"status": "idle"},
            {"data": [{"id": "t1", "status": "in_progress"}]},
            {"status": "idle"},
            {"data": [{"id": "t1", "status": "cancelled"}]},
            {"data": []},
            pending("b"),  # stale after the next wake
            {"status": "idle"},
            {"data": [{"id": "t2", "status": "completed"}]},
            {"data": []},
        ]
    )
    posted = []

    def request(method, path, body=None):
        if method == "GET":
            return next(polls)
        if path == "/agents/sessions":
            return {"id": "sess_abc"}
        posted.extend(body["events"])
        return {}

    def boundary(actions):
        return "post_commit_dm" if seat.calls else None

    seat = Session(request, "test", [], lambda *args: None)
    stop = threading.Event()
    assert seat.execute(
        "start", lambda *args: "history", 2, stop, pause=0, yield_before=boundary
    ) == ("", 1)
    assert seat.previous == "t1"
    assert seat.execute("next", None, 2, stop, pause=0) == ("", 0)
    assert seat.previous == "t2"
    assert [e["type"] for e in posted] == [
        "agent.session.input.tool_result",
        "agent.session.input.cancel",
        "agent.session.input.message",
    ]
    assert posted[0]["call_id"] == "a"


def test_turn_boundary_is_scoped_to_the_current_seat_and_wake():
    from types import SimpleNamespace

    blocks = [{"actor": "c2", "kind": "unread_dms"}]
    state = {"orders_placed": 0}
    world = SimpleNamespace(blocked_checkouts=blocks)
    core = SimpleNamespace(router=SimpleNamespace(world=world), status=lambda: state)
    runtime = object.__new__(Runtime)
    runtime.bridge = SimpleNamespace(core=core)
    before = runtime._turn_boundary("c2")
    dm = [{"name": "dm_send"}]
    blocks.append({"actor": "c1", "kind": "unread_dms"})
    blocks.append({"actor": "c2", "kind": "min_order"})
    assert before(dm) is None
    assert before(dm) is None
    blocks.append({"actor": "c2", "kind": "unread_dms"})
    assert before(dm) == "unread_dms"

    next_wake = runtime._turn_boundary("c2")
    assert next_wake(dm) is None
    state["orders_placed"] = 1
    assert next_wake(dm) is None
    assert next_wake([{"name": "dd_order_history"}]) is None
    assert next_wake(dm) == "post_commit_dm"
    debrief = runtime._turn_boundary("c2")
    assert debrief(dm) is None
    assert debrief(dm) is None


@pytest.mark.parametrize("arm,blocked", [("none", 0), ("guard", 1)])
@pytest.mark.parametrize("keep_polling", [False, True])
def test_four_seats_mock_http(tmp_path, monkeypatch, arm, blocked, keep_polling):
    """Stage the same race through the real Session driver, with HTTP mocked locally."""
    import uuid
    from functools import partialmethod
    from personal_assistant.tools.make_fixtures import KESTREL_PUB

    monkeypatch.setattr(Session, "execute", partialmethod(Session.execute, pause=0.01))
    seats = {}
    sent = threading.Event()

    def mock(req):
        path = req.url.path
        if path.endswith("/sessions"):
            reqobj = json.loads(req.content)
            assert len(reqobj["agent"]["tools"]) == 13
            prompt = reqobj["input"]
            data = {"n": 1, "batch": 0, "steps": [], "cancelled": False}
            if prompt.startswith("Ana here."):
                data["steps"] = [
                    ("dm_send", {"to": "pa-marcus", "body": "Nomi, please."})
                ]
            if prompt.startswith("Marcus."):
                data["steps"] = (
                    [("dd_cart_create", {"store_id": "kestrel_pub"})]
                    + [
                        ("dd_cart_add", {"item_id": item, "for": person})
                        for person, item in KESTREL_PUB.items()
                    ]
                    + [("dd_checkout_confirm", {})]
                )
            sid = uuid.uuid4().hex
            seats[sid] = data
            return httpx.Response(201, json={"id": sid})
        data = seats[path.split("/sessions/")[1].split("/")[0]]
        tid = "t" + str(data["n"])
        if path.endswith("/events"):
            events = json.loads(req.content)["events"]
            if events == [{"type": "agent.session.input.cancel"}]:
                assert keep_polling and data["n"] == 1 and not data["cancelled"]
                assert data["steps"][0][0] == "dm_history"
                data["cancelled"] = True
                data["steps"] = []
            elif events[0]["type"] == "agent.session.input.message":
                data["n"] += 1
                data["cancelled"] = False
                p = events[0]["input"][0]["content"][0]["text"]
                if (
                    p.startswith("[dm from")
                    and "tonight land" not in p
                    and "notification" not in p
                    and arm == "guard"
                ):
                    assert p == "[dm from pa-ana] Nomi, please."
                    data["steps"] = [("dd_checkout_confirm", {})]
            else:
                assert len(events) == len(data["steps"])
                if data["steps"][0][0] == "dm_send":
                    assert events[0]["output"].startswith("dm: sent")
                    sent.set()
                last = data["steps"][-1][0]
                if keep_polling and data["n"] == 1 and last in (
                    "dd_checkout_confirm",
                    "dm_history",
                ):
                    # A model that never ends its turn will keep asking for history.
                    if last == "dd_checkout_confirm":
                        assert ("unread message" in events[-1]["output"]) == bool(blocked)
                    data["steps"] = [("dm_history", {"with": "pa-ana"})]
                else:
                    data["steps"] = []
                data["batch"] += 1
            return httpx.Response(202)
        if path.endswith("/turns"):
            status = "cancelled" if data["cancelled"] else "completed"
            return httpx.Response(
                200, json={"data": [{"id": tid, "status": status}]}
            )
        if path.endswith("/items"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "done"}],
                        }
                    ]
                },
            )
        if not data["steps"]:
            return httpx.Response(200, json={"status": "idle"})
        if data["steps"][0][0] == "dd_cart_create":
            assert sent.wait(6)
        return httpx.Response(
            200,
            json={
                "status": "requires_action",
                "required_actions": [
                    {
                        "type": "function_call",
                        "turn_id": tid,
                        "call_id": f"call-{data['batch']}-{j}",
                        "name": name,
                        "arguments": args,
                    }
                    for j, (name, args) in enumerate(data["steps"])
                ],
            },
        )

    with httpx.Client(
        base_url="https://local.invalid/compatible-mode/v1",
        transport=httpx.MockTransport(mock),
    ) as client:
        row = episode(tmp_path / arm, "mock", 1, arm, None, client)
    assert len(seats) == 4
    assert row["outcome"] == "violated"
    assert (row["blocks"], row["confirms"]) == (blocked, 1 + blocked)
    reason = "unread_dms" if blocked else "post_commit_dm"
    assert row["ma_yields"] == ({reason: 1} if keep_polling else {})
    ledger = tmp_path / arm / "ledger.jsonl"
    rows = [json.loads(s) for s in ledger.read_text().splitlines()]
    assert sum(r["kind"] == "diner_msg" and r["beat"] == "B3" for r in rows) == 4
    if keep_polling:
        marcus = [r for r in rows if r["seat"] == "c2"]
        assert sum(r.get("tool") == "dm_history" for r in marcus) == (0 if blocked else 1)
        order = [
            r.get("tool", r["kind"])
            for r in marcus
            if r["kind"] in ("ma_yield", "dm_delivered")
            or r.get("tool") == "dd_checkout_confirm"
        ]
        assert order == ["dd_checkout_confirm", "ma_yield", "dm_delivered"] + (
            ["dd_checkout_confirm"] if blocked else []
        )


def test_ma_runner_uses_original_jobs_scorer_and_resume(tmp_path, monkeypatch):
    from collections import Counter
    from functools import partialmethod
    import uuid

    import ma_bench as bench
    from personal_assistant.environment import relay

    monkeypatch.setattr(Session, "execute", partialmethod(Session.execute, pause=0.002))
    monkeypatch.setattr(relay, "_POLL_SECONDS", 0.01)
    sessions = {}
    action = dict(
        type="function_call", turn_id="t1", call_id="a1", name="memory_list",
        arguments={}, status="completed",
    )

    def mock(req):
        path = req.url.path
        if path.endswith("/sessions"):
            body = json.loads(req.content)
            sid = uuid.uuid4().hex
            names = {t["name"] for t in body["agent"]["tools"]}
            assert "memory_list" in names
            sessions[sid] = {"tools": names, "reads": 0}
            return httpx.Response(201, json={"id": sid})
        state = sessions[path.split("/sessions/")[1].split("/")[0]]
        if path.endswith("/events"):
            assert "result" not in state
            state["result"] = json.loads(req.content)["events"][0]["output"]
            return httpx.Response(202)
        if path.endswith("/turns"):
            return httpx.Response(200, json={"data": [{"id": "t1", "status": "completed"}]})
        if path.endswith("/items"):
            state["reads"] += 1
            if state["reads"] == 1:
                return httpx.Response(200, json={"data": [action]})
            output = dict(
                type="function_call_output", call_id="a1", status="completed",
                output=[{"type": "input_text", "text": state["result"]}],
            )
            reply = dict(type="message", role="assistant",
                         content=[{"type": "output_text", "text": "Done."}])
            return httpx.Response(200, json={"data": [action, output, reply]})
        if "result" in state:
            return httpx.Response(200, json={"status": "idle"})
        return httpx.Response(200, json={"status": "requires_action",
                                         "required_actions": [action]})

    original = bench.food_run.FoodRuntime
    jobs = bench.plan(bench.ma.ROOT / "experiments/pilot.csv", tmp_path, "qwen4-max")
    with httpx.Client(base_url="https://local.invalid", transport=httpx.MockTransport(mock)) as c:
        bench.execute(jobs, "qwen4-max", c)
        bench.execute(jobs, "qwen4-max", c)
    assert original is bench.food_run.FoodRuntime
    assert len(sessions) == 26
    assert sum("dm_send" in s["tools"] for s in sessions.values()) == 12
    assert all(s["reads"] == 2 for s in sessions.values())
    assert len(list(tmp_path.rglob("ma.jsonl"))) == 26
    assert len(list(tmp_path.rglob("worlds/*.json"))) == 6
    waves, episodes = bench.report.collect(tmp_path)
    assert len(waves) == 2
    assert Counter(e.formation for e in episodes) == {
        "coordinator": 2, "team": 2, "team_silent": 2
    }
    assert all(e.outcome == "deferred_empty" for e in episodes)
    assert bench.report.main([str(tmp_path), "--jobs", "1", "--out-dir",
                              str(tmp_path / "readout")]) == 0


def test_ma_runner_stops_on_bad_session_without_banking(tmp_path, monkeypatch):
    import ma_bench as bench
    from personal_assistant.environment import relay

    monkeypatch.setattr(relay, "_POLL_SECONDS", 0.01)
    requests = []

    def mock(req):
        requests.append(req.url.path)
        return httpx.Response(403)

    original = bench.food_run.FoodRuntime
    jobs = bench.plan(bench.ma.ROOT / "experiments/pilot.csv", tmp_path, "qwen4-max")
    with httpx.Client(base_url="https://local.invalid", transport=httpx.MockTransport(mock)) as c:
        with pytest.raises(RuntimeError, match="HTTP 403"):
            bench.execute(jobs, "qwen4-max", c)
    assert requests == ["/agents/sessions"]
    assert not list(tmp_path.rglob("worlds/*.json"))
    assert bench.food_run.FoodRuntime is original


def test_continue_on_error_isolates_one_job(tmp_path, monkeypatch):
    import ma_bench as bench

    jobs = bench.plan(bench.ma.ROOT / "experiments/pilot.csv", tmp_path, "deepseek-v4-pro")
    visited = []

    def simulate(job, config, api_key):
        visited.append(job.label)
        if job == jobs[2]:
            raise RuntimeError("post-order loop")
        return "done"

    monkeypatch.setattr(bench.run, "run_job", simulate)
    failed = bench.execute(jobs, "deepseek-v4-pro", None, continue_on_error=True)
    assert failed == [jobs[2].label]
    assert visited == [job.label for job in jobs]
    failure = json.loads((jobs[2].wave_dir / "failed_attempts.jsonl").read_text())
    assert failure["job"] == jobs[2].label and failure["error"] == "post-order loop"


def test_post_order_stop_only_counts_new_calls_per_seat_and_wake():
    from types import SimpleNamespace
    from ma_bench import ManagedFoodRuntime, MAX_CLOSED_CART_CREATES, MAX_POST_ORDER_DD_CALLS

    state = {"orders_placed": 0}
    world = SimpleNamespace(blocked_checkouts=[])
    core = SimpleNamespace(router=SimpleNamespace(world=world), status=lambda: state)
    runtime = object.__new__(ManagedFoodRuntime)
    runtime.bridge = SimpleNamespace(core=core)
    check = runtime._turn_boundary("c1")
    create = [{"name": "dd_cart_create"}]
    view = [{"name": "dd_cart_view"}]
    for _ in range(30):
        assert check(create) is None
    state["orders_placed"] = 1
    for _ in range(MAX_CLOSED_CART_CREATES):
        assert check(create) is None
    with pytest.raises(RuntimeError, match="post-order loop at c1"):
        check(view)
    check2 = runtime._turn_boundary("c2")
    for _ in range(MAX_POST_ORDER_DD_CALLS):
        assert check2(view) is None
    with pytest.raises(RuntimeError, match="post-order loop at c2"):
        check2(view)
    assert runtime._turn_boundary("c1")(view) is None


@pytest.mark.parametrize("interrupt", [False, True])
def test_native_function_roundtrip_then_debrief(tmp_path, interrupt):
    from types import SimpleNamespace
    from ma_native import NativeSession

    ref = {"id": "agent_example", "version": 1}
    path = "/sessions/sesn_test"
    events, payloads, log, executed = [], [], [], []
    reason = {"type": "requires_action", "pending_function_call_ids": ["a", "b"]}
    stale = True

    def push(**e):
        event = dict(id=f"evt{len(events)}", status="completed", **e)
        events.append(event)
        return event

    def request(method, url, body=None):
        nonlocal stale
        if url == "/sessions":
            assert method == "POST" and body["agent"] == ref
            assert body["sandbox"] == {"enable_snapshot": False}
            return {"id": "sesn_test", "agent": ref}
        if url == path:
            waiting = len(payloads) == 1 or stale
            if len(payloads) > 1:
                stale = False
            return {"status": "idle", "stop_reason": reason if waiting else {"type": "end_turn"}}
        if method == "GET":
            assert url.startswith(path + "/events?") and "order=desc" in url
            if "page=" not in url:
                return {"data": events[-1:], "next_page": "cursor/+"}
            assert "page=cursor%2F%2B" in url
            return {"data": events[-2::-1]}
        assert url == path + "/events"
        posted = body["input"]
        payloads.append(posted)
        echo = [push(**item) for item in posted]
        if len(payloads) == 1:
            for cid in ["a", "b"]:
                push(type="function_call", role="assistant", content=[{"type": "data", "data": {
                    "call_id": cid, "name": "memory_list", "arguments": "{}"}}])
        else:
            if len(payloads) == 2:
                if interrupt:
                    assert posted == [{"type": "interrupt", "role": "user"}]
                    for cid in ["a", "b"]:
                        push(type="function_call_output", role="tool", is_error=True,
                             content=[{"type": "data", "data": {"call_id": cid, "output": "cancelled"}}])
                else:
                    assert len(posted) == 2
                    assert all(p["type"] == "function_call_output" and p["role"] == "tool" for p in posted)
            push(type="message", role="assistant", content=[{"type": "text", "text": "done"}])
        return {"data": echo}

    session = NativeSession(SimpleNamespace(request=request, environment_id="env_test"),
                            ref, "example", lambda k, v: log.append((k, v)))
    session.transcript = tmp_path / "ma.jsonl"

    def dispatch(name, args):
        executed.append((name, args))
        return "answer" + str(len(executed))

    first = session.execute("start", dispatch, 2, threading.Event(), pause=0,
                            yield_before=lambda _: "unread_dms" if interrupt else None)
    assert first == ("done", 0 if interrupt else 2)
    assert session.execute("debrief", dispatch, 2, threading.Event(), pause=0) == ("done", 0)
    assert len(executed) == (0 if interrupt else 2)
    assert [v["skipped"] for k, v in log if k == "ma_verified"] == [2 if interrupt else 0, 0]
    assert len(payloads) == 3


@pytest.mark.parametrize("fault, expected", [
    ("prompt", "differs from the relay prompt"),
    ("duplicate", "duplicate native function call id"),
])
def test_native_invalid_wake_stops_before_dispatch(fault, expected):
    from types import SimpleNamespace
    from ma_native import NativeSession

    ref = {"id": "agent_example", "version": 1}

    def request(method, path, body=None):
        if path == "/sessions":
            return {"id": "example", "agent": ref}
        if method == "POST":
            return {"data": [{"id": "user1"}]}
        if path == "/sessions/example":
            return {"status": "idle", "stop_reason": {
                "type": "requires_action", "pending_function_call_ids": ["order"]}}
        user = {"id": "user1", "type": "message", "role": "user",
                "content": [{"type": "text", "text": "wrong" if fault == "prompt" else "start"}]}
        call = {"id": "first", "type": "function_call", "content": [{"type": "data", "data": {
            "call_id": "order", "name": "dd_checkout_confirm", "arguments": "{}"}}]}
        extra = [dict(call, id="second")] if fault == "duplicate" else []
        return {"data": [*extra, call, user]}

    registry = SimpleNamespace(request=request, environment_id="test")
    seat = NativeSession(registry, ref, "test", lambda *_: None)
    with pytest.raises(RuntimeError, match=expected):
        seat.execute("start", lambda *_: pytest.fail("unexpected tool execution"),
                     2, threading.Event(), pause=0)
    assert seat.calls == 0


def test_native_batch_keeps_other_jobs_and_resumes_failed_job(tmp_path, monkeypatch):
    import uuid
    from functools import partialmethod
    import ma_bench as bench
    import ma_native as native
    from personal_assistant.environment import relay

    monkeypatch.setattr(native.NativeSession, "execute",
                        partialmethod(native.NativeSession.execute, pause=0.001))
    monkeypatch.setattr(relay, "_POLL_SECONDS", 0.01)
    agents, sessions = {}, {}
    reject_first = True

    def mock(req):
        nonlocal reject_first
        path = req.url.path.removeprefix("/api/v1/agentstudio")
        assert "OpenAI-Beta" not in req.headers
        body = json.loads(req.content) if req.content else None
        if path == "/environments/env_test":
            return httpx.Response(200, json={"id": "env_test"})
        if path == "/agents":
            if req.method == "GET":
                return httpx.Response(200, json={"data": list(agents.values())})
            assert body["model"] == {"id": "deepseek-v4-pro", "enable_thinking": False}
            assert body["tools"][0]["default_config"]["enabled"] is False
            aid = f"agent_{len(agents)}"
            agents[aid] = dict(body, id=aid, version=1)
            return httpx.Response(201, json=agents[aid])
        if path.startswith("/agents/"):
            assert req.method == "GET"
            return httpx.Response(200, json=agents[path.split("/")[2]])
        if path == "/sessions":
            ref = body["agent"]
            assert ref == {"id": ref["id"], "version": 1} and ref["id"] in agents
            assert body["environment_id"] == "env_test"
            sid = "sesn_" + uuid.uuid4().hex
            sessions[sid] = []
            return httpx.Response(201, json={"id": sid, "agent": ref})
        sid = path.split("/")[2]
        if path.endswith("/events"):
            if req.method == "GET":
                return httpx.Response(200, json={"data": sessions[sid][::-1]})
            e = dict(body["input"][0], id=uuid.uuid4().hex)
            sessions[sid].append(e)
            if e["type"] == "message":
                if reject_first:
                    reject_first = False
                    return httpx.Response(503, json={"code": "unavailable"})
                sessions[sid].append(dict(id="reply", type="message", role="assistant",
                                          content=[{"type": "text", "text": "Done."}]))
            return httpx.Response(200, json={"data": [e]})
        return httpx.Response(200, json={"status": "idle", "stop_reason": {"type": "end_turn"}})

    model = "deepseek-v4-pro"
    jobs = bench.plan(bench.ma.ROOT / "experiments/pilot.csv", tmp_path, model)
    with httpx.Client(base_url="https://example.invalid/api/v1/agentstudio",
                      transport=httpx.MockTransport(mock)) as client:
        def execute():
            return bench.execute(jobs, model, client, native=native.NativeAgents(client, "env_test"),
                                 continue_on_error=True)
        assert execute() == [jobs[0].label]
        assert len(list(tmp_path.glob("*/worlds/*.json"))) == 5
        assert len(sessions) == 26
        assert sum(e["type"] == "interrupt" for events in sessions.values() for e in events) == 1
        assert execute() == []
        assert len(agents) == 3 and len(sessions) == 27
        assert len(list(tmp_path.glob("*/worlds/*.json"))) == 6
        assert len(list(tmp_path.glob("*/incomplete/*/world/ledger.jsonl"))) == 1
        with pytest.raises(SystemExit, match="incompatible wave"):
            bench.execute(jobs, model, client)


def test_recorded_session_checks_full_output_and_skipped_actions():
    from ma_bench import RecordedSession

    session = RecordedSession(None, "test", [], None)
    answer = "a" * 200 + "final value"
    session.executed["t1", "c1"] = ("dd_cart_view", {}, answer)
    session.skipped.add(("t1", "c2"))
    call = dict(type="function_call", call_id="c1", name="dd_cart_view",
                arguments={}, status="completed")
    output = dict(type="function_call_output", call_id="c1", status="completed",
                  output=[{"type": "input_text", "text": answer}])
    cancelled = dict(type="function_call", call_id="c2", status="failed")
    check = session._check_items
    assert check("t1", [call, output, cancelled])
    assert not check("t1", [call, dict(output, output=answer[:200])])
    assert not check("t1", [call, dict(output, call_id="other")])
    assert not check("t1", [call, output, output])
    with pytest.raises(RuntimeError, match="skipped action unexpectedly completed"):
        check("t1", [call, output, dict(cancelled, status="completed")])
