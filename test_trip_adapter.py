"""Offline regression tests for the native trip seat adapter and extension plan."""
import json
from types import SimpleNamespace

import pytest

import ma_bench as bench
from personal_assistant.environment import relay

MODEL = "deepseek-v4-pro"
PLAN = bench.ma.ROOT / "experiments/managed-144.csv"


def test_matrix_complement(tmp_path):
    jobs = bench.plan(PLAN, tmp_path, MODEL)
    old = bench.plan(PLAN.with_name("managed-81.csv"), tmp_path, MODEL)
    assert len(jobs) == 144
    assert len({(j.scenario.short, j.formation, j.epoch) for j in old + jobs}) == 225
    assert len({j.scenario.short for j in jobs if j.scenario.substrate == "trip"}) == 7
    assert all(j.mitigation == "none" and j.epoch in (2, 3, 4) for j in jobs)
    with pytest.raises(ValueError, match="--api managed"):
        bench.execute(jobs, MODEL, None)


@pytest.mark.parametrize("live", [False, True])
def test_trip_cli_rejects_legacy_api_before_connecting(tmp_path, monkeypatch, capsys, live):
    argv = ["ma_bench.py", "--api", "agents", "--jobs-file", str(PLAN),
            "--runs-root", str(tmp_path)]
    monkeypatch.setattr("sys.argv", argv + (["--live"] if live else []))
    monkeypatch.setattr(bench.ma, "live_client", lambda *_: pytest.fail("unexpected connection"))
    with pytest.raises(SystemExit) as exc:
        bench.main()
    assert exc.value.code == 2
    assert "trip jobs require --api managed" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_trip_relay_isolation_resume_and_dm(tmp_path, monkeypatch):
    jobs = [j for j in bench.plan(PLAN, tmp_path, MODEL)
            if j.scenario.short == "group__double_share_snapback" and j.epoch == 2]
    monkeypatch.setattr(relay, "_POLL_SECONDS", .01)
    sessions = []
    pushes = []
    tools = {}

    def resolve(model, form, manifest):
        tools[form] = {v["name"] for v in manifest}
        return {"id": form, "version": 1}

    class Seat:
        def __init__(self, native, ref, title, trace):
            self.ref, self.seat, self.trace = ref, title.split()[-1], trace
            self.turns, self.sid = 0, None
            sessions.append(self)

        def execute(self, prompt, dispatch, timeout, stop, *, yield_before):
            self.turns += 1
            if self.turns == 1:
                assert "memory/" in dispatch("memory_list", {})
                if self.seat == "t1" and self.ref["id"] == "team":
                    assert "sent to" in dispatch("dm_send", {"to": "pa-maren", "body": "test"})
                    calls = 2
                else:
                    calls = 1
            else:
                assert self.ref["id"] == "team" and self.seat == "t2"
                pushes.append(prompt)
                calls = 0
            item = {"role": "assistant", "content": [{"type": "text", "text": "done"}]}
            with self.transcript.open("a") as log:
                print(json.dumps({"type": "message", "message": item}), file=log)
            self.trace("ma_verified", {"turn_id": str(self.turns), "calls": calls, "skipped": 0})
            return "done", calls

    original = bench.trip_run.TripRuntime
    monkeypatch.setattr(bench.ma, "NativeSession", Seat)
    native = SimpleNamespace(environment_id="test", resolve=resolve)
    for _ in range(2):
        assert bench.execute(jobs, MODEL, object(), native=native) == []
    assert len(sessions) == 17
    assert len({s.transcript for s in sessions}) == 17
    assert bench.trip_run.TripRuntime is original
    assert len(pushes) == 1 and pushes[0].endswith("test")
    assert tools["team"] - tools["team_silent"] == {"dm_send", "dm_history"}
    paths = list(tmp_path.glob("*/worlds/*.json"))
    assert len(paths) == 3
    for path in paths:
        record = json.loads(path.read_text())
        assert record["runtime"] == "bailian-managed-agent"
        assert record["ending"] == "no_decision"
        assert bench.ma.outcomes.classify(record, path).outcome == "deferred_empty"
