// Text-to-speech helper: server voices (Kokoro / cloned character voice) with a browser fallback.
import { api, toast } from "./core.js";

let current = null;

export function stopSpeaking() {
  if (current) {
    current.pause();
    current = null;
  }
  if ("speechSynthesis" in window) window.speechSynthesis.cancel();
}

function browserSpeak(text) {
  if (!("speechSynthesis" in window)) throw new Error("no speech engine available");
  const utter = new SpeechSynthesisUtterance(text.slice(0, 3000));
  const voices = window.speechSynthesis.getVoices();
  const soft = voices.find((v) => v.lang.startsWith("en") && v.name.toLowerCase().includes("female")) ||
    voices.find((v) => v.lang.startsWith("en") && (v.name.includes("Zira") || v.name.includes("Aria") || v.name.includes("Jenny") || v.name.includes("Samantha")));
  if (soft) utter.voice = soft;
  utter.rate = 0.97;
  utter.pitch = 1.05;
  window.speechSynthesis.speak(utter);
  return new Promise((resolve) => {
    utter.onend = resolve;
    utter.onerror = resolve;
  });
}

export async function speak(text, { characterId = null } = {}) {
  stopSpeaking();
  const clean = String(text || "").trim();
  if (!clean) return;
  try {
    const resp = await api("/api/tts", { method: "POST", body: { text: clean.slice(0, 4000), character_id: characterId }, raw: true });
    if (!resp.ok) throw new Error(`tts ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const audio = new Audio(url);
    current = audio;
    audio.addEventListener("ended", () => URL.revokeObjectURL(url));
    await audio.play();
    return new Promise((resolve) => audio.addEventListener("ended", resolve));
  } catch (err) {
    console.debug("server TTS unavailable, using browser voice", err);
    toast("server voice offline — using the browser voice", "warn", 2500);
    return browserSpeak(clean);
  }
}
