"""Which provider failures say something about the decision, and which only about the provider's account.

A decision that fails because the account is unfunded, the key is bad or expired, the quota is spent, or the provider is down
has shown nothing against the request: sending it again later is the right thing. Only a failure about the decision itself
(an unusable reply, a validation error, a refusal of this request's content) is a strike against it. Class and status only.
"""

ACCOUNT_STATUSES = frozenset({401, 402, 403, 429})


def status_of(error):
    for name in ("status", "status_code"):
        value = getattr(error, name, None)
        if type(value) is int:
            return value
    return None


def account_level(error):
    """True when ``error`` is the provider's account or availability failing, not this request.

    Recognised by HTTP status (401, 402, 403, 429, and any 5xx) and by a lost connection or timeout. An error that carries
    no status and is not a connection failure (a bad reply, a validation error) is about the decision."""
    status = status_of(error)
    if status is not None:
        return status in ACCOUNT_STATUSES or status >= 500
    return isinstance(error, (TimeoutError, ConnectionError))
