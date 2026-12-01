"""Contract tests for the vendor-neutral duplex layer (offline, fake provider)."""

from __future__ import annotations

import unittest

from duplex import REGISTRY, CapabilitySet, ProviderRegistry, ProviderUnavailable, register
from duplex import base as duplex_base
from duplex import contract as duplex_contract
from duplex.providers.fake import FakeProvider
from duplex.router import RoutingError, mode_for, next_after, resolve_chain
from voice_port import VoiceMode


class RoutingTest(unittest.TestCase):
    def test_delegated_when_foreground_and_delegation(self) -> None:
        caps = CapabilitySet(native_reply=True, delegation=True)
        self.assertIs(mode_for(caps), VoiceMode.DELEGATED)

    def test_native_when_only_native_reply(self) -> None:
        self.assertIs(mode_for(CapabilitySet(native_reply=True)), VoiceMode.NATIVE)

    def test_brain_when_only_verbatim(self) -> None:
        self.assertIs(mode_for(CapabilitySet(verbatim_tts=True)), VoiceMode.BRAIN)

    def test_no_capability_rejected(self) -> None:
        with self.assertRaises(RoutingError):
            mode_for(CapabilitySet(tools=True))

    def test_chain_deduplicates_and_filters(self) -> None:
        self.assertEqual(
            resolve_chain("mosslive", ["mosslive", "cascade", "missing"], {"mosslive", "cascade"}),
            ["mosslive", "cascade"],
        )

    def test_chain_all_missing_rejected(self) -> None:
        with self.assertRaises(ProviderUnavailable):
            resolve_chain("mosslive", ["cascade"], set())

    def test_next_after(self) -> None:
        self.assertEqual(next_after("a", ["a", "b"]), "b")
        self.assertIsNone(next_after("b", ["a", "b"]))
        self.assertEqual(next_after("x", ["a"]), "a")


class RegistryTest(unittest.TestCase):
    def test_register_duplicate_rejected(self) -> None:
        registry = ProviderRegistry()
        registry.register("fake", FakeProvider)
        with self.assertRaises(ValueError):
            registry.register("fake", FakeProvider)

    def test_unknown_provider(self) -> None:
        with self.assertRaises(ProviderUnavailable):
            ProviderRegistry().create("nope")

    def test_global_registry_has_fake_after_decorator(self) -> None:
        @register("fake_test")
        def factory() -> FakeProvider:
            return FakeProvider()

        self.assertIn("fake_test", REGISTRY.names())
        self.assertIsInstance(REGISTRY.create("fake_test"), FakeProvider)


class AudioValidationTest(unittest.TestCase):
    def test_accepts_10ms_frames(self) -> None:
        duplex_base.validate_pcm16k(b"\x00\x00" * 320)

    def test_rejects_odd_length(self) -> None:
        with self.assertRaises(ValueError):
            duplex_base.validate_pcm16k(b"\x00")

    def test_rejects_non_10ms_multiple(self) -> None:
        with self.assertRaises(ValueError):
            duplex_base.validate_pcm16k(b"\x00\x00" * 7)

    def test_frames_split(self) -> None:
        chunks = duplex_base.frames(b"\x00\x00" * 160)
        self.assertEqual([len(chunk) for chunk in chunks], [320])


class ContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_fake_provider_passes_contract(self) -> None:
        failures = await duplex_contract.run(FakeProvider)
        self.assertEqual(failures, [])

    async def test_contract_detects_broken_provider(self) -> None:
        class Broken(FakeProvider):
            async def speak(self, text: str, *, verbatim: bool = False) -> None:
                return None

        failures = await duplex_contract.run(Broken)
        self.assertTrue(any("no AudioChunk" in item for item in failures), failures)

    async def test_events_are_normalized(self) -> None:
        provider = FakeProvider()
        await provider.open(
            duplex_base.ProviderConfig(name="fake", model="m"),
            duplex_base.Persona(name="JARVIS", prompt="你是 JARVIS。"),
        )
        iterator = provider.events().__aiter__()
        await provider.user_says("你好")
        first = await anext(iterator)
        second = await anext(iterator)
        third = await anext(iterator)
        self.assertIsInstance(first, duplex_base.SpeechStarted)
        self.assertIsInstance(second, duplex_base.UserTranscript)
        self.assertEqual(second.text, "你好")
        self.assertIsInstance(third, duplex_base.SpeechStopped)
        await provider.close()


if __name__ == "__main__":
    unittest.main()
