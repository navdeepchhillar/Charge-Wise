"""Server-side voice for Volt: text -> WAV audio, with the free keys the app already uses.

Phone browsers' built-in speech (speechSynthesis) is often silent or routed to the earpiece after the mic was
used, so the page plays this audio in a normal <audio> element instead and only falls back to speechSynthesis
when no key is set or both providers fail.

  Groq  (GROQ_API_KEY):   /openai/v1/audio/speech, Orpheus / PlayAI voices, returns WAV.  GROQ_TTS_MODEL overrides.
  Gemini (GEMINI_API_KEY): gemini TTS models, return 24 kHz 16-bit PCM, wrapped in a WAV header here.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import urllib.error
import urllib.request
import wave
from typing import Dict, List, Optional, Tuple

GROQ_TTS = (("canopylabs/orpheus-v1-english", "troy"), ("playai-tts", "Fritz-PlayAI"))
GEMINI_TTS = ("gemini-2.5-flash-preview-tts", "gemini-2.5-flash-tts", "gemini-2.5-pro-preview-tts")
_bad: set = set()                       # models that answered 400/403/404: skipped until a cold start
last_error: Dict[str, str] = {}         # shown in /api/health (no keys, only the provider's message)


def enabled() -> bool:
    return bool(os.environ.get("GROQ_API_KEY") or os.environ.get("GEMINI_API_KEY"))


def _post(url: str, body: Dict, headers: Dict[str, str], timeout: float = 10) -> Tuple[bytes, str]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json",
                                 "User-Agent": "chargewise/3.3", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers.get("Content-Type", "")


def _why(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        try:
            j = json.loads(e.read().decode(errors="ignore") or "{}")
            err = j.get("error")
            msg = err.get("message") if isinstance(err, dict) else err
        except Exception:  # noqa: BLE001
            msg = ""
        return f"HTTP {e.code}" + (f": {str(msg)[:160]}" if msg else "")
    return type(e).__name__


def _model_error(e: Exception) -> bool:
    return isinstance(e, urllib.error.HTTPError) and e.code in (400, 403, 404)


def _wav(pcm: bytes, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm)
    return buf.getvalue()


def _groq(text: str) -> Optional[bytes]:
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        return None
    models: List[Tuple[str, str]] = list(GROQ_TTS)
    if os.environ.get("GROQ_TTS_MODEL"):
        models = [(os.environ["GROQ_TTS_MODEL"], os.environ.get("GROQ_TTS_VOICE", "troy"))]
    for model, voice in models:
        if model in _bad:
            continue
        try:
            audio, _ = _post("https://api.groq.com/openai/v1/audio/speech",
                             {"model": model, "voice": voice, "input": text, "response_format": "wav"},
                             {"Authorization": f"Bearer {key}"})
            if audio[:4] == b"RIFF":
                return audio
            last_error["groq"] = f"{model}: not WAV audio"
        except Exception as e:  # noqa: BLE001
            last_error["groq"] = f"{model}: {_why(e)}"
            if _model_error(e):
                _bad.add(model); continue
            return None                                   # timeout / rate limit: try Gemini
    return None


def _gemini(text: str) -> Optional[bytes]:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    for model in ((os.environ["GEMINI_TTS_MODEL"],) if os.environ.get("GEMINI_TTS_MODEL") else GEMINI_TTS):
        if model in _bad:
            continue
        try:
            raw, _ = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                           {"contents": [{"parts": [{"text": "Say in a friendly, clear voice: " + text}]}],
                            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": os.environ.get("GEMINI_TTS_VOICE", "Kore")}}}}},
                           {"x-goog-api-key": key}, timeout=12)
            part = json.loads(raw)["candidates"][0]["content"]["parts"][0]["inlineData"]
            m = re.search(r"rate=(\d+)", part.get("mimeType", ""))
            return _wav(base64.b64decode(part["data"]), int(m.group(1)) if m else 24000)
        except Exception as e:  # noqa: BLE001
            last_error["gemini"] = f"{model}: {_why(e)}"
            if _model_error(e):
                _bad.add(model); continue
            return None
    return None


def speak(text: str) -> Optional[bytes]:
    """WAV bytes for `text`, or None (no key / every provider failed): the page then uses the browser's voice."""
    text = re.sub(r"\s+", " ", text or "").strip()[:600]
    if not text:
        return None
    return _groq(text) or _gemini(text)
