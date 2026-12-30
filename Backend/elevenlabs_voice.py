"""ElevenLabs text-to-speech, shaped like tiktokvoice.tts so either can be used.

Only the synthesis endpoint is touched. The API key is restricted to it, and
nothing here needs voice listing or history.
"""

import os
from typing import Optional

import requests

from logstream import log

ELEVENLABS_URL = "https://api.elevenlabs.io/v1/text-to-speech"
# Fallback for callers that do not name one; the format normally decides.
ELEVENLABS_MODEL = "eleven_multilingual_v2"
ELEVENLABS_TIMEOUT = 120


def api_key() -> str:
    """The configured key, or "" when the integration is switched off."""
    return os.getenv("ELEVENLABS_API_KEY", "").strip()


def is_configured() -> bool:
    return bool(api_key())


def scrub(text: str, key: Optional[str] = None) -> str:
    """Removes the API key from arbitrary text.

    The key travels in a header rather than the URL, so it rarely appears in
    errors — but "rarely" is not "never", and a leaked key here would be live.
    """
    key = api_key() if key is None else key
    return text.replace(key, "<key>") if key else text


# Request stitching gives each chunk the neighbouring text so prosody carries
# across a join instead of restarting. ElevenLabs does not offer it on v3, and
# sending the fields anyway is a request the API may reject, so it is asked for
# only where it exists. v4 has it back: both v4 variants accepted whole
# neighbouring sections as context on 2026-10-05.
STITCHING_UNSUPPORTED_PREFIXES = ("eleven_v3",)

# Eleven v4 and v4 Turbo.
V4_PREFIX = "eleven_v4"

# v4 has two voice settings, Stability and Similarity; Style and Speed do not
# exist on it. These are the settings of the take chosen by ear on 2026-10-05,
# out of ten narrations of the same Short. A take directed with audio tags and
# stability 0.35 was rejected as too expressive for popular science: "[with
# renewed energy]" read as a presenter, and "[quiet, ominous]" in a long
# section turned the narration into a whisper. So no tags, and the default
# stability; the voice is held a little closer to its reference than the 0.75
# default.
V4_VOICE_SETTINGS = {"stability": 0.5, "similarity_boost": 0.8, "use_speaker_boost": True}


def _body(
    text: str, model: str, previous_text: Optional[str], next_text: Optional[str],
    voice_settings: Optional[dict] = None,
) -> dict:
    body = {"text": text, "model_id": model}
    if supports_stitching(model):
        if previous_text:
            body["previous_text"] = previous_text
        if next_text:
            body["next_text"] = next_text
    if is_v4(model):
        # A persona brings its own; see persona.Persona.stability.
        body["voice_settings"] = dict(voice_settings or V4_VOICE_SETTINGS)
        # "auto" leaves it to the model whether "$25,000" or "4.23 grams per
        # gallon" are expanded into words. "on" always does. Only on v4: Flash
        # forces it on the Enterprise plan alone.
        body["apply_text_normalization"] = "on"
    return body


def supports_stitching(model: str) -> bool:
    """Whether this model accepts previous_text / next_text."""
    return not (model or "").startswith(STITCHING_UNSUPPORTED_PREFIXES)


def is_v4(model: str) -> bool:
    """Whether this is one of the Eleven v4 models, which take their own settings."""
    return (model or "").startswith(V4_PREFIX)


def failure_detail(response: requests.Response) -> str:
    """What ElevenLabs says went wrong, as " (status: message)", or "".

    The status line alone hides the cause: an exhausted quota and a revoked key
    are both "401 Unauthorized". From 2026-12-06 to 2026-12-26 every Short was
    narrated by TikTok over a 401 nobody could tell the reason of afterwards.
    """
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return ""
    if isinstance(detail, dict):
        parts = [str(detail.get(key) or "").strip() for key in ("status", "message")]
        detail = ": ".join(part for part in parts if part)
    return f" ({detail.strip()[:200]})" if isinstance(detail, str) and detail.strip() else ""


def tts(
    text: str,
    voice_id: str,
    filename: str,
    model: str = ELEVENLABS_MODEL,
    previous_text: Optional[str] = None,
    next_text: Optional[str] = None,
    voice_settings: Optional[dict] = None,
) -> None:
    """Synthesizes one piece of text to an mp3 file.

    Args:
        text (str): What to say.
        voice_id (str): ElevenLabs voice id.
        filename (str): Where to write the mp3.
        model (str): ElevenLabs model id. Cheaper models bill fewer credits.
        previous_text (Optional[str]): What is spoken just before this chunk.
        next_text (Optional[str]): What is spoken just after it. Both are
            context only — never synthesized — and are ignored by models that
            do not support stitching.

    Raises:
        RuntimeError: On any failure, with the key removed from the message.
    """
    key = api_key()
    if not key:
        raise RuntimeError("ELEVENLABS_API_KEY is not set.")

    try:
        response = requests.post(
            f"{ELEVENLABS_URL}/{voice_id}",
            headers={"xi-api-key": key, "Content-Type": "application/json"},
            json=_body(text, model, previous_text, next_text, voice_settings),
            timeout=ELEVENLABS_TIMEOUT,
        )
    except Exception as err:
        raise RuntimeError(f"ElevenLabs request failed: {scrub(str(err))}") from err
    if not response.ok:
        raise RuntimeError(
            f"ElevenLabs request failed: HTTP {response.status_code}"
            f"{scrub(failure_detail(response))}"
        )

    if not response.content:
        raise RuntimeError("ElevenLabs returned an empty audio body.")

    with open(filename, "wb") as handle:
        handle.write(response.content)
    log(f"[+] ElevenLabs audio saved as '{filename}'", "success")
