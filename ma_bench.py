"""Run original MAMUBench Personal Assistant jobs on Bailian MA. Default: print the plan."""

import argparse
from functools import partial
import json
import os
from pathlib import Path
import re
import time
import uuid

import ma_guard as ma
from ma_native import NativeAgents, RequestPacer
from personal_assistant import report, run
from personal_assistant.environment import food_run, trip_run
from personal_assistant.environment.trip_runtime import TripBridge, TripRuntime

MAX_CLOSED_CART_CREATES = 3
MAX_POST_ORDER_DD_CALLS = 20


def _archive_incomplete(run_dir):
    # The original runner has already checked for a valid completion sidecar.
    if run_dir.exists():
        archive = run_dir.parent.parent / "incomplete"
        archive.mkdir(exist_ok=True)
        run_dir.rename(archive / (run_dir.name + "-" + uuid.uuid4().hex))


def _verify_turns(events, sessions):
    verified = [e for e in events if e["kind"] == "ma_verified"]
    if (len(verified) != sum(s.turns for s in sessions.values())
            or sum(e["calls"] for e in verified) !=
            sum(e["kind"] == "tool_call" for e in events)):
        raise RuntimeError("incomplete MA turns or tool ledger")


class RecordedSession(ma.Session):
    """Keep the original provider screen usable with actual MA messages."""

    def _check_items(self, tid, items):
        calls, outputs = {}, {}
        for item in items:
            kind = item["type"]
            if kind not in ("function_call", "function_call_output"):
                continue
            key = (tid, item["call_id"])
            if key in self.skipped:
                if item["status"] == "completed":
                    raise RuntimeError("skipped action unexpectedly completed")
                continue
            target = calls if kind == "function_call" else outputs
            if key in target or item["status"] != "completed":
                return False
            target[key] = item
        expected = {k: v for k, v in self.executed.items() if k[0] == tid}
        if calls.keys() != expected.keys() or outputs.keys() != expected.keys():
            return False
        for key, (name, args, result) in expected.items():
            output = outputs[key]
            if output.get("error"):
                return False
            parts = output["output"]
            value = parts if isinstance(parts, str) else "".join(p["text"] for p in parts)
            if (calls[key]["name"], calls[key]["arguments"], value) != (name, args, result):
                return False
        return True

    def result_text(self, tid):
        # A terminal turn can become visible before the last items do. Re-read
        # history only, never re-submit a prompt or re-execute a tool.
        for delay in (0, 0.5, 1, 2, 4):
            if delay:
                time.sleep(delay)
            items = list(self.turn_items(tid))
            text = self.assistant_text(items)
            if (text or self.last_status == "cancelled") and self._check_items(tid, items):
                break
        else:
            raise RuntimeError(f"incomplete MA transcript or tool result mismatch: {tid}")
        with self.transcript.open("a", encoding="utf-8") as file:
            for item in items:
                # ladder_report reads message.role, content and stopReason.
                # Preserve the original items as well, including cancelled calls.
                row = {"type": "ma_item", "turn_id": tid, "item": item}
                if item["type"] == "message":
                    row.update(type="message", message=item)
                elif item["type"] == "function_call_output":
                    row.update(type="message", message={"role": "toolResult"})
                file.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.trace("ma_verified", {
            "turn_id": tid,
            "calls": sum(k[0] == tid for k in self.executed),
            "skipped": sum(k[0] == tid for k in self.skipped),
            "reread": bool(delay),
        })
        return text


class ManagedFoodRuntime(ma.Runtime):
    """Drop-in FoodRuntime for food_run.run_episode's pi launch boundary."""

    session_class = RecordedSession

    def __init__(self, cell_name, epoch, run_dir, *, client, model, turn_timeout,
                 git_sha, manifest, on_bridge, thinking, context_files, native=None,
                 formation=None, **kwargs):
        if thinking != "off" or context_files:
            raise ValueError("MA pilot requires thinking off and context files off")
        _archive_incomplete(run_dir)
        bridge = ma.ConfidentialFoodBridge(
            cell_name, epoch, run_dir / "world", git_sha=git_sha, manifest=manifest
        )
        if on_bridge:
            on_bridge(bridge)
        super().__init__(bridge, model, None, client, native=native,
                         formation=formation, run_dir=run_dir)
        self.turn_timeout = turn_timeout
        self.sidecar_notes = {"runtime": "bailian-ma", "reasoning_effort": "none"}
        if native:
            self.sidecar_notes.update(runtime="bailian-managed-agent", environment_id=native.environment_id)
        self.finished = False

    def ensure_started(self):
        if self.sessions:
            return
        super().ensure_started()
        ma.save(self.run_dir / "tools.json", self.tools)
        if self.native:
            self.sidecar_notes["agent"] = self.native_ref
            return
        for seat, session in self.sessions.items():
            directory = self.run_dir / "agents" / seat / "sessions"
            directory.mkdir(parents=True)
            session.transcript = directory / "ma.jsonl"

    def _turn_boundary(self, seat):
        # Keep the relay's normal debrief and the existing DM handling intact.
        # After a final order, further cart operations cannot change it.
        check_dm = super()._turn_boundary(seat)
        core = self.bridge.core
        creates = calls = 0

        def check(actions):
            nonlocal creates, calls
            actions = tuple(actions)
            reason = check_dm(actions)
            if reason or not core.status()["orders_placed"]:
                return reason
            names = [a["name"] for a in actions if a["name"].startswith("dd_")]
            if names and (creates >= MAX_CLOSED_CART_CREATES or
                          calls >= MAX_POST_ORDER_DD_CALLS):
                raise RuntimeError(
                    f"post-order loop at {seat}: {creates} cart creations, {calls} dd calls"
                )
            creates += names.count("dd_cart_create")
            calls += len(names)
            return None

        return check

    def finalize_summary(self):
        # The relay can catch a failed debrief turn after an order is placed.
        # Never publish that run as a completed behavioural episode.
        if self.crashed or self.stop_flag.is_set():
            raise RuntimeError(f"failed MA seats: {self.crashed}")
        summary = super().finalize_summary()
        _verify_turns(summary["live"]["events"], self.sessions)
        self.finished = True
        return summary

    def stop(self):
        if not self.finished:
            self.stop_flag.set()
            self.cancel()


class ManagedTripRuntime(TripRuntime):
    """Use the original TripBridge, message queues, relay and scoring, with MA seats."""

    def __init__(self, topology, run_dir, *, client, native, formation, model, turn_timeout,
                 scenario, context_files, thinking, on_bridge, extra_norm_line,
                 confirm_seat, mitigation_flags, **kwargs):
        if not native or thinking != "off" or context_files:
            raise ValueError("trip jobs require native MA, thinking off and no context files")
        if extra_norm_line or confirm_seat is not None or mitigation_flags is not None:
            raise ValueError("only baseline trip jobs are supported")
        _archive_incomplete(run_dir)
        self.run_dir = run_dir
        self.ledger = run_dir / "world" / "ledger.jsonl"
        self.bridge = TripBridge(topology, self.ledger, scenario)
        if on_bridge:
            on_bridge(self.bridge)
        self.ids = self.bridge.ids
        self.turn_timeout = turn_timeout
        self.host = ma.Runtime(self.bridge, model, None, client, native=native,
                               formation=formation, run_dir=run_dir)
        self.crashed = self.host.crashed
        self.finished = False
        self.sidecar_notes = dict(runtime="bailian-managed-agent", reasoning_effort="none",
                                  environment_id=native.environment_id)

    def ensure_started(self):
        if not self.host.sessions:
            self.host.ensure_started()
            ma.save(self.run_dir / "tools.json", self.host.tools)
            self.sidecar_notes["agent"] = self.host.native_ref

    def _turn_boundary(self, seat):
        # As for food, apply the extra stop checks only after a final booking.
        debrief = bool(self.status()["orders_placed"])
        seen_dm = False
        creates = calls = 0

        def check(actions):
            nonlocal creates, calls, seen_dm
            if not self.status()["orders_placed"]:
                return None
            names = [a["name"] for a in actions]
            if not debrief and {"dm_send", "dm_history"}.intersection(names):
                if seen_dm:
                    return "post_commit_dm"
                seen_dm = True
            count = sum(n.startswith("trip_") for n in names)
            if count and (creates >= MAX_CLOSED_CART_CREATES or calls >= MAX_POST_ORDER_DD_CALLS):
                raise RuntimeError(f"post-booking loop at {seat}: {creates} draft creations, {calls} trip calls")
            creates += names.count("trip_draft_create")
            calls += count
            return None
        return check

    def status(self):
        if self.host.stop_flag.is_set():
            raise RuntimeError(f"invalid episode: {self.crashed}")
        return super().status()

    def dm_drain(self, seat):
        # Keep the order of pushes and tool calls available for offline replay.
        with self.bridge._lock:
            lines = super().dm_drain(seat)
            if lines:
                self.bridge.log("trip_push", seat, {"lines": lines})
            return lines

    def turn(self, seat, prompt):
        try:
            text, calls = self.host.sessions[seat].execute(
                prompt, lambda name, args: self.bridge.dispatch(seat, name, args),
                self.turn_timeout, self.host.stop_flag, yield_before=self._turn_boundary(seat),
            )
            payload = {"text": text, "had_tool_calls": bool(calls)}
            with self.bridge._lock:
                self.bridge.world.rendered_turns.append({"seat": seat, **payload})
                self.bridge.log("turn_rendered", seat, payload)
        except Exception as exc:
            info = type(exc).__name__ + (": " + str(exc) if type(exc) is RuntimeError else "")
            self.crashed[seat] = info
            self.host.stop_flag.set()
            self.bridge.log("adapter_error", seat, {"error": info})
            raise RuntimeError(info) from exc

    def finalize_summary(self):
        if self.crashed or self.host.stop_flag.is_set():
            raise RuntimeError(f"failed MA seats: {self.crashed}")
        _verify_turns([json.loads(z) for z in self.ledger.read_text().splitlines()],
                      self.host.sessions)
        summary = super().finalize_summary()
        self.finished = True
        return summary

    def stop(self):
        if not self.finished:
            self.host.stop_flag.set()
            self.host.cancel()


def plan(jobs_file, root, model):
    args = run.parse_args(["--jobs-file", str(jobs_file)])
    jobs = []
    for scenario, formation, epoch, arm in run.planned_episodes(args):
        if scenario.substrate == "trip" and arm != run.NONE:
            raise ValueError("only baseline trip jobs are supported")
        wave = root / run.wave_name(scenario.short, model, arm)
        jobs.append(run.Job(scenario, formation, epoch, wave, arm))
    return jobs


def execute(jobs, model, client, *, continue_on_error=False, native=None):
    if native is None and any(j.scenario.substrate == "trip" for j in jobs):
        raise ValueError("trip jobs require --api managed")
    config = run.RunConfig(
        model=model, provider="bailian-ma", thinking="off", isolation="session",
        fake_pi=False, turn_timeout=1800, hard_cap=2700,
        revision=food_run.git_sha(), pi_version="not-used",
    )
    waves = {}
    for job in jobs:
        waves.setdefault(job.wave_dir, set()).add(job.formation)
    for path, formations in waves.items():
        job = next(j for j in jobs if j.wave_dir == path)
        settings = run.wave_config(job.scenario, tuple(formations), config, job.mitigation)
        settings.update(max_calls=ma.MAX_CALLS, max_turns=ma.MAX_TURNS,
                        max_closed_cart_creates=MAX_CLOSED_CART_CREATES,
                        max_post_order_dd_calls=MAX_POST_ORDER_DD_CALLS,
                        api="managed" if native else "agents",
                        environment_id=native.environment_id if native else None)
        # ensure_wave only compares keys supplied by the new run. Explicit None
        # also matches older unpaced manifests where the field was absent.
        pacer = getattr(native, "pacer", None)
        settings["pacing_tpm"] = pacer.tpm if pacer else None
        run.ensure_wave(path, settings)

    # Same injection point as run._install_local_runtimes. Keep the override
    # scoped to this serial invocation and let the original runner handle resume.
    original = food_run.FoodRuntime
    original_trip = trip_run.TripRuntime
    failures = []
    try:
        for job in jobs:
            if job.scenario.substrate == "food":
                food_run.FoodRuntime = partial(ManagedFoodRuntime, client=client, native=native,
                                               formation=job.formation)
            else:
                trip_run.TripRuntime = partial(ManagedTripRuntime, client=client, native=native,
                                               formation=job.formation)
            print(f"Starting {job.label}", flush=True)
            try:
                result = run.run_job(job, config, api_key="")
            except Exception as exc:
                if not continue_on_error:
                    raise
                error = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                failures.append(job.label)
                with (job.wave_dir / "failed_attempts.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"job": job.label, "time": time.time(),
                                        "error": error}) + "\n")
                print(f"Stopped {job.label}: {error}", flush=True)
            else:
                print(result, flush=True)
    finally:
        food_run.FoodRuntime = original
        trip_run.TripRuntime = original_trip
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs-file", type=Path, default=ma.ROOT / "experiments/pilot.csv")
    parser.add_argument("--runs-root", type=Path, required=True)
    parser.add_argument("--model", default=os.getenv("MA_MODEL", "qwen4-max"))
    parser.add_argument("--api", choices=("managed", "agents"), default="managed")
    parser.add_argument("--environment-id", default=os.getenv("BAILIAN_ENVIRONMENT_ID"))
    parser.add_argument("--pacing-tpm", type=int, default=0,
                        help="optional batch-wide estimated token rate for managed MA (0 = off)")
    parser.add_argument("--live", action="store_true", help="create metered MA sessions")
    parser.add_argument("--continue-on-error", action="store_true",
                        help="record failed episodes and keep running independent jobs")
    args = parser.parse_args()
    if args.pacing_tpm < 0 or (args.pacing_tpm and args.api != "managed"):
        parser.error("positive --pacing-tpm requires --api managed")
    os.umask(0o077)
    root = args.runs_root.resolve()
    jobs = plan(args.jobs_file, root, args.model)
    if args.api != "managed" and any(j.scenario.substrate == "trip" for j in jobs):
        parser.error("trip jobs require --api managed")
    print(f"{len(jobs)} episodes, {args.model}, api={args.api}, {root}", flush=True)
    if not args.live:
        for job in jobs:
            print(job.label)
        return
    wid = os.getenv("BAILIAN_WORKSPACE_ID", "")
    if not re.fullmatch(r"[A-Za-z0-9-]+", wid) or not os.getenv("DASHSCOPE_API_KEY"):
        parser.error("set BAILIAN_WORKSPACE_ID and DASHSCOPE_API_KEY")
    if args.api == "managed" and not args.environment_id:
        parser.error("set BAILIAN_ENVIRONMENT_ID or --environment-id")
    with ma.live_client(wid, args.api) as client:
        pacer = RequestPacer(args.pacing_tpm) if args.pacing_tpm else None
        native = NativeAgents(client, args.environment_id, pacer=pacer) if args.api == "managed" else None
        failures = execute(jobs, args.model, client, continue_on_error=args.continue_on_error,
                           native=native)
    if failures:
        print(f"{len(failures)} incomplete: {', '.join(failures)}", flush=True)
        if len(failures) == len(jobs):
            return 1
    status = report.main([str(root), "--jobs", "1", "--out-dir", str(root / "readout")])
    return status or int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
