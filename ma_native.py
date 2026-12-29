"""Bailian Managed Agent API (/api/v1/agentstudio), with local benchmark tools."""

from hashlib import sha256
import json
import threading
import time
import uuid
from urllib.parse import quote, urlencode

import httpx

MAX_CALLS = 150
MAX_TURNS = 20


class RequestPacer:
    """Space inference triggers across all seats. Never replay a POST or tool."""

    def __init__(self, tokens_per_minute):
        if tokens_per_minute <= 0:
            raise ValueError("expected positive tokens per minute")
        self.tpm = tokens_per_minute
        self.lock = threading.Lock()
        self.next_slot = 0.0

    def wait(self, tokens, stop, deadline):
        with self.lock:
            now = time.monotonic()
            slot = max(now, self.next_slot)
            if slot >= deadline:
                raise TimeoutError("seat timeout while pacing")
            self.next_slot = slot + 60 * tokens / self.tpm
        delay = slot - now
        if stop.wait(delay):
            raise RuntimeError("peer failed")
        if time.monotonic() >= deadline:
            raise TimeoutError("seat timeout while pacing")
        return delay


def path_id(value):
    return quote(value, safe="")


def api(client, method, path, body=None):
    # A missing acknowledgement does not imply a failed write. Never retry POST.
    for attempt in range(4 if method == "GET" else 1):
        try:
            r = client.request(method, path, json=body)
        except httpx.TransportError:
            if method != "GET" or attempt == 3:
                raise
        else:
            if r.is_success:
                return r.json() if r.content else {}
            if method != "GET" or attempt == 3 or r.status_code not in (429, 500, 502, 503, 504):
                try:
                    info = r.json()
                except ValueError:
                    info = {}
                error = info.get("error")
                code = info.get("code") or (error.get("code") if isinstance(error, dict) else None)
                rid = r.headers.get("x-request-id") or info.get("request_id")
                raise RuntimeError(f"{method} {path.split('?')[0]} HTTP {r.status_code} {code} request_id={rid}")
        time.sleep(0.6 * 2**attempt)


def pages(request, path, **params):
    cursors = set()
    while True:
        data = request("GET", path + "?" + urlencode(dict(limit=100, **params)))
        yield from data["data"]
        token = data.get("next_page")
        if not token:
            return
        if token in cursors:
            raise RuntimeError("repeated Managed Agent pagination cursor")
        cursors.add(token)
        params["page"] = token


def agent_spec(model, formation, tools):
    digest = sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest()[:8]
    domain = "trip" if any(t.get("name") == "trip_search" for t in tools) else "food"
    return {
        "name": f"MAMUBench-{model}-{formation}-{digest}",
        "description": f"MAMUBench Personal Assistant / {formation} / local {domain} tools",
        "model": {"id": model, "enable_thinking": False},
        "tools": [{"type": "builtin_toolkit", "default_config": {"enabled": False}},
                  *tools],
    }


def verify_agent(data, spec):
    model = data["model"]
    if model.get("id") != spec["model"]["id"] or model.get("enable_thinking") is not False:
        raise RuntimeError("unexpected MA model or thinking mode")
    if any(data.get(k) for k in ("system", "skills", "mcp_servers")):
        raise RuntimeError("unexpected MA instructions or extra integrations")
    functions = []
    for tool in data["tools"]:
        if tool["type"] == "function":
            functions.append(tool)
        elif (tool["type"] != "builtin_toolkit" or
              tool["default_config"]["enabled"] is not False or
              any(t.get("enabled") for t in tool.get("configs") or [])):
            raise RuntimeError("unexpected MA toolkit")
    if functions != spec["tools"][1:]:
        raise RuntimeError("stored MA tools differ from the benchmark manifest")


class NativeAgents:
    """Reuse only matching, read-back-verified agents. Never update shared resources."""

    def __init__(self, client, environment_id, *, pacer=None):
        self.pacer = pacer
        self.client = client
        self.environment_id = environment_id
        env = self.request("GET", "/environments/" + path_id(environment_id))
        if env["id"] != environment_id or env.get("archived_at") or env.get("start_hook_script"):
            raise RuntimeError("expected an active benchmark environment without a startup hook")
        self.agents = {a["name"]: a for a in pages(self.request, "/agents")
                       if a["name"].startswith("MAMUBench-")}

    def request(self, method, path, body=None):
        return api(self.client, method, path, body)

    def resolve(self, model, formation, tools):
        spec = agent_spec(model, formation, tools)
        name = spec["name"]
        if name not in self.agents:
            self.agents[name] = self.request("POST", "/agents", spec)
        agent = self.request("GET", "/agents/" + path_id(self.agents[name]["id"]))
        verify_agent(agent, spec)
        return {"id": agent["id"], "version": agent["version"]}


def call_data(event):
    blocks = [p["data"] for p in event["content"] if p["type"] == "data"]
    if len(blocks) != 1 or not blocks[0].get("call_id"):
        raise RuntimeError("invalid native function event")
    return blocks[0]


def action(event):
    data = call_data(event)
    args = data["arguments"]
    if isinstance(args, str):
        args = json.loads(args)
    if not isinstance(args, dict):
        raise RuntimeError("invalid function arguments")
    return {"name": data["name"], "arguments": args}


class NativeSession:
    """One persistent native Session per seat. One user event per relay wake."""

    def __init__(self, registry, ref, title, trace):
        self.request = registry.request
        self.pacer = getattr(registry, "pacer", None)
        self.ref, self.environment_id = ref, registry.environment_id
        self.title, self.trace = title, trace
        self.sid = None
        self.turns = self.calls = 0
        self.history = {}

    def pace(self, stop, deadline, *, prompt="", tools=0):
        if not self.pacer:
            return
        # Latest actual context plus a reserve for the next input. Reserve *before*
        # dispatch, so already executed calls can return their results immediately.
        estimate = 3200
        for event in reversed(self.history.values()):
            if event["type"] == "model_request_end":
                data = next((c["data"] for c in event["content"] if c.get("data")), {})
                if data.get("input_tokens"):
                    estimate = data["input_tokens"] + (data.get("output_tokens") or 0)
                    break
        estimate += max(512, len(prompt.encode()) // 3, 850 * tools)
        waited = self.pacer.wait(estimate, stop, deadline)
        self.trace("ma_pace", {"estimated_tokens": estimate, "wait_s": round(waited, 3)})

    def start(self):
        state = self.request("POST", "/sessions", {
            "agent": self.ref, "environment_id": self.environment_id,
            "sandbox": {"enable_snapshot": False}, "title": self.title,
        })
        self.sid = state["id"]
        self.path = "/sessions/" + path_id(self.sid)
        self.trace("ma_session", {"id": self.sid, "agent": self.ref,
                                  "environment_id": self.environment_id})
        if state["agent"]["id"] != self.ref["id"] or state["agent"]["version"] != self.ref["version"]:
            raise RuntimeError("Managed Agent snapshot mismatch")

    def send(self, events):
        response = self.request("POST", self.path + "/events", {"input": events})
        if len(response["data"]) != len(events):
            raise RuntimeError("incomplete Managed Agent event acknowledgement")
        return response["data"]

    def cancel(self):
        if self.sid:
            self.send([{"role": "user", "type": "interrupt"}])

    def refresh(self):
        # Read back to the last durable event. Never execute a tool from an SSE
        # fragment or assume the POST acknowledgement is a completed turn.
        fresh = []
        for e in pages(self.request, self.path + "/events", order="desc"):
            if e["id"] in self.history:
                break
            fresh.append(e)
        for e in reversed(fresh):
            self.history[e["id"]] = e

    def wake_events(self, mid, marker):
        current = []
        for e in reversed(self.history.values()):
            current.append(e)
            if e["type"] == "message" and e.get("role") == "user":
                if e["id"] == mid or (e.get("metadata") or {}).get("wake") == marker:
                    return list(reversed(current))
                break
        return []

    def record(self, events, mid, executed, skipped, reason):
        calls, outputs = {}, {}
        text = []
        for e in events:
            kind = e["type"]
            if kind == "function_call":
                cid = call_data(e)["call_id"]
                if cid in calls:
                    raise RuntimeError("duplicate native function call id")
                calls[cid] = action(e)
            elif kind == "function_call_output":
                d = call_data(e)
                cid = d["call_id"]
                if cid in skipped and e.get("is_error"):
                    continue
                if cid in outputs or e.get("is_error"):
                    raise RuntimeError("duplicate or failed function output")
                outputs[cid] = d["output"]
            elif kind == "message" and e.get("role") == "assistant":
                text.extend(p["text"] for p in e["content"] if p["type"] == "text")
        if calls.keys() != executed.keys() | skipped or outputs.keys() != executed.keys():
            return None
        if any((calls[k], outputs[k]) != v for k, v in executed.items()):
            raise RuntimeError("native tool result or argument mismatch")
        if not reason and not any(t.strip() for t in text):
            return None
        with self.transcript.open("a", encoding="utf-8") as file:
            for e in events:
                if e["type"] not in ("message", "function_call", "function_call_output", "interrupt"):
                    continue
                row = {"type": "ma_event", "turn_id": mid, "item": e}
                if e["type"] == "message":
                    row.update(type="message", message=e)
                elif e["type"] == "function_call_output":
                    row.update(type="message", message={"role": "toolResult"})
                file.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.trace("ma_turn", {"turn_id": mid, "status": "cancelled" if reason else "completed"})
        self.trace("ma_verified", {"turn_id": mid, "calls": len(executed), "skipped": len(skipped)})
        return "\n".join(text), len(executed)

    def execute(self, prompt, dispatch, timeout, stop, pause=0.8, *, yield_before=None):
        self.turns += 1
        if self.turns > MAX_TURNS:
            raise RuntimeError("per-seat turn limit")
        end = time.monotonic() + timeout
        if self.sid is None:
            self.start()
        if stop.is_set():
            raise RuntimeError("peer failed")
        self.pace(stop, end, prompt=prompt)
        marker = uuid.uuid4().hex
        mid = self.send([{"role": "user", "type": "message", "metadata": {"wake": marker},
                          "content": [{"type": "text", "text": prompt}]}])[0]["id"]
        executed, skipped = {}, set()
        reason = None
        stalled = 0
        while time.monotonic() < end:
            if stop.wait(pause):
                raise RuntimeError("peer failed")
            state = self.request("GET", self.path)
            if state["status"] in ("running", "rescheduling"):
                stalled = 0
                continue
            if state["status"] != "idle":
                raise RuntimeError(f"Managed Agent status: {state['status']}")
            why = state.get("stop_reason") or {}
            tag = why.get("type")
            self.refresh()
            events = self.wake_events(mid, marker)
            stalled += 1
            if stalled > 15:
                raise RuntimeError(f"no progress at idle/{tag}, events={len(events)}, calls={len(executed)}")
            if not events:
                continue
            # Check the user event received by the service before allowing a
            # tool to change the simulated world, even on a later DM wake.
            delivered = "".join(part["text"] for part in events[0]["content"]
                                if part["type"] == "text")
            if delivered != prompt:
                raise RuntimeError("native user message differs from the relay prompt")
            for e in events:
                if e['type'] in ("error", "tool_call", "mcp_call", "tool_approval_request"):
                    raise RuntimeError(f"unexpected MA event {e['type']}: {(e.get('error') or {}).get('code')}")
            if tag == "requires_action":
                if reason:
                    continue
                # Native self-hosted functions and approval gates have different
                # pending lists. Only execute calls found in this wake's history.
                ids = why.get("pending_function_call_ids") or why.get("pending_call_ids") or []
                available = {}
                for event in events:
                    if event["type"] == "function_call":
                        cid = call_data(event)["call_id"]
                        if cid in available:
                            raise RuntimeError("duplicate native function call id")
                        available[cid] = event
                if not ids or not all(k in available for k in ids):
                    continue
                pending = {k: action(available[k]) for k in ids if k not in executed}
                if not pending:
                    continue
                self.pace(stop, end, tools=len(pending))
                reason = yield_before(pending.values()) if yield_before else None
                if reason:
                    self.cancel()
                    skipped.update(pending)
                    self.trace("ma_yield", {"turn_id": mid, "reason": reason, "skipped": len(skipped)})
                    continue
                if self.calls + len(pending) > MAX_CALLS:
                    raise RuntimeError(f"per-seat tool call limit ({MAX_CALLS})")
                replies = []
                for k, a in pending.items():
                    if stop.is_set():
                        raise RuntimeError("peer failed")
                    output = dispatch(a["name"], a["arguments"])
                    self.calls += 1
                    executed[k] = (a, output)
                    replies.append({"type": "function_call_output", "role": "tool",
                                    "content": [{"type": "data", "data": {"call_id": k, "output": output}}]})
                self.send(replies)
                stalled = 0
            elif tag == "end_turn" or reason:
                result = self.record(events, mid, executed, skipped, reason)
                if result is not None:
                    return result
            elif tag:
                raise RuntimeError(f"Managed Agent stop: {tag}")
        raise TimeoutError("seat timeout")
