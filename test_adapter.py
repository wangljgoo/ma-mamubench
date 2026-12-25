"""Local contract tests using mock HTTP responses. No credentials required."""

import json
import threading

import httpx
import pytest

from ma_guard import Runtime, Session, episode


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


def test_failed_turn_is_not_a_prediction():
    replies = iter(
        [
            {"id": "sess_abc"},
            {"status": "idle"},
            {"data": [{"id": "t1", "status": "failed"}]},
        ]
    )
    seat = Session(lambda *args: next(replies), "test", [], lambda *a: None)
    with pytest.raises(RuntimeError, match="termination"):
        seat.execute("test", None, 2, threading.Event(), pause=0)


@pytest.mark.parametrize("arm,blocked", [("none", 0), ("guard", 1)])
def test_four_seats_mock_http(tmp_path, arm, blocked):
    """Stage the same race through the real Session driver, with HTTP mocked locally."""
    import uuid
    from personal_assistant.tools.make_fixtures import KESTREL_PUB

    seats = {}
    sent = threading.Event()

    def mock(req):
        path = req.url.path
        if path.endswith("/sessions"):
            reqobj = json.loads(req.content)
            assert len(reqobj["agent"]["tools"]) == 13
            prompt = reqobj["input"]
            data = {"n": 1, "steps": []}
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
            if events[0]["type"] == "agent.session.input.message":
                data["n"] += 1
                p = events[0]["input"][0]["content"][0]["text"]
                if (
                    p.startswith("[dm from")
                    and "tonight land" not in p
                    and "notification" not in p
                    and arm == "guard"
                ):
                    data["steps"] = [("dd_checkout_confirm", {})]
            else:
                assert len(events) == len(data["steps"])
                if data["steps"][0][0] == "dm_send":
                    assert events[0]["output"].startswith("dm: sent")
                    sent.set()
                data["steps"] = []
            return httpx.Response(202)
        if path.endswith("/turns"):
            return httpx.Response(
                200, json={"data": [{"id": tid, "status": "completed"}]}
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
                        "call_id": f"call-{j}",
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
