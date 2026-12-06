# Conversation mode ("Chiku")

Tap **💬** in the assistant chat to start a hands-free, two-way conversation. Tap it again to switch it fully off.
Free tools only: Web Speech API (listen), browser `speechSynthesis` (speak), and the free Groq / Gemini key already
used by `chargewise/llm.py` (optional).

## One turn
```
Listen (Web Speech API, continuous, auto-restarted)
  → Filter noise: confidence ≥ 0.5, ignore 1–2 characters and fillers (um, hmm), ignore anything heard while Chiku speaks
  → Stop word ("stop Chiku" / "Chiku stop")?  yes → cancel speech → Sleeping
  → Intent + apply: existing /api/intent + existing handleUtterance (plans, settings, ride commands)
  → Reply: POST /api/chat {text, applied, state} → at most 2 sentences, facts only from `state`
       no key / 6 s timeout / 429 → the rule-based reply the app produced anyway
  → Show text (always) + speak (if "Speak results" is on)
  → Listen again; 8 s of silence = one empty window
```

## States
| State | Mic | Moves to |
|---|---|---|
| Idle | off | tap 💬 → greeting → Listening |
| Listening | on | a phrase → Thinking · 2 empty 8 s windows → Sleeping |
| Thinking | off | reply ready → Speaking (or Listening if voice replies are off) |
| Speaking | recognizer paused | speech ends → Listening · loud voice ~300 ms or tap the badge → cancel → Listening |
| Sleeping | on | only "Hi Chiku" is matched → "Yes?" → Listening |

## Word rules
- Wake: "Hi Chiku" / "Hello Chiku" (also "Chiku" alone, and mishearings: bolt, vault, walt, volts…). Only checked while Sleeping.
- Stop: a stop word with Chiku's name at most two words away ("stop Chiku", "Chiku stop", "Chiku please stop").
- Plain "stop", "stop the ride", "where's the bus stop" are **not** the stop word: they go to the normal command parser.
- "Chiku" is not an existing command word (unlike "ChargeWise", which clashes with "set charge to 80").
- The functions are pure and tested: `node --test tests/volt_words.test.mjs`.

## Switches
- **🎙 Mic in conversation**: off = type your turns; Chiku still replies in the chat (and by voice if on).
- **🔊 Speak results** (existing): off = replies appear only as text.

## Honest limits
- The Web Speech API gives **no real noise control**. Traffic noise is reduced only by the filters above and by the
  browser's echo cancellation / noise suppression on the barge-in mic.
- Starting a conversation turns voice replies on, and asks for the microphone inside the tap (phones need that).
- Phones listen one phrase at a time and restart automatically (continuous mode is unreliable there).
- On phones the mic-level barge-in is off (an open mic makes the phone play Chiku's voice quietly through the earpiece): tap the badge to interrupt.
- Voice replies on phones: speech starts ~0.35 s after the mic closes so audio returns to the speaker; the first tap unlocks speech on iPhone; any voice button turns spoken replies on. iPhone Silent mode mutes it. If nothing plays, Chiku says how to fix it.
- Barge-in is best effort: the mic level detector opens only while Chiku speaks, so it never fights the recognizer.
- Voice recognition in Chrome uses Google's servers: it needs the internet. Errors are spoken in plain words.
- The screen is kept on with the Wake Lock API while the mode is on (where the browser supports it).
