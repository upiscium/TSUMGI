"""Shared test setup."""
import pytest


@pytest.fixture(autouse=True)
def _synthetic_voicevox_engines_are_accepted(request, monkeypatch):
    """The strict reviewed VOICEVOX policy (#309 D7) has its own tests.

    The older synthetic engines in the discovery and external-runtime tests announce invented
    versions and voices, so they run under a permissive policy unless the module opts out.
    """
    if request.module.__name__ == "test_voicevox_discovery_authority":
        return
    from tsumgi.runtime.providers import voicevox_discovery as discovery
    monkeypatch.setattr(discovery, "REVIEWED_POLICY", discovery.VoicevoxEnginePolicy(
        frozenset({"0.15.0", "0.16.0", "0.26.2", "9.9.9", "test-version.1"}), (),
    ))
