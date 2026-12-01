"""Strict, optional #318 policy keys of [audio_gateway]; defaults keep old behaviour."""

from __future__ import annotations

import pytest

from test_audio_gateway_daemon import TOKEN, _invalid, _no_spools, env  # noqa: F401


def _set(env, path, value):
    target = env.policy
    parts = path.split(".")
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = value


def _limits(app_factory_env, monkeypatch):
    from tsumgi.control import audio_gateway_config as audio_config
    seen = {}
    for name in ("create_audio_speech_router", "create_audio_transcriptions_router"):
        original = getattr(audio_config, name)

        def record(*args, _name=name, _original=original, **kwargs):
            seen[_name] = kwargs["limits"]
            return _original(*args, **kwargs)

        monkeypatch.setattr(audio_config, name, record)
    app_factory_env.build()
    return seen


@pytest.mark.parametrize("configured", [False, True])
def test_retry_after_defaults_and_is_configurable(env, monkeypatch, configured):
    if configured:
        _set(env, "speech.retry_after_seconds", 9)
        _set(env, "transcriptions.retry_after_seconds", 11)
    seen = _limits(env, monkeypatch)
    assert seen["create_audio_speech_router"].retry_after_seconds == (9 if configured else 2)
    assert seen["create_audio_transcriptions_router"].retry_after_seconds == (
        11 if configured else 2)


@pytest.mark.parametrize("section", ["speech", "transcriptions"])
@pytest.mark.parametrize("value", [0, 31, True, 1.5, "2", -1])
def test_retry_after_is_strict(env, section, value):
    _set(env, f"{section}.retry_after_seconds", value)
    _invalid(env)


def test_transcription_credit_is_optional_and_strict(env, monkeypatch):
    _set(env, "transcriptions.credit", "Synthetic STT credit")
    seen = _limits(env, monkeypatch)
    assert seen["create_audio_transcriptions_router"].credit == "Synthetic STT credit"


@pytest.mark.parametrize("value", ["", "x" * 257, "a\nb", 3, True])
def test_transcription_credit_rejects_malformed(env, value):
    _set(env, "transcriptions.credit", value)
    _invalid(env)


def test_declared_stt_format_keys(env, monkeypatch):
    _set(env, "transcriptions.accepted_sample_rates", [16000])
    _set(env, "transcriptions.accepted_channels", [1])
    limits = _limits(env, monkeypatch)["create_audio_transcriptions_router"]
    assert limits.accepted_sample_rates == (16000,) and limits.accepted_channels == (1,)


@pytest.mark.parametrize("key,value", [
    ("accepted_sample_rates", [100]), ("accepted_sample_rates", "16000"),
    ("accepted_channels", [0]), ("accepted_channels", [1.0]),
])
def test_declared_stt_format_keys_are_strict(env, key, value):
    _set(env, f"transcriptions.{key}", value)
    _invalid(env)


@pytest.mark.parametrize("section,max_bytes", [("input_spool", 1024), ("output_spool", 512)])
def test_spool_disk_floor_default_and_override(env, monkeypatch, section, max_bytes):
    from tsumgi.control import audio_gateway_config as audio_config
    built = {}
    original = audio_config._SpoolConfig.floor

    def spy(self, size):
        floor = original(self, size)
        built[self.root.name] = floor
        return floor

    monkeypatch.setattr(audio_config._SpoolConfig, "floor", spy)
    _set(env, f"{section}.min_free_bytes", 12345)
    env.build()
    other = "output_spool" if section == "input_spool" else "input_spool"
    assert built[env.policy[section]["root"].rsplit("/", 1)[1]].min_free_bytes == 12345
    assert built[env.policy[other]["root"].rsplit("/", 1)[1]].min_free_bytes == 1024 ** 3


@pytest.mark.parametrize("section", ["input_spool", "output_spool"])
@pytest.mark.parametrize("value", [-1, 1.5, True, "1"])
def test_spool_disk_floor_is_strict(env, section, value):
    _set(env, f"{section}.min_free_bytes", value)
    _invalid(env)


def test_output_read_grace_default_and_override(env, monkeypatch):
    seen = {}
    from tsumgi.audio.output_channel import AudioOutputChannel
    original = AudioOutputChannel.__init__

    def spy(self, *args, **kwargs):
        seen.update(kwargs)
        original(self, *args, **kwargs)

    monkeypatch.setattr(AudioOutputChannel, "__init__", spy)
    env.build()
    assert seen["read_grace_seconds"] == 60.0


def test_output_read_grace_zero_disables_and_value_is_used(env, monkeypatch):
    seen = {}
    from tsumgi.audio.output_channel import AudioOutputChannel
    original = AudioOutputChannel.__init__

    def spy(self, *args, **kwargs):
        seen.update(kwargs)
        original(self, *args, **kwargs)

    monkeypatch.setattr(AudioOutputChannel, "__init__", spy)
    _set(env, "output_spool.read_grace_seconds", 0)
    env.build()
    assert seen["read_grace_seconds"] is None


@pytest.mark.parametrize("path,value", [
    ("output_spool.read_grace_seconds", -1), ("output_spool.read_grace_seconds", 3601),
    ("output_spool.read_grace_seconds", float("inf")),
    ("output_spool.read_grace_seconds", "5"), ("output_spool.read_grace_seconds", True),
    ("input_spool.read_grace_seconds", 5),  # inputs follow Job state, not reads
])
def test_read_grace_is_strict(env, path, value):
    _set(env, path, value)
    _invalid(env)


def _repository_kwargs(env, monkeypatch):
    from tsumgi.control import daemon
    seen = {}

    def capture(*args, **kwargs):
        seen.update(kwargs)
        return env.repository

    monkeypatch.setattr(daemon, "PostgresControlRepository", capture)
    env.build()
    return seen


def test_claim_lease_default_is_below_the_request_deadlines(env, monkeypatch):
    # deadlines are 2.0 s and 1.5 s here: min(30, floor(1.5 / 2)) = 0 -> not derivable
    seen = _repository_kwargs(env, monkeypatch)
    assert seen["audio_lease_seconds"] is None and seen["lease_seconds"] == 300


@pytest.mark.parametrize("timeout,expected", [(120.0, 30), (40.0, 20), (3.0, 1)])
def test_claim_lease_default_derivation(env, monkeypatch, timeout, expected):
    _set(env, "speech.request_timeout_seconds", timeout)
    _set(env, "transcriptions.request_timeout_seconds", timeout)
    _set(env, "input_spool.ttl_seconds", timeout + 100)
    _set(env, "output_spool.ttl_seconds", timeout + 100)
    assert _repository_kwargs(env, monkeypatch)["audio_lease_seconds"] == expected


def test_claim_lease_explicit_and_below_deadline(env, monkeypatch):
    _set(env, "claim_lease_seconds", 1)
    assert _repository_kwargs(env, monkeypatch)["audio_lease_seconds"] == 1


@pytest.mark.parametrize("value", [0, -3, 2, 1.5, True, "1"])  # 2 >= the 1.5 s deadline
def test_claim_lease_must_be_a_whole_second_strictly_below_the_deadline(env, value):
    _set(env, "claim_lease_seconds", value)
    _invalid(env)


def test_audio_disabled_leaves_the_generic_lease_alone(env, monkeypatch):
    from tsumgi.control import daemon
    seen = {}

    def capture(*args, **kwargs):
        seen.update(kwargs)
        return env.repository

    monkeypatch.setattr(daemon, "PostgresControlRepository", capture)
    env.build(None)
    assert seen["audio_lease_seconds"] is None


def _app_kwargs(env, monkeypatch):
    from tsumgi.control import daemon
    seen = {}
    original = daemon.create_app

    def capture(*args, **kwargs):
        seen.update(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(daemon, "create_app", capture)
    env.build()
    return seen


def test_text_retention_default_is_one_hour(env, monkeypatch):
    assert _app_kwargs(env, monkeypatch)["audio_text_retention_seconds"] == 3600


@pytest.mark.parametrize("configured,expected", [(0, None), (45, 45), (30 * 24 * 3600, 2592000)])
def test_text_retention_configurable_and_zero_disables(env, monkeypatch, configured, expected):
    _set(env, "text_retention_seconds", configured)
    assert _app_kwargs(env, monkeypatch)["audio_text_retention_seconds"] == expected


@pytest.mark.parametrize("value", [-1, 30 * 24 * 3600 + 1, 1.5, True, "60", 2, 1])  # 1, 2 <= 2.0 s deadline
def test_text_retention_is_strict(env, value):
    _set(env, "text_retention_seconds", value)
    _invalid(env)


def test_audio_disabled_has_no_text_purge(env, monkeypatch):
    from tsumgi.control import daemon
    seen = {}
    original = daemon.create_app
    monkeypatch.setattr(daemon, "create_app",
                        lambda *a, **k: (seen.update(k), original(*a, **k))[1])
    env.build(None)
    assert seen["audio_text_retention_seconds"] is None


@pytest.mark.parametrize("configured", [False, True])
def test_speech_admission_wait_defaults_off_and_is_configurable(env, monkeypatch, configured):
    """G4 option A: opt-in bounded wait for the speech path; off keeps load shedding."""
    if configured:
        _set(env, "speech.admission_wait_seconds", 5)
        _set(env, "speech.max_admission_waiters", 4)
    seen = _limits(env, monkeypatch)
    speech = seen["create_audio_speech_router"]
    assert (speech.admission_wait_seconds, speech.max_admission_waiters) == ((5, 4) if configured else (0, 16))


@pytest.mark.parametrize("key, value", [
    ("admission_wait_seconds", -1), ("admission_wait_seconds", 121), ("admission_wait_seconds", True),
    ("admission_wait_seconds", "5"), ("max_admission_waiters", -1), ("max_admission_waiters", 1.5),
])
def test_speech_admission_wait_is_strict(env, key, value):
    _set(env, f"speech.{key}", value)
    _invalid(env)


@pytest.mark.parametrize("configured", [False, True])
def test_queue_depth_and_stt_wait_default_off_and_are_configurable(env, monkeypatch, configured):
    """#318 G4 option C and the STT admission wait: opt-in, default keeps the 429."""
    if configured:
        _set(env, "speech.queue_depth", 4)
        _set(env, "transcriptions.queue_depth", 2)
        _set(env, "transcriptions.admission_wait_seconds", 7)
        _set(env, "transcriptions.max_admission_waiters", 3)
    seen = _limits(env, monkeypatch)
    speech, stt = seen["create_audio_speech_router"], seen["create_audio_transcriptions_router"]
    assert speech.queue_depth == (4 if configured else 0)
    assert stt.queue_depth == (2 if configured else 0)
    assert stt.admission_wait_seconds == (7 if configured else 0)
    assert stt.max_admission_waiters == (3 if configured else 16)


@pytest.mark.parametrize("path", [
    "speech.queue_depth", "transcriptions.queue_depth",
    "transcriptions.admission_wait_seconds", "transcriptions.max_admission_waiters",
])
@pytest.mark.parametrize("value", [-1, 1025, True, "2"])
def test_queue_and_wait_keys_are_strict(env, path, value):
    _set(env, path, value)
    _invalid(env)


@pytest.mark.parametrize("path", ["speech.queue_depth", "transcriptions.queue_depth",
                                  "transcriptions.max_admission_waiters"])
def test_count_keys_reject_a_fraction(env, path):
    _set(env, path, 1.5)
    _invalid(env)
