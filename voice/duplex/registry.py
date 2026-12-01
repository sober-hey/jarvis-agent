"""Provider registry: the only place vendor names are resolved."""

from __future__ import annotations

from collections.abc import Callable

from .base import DuplexProvider, ProviderUnavailable

ProviderFactory = Callable[[], DuplexProvider]


class ProviderRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, ProviderFactory] = {}

    def register(self, name: str, factory: ProviderFactory) -> None:
        if not name or not name.replace("_", "").isalnum():
            raise ValueError("provider name must be alphanumeric/underscore")
        if name in self._factories:
            raise ValueError(f"provider already registered: {name}")
        self._factories[name] = factory

    def create(self, name: str) -> DuplexProvider:
        try:
            factory = self._factories[name]
        except KeyError:
            raise ProviderUnavailable(f"provider_unknown:{name}") from None
        return factory()

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def has(self, name: str) -> bool:
        return name in self._factories


REGISTRY = ProviderRegistry()


def register(name: str) -> Callable[[ProviderFactory], ProviderFactory]:
    def decorator(factory: ProviderFactory) -> ProviderFactory:
        REGISTRY.register(name, factory)
        return factory

    return decorator
