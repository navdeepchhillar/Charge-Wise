// Wake / stop word tests for conversation mode ("Chiku"). Run: node tests/volt_words.test.mjs
// The functions live in ui/index.html between the <chiku-words> markers; this test loads that exact code.
import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";

const html = readFileSync(new URL("../ui/index.html", import.meta.url), "utf8");
const block = html.split("// <volt-words>")[1].split("// </volt-words>")[0];
const VOLT = new Function(block + "\nreturn VOLT;")();

test("stop word needs the bot's name, either order", () => {
  for (const t of ["stop chiku", "Chiku stop", "Chiku, stop.", "stop, Chiku!", "chiku please stop", "okay stop it chiku"]) assert.ok(VOLT.isStop(t), t);
  for (const t of ["stop", "stop the ride", "where is the nearest bus stop", "stop at the next charger", "chiku what's my battery"]) assert.ok(!VOLT.isStop(t), t);
});

test("stop word mishearings", () => {
  for (const t of ["stop cheeku", "stop chikoo", "chico stop", "stop chee koo", "stap chiku"]) assert.ok(VOLT.isStop(t), t);
});

test("plain 'stop' stays a ride command during a conversation", () => {
  assert.deepEqual(VOLT.decide("stop", "listening"), { action: "turn", text: "stop" });
  assert.deepEqual(VOLT.decide("stop the ride", "listening"), { action: "turn", text: "stop the ride" });
  assert.equal(VOLT.decide("how far is the bus stop", "listening").action, "turn");
  assert.equal(VOLT.decide("stop chiku", "listening").action, "stop");
});

test("wake word and mishearings", () => {
  for (const t of ["hey chiku", "Hello Chiku", "hi cheeku", "hey chikoo", "high chiku", "hi chee koo", "hichiku", "hi cuckoo", "hike you", "hi kiku", "okay chiku", "a chiku", "Chiku"]) assert.equal(VOLT.wakeRest(t), "", t);
  assert.equal(VOLT.wakeRest("hey chiku what's my battery"), "what s my battery");
  for (const t of ["hello", "set charge to 80", "chicken biryani", "hey there", "charge wise"]) assert.equal(VOLT.wakeRest(t), null, t);
});

test("sleeping: only the wake word is matched", () => {
  assert.deepEqual(VOLT.decide("hey chiku", "sleeping"), { action: "wake", text: "" });
  assert.equal(VOLT.decide("hello cheeku take me home", "sleeping").text, "take me home");
  for (const t of ["take me to mysore", "stop", "stop chiku", "find a charger"]) assert.equal(VOLT.decide(t, "sleeping").action, "ignore", t);
});

test("wake word is ignored while a conversation is active", () => {
  assert.equal(VOLT.decide("hey chiku", "listening").action, "ignore");
  assert.deepEqual(VOLT.decide("hey chiku find a charger", "listening"), { action: "turn", text: "find a charger" });
  assert.equal(VOLT.decide("hey chiku", "idle").action, "ignore");
});

test("wake word is not an existing command word", () => {
  for (const t of ["set charge to 80", "chargewise", "charge to 90 percent", "start the ride", "cancel everything"]) {
    assert.equal(VOLT.wakeRest(t), null, t); assert.ok(!VOLT.isStop(t), t);
  }
});

test("noise filter", () => {
  assert.equal(VOLT.ignoreReason({ text: "take me home", confidence: 0.3 }), "low-confidence");
  assert.equal(VOLT.ignoreReason({ text: "take me home", confidence: 0.9 }), "");
  assert.equal(VOLT.ignoreReason({ text: "take me home", confidence: 0 }), "");      // 0 = browser gave no score
  assert.equal(VOLT.ignoreReason({ text: "a", confidence: 0.9 }), "too-short");
  assert.equal(VOLT.ignoreReason({ text: "ab", confidence: 0.9 }), "too-short");
  assert.equal(VOLT.ignoreReason({ text: "no", confidence: 0.9 }), "");             // yes/no answers are kept
  assert.equal(VOLT.ignoreReason({ text: "umm hmm", confidence: 0.9 }), "filler");
  assert.equal(VOLT.ignoreReason({ text: "take me home", confidence: 0.9, botSpeaking: true }), "bot-speaking");
});

test("the page's script has no syntax errors", () => {
  const js = html.split("<script>\n")[1].split("</script>")[0];
  assert.doesNotThrow(() => new Function(js));
});
