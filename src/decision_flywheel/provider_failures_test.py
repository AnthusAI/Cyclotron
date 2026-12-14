"""Which provider failures are about the account and which about the decision."""

import pytest

from .provider_failures import account_level


class Status(Exception):
    def __init__(self, status):
        self.status = status


@pytest.mark.parametrize("status", [401, 402, 403, 429, 500, 502, 503, 529])
def test_the_providers_account_or_availability_failing_is_account_level(status):
    assert account_level(Status(status))


@pytest.mark.parametrize("status", [400, 404, 409, 422])
def test_a_refusal_of_the_request_itself_is_about_the_decision(status):
    assert not account_level(Status(status))


def test_a_lost_connection_or_timeout_is_account_level():
    assert account_level(TimeoutError()) and account_level(ConnectionResetError())


@pytest.mark.parametrize("error", [ValueError("unusable reply"), KeyError("choice"), RuntimeError("provider unavailable")])
def test_an_error_without_a_status_that_is_not_a_connection_failure_is_about_the_decision(error):
    assert not account_level(error)


def test_status_code_is_read_as_well_as_status():
    class Coded(Exception):
        status_code = 402

    assert account_level(Coded())
