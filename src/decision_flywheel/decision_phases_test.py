import json

from .decision_phases import job, phase


def lines(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_a_step_inside_a_job_logs_its_name_the_job_and_the_time_since_the_claim(capsys):
    ticks = iter([10.0, 10.25])
    with job("job-1", clock=lambda: next(ticks)):
        phase("engine_open", outputs=3)
    assert lines(capsys) == [{"event": "decision_phase", "jobId": "job-1", "phase": "engine_open", "atMs": 250, "outputs": 3}]


def test_a_step_outside_any_job_logs_nothing(capsys):
    phase("root_flush")
    with job("job-2"):
        pass
    phase("root_flush")
    assert capsys.readouterr().out == ""


def test_a_job_that_outlives_its_stall_interval_writes_every_threads_stack_to_stderr(capfd):
    import time

    with job("j", stall_seconds=0.05):
        time.sleep(0.3)
    err = capfd.readouterr().err
    assert "most recent call first" in err and "decision_phases_test" in err


def test_a_job_that_ends_in_time_writes_no_stack(capfd):
    with job("j", stall_seconds=5):
        pass
    assert capfd.readouterr().err == ""
