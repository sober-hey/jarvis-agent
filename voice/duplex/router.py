"""Capability -> interaction mode, and the fallback chain.

The gateway asks this module one question: "given what this provider can do,
which interaction shape do I run?" It never inspects vendor event names.
"""

from __future__ import annotations

from voice_port import VoiceMode

from .base import CapabilitySet, ProviderUnavailable


class RoutingError(RuntimeError):
    pass


def mode_for(capabilities: CapabilitySet) -> VoiceMode:
    """Pick the richest mode the provider can actually sustain.

    DELEGATED requires both a foreground voice (native_reply) and the host
    delegation hook; NATIVE requires the model to answer by itself; BRAIN only
    requires that it can speak given text.
    """
    if capabilities.native_reply and capabilities.delegation:
        return VoiceMode.DELEGATED
    if capabilities.native_reply:
        return VoiceMode.NATIVE
    if capabilities.verbatim_tts:
        return VoiceMode.BRAIN
    raise RoutingError("provider has neither native_reply nor verbatim_tts")


def resolve_chain(primary: str, fallback: list[str], available: set[str]) -> list[str]:
    """Ordered, de-duplicated list of providers that actually exist locally."""
    chain: list[str] = []
    for name in [primary, *fallback]:
        if name and name not in chain:
            chain.append(name)
    usable = [name for name in chain if name in available]
    if not usable:
        raise ProviderUnavailable("no_provider_available")
    return usable


def next_after(current: str, chain: list[str]) -> str | None:
    try:
        index = chain.index(current)
    except ValueError:
        return chain[0] if chain else None
    return chain[index + 1] if index + 1 < len(chain) else None
