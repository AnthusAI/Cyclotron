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
