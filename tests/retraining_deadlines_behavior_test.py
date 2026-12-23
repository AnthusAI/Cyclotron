"""Executable Gherkin contract: a retraining task cannot go quiet."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from pytest_bdd import given, scenarios, then, when

from decision_flywheel.models import DecisionTask
from decision_flywheel.optimizer_agent import FeedbackBriefing, OptimizerAgent
from decision_flywheel.retraining import run_within

scenarios("features/retraining_deadlines.feature")


@pytest.fixture
def lab():
    return SimpleNamespace(events=[], ticks=[], recorded=[], left=[], release=threading.Event(), error=None)


@given("an optimizer request that never returns")
def never_returns(lab):
    def hung(messages):
        lab.release.wait(30)

    lab.transport = hung


@when("the optimizer is asked under a deadline")
def ask(lab):
    briefing = FeedbackBriefing.build(DecisionTask("t", ("yes", "no"), "Q?"), (), current={"rubric": ""}, protected=())
    agent = OptimizerAgent(lab.transport, observer=lab.events.append, call_seconds=0.1)

    async def scenario():
        async def tick():
            while True:
                lab.ticks.append(1)
                await asyncio.sleep(0.005)

        ticker = asyncio.create_task(tick())
        try:
            await agent.propose_async(briefing)
        except RuntimeError as error:
            lab.error = error
        finally:
            ticker.cancel()
            lab.release.set()

    asyncio.run(scenario())


@then("the request fails with a recorded timeout")
def timed_out(lab):
    assert lab.error is not None
    assert lab.events[-1]["kind"] == "optimizer-failed" and lab.events[-1]["error_type"] == "TimeoutError"


@then("the event loop was free while it waited")
def loop_free(lab):
    assert len(lab.ticks) > 3


@given("a task stuck in a call that never returns")
def stuck(lab):
    lab.work = lambda: lab.release.wait(30)


@when("the task's deadline passes")
def deadline(lab):
    done = threading.Event()

    def leave(status):
        lab.left.append(status)
        done.set()
        lab.release.set()

    run_within(0.05, lab.work, lab.recorded.append, leave=leave)
    assert done.wait(5)


@then("the failure is recorded")
def recorded(lab):
    assert [row["error_type"] for row in lab.recorded] == ["RunDeadlineExceeded"]


@then("the process leaves with a failing status")
def leaves(lab):
    assert lab.left == [1]
