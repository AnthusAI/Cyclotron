"""Executable Gherkin contract: deriving from the event log always ends, or fails loudly."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from pytest_bdd import given, scenarios, then, when

from decision_flywheel.decision_phases import job
from decision_flywheel.embedded_cyclotron import Cyclotron, DerivePagingError
from decision_flywheel.embedded_cyclotron_test import DEFINITION, Model, item

scenarios("features/derive_paging.feature")


@pytest.fixture
def lab(tmp_path, capsys):
    with Cyclotron.open(tmp_path / "c", DEFINITION, Model()) as cyclotron:
        yield SimpleNamespace(cyclotron=cyclotron, capsys=capsys, error=None, pages=[], log="")


def waiting_events(lab):
    """Decide an item, then rewind the derive position so its events wait to be derived again."""
    asyncio.run(lab.cyclotron.decide(item("ref-1")))
    cid = next(iter(lab.cyclotron.wheels))
    lab.cid, lab.wheel = cid, lab.cyclotron.wheels[cid]
    lab.cyclotron._seen[cid] = 0
    lab.cursor_before = lab.cyclotron.root_storage.meta(f"cursor:{cid}")
    assert lab.wheel.trace_events(after_event_id=0, limit=1000)["events"]


def sync_with(lab, answer):
    original = lab.wheel.trace_events

    def paged(*, after_event_id=0, limit=100):
        page = original(after_event_id=after_event_id, limit=limit)
        lab.pages.append((after_event_id, page["cursor"], len(page["events"])))
        return answer(after_event_id, page) if page["events"] else page

    lab.wheel.trace_events = paged
    lab.capsys.readouterr()
    try:
        with job("job-1"):
            lab.cyclotron._sync()
    except DerivePagingError as error:
        lab.error = error
    lab.log = lab.capsys.readouterr().out


@given("a classifier with events waiting to be derived")
def _(lab):
    waiting_events(lab)


@when("the event log answers with a page whose cursor is not past the one asked for")
def _(lab):
    sync_with(lab, lambda after, page: {**page, "cursor": after})


@when("the event log answers with a page whose events are out of order")
def _(lab):
    sync_with(lab, lambda after, page: {**page, "events": list(reversed(page["events"]))})


@when("deriving reads the log a page at a time")
def _(lab):
    sync_with(lab, lambda after, page: page)


@then("deriving is refused instead of reading the page again")
def _(lab):
    assert isinstance(lab.error, DerivePagingError)
    assert len(lab.pages) == 1


@then("the log names the refused derive page")
def _(lab):
    lines = [json.loads(line) for line in lab.log.splitlines() if '"decision_phase"' in line]
    assert [line["phase"] for line in lines if line["phase"] == "derive_page_refused"] == ["derive_page_refused"]


@then("nothing from that page was derived")
def _(lab):
    assert lab.cyclotron.root_storage.meta(f"cursor:{lab.cid}") == lab.cursor_before


@then("every page advanced past the one before")
def _(lab):
    assert lab.error is None and len(lab.pages) >= 2
    assert all(cursor > after for after, cursor, count in lab.pages if count)


@then("deriving reaches the end of the log")
def _(lab):
    assert lab.pages[-1][2] == 0
