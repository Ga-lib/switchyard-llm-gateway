"""Settings: one YAML file plus environment variables for everything secret."""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

_VAR = re.compile(r"\$\{(\w+)\}")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProviderConfig(_Strict):
    kind: Literal["openai", "anthropic"] = "openai"
    base_url: str
    api_key: str = Field(repr=False)
    max_tokens_field: str = "max_tokens"
    drop_params: list[str] = []


class Route(_Strict):
    provider: str
    model: str
    input: float = Field(ge=0)
    output: float = Field(ge=0)

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"

    def cost_nano(self, input_tokens: int, output_tokens: int) -> int:
        """Cost in billionths of a dollar. USD per 1M tokens is 1,000 nano-USD per token."""
        return round((self.input * input_tokens + self.output * output_tokens) * 1000)


class Team(_Strict):
    name: str = ""
    requests_per_minute: float = Field(gt=0)
    burst: int = Field(gt=0)
    monthly_budget_usd: float = Field(ge=0)
    max_output_tokens: int = Field(default=2048, gt=0)
    models: list[str] | None = None
    allow_break: bool = False

    @property
    def budget_nano(self) -> int:
        return round(self.monthly_budget_usd * 1e9)


class Timeouts(_Strict):
    attempt: float = 20
    idle: float = 20
    total: float = 45


class BreakerConfig(_Strict):
    failures: int = 3
    cooldown: float = 30
    max_cooldown: float = 300


class Config(_Strict):
    providers: dict[str, ProviderConfig]
    models: dict[str, list[Route]]
    teams: dict[str, Team]
    demo_team: str | None = None  # serves a public demo page that spends this team's budget
    timeouts: Timeouts = Timeouts()
    breaker: BreakerConfig = BreakerConfig()

    @model_validator(mode="after")
    def _references_exist(self) -> "Config":
        for name, routes in self.models.items():
            for route in routes:
                if route.provider not in self.providers:
                    raise ValueError(f"model {name!r} uses unknown provider {route.provider!r}")
        for name, team in self.teams.items():
            team.name = name
            for model in team.models or []:
                if model not in self.models:
                    raise ValueError(f"team {name!r} allows unknown model {model!r}")
        if self.demo_team is not None and (
            self.demo_team not in self.teams or "smart" not in self.models
        ):
            raise ValueError("demo_team needs an existing team and a model named 'smart'")
        return self


def load_config(path: str | Path, env: Mapping[str, str]) -> Config:
    """Read the file and leave out providers whose environment variables are not set."""
    raw = yaml.safe_load(Path(path).read_text())
    config = Config.model_validate(raw)
    enabled = {}
    for name, provider in config.providers.items():
        wanted = _VAR.findall(provider.base_url + provider.api_key)
        if all(env.get(var, "").strip() for var in wanted):
            enabled[name] = provider.model_copy(
                update={
                    "base_url": _expand(provider.base_url, env).rstrip("/"),
                    "api_key": _expand(provider.api_key, env),
                }
            )
    config.providers = enabled
    config.models = {
        name: [r for r in routes if r.provider in enabled] for name, routes in config.models.items()
    }
    return config


def _expand(text: str, env: Mapping[str, str]) -> str:
    return _VAR.sub(lambda match: env[match.group(1)].strip(), text)
