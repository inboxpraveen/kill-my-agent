"""Worker settings, read from the environment."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    dsn: str
    provider_url: str
    provider_secret: str  # what the provider signs its answers with
    lease_seconds: float = 5
    provider_timeout: float = 5
    payment_tries: int = 6
    # Take only refunds, and runs where a visitor is the model, so a hung model can't hold those up.
    refunds_only: bool = False
    # Leave the URL empty to use the built-in stand-in, which needs no API key.
    model_url: str = ""
    model_name: str = ""
    model_key: str = ""
    model_timeout: float = 60
    model_max_tokens: int = 1000
    # Newer OpenAI models want "max_completion_tokens" here.
    model_max_tokens_field: str = "max_tokens"
    # Tokens all runs together may take from the model in 24 hours. 0 means no limit.
    daily_tokens: int = 0

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ
        return cls(
            dsn=env["KMA_WORKER_DSN"],
            provider_url=env["KMA_PROVIDER_URL"],
            provider_secret=env["KMA_PROVIDER_SECRET"],
            lease_seconds=float(env.get("KMA_LEASE_SECONDS", cls.lease_seconds)),
            provider_timeout=float(env.get("KMA_PROVIDER_TIMEOUT", cls.provider_timeout)),
            refunds_only=env.get("KMA_REFUNDS_ONLY") == "1",
            model_url=env.get("KMA_MODEL_URL", cls.model_url),
            model_name=env.get("KMA_MODEL_NAME", cls.model_name),
            model_key=env.get("KMA_MODEL_KEY", cls.model_key),
            model_timeout=float(env.get("KMA_MODEL_TIMEOUT", cls.model_timeout)),
            model_max_tokens=int(env.get("KMA_MODEL_MAX_TOKENS", cls.model_max_tokens)),
            model_max_tokens_field=env.get("KMA_MODEL_MAX_TOKENS_FIELD", cls.model_max_tokens_field),
            daily_tokens=int(env.get("KMA_DAILY_TOKENS", cls.daily_tokens)),
        )
