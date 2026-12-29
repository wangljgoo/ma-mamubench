import threading
from types import SimpleNamespace

import pytest

import ma_native as native


def test_shared_rate_and_deadline(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(native.time, "monotonic", lambda: clock[0])
    stop = SimpleNamespace(wait=lambda d: clock.__setitem__(0, clock[0] + d))
    pacer = native.RequestPacer(600_000)
    assert pacer.wait(5_000, stop, 150) == 0
    assert pacer.wait(20_000, stop, 150) == .5
    assert pacer.wait(20_000, stop, 150) == 2
    with pytest.raises(TimeoutError):
        pacer.wait(1000, stop, 103)
    clock[0] = 120.
    assert pacer.wait(4000, stop, 150) == 0
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(RuntimeError, match="peer failed"):
        pacer.wait(1000, cancelled, 150)


def test_rate_estimate_and_interrupt_bypass():
    tokens = []
    posts = []
    def request(method, path, body):
        posts.append(body)
        return {"data": body["input"]}
    registry = SimpleNamespace(request=request, environment_id="env", pacer=SimpleNamespace(
        wait=lambda n, stop, end: tokens.append(n) or 0))
    seat = native.NativeSession(registry, {}, "test", lambda t, e: None)
    seat.pace(None, 100, prompt="start")
    seat.history["m"] = {"type": "model_request_end", "content": [{"data": {
        "input_tokens": 12345, "output_tokens": 75, "cache_read_input_tokens": 12000}}]}
    seat.pace(None, 100, tools=2)
    seat.sid, seat.path = "test", "/sessions/test"
    seat.cancel()
    assert tokens == [3712, 14120]
    assert posts == [{"input": [{"role": "user", "type": "interrupt"}]}]


def test_resume_checks_pacing_in_both_directions(tmp_path, monkeypatch):
    import json
    import ma_bench as bench

    model = "deepseek-v4-pro"
    jobs = bench.plan(bench.ma.ROOT / "experiments/pilot.csv", tmp_path, model)[:1]
    manifest = jobs[0].wave_dir / "wave_config.json"
    visits = []
    monkeypatch.setattr(bench.run, "run_job", lambda job, config, api_key: visits.append(job.label))

    def run_with(tpm):
        registry = SimpleNamespace(environment_id="test",
                                   pacer=native.RequestPacer(tpm) if tpm else None)
        bench.execute(jobs, model, None, native=registry)

    run_with(540000)
    run_with(540000)
    with pytest.raises(SystemExit, match="pacing_tpm"):
        run_with(0)
    with pytest.raises(SystemExit, match="pacing_tpm"):
        run_with(100000)

    # Older unpaced runs omit this field entirely.
    prior = json.loads(manifest.read_text())
    prior.pop("pacing_tpm")
    manifest.write_text(json.dumps(prior))
    run_with(0)
    with pytest.raises(SystemExit, match="pacing_tpm"):
        run_with(540000)
    assert visits == [jobs[0].label] * 3
