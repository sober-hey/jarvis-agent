"""Read the `duplex` block from voice_config.json; never invent defaults that hide typos."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .base import ProviderConfig

DEFAULT_PROVIDERS = ("mosslive", "cascade")


@dataclass(frozen=True)
class DuplexCost:
    currency: str = "CNY"
    monthly_limit: float = 500.0
    warn_ratio: float = 0.8
    price_per_minute: float = 0.0

    def __post_init__(self) -> None:
        if self.monthly_limit < 0 or self.price_per_minute < 0:
            raise ValueError("cost values must be nonnegative")
        if not 0 <= self.warn_ratio <= 1:
            raise ValueError("warn_ratio must be 0..1")


@dataclass(frozen=True)
class DuplexSettings:
    active: str = "cascade"
    fallback: tuple[str, ...] = ("cascade",)
    providers: dict[str, dict[str, object]] = field(default_factory=dict)
    max_sessions: int = 1
    cost: DuplexCost = field(default_factory=DuplexCost)

    def __post_init__(self) -> None:
        if not self.active:
            raise ValueError("duplex.active must be non-empty")
        if self.max_sessions < 1:
            raise ValueError("duplex.max_sessions must be >= 1")
        if self.active != "cascade" and self.active not in self.providers:
            raise ValueError(f"duplex.active has no provider block: {self.active}")

    def provider_config(self, name: str) -> ProviderConfig:
        block = self.providers.get(name)
        if block is None:
            raise KeyError(name)
        options = {
            key: value
            for key, value in block.items()
            if key not in {"model", "key_file", "voice_id"}
        }
        key_file = block.get("key_file")
        return ProviderConfig(
            name=name,
            model=str(block.get("model") or ""),
            key_file=Path(str(key_file)).expanduser() if key_file else None,
            voice_id=str(block["voice_id"]) if block.get("voice_id") else None,
            options=options,
        )


def load(path: str | Path) -> DuplexSettings:
    """Missing block => cascade. A malformed block raises instead of silently degrading."""
    raw = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("voice config must be an object")
    block = raw.get("duplex")
    if block is None:
        return DuplexSettings()
    if not isinstance(block, dict):
        raise ValueError("duplex must be an object")
    providers = block.get("providers") or {}
    if not isinstance(providers, dict):
        raise ValueError("duplex.providers must be an object")
    fallback = block.get("fallback") or ["cascade"]
    if not isinstance(fallback, list) or not all(
        isinstance(item, str) and item for item in fallback
    ):
        raise ValueError("duplex.fallback must be a list of provider names")
    cost_block = block.get("cost") or {}
    if not isinstance(cost_block, dict):
        raise ValueError("duplex.cost must be an object")
    return DuplexSettings(
        active=str(block.get("active") or "cascade"),
        fallback=tuple(fallback),
        providers={
            str(name): dict(value) for name, value in providers.items() if isinstance(value, dict)
        },
        max_sessions=int(block.get("max_sessions") or 1),
        cost=DuplexCost(
            currency=str(cost_block.get("currency") or "CNY"),
            monthly_limit=float(cost_block.get("monthly_limit", 500.0)),
            warn_ratio=float(cost_block.get("warn_ratio", 0.8)),
            price_per_minute=float(cost_block.get("price_per_minute", 0.0)),
        ),
    )
