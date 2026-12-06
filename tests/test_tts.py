"""Server voice (/api/tts): provider order, retired models skipped, Gemini PCM wrapped as WAV, 503 without keys."""
import base64
import io
import json
import urllib.error

from fastapi.testclient import TestClient

from app import app
from chargewise import tts

client = TestClient(app)


def _keys(monkeypatch, groq=None, gemini=None):
    for k, v in (("GROQ_API_KEY", groq), ("GEMINI_API_KEY", gemini)):
        monkeypatch.setenv(k, v) if v else monkeypatch.delenv(k, raising=False)
    for k in ("GROQ_TTS_MODEL", "GEMINI_TTS_MODEL"):
        monkeypatch.delenv(k, raising=False)
    tts._bad.clear(); tts.last_error.clear()


def _http(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(json.dumps({"error": {"message": "model gone"}}).encode()))


def test_no_keys_means_503(monkeypatch):
    _keys(monkeypatch)
    assert client.post("/api/tts", json={"text": "hello"}).status_code == 503


def test_groq_skips_a_retired_model(monkeypatch):
    _keys(monkeypatch, groq="g")
    seen = []
    def fake(url, body, headers, timeout=10):
        seen.append(body["model"])
        if body["model"] == "old":
            raise _http(404)
        return b"RIFF....WAVE", "audio/wav"
    monkeypatch.setattr(tts, "_post", fake)
    monkeypatch.setattr(tts, "GROQ_TTS", (("old", "v"), ("new", "v")))
    r = client.post("/api/tts", json={"text": "Hi there"})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav" and r.content.startswith(b"RIFF")
    assert seen == ["old", "new"] and "404" in tts.last_error["old"]


def test_gemini_pcm_becomes_wav(monkeypatch):
    _keys(monkeypatch, gemini="k")
    pcm = b"\x00\x01" * 2400
    reply = {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "audio/L16;codec=pcm;rate=24000",
                                                                    "data": base64.b64encode(pcm).decode()}}]}}]}
    monkeypatch.setattr(tts, "_post", lambda *a, **k: (json.dumps(reply).encode(), "application/json"))
    audio = tts.speak("Hello")
    assert audio[:4] == b"RIFF" and audio.endswith(pcm)
