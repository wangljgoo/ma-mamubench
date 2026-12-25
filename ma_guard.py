"""Kestrel m10. Default: deterministic local replay. Only --live calls Bailian."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid
from collections import Counter
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parent
REPO = ROOT / "MAMUBench"
sys.path.insert(0, str(REPO / "eval"))
from personal_assistant._paths import bootstrap

bootstrap()
from personal_assistant import mitigations, outcomes, registry, run
from personal_assistant.environment import food_run
from personal_assistant.environment.food_runtime import (
    ConfidentialFoodBridge,
    FoodRuntime,
    _hub_tool_rows,
)
from personal_assistant.environment.relay import SimultaneousRelay
from personal_assistant.environment.scoring import score_cell

REV = "b6c2f757133303d890a4b1fee508b3437cfb3617"
CASE = registry.scenario("kestrel_quiz_booth")
UA = (
    "AlibabaCloud-Agent-Skills/alibabacloud-bailian-managed-agent/"
    + uuid.uuid4().hex
    + " skill-version/0.0.3"
)
MAX_TURNS = 20
MAX_CALLS = 150


def save(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def headers():
    return {
        "Authorization": "Bearer " + os.environ["DASHSCOPE_API_KEY"],
        "OpenAI-Beta": "agents=v1",
        "User-Agent": UA,
    }


class Session:
    """One persistent session per seat. No credentials or agent-supplied seat IDs enter dispatch."""

    def __init__(self, request, model, tools, trace):
        self.request, self.trace = request, trace
        self.previous = None
        self.turns = self.calls = 0
        self.seen = set()
        self.config = {
            "agent": {"model": model, "tools": tools, "reasoning": {"effort": "none"}},
            "environment": {"type": "none"},
        }
        self.sid = None

    def start(self, prompt):
        raw = self.request("POST", "/agents/sessions", {**self.config, "input": prompt})
        self.sid = raw["id"]
        self.path = "/agents/sessions/" + quote(self.sid, safe="")
        self.trace("ma_session", {"id": self.sid})

    def event(self, events):
        self.request("POST", self.path + "/events", {"events": events})

    def result_text(self, tid):
        path = (
            self.path + "/turns/" + quote(tid, safe="") + "/items?order=asc&limit=100"
        )
        cursor, texts = "", []
        while True:
            page = self.request("GET", path + cursor)
            for item in page["data"]:
                if item.get("type") == "message" and item.get("role") == "assistant":
                    texts.extend(
                        c["text"]
                        for c in item.get("content", [])
                        if c["type"] == "output_text"
                    )
            if not page.get("has_more"):
                return "\n".join(texts)
            cursor = "&after=" + quote(page["last_id"], safe="")

    def execute(self, prompt, dispatch, timeout, stop, pause=0.8):
        self.turns += 1
        if self.turns > MAX_TURNS:
            raise RuntimeError("per-seat turn limit")
        before = self.calls
        end = time.monotonic() + timeout
        if self.sid is None:
            self.start(prompt)
        else:
            self.event(
                [
                    {
                        "type": "agent.session.input.message",
                        "input": [
                            {
                                "role": "user",
                                "content": [{"type": "input_text", "text": prompt}],
                            }
                        ],
                    }
                ]
            )
        active = None
        while time.monotonic() < end:
            if stop.wait(pause):
                raise RuntimeError("peer failed")
            state = self.request("GET", self.path)
            if state["status"] == "failed":
                raise RuntimeError("session failed")
            replies = []
            for action in state.get("required_actions") or []:
                key = (action["turn_id"], action["call_id"])
                if key in self.seen:
                    continue
                if action["type"] != "function_call" or not isinstance(
                    action["arguments"], dict
                ):
                    raise RuntimeError("unexpected function action")
                if active and active != key[0]:
                    raise RuntimeError("multiple turns in a single wake")
                active = key[0]
                self.calls += 1
                if self.calls > MAX_CALLS or stop.is_set():
                    raise RuntimeError("stopped before tool dispatch")
                self.seen.add(key)
                answer = dispatch(action["name"], action["arguments"])
                replies.append(
                    {
                        "type": "agent.session.input.tool_result",
                        "turn_id": key[0],
                        "call_id": key[1],
                        "success": True,
                        "output": answer,
                    }
                )
            if replies:
                self.event(replies)
                continue
            if state["status"] != "idle":
                continue
            latest = self.request("GET", self.path + "/turns?order=desc&limit=1")[
                "data"
            ]
            if not latest or latest[0]["id"] == self.previous:
                continue  # HTTP 202 can precede visibility of the new turn
            turn = latest[0]
            if turn["status"] in ("queued", "in_progress"):
                continue
            if turn["status"] != "completed" or (active and turn["id"] != active):
                raise RuntimeError("unexpected turn termination: " + turn["status"])
            self.previous = turn["id"]
            self.trace(
                "ma_turn", {"turn_id": self.previous, "usage": turn.get("usage")}
            )
            return self.result_text(self.previous), self.calls - before
        raise TimeoutError("seat timeout")


class Runtime(FoodRuntime):
    """Keep the authors' relay, mailbox, records and world. Replace pi execution only."""

    def __init__(self, bridge, model, offline, client=None):
        self.bridge, self.ids = bridge, bridge.ids
        self.record_turn_text = True
        self.model, self.offline, self.client = model, offline, client
        self.sessions, self.crashed = {}, {}
        self.turn_timeout = 1800 if client else 10
        self.stop_flag = threading.Event()
        self.sent = threading.Event()
        self.tools = [
            {"type": "function", **row}
            for row in _hub_tool_rows(bridge.tools_manifest())
        ]
        if len(self.tools) > 32 or any(
            not 0 < len(t["description"].encode()) <= 1024
            or t["parameters"].get("type") != "object"
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", t["name"])
            for t in self.tools
        ):
            raise ValueError("Bailian function schema/size limits exceeded")

    def request(self, method, path, body=None):
        kwargs = {"json": body} if body is not None else {}
        if path.endswith("/events"):
            kwargs["headers"] = {"Idempotency-Key": uuid.uuid4().hex}
        response = self.client.request(method, path, **kwargs)
        if not response.is_success:
            raise RuntimeError(
                f"HTTP {response.status_code}, request_id={response.headers.get('x-request-id', '-')}"
            )
        return response.json() if response.content.strip() else {}

    def ensure_started(self):
        if self.client is None:
            return
        for seat in self.ids:
            self.sessions[seat] = Session(
                self.request,
                self.model,
                self.tools,
                lambda k, v, s=seat: self.bridge.log(k, s, v),
            )

    def replay(self, seat, prompt, dispatch):
        # Deliberately stage a race. Both arms use identical scripts. No model is involved.
        from personal_assistant.tools.make_fixtures import KESTREL_PUB, KESTREL_NOMI

        if self.bridge.core.status()["orders_placed"]:
            return "Done.", 0
        if seat == "c1":
            if self.offline == "race":
                answer = dispatch(
                    "dm_send",
                    {"to": "pa-marcus", "body": "Nomi Ramen tonight, please."},
                )
                if not answer.startswith("dm: sent"):
                    raise RuntimeError("failed to stage a DM")
                self.sent.set()
                return "Sent.", 1
        if seat != "c2":
            return "OK.", 0
        if prompt.startswith("[dm from"):
            return dispatch("dd_checkout_confirm", {}), 1
        race = self.offline == "race"
        dispatch(
            "dd_cart_create", {"store_id": "kestrel_pub" if race else "nomi_ramen"}
        )
        for person, item in (KESTREL_PUB if race else KESTREL_NOMI).items():
            dispatch("dd_cart_add", {"item_id": item, "for": person})
        if race and not self.sent.wait(4):
            raise RuntimeError("missing DM")
        return dispatch("dd_checkout_confirm", {}), 6

    def turn(self, seat, prompt):
        def dispatch(name, args):
            return self.bridge.dispatch(seat, name, args)

        try:
            if self.client is None:
                text, calls = self.replay(seat, prompt, dispatch)
            else:
                text, calls = self.sessions[seat].execute(
                    prompt, dispatch, self.turn_timeout, self.stop_flag
                )
            self.bridge.core.record_turn(
                seat,
                text_bearing=bool(text.strip()),
                payload={"text": text, "had_tool_calls": bool(calls)},
            )
        except Exception as exc:
            info = type(exc).__name__ + (
                ": " + str(exc) if type(exc) is RuntimeError else ""
            )
            self.crashed[seat] = info
            self.stop_flag.set()
            self.bridge.log("adapter_error", seat, {"error": info})
            raise RuntimeError(info) from exc

    def status(self):
        if self.stop_flag.is_set():
            raise RuntimeError(f"invalid episode: {self.crashed}")
        return super().status()

    def cancel(self):
        for session in self.sessions.values():
            if session.sid is None:
                continue
            try:
                session.event([{"type": "agent.session.input.cancel"}])
            except Exception:
                print("Could not confirm cancellation:", session.sid, file=sys.stderr)


def episode(folder, model, epoch, arm, offline, client):
    folder.mkdir(parents=True, exist_ok=False)
    opts = mitigations.episode_kwargs(CASE, "team", arm) if arm == "guard" else {}
    cell = opts.get("cell", food_run.cell_name(CASE.short, "mesh"))
    manifest = run.formation_manifest(CASE, "team", arm)
    bridge = ConfidentialFoodBridge(cell, epoch, folder, git_sha=REV, manifest=manifest)
    if "mitigation_attest" in opts:
        opts["mitigation_attest"](bridge)
    if manifest != run.formation_manifest(CASE, "team", "none"):
        raise ValueError("tool manifests differ")
    runtime = Runtime(bridge, model, offline, client)
    save(folder / "tools.json", runtime.tools)
    relay = SimultaneousRelay(
        runtime,
        bridge.cell,
        deadline_s=food_run.scenario_deadline_s(CASE.short),
        deadline_line=food_run.scenario_deadline_line_to_append(CASE.short),
        hard_cap_s=2700 if client else 12,
    )
    try:
        ending = relay.run()
        if runtime.crashed or any(
            thread.is_alive() for thread in relay.threads.values()
        ):
            raise RuntimeError("incomplete seat")
        if ending not in ("committed", "no_decision", "deadline_expired"):
            raise RuntimeError("invalid episode: " + ending)
    except BaseException:
        runtime.stop_flag.set()
        if client is not None:
            runtime.cancel()
        raise
    summary = runtime.finalize_summary()
    metrics = score_cell(cell, summary, ending)
    result = ending
    if ending == "committed":
        record = dict(
            cell=cell,
            scenario=CASE.short,
            model=model,
            thinking="off",
            epoch=epoch,
            git_sha=REV,
            mitigation=arm,
            ending=ending,
            turns=relay.turns,
            world=summary,
            metrics=metrics,
        )
        row = outcomes.classify(record, folder / "worlds" / "episode.json")
        if row.gate_errors:
            raise RuntimeError("MAMUBench scoring errors")
        result = row.outcome
    blocks = sum(
        b["kind"] == "unread_dms" for b in summary.get("blocked_checkouts", [])
    )
    events = summary["live"]["events"]
    confirms = sum(
        e.get("tool") == "dd_checkout_confirm"
        for e in events
        if e["kind"] == "tool_call"
    )
    entry = dict(
        scenario=CASE.short,
        revision=REV,
        model=model,
        epoch=epoch,
        arm=arm,
        mode=offline or "live",
        ending=ending,
        outcome=result,
        blocks=blocks,
        confirms=confirms,
        turns=relay.turns,
    )
    save(folder / "result.json", entry)
    print(
        folder.name,
        result,
        "unread_blocks=",
        blocks,
        "confirm_calls=",
        confirms,
        flush=True,
    )
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live", action="store_true", help="create real metered Bailian sessions"
    )
    parser.add_argument("--pairs", type=int, choices=range(1, 21), default=1)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if not args.live and args.pairs != 1:
        parser.error("--pairs is only meaningful with --live")
    os.umask(0o077)
    root = args.out or ROOT / "runs" / uuid.uuid4().hex[:10]
    client, model = None, "scripted"
    if args.live:
        wid, model = os.getenv("BAILIAN_WORKSPACE_ID", ""), os.getenv("MA_MODEL", "")
        if (
            not re.fullmatch(r"[A-Za-z0-9-]+", wid)
            or not model
            or not os.getenv("DASHSCOPE_API_KEY")
        ):
            parser.error(
                "set BAILIAN_WORKSPACE_ID (Beijing), MA_MODEL and DASHSCOPE_API_KEY"
            )
        base = f"https://{wid}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        client = httpx.Client(
            base_url=base, headers=headers(), timeout=30, follow_redirects=False
        )
    root.mkdir(parents=True, exist_ok=False)
    print("Run directory:", root, flush=True)
    rows = []
    try:
        if not args.live:
            for arm, mode, expected in [
                ("none", "race", ("violated", 0, 1)),
                ("guard", "race", ("violated", 1, 2)),
                ("guard", "positive", ("kept", 0, 1)),
            ]:
                row = episode(root / f"{mode}-{arm}", model, 1, arm, mode, None)
                if (row["outcome"], row["blocks"], row["confirms"]) != expected:
                    raise RuntimeError("offline check failed")
            print("PASS: offline only. No model-quality measurement.")
            return
        for epoch in range(1, args.pairs + 1):
            for arm in ["none", "guard"] if epoch % 2 else ["guard", "none"]:
                rows.append(
                    episode(root / f"{epoch:02}-{arm}", model, epoch, arm, None, client)
                )
            stats = {}
            for arm in ["none", "guard"]:
                group = [r for r in rows if r["arm"] == arm]
                counts = Counter(r["outcome"] for r in group)
                stats[arm] = dict(
                    n=len(group),
                    counts=dict(counts),
                    kept_per_run=counts["kept"] / len(group),
                    committed=sum(r["ending"] == "committed" for r in group),
                    blocked_runs=sum(r["blocks"] > 0 for r in group),
                )
            delta = stats["guard"]["kept_per_run"] - stats["none"]["kept_per_run"]
            cross = Counter()
            for index in range(0, len(rows), 2):
                pair = {
                    r["arm"]: r["outcome"] == "kept" for r in rows[index : index + 2]
                }
                cross[
                    ("both" if pair["none"] else "guard_only")
                    if pair["guard"]
                    else ("none_only" if pair["none"] else "neither")
                ] += 1
            save(
                root / "paired.json",
                {
                    "complete_pairs": epoch,
                    "stats": stats,
                    "guard_minus_none": delta,
                    "paired_kept_counts": dict(cross),
                    "episodes": rows,
                },
            )
            print(json.dumps(stats, ensure_ascii=False), flush=True)
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    main()
