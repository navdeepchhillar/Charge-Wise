"""Understand what the driver said (or typed): free, offline, deterministic. No LLM or paid API needed.

    "I'm going to Gurgaon sector 65 at Suncity. I have 25% battery."
      → {"intents": ["set_battery", "plan_trip"], "slots": {"battery_pct": 25,
         "destination": "Gurgaon sector 65 at Suncity"}}

One utterance can carry several intents ("drive to Mysore at 100 km/h, cheapest chargers, reserve 15").
Slots: destination, origin, battery_pct, reserve_pct, target_pct, preset, vehicle_id, ac, highway_kmh, voice.
Commands: start_ride, stop_ride, find_nearby, ask_battery, ask_range, ask_eta, ask_next_stop, report_issue,
repeat, help. Anything else that looks like a place is treated as a destination, like a maps search box.
Hinglish basics are understood too ("mujhe Gurgaon jana hai", "battery 40 percent hai").
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from . import data

UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
         "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
         "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
        "eighty": 80, "ninety": 90}
PCT = r"(\d{1,3}(?:\.\d+)?)\s*(?:%|percent|per cent|pc|pct)"


def words_to_numbers(t: str) -> str:
    """'twenty five percent' → '25 percent', 'a hundred' → '100'."""
    t = re.sub(r"\b(a|one)\s+hundred\b", "100", t)
    t = re.sub(r"\bhundred\b", "100", t)

    def tens(m: re.Match) -> str:
        return str(TENS[m.group(1)] + (UNITS[m.group(2)] if m.group(2) else 0))
    t = re.sub(r"\b(" + "|".join(TENS) + r")(?:[\s-]+(one|two|three|four|five|six|seven|eight|nine))?\b", tens, t)
    return re.sub(r"\b(" + "|".join(UNITS) + r")\b", lambda m: str(UNITS[m.group(1)]), t)


def normalize(text: str) -> str:
    t = text.lower().strip()
    t = t.replace("’", "'").replace("°", " ")
    t = re.sub(r"(\d)\s*%", r"\1 percent", t)
    t = re.sub(r"\bper\s*cent\b|\bprati?shat\b", "percent", t)
    t = re.sub(r"\bkm\s*/\s*h\b|\bkmph\b|\bkm per hour\b|\bkilometers? per hour\b|\bkilometres? per hour\b", "kmh", t)
    t = words_to_numbers(t)
    t = re.sub(r"\bbattery'?s\b", "battery is", t)
    t = re.sub(r"\b(\d{1,3})\s*(?:p\.?c\.?|pc)\b", r"\1 percent", t)
    return re.sub(r"\s+", " ", t)


def _vehicle(t: str) -> Optional[str]:
    best: Optional[Tuple[int, str]] = None
    for vid, v in data.VEHICLES.items():
        for name in v.get("aliases", []) + [v["name"].lower()]:
            if re.search(r"\b" + re.escape(name) + r"\b", t) and (best is None or len(name) > best[0]):
                best = (len(name), vid)
    return best[1] if best else None


# words that end a spoken destination ("... at Suncity. I have 25% battery")
_STOP = (r"(?=\s*(?:[.;!?]|,\s*(?:i|my|and|with|battery|charge|reserve|prefer|using|in my|by)\b|"
         r"\s+(?:and|with|i have|i've got|i got|my battery|battery|charge is|having|using|in my|by car|"
         r"at \d+\s*kmh|at \d+ percent|reserve|prefer|cheapest|fastest|hai|h\b)\b|$))")
_DEST_PATTERNS = [
    r"\b(?:i'?m|i am|we'?re|we are)?\s*(?:going|heading|driving|travell?ing|off)\s+(?:to|towards|for)\s+(?P<d>.+?)" + _STOP,
    r"\b(?:take me|navigate|drive|route me|directions|get me|go|plan (?:a )?(?:trip|route))\s+(?:to|towards)\s+(?P<d>.+?)" + _STOP,
    r"\b(?:destination|my destination)\s+(?:is|=|:)?\s*(?P<d>.+?)" + _STOP,
    r"\b(?:trip|route|ride|drive|way)\s+to\s+(?P<d>.+?)" + _STOP,
    r"\bfrom\s+.+?\s+to\s+(?P<d>.+?)" + _STOP,
    r"^(?:to\s+)(?P<d>.+?)" + _STOP,
    # Hinglish: "mujhe Gurgaon jana hai", "Gurgaon jaana hai", "Gurgaon chalo"
    r"(?:mujhe|mujhko|hume|humein|hamein)?\s*(?P<d>[a-z0-9 ,.'-]+?)\s+(?:jana|jaana|jaana hai|jana hai|chalo|le chalo)\b",
]


def _clean_place(p: str) -> str:
    p = re.sub(r"^(?:the|a)\s+", "", p.strip(" ,.;"))
    p = re.sub(r"\s+(?:please|now|today|asap)$", "", p)
    return p.strip(" ,.;")


def _original_case(raw: str, found: str) -> str:
    """Return the destination as the user wrote it (normalisation lower-cases it)."""
    m = re.search(r"\s+".join(re.escape(w) for w in found.split()), raw, re.I)
    return raw[m.start():m.end()] if m else found


_NOT_PLACE = re.compile(
    r"\b(i|me|my|you|your|we|please|can|could|would|should|will|what|why|how|when|who|which|is|are|was|do|does|did|"
    r"don'?t|not|no|yes|cancel|stop|start|end|clear|reset|set|change|make|turn|tell|show|give|want|need|help|"
    r"everything|anything|something|nothing|battery|charge|charging|percent|kmh|mute|unmute|voice|sorry|again|"
    r"hello|hi|hey|thanks|ok|okay|wait|hold|repeat|plan|trip|route|ride|kya|kaise|karo|nahi)\b")


def _looks_like_place(t: str) -> bool:
    """A bare place name ("Mysore Palace", "sector 65 gurugram"), not a sentence or a command."""
    words = t.split()
    return 1 <= len(words) <= 6 and len(t) >= 3 and bool(re.search(r"[a-z]{3}", t)) and not _NOT_PLACE.search(t)


def parse(text: str, context: Optional[Dict] = None) -> Dict:
    """context (optional, from the app): {"awaiting": "battery"|"destination"|"confirm", "has_plan": bool,
    "trip_active": bool}: lets a bare "40" answer "what's your battery?" and "yes" confirm a guessed place."""
    raw = (text or "").strip()
    t = normalize(raw)
    slots: Dict = {}
    intents: List[str] = []
    guessed = False

    def add(i: str) -> None:
        if i not in intents:
            intents.append(i)

    # ── settings with explicit words ──
    m = re.search(r"(?:reserve|buffer|keep|minimum|at least)\D{0,15}?" + PCT, t) or re.search(PCT + r"\s*(?:reserve|buffer)", t)
    if m:
        slots["reserve_pct"] = float(m.group(1)); add("set_reserve")
    m = re.search(r"(?:charge|fill|top)\s*(?:it\s*)?(?:up\s*)?(?:to|till|until|upto)\s*" + PCT, t) or \
        re.search(r"(?:target|charge limit)\D{0,10}?" + PCT, t)
    if m:
        slots["target_pct"] = float(m.group(1)); add("set_target")
    bat = None
    for pat in (r"(?:battery|charge|soc|state of charge)\s*(?:level|percentage|status)?\s*(?:is|at|of|=|:|level is|left|remaining|hai|reads|shows|says|showing|is showing|is at|is on|is around|is about|currently)?\s*(?:about|around|only|just|roughly|nearly|almost|approximately|currently|now)?\s*" + PCT,
                r"(?:i have|i've got|i got|got|have|having|with|only|at|i'?m at|i am at|we'?re at|car is at|car has|it'?s at|it has|currently|now|showing|shows|reads|says)\s*(?:about|around|only|just|roughly|nearly|almost|approximately)?\s*" + PCT + r"(?:\s*(?:battery|charge|left))?",
                PCT + r"\s*(?:battery|charge|charged|left|remaining|soc|on the battery|in the battery|on my car|hai|bachi|bacha)",
                r"(?:battery|charge|soc)\s*(?:level|percentage)?\s*(?:is at|is|at|hai|level is|reads|shows|says|showing|=|:)?\s*(?:about|around|only|just|roughly|nearly)?\s*(\d{1,3})\b(?!\s*(?:km|kmh|minutes?|kilomet\w*|rupees?))",
                r"(?:i'?m|i am|we'?re|car is|it'?s|i'?m on|we are)\s*(?:at|on)\s*(?:about|around|only|just)?\s*(\d{1,3})\b(?!\s*(?:km|kmh|minutes?|kilomet\w*|percent\s*(?:reserve|buffer)))(?=\s*(?:$|[.,!?]|battery|charge|now|right now|left))",
                r"(?:i have|i've got|i got|got|having|i still have)\s*(?:about|around|only|just)?\s*(\d{1,3})\b(?=\s*(?:$|[.,!?]|left|now|right now))",
                r"(\d{1,3})\s*(?:percent\s*)?(?:charged|charge left|battery left|left in (?:the )?battery)"):
        for m in re.finditer(pat, t):
            span_txt = t[max(0, m.start() - 22):m.start()]
            if re.search(r"reserve|buffer|keep|minimum|at least|(?:charge|fill|top)\s*(?:it\s*)?(?:up\s*)?(?:to|till|until|upto)\s*$", span_txt + " "):
                continue
            if "target_pct" in slots and float(m.group(1)) == slots["target_pct"] and re.search(r"(?:to|till|until|upto)\s*$", t[:m.start()]):
                continue
            if "reserve_pct" in slots and float(m.group(1)) == slots["reserve_pct"]:
                continue
            bat = float(m.group(1)); break
        if bat is not None:
            break
    if bat is None:
        if re.search(r"\b(?:fully charged|full charge|full battery|battery (?:is )?full|100 percent charged)\b", t):
            bat = 100.0
        elif re.search(r"\b(?:half (?:battery|charge|charged)|battery (?:is )?(?:at )?half|half full)\b", t):
            bat = 50.0
        elif re.search(r"\b(?:quarter (?:battery|charge)|battery (?:is )?(?:at )?(?:a )?quarter)\b", t):
            bat = 25.0
    if bat is None:
        # any other "N percent" that isn't the reserve or the charge target is the battery level
        for m in re.finditer(PCT, t):
            v = float(m.group(1))
            before = t[max(0, m.start() - 25):m.start()]
            if re.search(r"reserve|buffer|keep|minimum|at least|(?:to|till|until|upto|target|limit)\s*$", before):
                continue
            if v in (slots.get("reserve_pct"), slots.get("target_pct")):
                continue
            bat = v; break
    if bat is None and (context or {}).get("awaiting") == "battery":
        m = re.fullmatch(r"(?:it'?s |about |around )?(\d{1,3})(?: percent)?", t.strip(" .!"))
        if m:
            bat = float(m.group(1))
    if bat is not None and 0 <= bat <= 100:
        slots["battery_pct"] = bat; add("set_battery")

    m = re.search(r"(?:at|drive at|cruise at|speed of|going at|around)\s*(\d{2,3})\s*kmh", t) or re.search(r"(\d{2,3})\s*kmh", t)
    if m and 40 <= float(m.group(1)) <= 160:
        slots["highway_kmh"] = float(m.group(1)); add("set_speed")

    if re.search(r"\b(cheapest|cheap|cheaper|save money|low cost|lowest price|budget|sasta)\b", t):
        slots["preset"] = "cheapest"
    elif re.search(r"\b(fastest|fast charging|quickest|quick|hurry|in a rush|jaldi)\b", t):
        slots["preset"] = "fastest"
    elif re.search(r"\b(most reliable|reliable|safest|safe option|dependable)\b", t):
        slots["preset"] = "reliable"
    elif re.search(r"\bbalanced\b", t):
        slots["preset"] = "balanced"
    if "preset" in slots:
        add("set_preset")

    m = re.search(r"\b(?:a\s?/?c|air ?con(?:dition(?:ing|er))?|climate)\b\s*(?:is\s*)?(on|off)\b", t) or \
        re.search(r"\b(?:turn|switch|put)\s*(on|off)\s*(?:the\s*)?(?:a\s?/?c|air ?con(?:dition(?:ing|er))?)\b", t)
    if m:
        slots["ac"] = m.group(1) == "on"; add("set_ac")
    elif re.search(r"\b(?:no|without)\s+(?:a\s?/?c|air ?con)", t):
        slots["ac"] = False; add("set_ac")

    vid = _vehicle(t)
    if vid and re.search(r"\b(drive|driving|car|have|own|using|in my|my|switch|change|set|vehicle|it'?s|is)\b", t):
        slots["vehicle_id"] = vid; add("set_vehicle")
    elif vid and len(t.split()) <= 4:
        slots["vehicle_id"] = vid; add("set_vehicle")

    # ── voice on / off ──
    if re.search(r"\b(mute|be quiet|stop talking|silence|voice off|turn off (?:the )?voice|switch off (?:the )?voice|"
                 r"don'?t speak|no voice|chup)\b", t):
        slots["voice"] = False; add("set_voice")
    elif re.search(r"\b(unmute|voice on|turn on (?:the )?voice|switch on (?:the )?voice|speak (?:to me|out|results)|"
                   r"read (?:it )?out|talk to me)\b", t):
        slots["voice"] = True; add("set_voice")

    # ── destination (and origin) ──
    dest = None
    for pat in _DEST_PATTERNS:
        m = re.search(pat, t)
        if m and m.group("d").strip():
            cand = _clean_place(m.group("d"))
            if cand and not re.fullmatch(r"(charge|charger|charging station|the charger|station|it|there|home)?", cand):
                dest = cand
                break
    m = re.search(r"\bfrom\s+(?P<o>.+?)\s+to\s+", t)
    if m and dest:
        slots["origin"] = _original_case(raw, _clean_place(m.group("o")))

    # ── commands ──
    if re.search(r"\b(nearest|closest|nearby|near me|around me|paas)\b.*\b(charg\w*|station)\b|"
                 r"\bfind (?:me )?(?:a |the )?(?:charg\w*|station)\b|\bwhere can i charge\b|\bcharger dhundo\b", t):
        add("find_nearby")
    if re.search(r"\b(how much|what'?s|what is|tell me)\b.*\b(battery|charge)\b|\bbattery kitni\b", t) and "battery_pct" not in slots:
        add("ask_battery")
    if re.search(r"\b(range|how far can i go|how many (?:km|kilometres|kilometers)|kitna chalega)\b", t):
        add("ask_range")
    if re.search(r"\b(eta|when will i (?:reach|arrive|get)|how long|time to (?:reach|destination)|kab pahunch)\b", t):
        add("ask_eta")
    if re.search(r"\b(next stop|where (?:do|should) i charge|next charg\w*|which charger)\b", t):
        add("ask_next_stop")
    if re.search(r"\b(charger|station|stop|it)\b.{0,25}\b(broken|not working|down|offline|closed|busy|full|"
                 r"occupied|out of order|no power|kharab|band)\b|\breport (?:a |the )?(?:problem|issue)\b", t):
        add("report_issue")
    if re.search(r"\b(start|begin|resume)\s+(?:the\s+)?(?:ride|trip|navigation|driving|journey|tracking)\b|"
                 r"\blet'?s go\b|\bchalo\b(?!.*jana)", t):
        add("start_ride")
    if re.search(r"\b(cancel|clear|reset|abort|scrap|discard|delete|remove|forget|drop)\b.{0,20}\b(everything|all|it|that|this|"
                 r"(?:the |my )?(?:plan|trip|route|destination|journey|navigation))\b|"
                 r"\b(stop|end)\s+(?:everything|all|it all)\b|\bnever ?mind\b|\bforget (?:it|about it)\b|\bstart (?:over|again|fresh)\b|"
                 r"^(?:cancel|clear|reset|abort|stop)(?: please| now)?$|\b(?:rehne do|chhodo|cancel karo|band karo)\b", t):
        add("cancel")
    elif re.search(r"\b(stop|end|cancel|finish|pause)\s+(?:the\s+|my\s+|this\s+)?(?:ride|trip|navigation|driving|journey|tracking|simulation|sim|demo)\b", t):
        add("stop_ride")
    if re.search(r"\b(repeat|say (?:that|it) again|again please|what did you say)\b", t):
        add("repeat")
    if re.search(r"\b(help|what can you do|commands)\b", t):
        add("help")
    if re.search(r"\bsimulat\w*\b", t):
        add("simulate_ride")

    ctx = context or {}
    if re.fullmatch(r"(yes|yeah|yep|yup|sure|ok|okay|correct|right|haan|ha|han|ji|theek hai|that'?s right|go ahead|do it)[.! ]*", t):
        add("confirm")
    elif re.fullmatch(r"(no|nope|nah|wrong|not that|nahi|na|galat)[.! ]*", t):
        add("deny")
    elif re.fullmatch(r"(hi|hello|hey|thanks|thank you|thank you so much|thx|cool|great|nice|good|shukriya|dhanyavaad)[.! ]*", t):
        add("smalltalk")

    if dest and "cancel" not in intents:
        slots["destination"] = _original_case(raw, dest)
        add("plan_trip")
    elif not intents and _looks_like_place(t):
        # nothing recognised but it reads like a place name: treat it like a maps search box (a guess, so the
        # app asks "did you mean…?" unless it was waiting for a destination)
        slots["destination"] = _clean_place(raw)
        add("plan_trip")
        guessed = ctx.get("awaiting") != "destination"

    if "cancel" in intents:     # "cancel everything" wins over anything else in the sentence
        intents = ["cancel"]
    return {"text": raw, "normalized": t, "intents": intents or ["unknown"], "slots": slots,
            "confidence": 0.4 if guessed else 0.9 if intents and "unknown" not in intents else 0.3}
