"""Speech: the one engine that does not speak the OpenAI shape, and recordings of any common format."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx

from .fleet import Call, Fleet, Refused

# Containers people actually record in. The list also keeps ffmpeg away from playlist formats, which
# can name other files and addresses.
FORMATS = "aac,aiff,amr,asf,caf,flac,matroska,mov,mp3,ogg,wav"
CONVERT_SECONDS = 300.0


def voice_of(call: Call, voice: object) -> dict:
    voices = call.model.voices
    if not isinstance(voice, str) or voice not in voices:
        raise Refused(400, "unknown_voice", f"その声はありません。使える声: {'、'.join(voices) or 'なし'}")
    return voices[voice] if isinstance(voices[voice], dict) else {}


def credit_header(voice: dict) -> dict[str, str]:
    """Who must be credited for this voice, percent-encoded because headers are ASCII."""
    credit = voice.get("credit")
    return {"x-tsumgi-credit": quote(credit, safe=" :-._~")} if isinstance(credit, str) else {}


async def voicevox(fleet: Fleet, call: Call, text: str, voice: dict) -> httpx.Response:
    """VOICEVOX wants two calls: text to a query, then the query to sound."""
    machine = call.model.machine
    base = f"{machine.config.url}/upstream/{quote(call.model.id, safe='')}"
    speaker = voice.get("style")
    if type(speaker) is not int:
        raise Refused(500, "voice_config", "この声の設定に style（VOICEVOXの番号）がありません")
    headers = fleet.headers(machine)
    query = await fleet.http.post(f"{base}/audio_query", params={"text": text, "speaker": speaker}, headers=headers)
    if query.status_code != 200:
        return query
    return await fleet.http.post(f"{base}/synthesis", params={"speaker": speaker}, content=query.content,
                                 headers={**headers, "content-type": "application/json"})


async def to_wav(source: Path) -> bytes:
    """Any recording to the one form every speech-to-text engine reads: 16 kHz, one channel, 16 bit."""
    with tempfile.NamedTemporaryFile(suffix=".wav") as out:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file", "-format_whitelist", FORMATS,
            "-i", os.fspath(source), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", out.name,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            async with asyncio.timeout(CONVERT_SECONDS):
                code = await process.wait()
        except TimeoutError:
            raise Refused(400, "recording_too_long", "録音の変換に時間がかかりすぎました") from None
        finally:
            if process.returncode is None:  # timed out, or the caller went away
                process.kill()
                await process.wait()
        if code != 0:
            raise Refused(400, "unreadable_recording", "録音として読めませんでした")
        return await asyncio.to_thread(Path(out.name).read_bytes)
