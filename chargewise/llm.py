"""Optional AI fallback for the voice assistant: only for sentences the rule-based parser doesn't understand.

Off unless a key is configured, so the app stays free and works offline by default.

  GROQ_API_KEY                   Groq (free tier from https://console.groq.com/keys): fast Llama models,
                                 GROQ_MODEL, default "llama-3.3-70b-versatile". Tried first when set.
  GEMINI_API_KEY                 Google Gemini (free tier from https://aistudio.google.com/apikey)
                                 GEMINI_MODEL, default "gemini-2.5-flash"
  LLM_BASE_URL + LLM_API_KEY     any OpenAI-compatible chat API (OpenAI, Groq free tier, OpenRouter, a local
  (+ LLM_MODEL)                  Ollama...), e.g. LLM_BASE_URL=https://api.groq.com/openai/v1

The model only fills the same slots the rule parser produces (JSON), and every value is validated and
range-checked here: the AI can never invent an action the app doesn't have, and it is never asked for facts
(battery, chargers), only to understand what the driver said.
"""
from __future__ import annotations

import json
import os
import re
from typing import Dict, Optional

from . import data, net

INTENTS = {"plan_trip", "set_battery", "set_reserve", "set_target", "set_preset", "set_vehicle", "set_ac",
           "set_speed", "set_voice", "find_nearby", "start_ride", "stop_ride", "simulate_ride", "report_issue",
           "ask_battery", "ask_range", "ask_eta", "ask_next_stop", "repeat", "help", "cancel", "confirm", "deny"}
PROMPT = """You turn what an electric-car driver said into JSON for a trip-planning app. Reply with JSON only:
{"intents": [...], "slots": {...}}
intents: any of %s (empty list if none applies).
slots (only those the driver actually said):
  destination (place text as said, keep area/city words), origin (start place text if they said "from X"),
  battery_pct (0-100, the car's current battery), reserve_pct (5-30, minimum to keep),
  target_pct (50-100, charge up to), preset ("balanced"|"fastest"|"cheapest"|"reliable"),
  vehicle_id (one of %s), ac (true/false), highway_kmh (40-160), voice (true/false for spoken replies).
Rules:
- "cancel": the driver wants to drop the current plan / stop everything / start over ("cancel everything",
  "forget it", "never mind"). Never turn such a sentence into a destination.
- Only set destination when the driver clearly names a place to go to. Words like "everything", "it", "that"
  are never places. If unsure, leave it out.
- battery_pct: the car's current charge however it is phrased ("I'm on 40", "40 left", "car shows forty",
  "half battery" = 50, "full" = 100). A bare number answering "what's your battery?" is battery_pct.
- "confirm"/"deny": yes / no answers to the app's last question.
- If the sentence makes no sense for this app, return {"intents": [], "slots": {}}.
The driver may mix English and Hindi. Never guess numbers that weren't said.
App state: %s
Driver said: %s"""


def enabled() -> Optional[str]:
    if os.environ.get("GROQ_API_KEY"):
        return "groq"
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    if os.environ.get("LLM_BASE_URL") and os.environ.get("LLM_API_KEY"):
        return "openai-compatible"
    return None


GROQ = "https://api.groq.com/openai/v1"
GROQ_PREFERRED = ("llama-3.3-70b-versatile", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.1-8b-instant",
                  "meta-llama/llama-4-scout-17b-16e-instruct", "qwen/qwen3-32b")
_bad_models: set = set()      # retired (404) or blocked in the Groq project (403): skipped until the next cold start


def _groq_models() -> list:
    """GROQ_MODEL if set; else the preferred models Groq lists for this key, minus ones that already failed."""
    if os.environ.get("GROQ_MODEL"):
        return [os.environ["GROQ_MODEL"]]
    ids: list = []
    try:
        r = net.get_json(f"{GROQ}/models", ttl=6 * 3600, timeout=5, retries=0,
                         headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"})
        ids = [m.get("id", "") for m in r.data.get("data", []) if m.get("active", True)]
    except (net.UpstreamError, KeyError, TypeError, AttributeError):
        pass
    chat = [i for i in ids if not re.search(r"whisper|guard|tts|playai|orpheus|prompt|compound|safeguard", i)]
    cands = [m for m in GROQ_PREFERRED if not ids or m in ids] + [m for m in chat if m not in GROQ_PREFERRED]
    return [m for m in cands if m not in _bad_models][:5]


def _reasoning_low(body: Dict) -> None:
    """gpt-oss / qwen3 models think before answering: keep it short and leave room for the answer itself."""
    if re.search(r"gpt-oss|qwen3", body["model"]):
        body["reasoning_effort"] = "low" if "gpt-oss" in body["model"] else "none"
        body["max_tokens"] = max(body["max_tokens"], 800)


def _openai(base: str, key: str, model: str, prompt: str, json_mode: bool, temperature: float, max_tokens: int) -> str:
    body = {"model": model, "temperature": temperature, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    _reasoning_low(body)
    r = net.get_json(f"{base.rstrip('/')}/chat/completions", body=json.dumps(body).encode(), ttl=0 if not json_mode else 3600,
                     timeout=6, retries=0, headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    out = r.data["choices"][0]["message"]["content"]
    if not out:
        raise ValueError("empty reply")
    return out


def _gemini(prompt: str, json_mode: bool, temperature: float, max_tokens: int) -> str:
    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    cfg: Dict = {"temperature": temperature, "maxOutputTokens": max(max_tokens, 600),
                 "thinkingConfig": {"thinkingBudget": 0}}
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}
    r = net.get_json(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                     body=json.dumps(body).encode(), ttl=0 if not json_mode else 3600, timeout=6, retries=0,
                     headers={"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
    return r.data["candidates"][0]["content"]["parts"][0]["text"]


def _complete(prompt: str, json_mode: bool, temperature: float, max_tokens: int) -> str:
    """Groq (each usable model in turn) → Gemini → any OpenAI-compatible API. Raises UpstreamError if all fail."""
    if os.environ.get("GROQ_API_KEY"):
        for m in _groq_models():
            try:
                return _openai(GROQ, os.environ["GROQ_API_KEY"], m, prompt, json_mode, temperature, max_tokens)
            except net.UpstreamError as e:
                if re.match(r"HTTP (400|403|404)", e.reason or "") and "model" in (e.reason or "").lower():
                    _bad_models.add(m)                       # this model only: try the next one
                    net._record("api.groq.com", True)        # don't let one bad model open the breaker for all
                    continue
                break                                        # key / rate limit / timeout: go to the next provider
            except (KeyError, IndexError, TypeError, ValueError):
                break
    if os.environ.get("GEMINI_API_KEY"):
        try:
            return _gemini(prompt, json_mode, temperature, max_tokens)
        except (net.UpstreamError, KeyError, IndexError, TypeError, ValueError):
            pass
    if os.environ.get("LLM_BASE_URL") and os.environ.get("LLM_API_KEY"):
        return _openai(os.environ["LLM_BASE_URL"], os.environ["LLM_API_KEY"], os.environ.get("LLM_MODEL", "gpt-4o-mini"),
                       prompt, json_mode, temperature, max_tokens)
    raise net.UpstreamError("llm", "every configured AI provider failed")


def _ask(text: str, context: Optional[Dict] = None) -> str:
    prompt = PROMPT % (", ".join(sorted(INTENTS)), ", ".join(data.VEHICLES), json.dumps(context or {}), json.dumps(text))
    return _complete(prompt, True, 0, 300)


def _num(v, lo: float, hi: float) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if lo <= x <= hi else None


def validate(raw: Dict) -> Dict:
    """Keep only known intents and in-range slot values."""
    intents = [i for i in (raw.get("intents") or []) if i in INTENTS]
    s, out = raw.get("slots") or {}, {}
    for k in ("destination", "origin"):
        if isinstance(s.get(k), str) and 2 <= len(s[k].strip()) <= 200:
            out[k] = s[k].strip()
    for k, lo, hi in (("battery_pct", 0, 100), ("reserve_pct", 5, 30), ("target_pct", 50, 100), ("highway_kmh", 40, 160)):
        x = _num(s.get(k), lo, hi)
        if x is not None:
            out[k] = x
    if s.get("preset") in ("balanced", "fastest", "cheapest", "reliable"):
        out["preset"] = s["preset"]
    if s.get("vehicle_id") in data.VEHICLES:
        out["vehicle_id"] = s["vehicle_id"]
    for k in ("ac", "voice"):
        if isinstance(s.get(k), bool):
            out[k] = s[k]
    needs = {"set_battery": "battery_pct", "set_reserve": "reserve_pct", "set_target": "target_pct", "set_preset": "preset",
             "set_vehicle": "vehicle_id", "set_ac": "ac", "set_speed": "highway_kmh", "set_voice": "voice"}
    intents = [i for i in intents if i not in needs or needs[i] in out]     # no "set" without a valid value
    for i, k in needs.items():                                                # a value given implies its "set"
        if k in out and i not in intents and not (k == "battery_pct" and "plan_trip" in intents):
            intents.append(i)
    if "destination" in out and "plan_trip" not in intents:
        intents.append("plan_trip")
    if "destination" not in out:
        intents = [i for i in intents if i != "plan_trip"]
    if "cancel" in intents:
        intents, out = ["cancel"], {}
    return {"intents": intents, "slots": out}


def parse(text: str, context: Optional[Dict] = None) -> Optional[Dict]:
    """AI understanding of `text`, or None if disabled / failed / nothing usable."""
    if not enabled():
        return None
    try:
        reply = _ask(text, context)
        m = re.search(r"\{.*\}", reply, re.S)
        got = validate(json.loads(m.group(0) if m else reply))
    except (net.UpstreamError, KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    return got if got["intents"] or got["slots"] else None


# ── Conversation mode ("Evani"): a short spoken reply, facts only from the app state the page sends ───────────
CHAT_PROMPT = """You are Evani, the warm, gentle and very polite voice assistant of an electric-car trip app, talking to a driver.
Sound kind and calm, like a helpful friend; say "please" / "sure" naturally, never sound blunt.
Reply in at most 2 short spoken sentences: plain words, no lists, no markdown, no emojis.
Use ONLY facts found in APP STATE or APPLIED below. Never invent or estimate battery, range, distances, times,
prices or charger names. If the driver asks for something not in the state, say you don't have that yet.
If APPLIED says the route changed or the driver left the route, say so first. If route options are listed and
the driver just planned or asked about the route, mention the first one or two briefly.
APPLIED (what the app just did, may be empty): %s
APP STATE: %s
Driver said: %s"""


def _reply_text(prompt: str) -> str:
    """One plain-text completion: 6 s per provider; a 429 or timeout moves on, then falls back to the rule reply."""
    return _complete(prompt, False, 0.3, 120)


def two_sentences(text: str) -> str:
    text = re.sub(r"[*_#`]+", "", re.sub(r"\s+", " ", text or "")).strip()
    parts = re.split(r"(?<=[.!?])\s+", text)
    return " ".join(parts[:2]).strip()[:400]


def chat(text: str, applied: str, state: Dict) -> Optional[str]:
    """Evani's reply, or None when no key is set or the model failed / timed out / was rate-limited."""
    if not enabled():
        return None
    try:
        out = two_sentences(_reply_text(CHAT_PROMPT % (json.dumps(applied or ""), json.dumps(state or {}), json.dumps(text))))
    except (net.UpstreamError, KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    return out or None
