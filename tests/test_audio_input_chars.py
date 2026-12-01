"""#308 E2: the serving contract states the engine's character limit and the Gateway enforces it."""
import pytest

from test_audio_gateway_contracts import profile, speech
from tsumgi.gateway.audio import (
    AudioGatewayError, AudioProfileCatalog, validate_speech_request,
)
from tsumgi.runtime.providers import voicevox_manifest as manifest
from dataclasses import fields

from tsumgi.runtime.providers.voicevox import VoicevoxAdapterConfig

LIMITS = {"input_bytes": 64, "input_chars": 5, "request_bytes": 1024}


def catalog():
    return AudioProfileCatalog((profile("voicevox", limits=LIMITS),))


def test_text_within_the_character_limit_is_accepted():
    # Five ASCII characters and five Japanese characters (15 bytes) both fit.
    for text in ("abcde", "日本語日本"):
        result = validate_speech_request(speech(input=text), catalog(), request_size_bytes=200)
        assert result.input == text


def test_one_character_more_is_refused_early_with_413_even_when_the_bytes_fit():
    with pytest.raises(AudioGatewayError) as error:
        validate_speech_request(speech(input="abcdef"), catalog(), request_size_bytes=200)
    assert error.value.status_code == 413 and error.value.code == "request_too_large"


def test_a_contract_without_input_chars_behaves_as_before():
    plain = AudioProfileCatalog((profile("voicevox", limits={"input_bytes": 64, "request_bytes": 1024}),))
    assert validate_speech_request(speech(input="abcdef"), plain, request_size_bytes=200).input == "abcdef"


@pytest.mark.parametrize("limits", [
    {"input_bytes": 64, "input_chars": 65, "request_bytes": 1024},   # more characters than bytes
    {"input_bytes": 64, "input_chars": 0, "request_bytes": 1024},
    {"input_chars": 5, "request_bytes": 1024},                       # input_bytes stays required
    {"input_bytes": 64, "input_chars": 5, "request_bytes": 1024, "unknown": 1},
])
def test_an_invalid_character_limit_is_refused_at_profile_build(limits):
    with pytest.raises(Exception):
        profile("voicevox", limits=limits)


def test_stt_profiles_do_not_take_input_chars():
    with pytest.raises(Exception):
        profile("model-stt", limits={"file_bytes": 1024, "metadata_bytes": 256, "request_bytes": 2048,
                                     "input_chars": 5})


def test_voicevox_declares_the_engine_limit_in_its_contract():
    cfg = manifest.VoicevoxProviderConfig(
        enabled=True, engine_root="/private/engine", private_home="/private/home", port=12345,
        archive_sha256=manifest.ARCHIVE_SHA256, rights_review_sha256="sha256:" + "1" * 64,
        validation_evidence_sha256="sha256:" + "2" * 64)
    limits = cfg.serving_declaration().contracts[0].limits
    default = {f.name: f.default for f in fields(VoicevoxAdapterConfig)}["max_text_chars"]
    assert limits["input_chars"] == 2730 == default
    assert limits["input_bytes"] == 8192
