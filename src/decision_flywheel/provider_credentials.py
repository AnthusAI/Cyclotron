"""Lazy, cached provider credential from AWS Secrets Manager; never logged, never in the environment."""

import json
import threading
from dataclasses import dataclass

from .command_refusal import CommandRefused

# The decision model's key (Jev, TypeSafe's hosted model); the name predates Jev.
SECRET_NAME = "cyclotron/providers/openai"
# OpenAI's key, for the retraining optimizer (GPT 6 Luna) only. The decision model never reads it.
OPTIMIZER_SECRET_NAME = "cyclotron/providers/openai-optimizer"


class ProviderKeyUnavailable(CommandRefused):
    def __init__(self):
        super().__init__("provider_key_unavailable", "provider credential is unavailable; no provider call was made")


def parse_secret(raw):
    """Plaintext key, or JSON {"api_key": "..."}. Returns None unless exactly one usable key."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("{"):
        try:
            value = json.loads(text)
        except ValueError:
            return None
        if not isinstance(value, dict) or set(value) - {"api_key"}:
            return None
        text = value.get("api_key")
        if not isinstance(text, str):
            return None
        text = text.strip()
    if len(text) < 8 or any(c.isspace() or not c.isprintable() for c in text):
        return None
    return text


class SecretsManagerKeySource:
    """Reads the fixed secret at first use and caches it for the warm container.

    ``client_factory`` is called lazily so the BFF, which has no read grant, never builds a client.
    Any failure collapses to ``ProviderKeyUnavailable`` carrying no provider or secret detail.
    """

    def __init__(self, client_factory, name=SECRET_NAME):
        self._client_factory, self.name = client_factory, name
        self._key, self._lock = None, threading.Lock()

    def __call__(self):
        with self._lock:
            if self._key is None:
                try:
                    key = parse_secret(self._client_factory().get_secret_value(SecretId=self.name).get("SecretString"))
                except Exception:
                    key = None
                if key is None:
                    raise ProviderKeyUnavailable() from None
                self._key = key
            return self._key


# How OpenAI is reached. Each workload names one mode in configuration; a failure in that mode is reported as such and
# never retried with the other, so a misconfiguration cannot quietly fall back to a long-lived key.
STORED_KEY = "stored_key"
WORKLOAD_IDENTITY = "workload_identity"
AUTH_MODES = (STORED_KEY, WORKLOAD_IDENTITY)
DEFAULT_AUDIENCE = "https://api.openai.com/v1"
SUBJECT_TOKEN_SECONDS = 300  # The IAM grant caps sts:DurationSeconds at this; OpenAI exchanges the token at once.


class OpenAIAuthUnavailable(CommandRefused):
    """The configured mode could not produce a credential. Names the mode and the failing class, never a secret."""

    def __init__(self, mode, reason):
        super().__init__("provider_auth_unavailable", f"OpenAI auth mode {mode} failed: {reason}; no provider call was made")
        self.mode = mode


@dataclass(frozen=True)
class OpenAIAuth:
    mode: str = STORED_KEY
    identity_provider_id: str = ""
    service_account_id: str = ""
    audience: str = DEFAULT_AUDIENCE

    @classmethod
    def from_environment(cls, environ):
        """OPENAI_AUTH_MODE (default stored_key), OPENAI_IDENTITY_PROVIDER_ID, OPENAI_SERVICE_ACCOUNT_ID, OPENAI_AUDIENCE."""

        def value(name):
            return (environ.get(name) or "").strip()

        mode = value("OPENAI_AUTH_MODE") or STORED_KEY
        if mode not in AUTH_MODES:
            raise OpenAIAuthUnavailable(mode, f"OPENAI_AUTH_MODE must be one of {', '.join(AUTH_MODES)}")
        auth = cls(
            mode,
            value("OPENAI_IDENTITY_PROVIDER_ID"),
            value("OPENAI_SERVICE_ACCOUNT_ID"),
            value("OPENAI_AUDIENCE") or DEFAULT_AUDIENCE,
        )
        if mode == WORKLOAD_IDENTITY and not (auth.identity_provider_id and auth.service_account_id):
            raise OpenAIAuthUnavailable(mode, "OPENAI_IDENTITY_PROVIDER_ID and OPENAI_SERVICE_ACCOUNT_ID are both required")
        return auth


def web_identity_token_provider(sts_client_factory, audience=DEFAULT_AUDIENCE):
    """The OpenAI SDK's ``get_token``: a fresh ES384 OIDC token for this role from the regional STS endpoint."""

    def get_token():
        try:
            reply = sts_client_factory().get_web_identity_token(
                Audience=[audience], SigningAlgorithm="ES384", DurationSeconds=SUBJECT_TOKEN_SECONDS
            )
            token = reply["WebIdentityToken"]
        except Exception as error:
            raise OpenAIAuthUnavailable(WORKLOAD_IDENTITY, f"AWS STS GetWebIdentityToken ({type(error).__name__})") from None
        if not isinstance(token, str) or not token:
            raise OpenAIAuthUnavailable(WORKLOAD_IDENTITY, "AWS STS returned no token")
        return token

    return get_token


def build_openai_client(auth, *, secrets_client_factory, sts_client_factory, secret_name, openai_factory=None, **client_options):
    """An OpenAI client for exactly the configured mode. Neither mode ever substitutes for the other."""
    if openai_factory is None:
        from openai import OpenAI as openai_factory
    if auth.mode == STORED_KEY:
        return openai_factory(api_key=SecretsManagerKeySource(secrets_client_factory, name=secret_name)(), **client_options)
    if auth.mode == WORKLOAD_IDENTITY:
        get_token = web_identity_token_provider(sts_client_factory, auth.audience)
        get_token()  # Fail now, naming the mode, instead of at the first request of a long job.
        return openai_factory(
            workload_identity={
                "identity_provider_id": auth.identity_provider_id,
                "service_account_id": auth.service_account_id,
                "provider": {"token_type": "jwt", "get_token": get_token},
            },
            **client_options,
        )
    raise OpenAIAuthUnavailable(auth.mode, f"mode must be one of {', '.join(AUTH_MODES)}")
