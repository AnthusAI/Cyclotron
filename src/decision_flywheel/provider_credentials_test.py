"""The provider key is read lazily from one fixed secret and never leaks into errors, logs or the environment."""

import json
import os
import sys
from types import ModuleType, SimpleNamespace

import pytest

from .adapters.hosted_jev import HostedJevFactory
from .provider_credentials import (
    DEFAULT_AUDIENCE,
    OPTIMIZER_SECRET_NAME,
    SECRET_NAME,
    OpenAIAuth,
    OpenAIAuthUnavailable,
    ProviderKeyUnavailable,
    SecretsManagerKeySource,
    build_openai_client,
    parse_secret,
)

KEY = "synthetic-key-value-0001"


class Client:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def get_secret_value(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


def test_the_fixed_secret_name_is_the_only_one_ever_read():
    assert SECRET_NAME == "cyclotron/providers/openai"
    client = Client({"SecretString": KEY})
    assert SecretsManagerKeySource(lambda: client)() == KEY
    assert client.calls == [{"SecretId": "cyclotron/providers/openai"}]


@pytest.mark.parametrize(
    "raw,expected",
    [
        (KEY, KEY),
        ("sk-" + "k" * 10_000, "sk-" + "k" * 10_000),
        (f"  {KEY}\n", KEY),
        (json.dumps({"api_key": KEY}), KEY),
        (json.dumps({"api_key": KEY, "other": "x"}), None),
        (json.dumps({"key": KEY}), None),
        (json.dumps({"api_key": ""}), None),
        ("", None),
        ("   ", None),
        ("two words here", None),
        ("{not json", None),
        (None, None),
        (b"bytes", None),
    ],
)
def test_plaintext_and_json_secrets_of_any_length_are_supported_and_anything_else_is_refused(raw, expected):
    assert parse_secret(raw) == expected


def test_the_key_is_read_lazily_once_and_cached_for_the_warm_container():
    built = []
    client = Client({"SecretString": KEY})
    source = SecretsManagerKeySource(lambda: built.append(1) or client)
    assert not built and not client.calls
    assert source() == source() == KEY
    assert len(built) == 1 and len(client.calls) == 1


@pytest.mark.parametrize(
    "client",
    [
        Client({"SecretString": ""}),
        Client({}),
        Client({"SecretBinary": b"x"}),
        Client(error=RuntimeError("ResourceNotFoundException " + KEY)),
        Client(error=PermissionError("AccessDeniedException")),
    ],
)
def test_missing_empty_or_unreadable_secrets_fail_closed_with_no_secret_text(client):
    source = SecretsManagerKeySource(lambda: client)
    with pytest.raises(ProviderKeyUnavailable) as error:
        source()
    assert error.value.code == "provider_key_unavailable"
    assert KEY not in str(error.value) and error.value.__cause__ is None and error.value.__suppress_context__
    # A failed read is never cached: creating the secret later recovers without a redeploy.
    client.response, client.error = {"SecretString": KEY}, None
    assert source() == KEY


def test_a_client_that_cannot_be_built_is_also_unavailable():
    def broken():
        raise RuntimeError("no region")

    with pytest.raises(ProviderKeyUnavailable):
        SecretsManagerKeySource(broken)()


def fake_sdk(monkeypatch):
    seen = {}

    class TypeSafeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    sdk, retry = ModuleType("typesafe_sdk"), ModuleType("typesafe_sdk._core.retry")
    sdk.TypeSafeClient, retry.RetryPolicy = TypeSafeClient, lambda **kwargs: SimpleNamespace(**kwargs)
    monkeypatch.setitem(sys.modules, "typesafe_sdk", sdk)
    monkeypatch.setitem(sys.modules, "typesafe_sdk._core", ModuleType("typesafe_sdk._core"))
    monkeypatch.setitem(sys.modules, "typesafe_sdk._core.retry", retry)
    return seen


def config():
    return {"decisions_provider": "jev", "decisions_model": "jev-1.13.0", "max_requests": 1}


def test_the_hosted_factory_hands_the_key_to_the_sdk_without_touching_dotenv_or_the_environment(monkeypatch):
    seen = fake_sdk(monkeypatch)
    monkeypatch.setitem(sys.modules, "dotenv", None)  # would raise ImportError if the factory loaded dotenv
    before = dict(os.environ)
    factory = HostedJevFactory("jev-1.13.0", SecretsManagerKeySource(lambda: Client({"SecretString": KEY})))
    model, optimizer = factory(config())
    assert seen["api_key"] == KEY and seen["model"] == "jev-1.13.0"
    assert model.model_identity == "jev:jev-1.13.0" and optimizer.enabled is False
    assert dict(os.environ) == before and KEY not in repr(factory)


def test_a_missing_key_fails_before_any_sdk_client_is_constructed(monkeypatch):
    seen = fake_sdk(monkeypatch)
    factory = HostedJevFactory("jev-1.13.0", SecretsManagerKeySource(lambda: Client({"SecretString": " "})))
    with pytest.raises(ProviderKeyUnavailable):
        factory(config())
    assert not seen


def test_without_a_key_source_the_factory_keeps_its_environment_based_behavior(monkeypatch):
    seen = fake_sdk(monkeypatch)
    dotenv = ModuleType("dotenv")
    dotenv.load_dotenv = lambda **kwargs: seen.setdefault("dotenv", True)
    monkeypatch.setitem(sys.modules, "dotenv", dotenv)
    HostedJevFactory("jev-1.13.0")(config())
    assert seen["dotenv"] and seen["api_key"] is None


class Sts:
    def __init__(self, error=None):
        self.error, self.calls = error, []

    def get_web_identity_token(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {"WebIdentityToken": "header.payload.signature"}


class FakeOpenAI:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


WORKLOAD = {"OPENAI_AUTH_MODE": "workload_identity", "OPENAI_IDENTITY_PROVIDER_ID": "idp_1", "OPENAI_SERVICE_ACCOUNT_ID": "sa_1"}


def build(auth, secrets=None, sts=None):
    return build_openai_client(
        auth,
        secrets_client_factory=lambda: secrets,
        sts_client_factory=lambda: sts,
        secret_name=OPTIMIZER_SECRET_NAME,
        openai_factory=FakeOpenAI,
        max_retries=0,
    )


def test_with_no_auth_settings_the_mode_is_the_stored_key():
    assert OpenAIAuth.from_environment({}) == OpenAIAuth("stored_key")
    assert OpenAIAuth.from_environment({"OPENAI_AUTH_MODE": ""}).mode == "stored_key"


def test_the_stored_key_mode_reads_the_secret_and_never_touches_sts():
    secrets, sts = Client({"SecretString": KEY}), Sts()
    client = build(OpenAIAuth.from_environment({**WORKLOAD, "OPENAI_AUTH_MODE": "stored_key"}), secrets, sts)
    assert client.kwargs == {"api_key": KEY, "max_retries": 0}
    assert secrets.calls == [{"SecretId": OPTIMIZER_SECRET_NAME}] and sts.calls == []


def test_the_workload_identity_mode_hands_the_sdk_a_regional_sts_token_provider_and_never_reads_the_secret():
    secrets, sts = Client({"SecretString": KEY}), Sts()
    client = build(OpenAIAuth.from_environment(WORKLOAD), secrets, sts)
    identity = client.kwargs["workload_identity"]
    assert "api_key" not in client.kwargs and client.kwargs["max_retries"] == 0
    assert identity["identity_provider_id"] == "idp_1" and identity["service_account_id"] == "sa_1"
    assert identity["provider"]["token_type"] == "jwt"
    assert identity["provider"]["get_token"]() == "header.payload.signature"
    assert sts.calls[-1] == {"Audience": [DEFAULT_AUDIENCE], "SigningAlgorithm": "ES384", "DurationSeconds": 300}
    assert secrets.calls == []


def test_the_audience_is_configurable():
    sts = Sts()
    client = build(OpenAIAuth.from_environment({**WORKLOAD, "OPENAI_AUDIENCE": "https://example.test/v1"}), None, sts)
    client.kwargs["workload_identity"]["provider"]["get_token"]()
    assert sts.calls[-1]["Audience"] == ["https://example.test/v1"]


def test_a_failing_workload_identity_names_the_mode_and_never_falls_back_to_the_stored_key():
    secrets = Client({"SecretString": KEY})
    with pytest.raises(OpenAIAuthUnavailable) as raised:
        build(OpenAIAuth.from_environment(WORKLOAD), secrets, Sts(RuntimeError("AccessDenied sk-leak")))
    assert "workload_identity" in raised.value.public_message and "RuntimeError" in raised.value.public_message
    assert "sk-leak" not in raised.value.public_message
    assert secrets.calls == []


def test_a_failing_stored_key_names_the_mode_via_the_unavailable_key_and_never_falls_back_to_workload_identity():
    sts = Sts()
    with pytest.raises(ProviderKeyUnavailable):
        build(OpenAIAuth.from_environment({**WORKLOAD, "OPENAI_AUTH_MODE": "stored_key"}), Client(error=RuntimeError()), sts)
    assert sts.calls == []


@pytest.mark.parametrize(
    "environ",
    [
        {"OPENAI_AUTH_MODE": "both"},
        {"OPENAI_AUTH_MODE": "workload_identity"},
        {"OPENAI_AUTH_MODE": "workload_identity", "OPENAI_IDENTITY_PROVIDER_ID": "idp_1"},
        {"OPENAI_AUTH_MODE": "workload_identity", "OPENAI_SERVICE_ACCOUNT_ID": "sa_1"},
    ],
)
def test_a_misconfigured_mode_is_refused_naming_the_mode_not_defaulted(environ):
    with pytest.raises(OpenAIAuthUnavailable) as raised:
        OpenAIAuth.from_environment(environ)
    assert environ["OPENAI_AUTH_MODE"] in raised.value.public_message


def test_an_sts_without_the_operation_is_reported_as_a_workload_identity_failure():
    with pytest.raises(OpenAIAuthUnavailable, match="workload_identity.*AttributeError"):
        build(OpenAIAuth.from_environment(WORKLOAD), None, object())


def test_the_installed_openai_sdk_accepts_workload_identity_without_a_network_call():
    openai = pytest.importorskip("openai")
    if "workload_identity" not in openai.OpenAI.__init__.__annotations__:
        pytest.skip("installed openai SDK predates workload identity")
    client = build_openai_client(
        OpenAIAuth.from_environment(WORKLOAD),
        secrets_client_factory=lambda: None,
        sts_client_factory=lambda: Sts(),
        secret_name=OPTIMIZER_SECRET_NAME,
    )
    assert client.workload_identity["identity_provider_id"] == "idp_1"
