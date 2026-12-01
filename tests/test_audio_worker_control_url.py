"""Owned audio Workers connect to Control like the other Workers: loopback http or https (production)."""
from types import SimpleNamespace

import pytest

from tsumgi.contracts import ResourceShape
from tsumgi.worker import daemon


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:18080",
    "http://127.0.0.1:1",
    "http://127.0.0.1:65535",
    "https://tsumgi.arc.upiscium.dev",
    "https://control.example:8443",
    "https://10.12.2.13",
    "https://a",
])
def test_the_reviewed_control_addresses_are_accepted(url):
    assert daemon._audio_control_url_ok(url) is True


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:0", "http://127.0.0.1:65536", "http://127.0.0.1", "http://127.0.0.1:18080/",
    "http://localhost:18080", "http://10.12.2.13:9000",          # plain http only on the loopback
    "https://", "https://user@tsumgi.arc.upiscium.dev", "https://user:pw@host", "https://host/path",
    "https://host/", "https://host?x=1", "https://host#f", "https://host:0", "https://host:65536",
    "https://-bad.example", "https://bad-.example", "https://ho st", "ftp://host", "tsumgi.arc.upiscium.dev",
    "", "https://" + "a" * 254,
])
def test_anything_else_is_refused(url):
    assert daemon._audio_control_url_ok(url) is False


def _speech(provider, url, **overrides):
    deployment = SimpleNamespace(provider_id=provider)
    declaration = SimpleNamespace(deployment=SimpleNamespace(provider_id=provider))
    spec = SimpleNamespace(capabilities={"audio.synthesize"}, resources=ResourceShape(),
                           gpu_uuids=(), accelerators=())
    section = {"control_url": url, "max_concurrency": 1, **overrides}
    return deployment, declaration, spec, section


@pytest.mark.parametrize("provider", ["voicevox", "style-bert-vits2"])
def test_owned_speech_workers_may_use_the_sites_https_control(provider):
    daemon._require_owned_speech_worker(*_speech(provider, "https://tsumgi.arc.upiscium.dev"))
    daemon._require_owned_speech_worker(*_speech(provider, "http://127.0.0.1:18080"))


@pytest.mark.parametrize("provider", ["voicevox", "style-bert-vits2"])
@pytest.mark.parametrize("override", [
    {"control_url": "http://10.12.2.13:9000"}, {"control_url": "https://host/x"},
    {"max_concurrency": 2}, {"health_host": "0.0.0.0"},
])
def test_the_other_owned_speech_requirements_still_hold(provider, override):
    args = list(_speech(provider, "https://tsumgi.arc.upiscium.dev"))
    args[3] = {**args[3], **override}
    with pytest.raises(RuntimeError, match="owned speech requires"):
        daemon._require_owned_speech_worker(*args)


def _stt(url, **overrides):
    deployment = SimpleNamespace(provider_id="faster-whisper-ja")
    declaration = SimpleNamespace(deployment=SimpleNamespace(provider_id="faster-whisper-ja"))
    spec = SimpleNamespace(capabilities={"audio.transcribe"},
                           resources=SimpleNamespace(gpu_count=1), gpu_uuids=("GPU-x",))
    section = {"control_url": url, "max_concurrency": 1, "gpu_preflight": True, **overrides}
    return deployment, declaration, spec, section


def test_faster_whisper_may_use_the_sites_https_control_and_keeps_its_other_requirements():
    daemon._require_faster_whisper_worker(*_stt("https://tsumgi.arc.upiscium.dev"))
    daemon._require_faster_whisper_worker(*_stt("http://127.0.0.1:18080"))
    for override in ({"control_url": "http://10.12.2.13:9000"}, {"max_concurrency": 2},
                     {"gpu_preflight": False}, {"health_host": "0.0.0.0"}):
        with pytest.raises(RuntimeError, match="Faster-Whisper requires"):
            daemon._require_faster_whisper_worker(*_stt("https://tsumgi.arc.upiscium.dev", **override))


def test_parakeet_keeps_its_loopback_requirement():
    deployment = SimpleNamespace(provider_id=daemon.PARAKEET_PROVIDER_ID)
    declaration = SimpleNamespace(deployment=SimpleNamespace(provider_id=daemon.PARAKEET_PROVIDER_ID))
    spec = SimpleNamespace(capabilities={"audio.transcribe"},
                           resources=SimpleNamespace(gpu_count=1), gpu_uuids=("GPU-x",))
    section = {"control_url": "https://tsumgi.arc.upiscium.dev", "max_concurrency": 1}
    with pytest.raises(RuntimeError, match="Parakeet requires"):
        daemon._require_parakeet_worker(deployment, declaration, spec, section, {})
