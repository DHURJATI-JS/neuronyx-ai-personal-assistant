// Live voice engine shared by /live and /immersive (VR): mic -> VAD -> WAV -> WebSocket -> streamed reply
// audio played in order. Falls back to browser speech recognition / speechSynthesis when the server
// engines are offline. No regex, no innerHTML.
import { csrfToken, storage, tzOffsetMinutes } from "./core.js";

const TARGET_RATE = 16000;
const FRAME_MS = 20;
const PRE_ROLL_FRAMES = 15; // 300 ms kept before speech starts
const START_FRAMES = 3; // 60 ms above threshold starts an utterance
const HANGOVER_FRAMES = 40; // 800 ms of silence ends an utterance
const MAX_FRAMES = Math.round(25000 / FRAME_MS);
const OVERLAP_MAX_FRAMES = Math.round(8000 / FRAME_MS); // talking over NYX: at most 8 s per utterance
const MIN_VOICED_FRAMES = 18; // ignore blips shorter than ~360 ms
// ---- talking over NYX: double-talk detection ----
const BARGE_WINDOW = 24; // talking over NYX is judged on the last 480 ms ...
const BARGE_IN_FRAMES = 13; // smart: ... more than half of it clearly above NYX's predicted echo
const HEADPHONE_BARGE_FRAMES = 8; // headphones: no echo to rule out, 160 ms of speech is enough
const ECHO_TAIL_MS = 650; // after playback ends the room / output buffer still echoes NYX for a moment
const ENV_FRAMES = 64; // 1.28 s of mic + speaker level history
const CORR_FRAMES = 20; // 400 ms window for the envelope correlation
const BASE_LAG_FRAMES = 15; // echo delays searched: 0..300 ms (+ the output latency the browser reports)
const WARMUP_MS = 600; // the browser's echo canceller re-converges whenever NYX starts talking
const FIRST_WARMUP_MS = 1400; // ... and needs longer the very first time
const FAST_LEARN_MS = 2000; // people rarely interrupt in NYX's first two seconds: learn the echo quickly then
const DUCK_GAIN = 0.18; // NYX's volume while the server checks whether that was really you
const VERDICT_TIMEOUT_MS = 9000; // stop waiting for that verdict and restore NYX's volume
export const DUPLEX_MODES = ["smart", "ignore", "headphones"];
export const DUPLEX_LABELS = {
  smart: "talk over NYX (echo-filtered)",
  ignore: "ignore every voice while NYX speaks",
  headphones: "headphones (instant interrupt)",
};

const clampCoupling = (value) => Math.min(12, Math.max(0.01, Number(value) || 1.2));

function pushCapped(list, value, cap) {
  list.push(value);
  if (list.length > cap) list.shift();
}

// "mic while NYX speaks" setting; migrates the older on/off "interrupt by voice" switch
export function savedDuplex() {
  const saved = storage.get("live:duplex", null);
  if (DUPLEX_MODES.includes(saved)) return saved;
  const mode = storage.get("live:bargein", true) === false ? "ignore" : "smart";
  storage.set("live:duplex", mode);
  storage.remove("live:bargein");
  return mode;
}

export function encodeWav(samples, sampleRate = TARGET_RATE) {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const writeAscii = (offset, text) => {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  };
  writeAscii(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  writeAscii(8, "WAVE");
  writeAscii(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(36, "data");
  view.setUint32(40, samples.length * 2, true);
  let offset = 44;
  for (let i = 0; i < samples.length; i += 1) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    offset += 2;
  }
  return buffer;
}

export function concatFrames(frames) {
  let total = 0;
  for (const f of frames) total += f.length;
  const out = new Float32Array(total);
  let pos = 0;
  for (const f of frames) {
    out.set(f, pos);
    pos += f.length;
  }
  return out;
}

// Resample + mix down an AudioBuffer (used by the characters page for voice samples).
export async function audioBufferToMono(buffer, rate) {
  const length = Math.ceil(buffer.duration * rate);
  const offline = new OfflineAudioContext(1, Math.max(1, length), rate);
  const src = offline.createBufferSource();
  src.buffer = buffer;
  src.connect(offline.destination);
  src.start();
  const rendered = await offline.startRendering();
  return rendered.getChannelData(0);
}

function rmsOf(analyser, scratch) {
  analyser.getFloatTimeDomainData(scratch);
  let sum = 0;
  for (let i = 0; i < scratch.length; i += 1) sum += scratch[i] * scratch[i];
  return Math.sqrt(sum / scratch.length);
}

// --------------------------------------------------------------- playback
class AudioOut {
  constructor(ctx, destination, emit) {
    this.ctx = ctx;
    this.dest = destination;
    this.emit = emit;
    this.items = new Map();
    this.next = 1;
    this.current = null;
    this.ended = true;
    this.generation = 0;
    this.voice = null;
    this.silent = false;
  }

  begin() {
    this.stop();
    this.ended = false;
    this.next = 1;
  }

  addSentence(seq, text) {
    if (!this.items.has(seq)) this.items.set(seq, { text, state: "waiting", buffer: null });
    else this.items.get(seq).text = text;
  }

  async addAudio(seq, bytes) {
    const generation = this.generation;
    const item = this.items.get(seq) || { text: "", state: "waiting", buffer: null };
    this.items.set(seq, item);
    try {
      item.buffer = await this.ctx.decodeAudioData(bytes.slice(0));
      item.state = "ready";
    } catch (err) {
      console.debug("audio decode failed, using the browser voice", err);
      item.state = "browser";
    }
    if (generation === this.generation) this.pump();
  }

  markBrowser(seq) {
    const item = this.items.get(seq) || { text: "", state: "waiting", buffer: null };
    item.state = "browser";
    this.items.set(seq, item);
    this.pump();
  }

  finish() {
    this.ended = true;
    for (const item of this.items.values()) if (item.state === "waiting") item.state = "browser";
    this.pump();
  }

  get busy() {
    return this.current !== null || [...this.items.keys()].some((seq) => seq >= this.next);
  }

  pump() {
    if (this.current) return;
    const item = this.items.get(this.next);
    if (!item) {
      if (this.ended) this.emit("playback", { playing: false });
      return;
    }
    if (item.state === "waiting") return;
    const generation = this.generation;
    const done = () => {
      if (generation !== this.generation) return;
      this.items.delete(this.next);
      this.next += 1;
      this.current = null;
      this.pump();
    };
    this.emit("playback", { playing: true, text: item.text, seq: this.next });
    if (item.state === "ready" && item.buffer) {
      const source = this.ctx.createBufferSource();
      source.buffer = item.buffer;
      source.connect(this.dest);
      source.onended = done;
      this.current = source;
      source.start();
    } else if ("speechSynthesis" in window && item.text && !this.silent) {
      const utter = new SpeechSynthesisUtterance(item.text);
      if (this.voice) utter.voice = this.voice;
      utter.rate = 1.0;
      utter.onend = done;
      utter.onerror = done;
      this.current = { stop: () => window.speechSynthesis.cancel(), browser: true };
      window.speechSynthesis.speak(utter);
    } else {
      done();
    }
  }

  stop() {
    this.generation += 1;
    if (this.current) {
      try {
        this.current.stop();
      } catch {
        /* already stopped */
      }
    }
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    this.current = null;
    this.items.clear();
    this.ended = true;
    this.emit("playback", { playing: false });
  }
}

function pickBrowserVoice() {
  if (!("speechSynthesis" in window)) return null;
  const voices = window.speechSynthesis.getVoices();
  const english = voices.filter((v) => v.lang && v.lang.toLowerCase().startsWith("en"));
  const preferred = ["aria", "jenny", "zira", "samantha", "female", "libby", "sonia", "natasha"];
  for (const name of preferred) {
    const found = english.find((v) => v.name.toLowerCase().includes(name));
    if (found) return found;
  }
  return english[0] || null;
}

// -------------------------------------------------------------- the client
export class LiveClient {
  constructor({ characterId = null, conversationId = null, mode = "vad", onEvent = () => {}, pictures = () => [] } = {}) {
    this.characterId = characterId;
    this.conversationId = conversationId;
    this.mode = mode; // vad (hands-free) | ptt (push-to-talk)
    this.onEvent = onEvent;
    this.pictures = pictures; // ids of scanned pictures to show NYX with the next thing you say or type
    this.state = "idle";
    this.ctx = null;
    this.stream = null;
    this.ws = null;
    this.audioHeaders = [];
    this.stopped = true;
    this.muted = false;
    this.sttMode = "server";
    this.recognizer = null;
    this.noise = 0.004;
    this.above = 0;
    this.silence = 0;
    this.inSpeech = false;
    this.ptt = false;
    this.preRoll = [];
    this.chunks = [];
    this.voiced = 0;
    this.micLevel = 0;
    this.reconnectDelay = 1000;
    this.pingTimer = null;
    this.replyActive = false;
    this.scratch = null;
    // echo control: NYX's own voice coming back through the mic must never become "user" speech
    this.duplex = savedDuplex(); // smart | ignore | headphones
    // learned: mic level of NYX's echo / speaker level (unknown room: start cautious, it adapts in seconds)
    this.coupling = clampCoupling(storage.get("live:coupling", 1.2));
    this.echoLag = 5; // learned echo delay in frames (~100 ms)
    this.bargeMargin = 1; // grows after false alarms (self-healing)
    this.micEnv = [];
    this.farEnv = [];
    this.micLog = [];
    this.farLog = [];
    this.bargeFrames = [];
    this.onsetFrames = [];
    this.evidence = []; // 1/0 per frame over the last BARGE_WINDOW frames
    this.playbackStartedAt = 0;
    this.playbackEndedAt = 0;
    this.warmupMs = FIRST_WARMUP_MS;
    this.playedOnce = false;
    this.wasPlaying = false;
    this.utteranceOverlap = false;
    this.utteranceBarge = false;
    this.soft = null; // a soft barge-in waiting for the server's verdict: { uid, timer }
    this.falseAlarms = [];
    this.uid = 0;
    this.replyId = null;
    this.ducked = false;
    this.synthPaused = false;
  }

  // how loud NYX is right now at the speaker output (RMS of what we play)
  farLevel() {
    if (!this.outAnalyser || !this.scratch) return 0;
    this.outAnalyser.getFloatTimeDomainData(this.scratch);
    let sum = 0;
    for (let i = 0; i < this.scratch.length; i += 1) sum += this.scratch[i] * this.scratch[i];
    return Math.sqrt(sum / this.scratch.length);
  }

  // NYX is audible: playing, or within the echo tail after playback (output latency + room reverb)
  aiAudible() {
    if (this.speaking) return true;
    const latency = this.ctx ? ((this.ctx.outputLatency || 0) + (this.ctx.baseLatency || 0)) * 1000 : 0;
    return performance.now() - this.playbackEndedAt < ECHO_TAIL_MS + latency;
  }

  // What the mic does while NYX speaks:
  //   smart      - talk over NYX; its echo is filtered and a suspected interruption first lowers NYX
  //   ignore     - every voice is ignored while NYX is audible (strict half-duplex, safest on speakers)
  //   headphones - no echo possible: plain voice detection interrupts NYX at once
  setDuplex(mode) {
    const next = DUPLEX_MODES.includes(mode) ? mode : "smart";
    this.duplex = next;
    storage.set("live:duplex", next);
    this.above = 0;
    this.bargeFrames = [];
    if (next === "ignore" && this.inSpeech && this.utteranceOverlap) this.discardUtterance("mode");
    if (next !== "smart" && this.soft) this.resolveSoft(false, "mode");
    this.sendJson({ t: "duplex", mode: next });
    this.emit("duplex", { mode: next });
  }

  // older API: on = talk over NYX, off = ignore the mic while NYX speaks
  setBargeIn(enabled) {
    this.setDuplex(enabled ? "smart" : "ignore");
  }

  // ------------------------------------------------- double-talk detection
  trackLevels(mic, far) {
    pushCapped(this.micEnv, mic, ENV_FRAMES);
    pushCapped(this.farEnv, far, ENV_FRAMES);
    pushCapped(this.micLog, Math.log(mic + 1e-4), ENV_FRAMES);
    pushCapped(this.farLog, Math.log(far + 1e-4), ENV_FRAMES);
  }

  maxLag() {
    const latency = this.ctx ? (this.ctx.outputLatency || 0) * 1000 : 0;
    return Math.min(ENV_FRAMES - CORR_FRAMES - 1, BASE_LAG_FRAMES + Math.round(latency / FRAME_MS));
  }

  // How closely the mic level follows NYX's (delayed) speaker level over the last 400 ms:
  // rho near 1 = the mic hears NYX's echo, near 0 = something else (you).
  echoMatch() {
    const n = this.micLog.length;
    let best = { rho: 0, lag: Math.round(this.echoLag), valid: false };
    if (n < CORR_FRAMES + 2) return best;
    const maxLag = this.maxLag();
    for (let lag = 0; lag <= maxLag && n - CORR_FRAMES - lag >= 0; lag += 1) {
      let sx = 0;
      let sy = 0;
      let sxx = 0;
      let syy = 0;
      let sxy = 0;
      for (let i = n - CORR_FRAMES; i < n; i += 1) {
        const x = this.micLog[i];
        const y = this.farLog[i - lag];
        sx += x;
        sy += y;
        sxx += x * x;
        syy += y * y;
        sxy += x * y;
      }
      const vx = sxx - (sx * sx) / CORR_FRAMES;
      const vy = syy - (sy * sy) / CORR_FRAMES;
      if (vx < 1e-6 || vy < 0.05) continue; // NYX's level barely moves: nothing to compare with
      const rho = (sxy - (sx * sy) / CORR_FRAMES) / Math.sqrt(vx * vy);
      if (!best.valid || rho > best.rho) best = { rho, lag, valid: true };
    }
    return best;
  }

  // Spread of the mic / speaker level ratio at the echo delay over the last 400 ms: small when the mic
  // hears nothing but a scaled copy of NYX, large when another voice (you) is mixed in.
  ratioStats(lag) {
    const n = this.micEnv.length;
    const logs = [];
    for (let i = Math.max(lag, n - CORR_FRAMES); i < n; i += 1) {
      const far = this.farEnv[i - lag];
      if (far < 0.01) continue;
      logs.push(Math.log(Math.max(this.micEnv[i] - this.noise, 1e-4) / far));
    }
    if (logs.length < 8) return null;
    logs.sort((a, b) => a - b);
    const median = logs[Math.floor(logs.length / 2)];
    let spread = 0;
    for (const value of logs) spread += Math.abs(value - median);
    return { median, spread: spread / logs.length };
  }

  // Learn how loud NYX's echo is - only from "pure echo" (the mic follows NYX closely and at a steady
  // ratio) and never from frames that look like you, so your own voice is never learned as echo. No upper
  // cap: loud speakers + automatic gain control can make the echo louder than NYX's own signal.
  learnEcho(stats, pure, lag, early) {
    const ratio = Math.exp(stats.median);
    if (pure) {
      const rate = ratio > this.coupling ? (early ? 0.2 : 0.04) : 0.05;
      this.coupling = clampCoupling(this.coupling + (ratio - this.coupling) * rate);
      this.echoLag = this.echoLag * 0.8 + lag * 0.2;
    } else if (ratio < this.coupling * 0.5) {
      // NYX is loud but the mic stays quiet: the echo canceller removes more than assumed
      this.coupling = clampCoupling(this.coupling * 0.99 + ratio * 0.01);
    }
  }

  // How the current mic level relates to NYX's echo. voice = there is more in the mic than NYX's echo
  // explains, i.e. someone (you) is talking. Without a valid echo model yet (the first ~0.4 s) nothing
  // counts as voice: NYX's own first syllables must never interrupt it.
  echoView(rms, threshold) {
    const match = this.echoMatch();
    const lag = match.valid ? match.lag : Math.round(this.echoLag);
    const stats = this.ratioStats(lag);
    const predicted = this.predictedEcho();
    const model = match.valid && !!stats;
    const known = model || predicted < threshold * 0.25; // no model needed while NYX's echo is negligible
    // pure: the mic is a steady, scaled copy of NYX. mismatch: its level does not follow NYX (someone else)
    const pure = model && match.rho >= 0.85 && stats.spread <= 0.25;
    const mismatch = model && (match.rho < 0.7 || stats.spread > 0.35);
    const since = performance.now() - this.playbackStartedAt;
    const warming = this.speaking && since < this.warmupMs;
    // the part of the mic level that NYX's echo does not explain (independent signals add in power)
    const residual = Math.sqrt(Math.max(0, rms * rms - predicted * predicted));
    const early = since < FAST_LEARN_MS; // the echo model is still settling: ask for a clearer signal
    const factor = mismatch && !early ? 0.7 : 1.4;
    const needed = Math.max(threshold * 1.5, predicted * factor * this.bargeMargin * (warming ? 1.8 : 1));
    const clear = Math.max(threshold * 1.5, predicted * 1.4 * this.bargeMargin); // unmistakably more than echo
    return { stats, lag, pure, early, voice: known && !pure && residual > needed, clearVoice: known && !pure && residual > clear };
  }

  // the mic level NYX's own voice is expected to produce right now
  predictedEcho() {
    const n = this.farEnv.length;
    const lag = Math.round(this.echoLag);
    let peak = 0;
    for (let k = Math.max(0, lag - 2); k <= lag + 2; k += 1) {
      const i = n - 1 - k;
      if (i >= 0) peak = Math.max(peak, this.farEnv[i]);
    }
    return this.coupling * peak;
  }

  // NYX is audible: is the mic hearing only NYX's echo, or you talking over it?
  detectBargeIn(rms, pcm, threshold) {
    pushCapped(this.onsetFrames, pcm, 4);
    let evidence = false;
    let needed = BARGE_IN_FRAMES;
    if (this.duplex === "headphones") {
      evidence = rms > Math.max(threshold * 1.8, 0.02);
      needed = HEADPHONE_BARGE_FRAMES;
    } else {
      const view = this.echoView(rms, threshold);
      evidence = view.voice;
      if (!evidence && this.above === 0 && view.stats) this.learnEcho(view.stats, view.pure, view.lag, view.early);
    }
    // speech over NYX is patchy (NYX's loud syllables mask parts of it): count evidence in a sliding window
    pushCapped(this.evidence, evidence ? 1 : 0, BARGE_WINDOW);
    let count = 0;
    for (const hit of this.evidence) count += hit;
    if (count === 0) this.bargeFrames = [];
    else {
      if (!this.bargeFrames.length) this.bargeFrames = this.onsetFrames.slice(0, -1); // keep your first word's start
      this.bargeFrames.push(pcm);
      if (this.bargeFrames.length > BARGE_WINDOW + 4) this.bargeFrames.shift();
    }
    this.above = count;
    if (count < needed) return;
    this.evidence = [];
    this.inSpeech = true;
    this.utteranceOverlap = true;
    this.utteranceBarge = this.speaking;
    this.chunks = this.bargeFrames; // only frames where you clearly spoke over NYX
    this.bargeFrames = [];
    this.silence = 0;
    this.voiced = this.above;
    this.above = 0;
    if (this.speaking) {
      if (this.duplex === "headphones") this.bargeIn();
      else this.softBargeIn();
    }
    this.setState("hearing");
    this.emit("speech", { active: true, bargeIn: true, soft: this.duplex === "smart" });
  }

  // ---------------------------------------------------------- soft barge-in
  // smart mode: lower NYX instead of cutting it off; the server's transcript verdict decides whether
  // that was you (NYX stops) or NYX's own echo (NYX carries on at full volume).
  softBargeIn() {
    if (this.soft) return;
    this.soft = { uid: null, timer: null };
    this.setDucked(true);
    if (this.sttMode !== "server" && this.recognizer) this.pauseRecognizer(false); // the browser recognizer listens now
    this.emit("barge_in", { soft: true });
  }

  armVerdictTimer() {
    if (!this.soft) return;
    clearTimeout(this.soft.timer);
    this.soft.timer = setTimeout(() => this.resolveSoft(false, "timeout"), VERDICT_TIMEOUT_MS);
  }

  resolveSoft(accepted, why = "") {
    const soft = this.soft;
    if (!soft) return;
    clearTimeout(soft.timer);
    this.soft = null;
    if (accepted) {
      if (this.out) this.out.stop(); // it was you: NYX stops (the server cancels the reply as well)
      this.setDucked(false);
      this.emit("barge_in", { confirmed: true });
      return;
    }
    this.setDucked(false);
    if (this.speaking && this.recognizer) this.pauseRecognizer(true);
    if (why === "echo" || why === "blip") this.falseAlarm();
    this.emit("barge_cancelled", { reason: why });
  }

  // a "barge-in" that was NYX's own voice: demand more evidence next time
  falseAlarm() {
    const now = performance.now();
    this.bargeMargin = Math.min(2.6, this.bargeMargin * 1.3);
    this.coupling = clampCoupling(this.coupling * 1.35);
    storage.set("live:coupling", this.coupling);
    this.falseAlarms = this.falseAlarms.filter((at) => now - at < 120000);
    this.falseAlarms.push(now);
    if (this.falseAlarms.length >= 3) {
      this.falseAlarms = [];
      this.emit("echo_hint", { coupling: this.coupling });
    }
  }

  setDucked(on) {
    this.ducked = on;
    if (this.duck && this.ctx) {
      const now = this.ctx.currentTime;
      const gain = this.duck.gain;
      gain.cancelScheduledValues(now);
      gain.setValueAtTime(gain.value, now);
      gain.linearRampToValueAtTime(on ? DUCK_GAIN : 1, now + (on ? 0.08 : 0.3));
    }
    if (!("speechSynthesis" in window)) return;
    const current = this.out && this.out.current;
    try {
      if (on && current && current.browser) {
        window.speechSynthesis.pause(); // the browser voice cannot be made quieter mid-sentence
        this.synthPaused = true;
      } else if (!on && this.synthPaused) {
        window.speechSynthesis.resume();
        this.synthPaused = false;
      }
    } catch {
      /* speech synthesis state race */
    }
  }

  discardUtterance(reason) {
    const voiced = this.voiced;
    this.inSpeech = false;
    this.chunks = [];
    this.silence = 0;
    this.voiced = 0;
    this.utteranceOverlap = false;
    this.utteranceBarge = false;
    this.emit("speech", { active: false });
    if (voiced >= MIN_VOICED_FRAMES) this.emit("discarded", { reason });
  }

  emit(type, data = {}) {
    try {
      this.onEvent(type, data);
    } catch (err) {
      console.error(err);
    }
  }

  setState(state) {
    if (this.state === state) return;
    this.state = state;
    this.emit("state", { state });
  }

  get speaking() {
    return this.out ? this.out.busy : false;
  }

  // ---------------------------------------------------------------- start
  async start() {
    if (!this.stopped) return;
    this.stopped = false;
    this.setState("connecting");
    this.ctx = new (window.AudioContext || window.webkitAudioContext)({ latencyHint: "interactive" });
    if (this.ctx.state === "suspended") await this.ctx.resume();
    this.duck = this.ctx.createGain(); // lowered while the server checks whether you talked over NYX
    this.outGain = this.ctx.createGain(); // the "AI voice on / captions only" switch
    this.outAnalyser = this.ctx.createAnalyser();
    this.outAnalyser.fftSize = 1024;
    this.duck.connect(this.outGain);
    this.outGain.connect(this.outAnalyser);
    this.outAnalyser.connect(this.ctx.destination);
    this.scratch = new Float32Array(this.outAnalyser.fftSize);
    this.out = new AudioOut(this.ctx, this.duck, (type, data) => this.onPlayback(type, data));
    if ("speechSynthesis" in window) {
      this.out.voice = pickBrowserVoice();
      window.speechSynthesis.onvoiceschanged = () => {
        this.out.voice = pickBrowserVoice();
      };
    }
    try {
      await this.openMic();
    } catch (err) {
      this.emit("error", { code: "mic", message: `microphone unavailable: ${err.message || err}` });
    }
    this.connect();
  }

  async openMic() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw new Error("this browser cannot record audio (HTTPS required)");
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    const source = this.ctx.createMediaStreamSource(this.stream);
    this.micAnalyser = this.ctx.createAnalyser();
    this.micAnalyser.fftSize = 1024;
    source.connect(this.micAnalyser);
    const sink = this.ctx.createGain();
    sink.gain.value = 0;
    sink.connect(this.ctx.destination);
    try {
      const url = new URL("./worklets/mic-processor.js", import.meta.url);
      await this.ctx.audioWorklet.addModule(url.href);
      this.micNode = new AudioWorkletNode(this.ctx, "nyx-mic", { processorOptions: { targetRate: TARGET_RATE } });
      this.micNode.port.onmessage = (event) => this.onFrame(event.data.rms, event.data.pcm);
      source.connect(this.micNode);
      this.micNode.connect(sink);
    } catch (err) {
      console.warn("AudioWorklet unavailable, using ScriptProcessor", err);
      this.micNode = this.scriptProcessor(source, sink);
    }
  }

  scriptProcessor(source, sink) {
    const node = this.ctx.createScriptProcessor(2048, 1, 1);
    const ratio = this.ctx.sampleRate / TARGET_RATE;
    const frameSize = Math.round(TARGET_RATE * (FRAME_MS / 1000));
    let frame = new Float32Array(frameSize);
    let filled = 0;
    let acc = 0;
    let count = 0;
    let phase = 0;
    node.onaudioprocess = (event) => {
      const data = event.inputBuffer.getChannelData(0);
      for (let i = 0; i < data.length; i += 1) {
        acc += data[i];
        count += 1;
        phase += 1;
        if (phase >= ratio) {
          phase -= ratio;
          frame[filled] = acc / count;
          filled += 1;
          acc = 0;
          count = 0;
          if (filled === frameSize) {
            let energy = 0;
            for (let j = 0; j < frameSize; j += 1) energy += frame[j] * frame[j];
            this.onFrame(Math.sqrt(energy / frameSize), frame);
            frame = new Float32Array(frameSize);
            filled = 0;
          }
        }
      }
    };
    source.connect(node);
    node.connect(sink);
    return node;
  }

  // ------------------------------------------------------------ socket
  connect() {
    if (this.stopped) return;
    const scheme = location.protocol === "https:" ? "wss://" : "ws://";
    const ws = new WebSocket(`${scheme}${location.host}/ws/live`);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    this.audioHeaders = [];
    ws.onopen = () => {
      this.reconnectDelay = 1000;
      ws.send(JSON.stringify({ t: "hello", csrf: csrfToken(), character_id: this.characterId, conversation_id: this.conversationId, tz: tzOffsetMinutes(), duplex: this.duplex }));
      clearInterval(this.pingTimer);
      this.pingTimer = setInterval(() => this.sendJson({ t: "ping" }), 20000);
    };
    ws.onmessage = (event) => {
      if (typeof event.data === "string") {
        let msg = null;
        try {
          msg = JSON.parse(event.data);
        } catch {
          return;
        }
        this.onMessage(msg);
      } else {
        const header = this.audioHeaders.shift();
        if (header) this.out.addAudio(header.seq, event.data);
      }
    };
    ws.onclose = (event) => {
      clearInterval(this.pingTimer);
      if (this.stopped) return;
      if (event.code === 4401) {
        location.assign("/login?next=" + encodeURIComponent(location.pathname));
        return;
      }
      if (event.code === 4403) {
        this.emit("error", { code: "forbidden", message: "the live session was refused (reload the page)" });
        this.setState("error");
        return;
      }
      this.setState("connecting");
      setTimeout(() => this.connect(), this.reconnectDelay);
      this.reconnectDelay = Math.min(this.reconnectDelay * 2, 10000);
    };
  }

  sendJson(payload) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  onMessage(msg) {
    switch (msg.t) {
      case "ready":
        this.sttMode = msg.stt;
        this.actionWait = msg.action_wait_s;
        if (msg.conversation_id) this.conversationId = msg.conversation_id;
        if (this.sttMode !== "server") this.startRecognizer();
        this.setState(this.muted ? "muted" : "listening");
        break;
      case "conversation":
        this.conversationId = msg.id;
        break;
      case "audio":
        this.audioHeaders.push(msg);
        return; // the binary frame follows
      case "assistant_start":
        this.replyActive = true;
        this.replyId = msg.id === undefined ? null : msg.id;
        if (this.soft) this.resolveSoft(false, "superseded");
        this.out.begin();
        this.setDucked(false);
        if (!msg.canned) this.setState("thinking");
        break;
      case "sentence":
        this.out.addSentence(msg.seq, msg.text);
        break;
      case "tts_unavailable":
        this.out.markBrowser(msg.seq);
        break;
      case "assistant_end":
        this.replyActive = false;
        this.out.finish();
        if (!this.out.busy) this.setState(this.muted ? "muted" : "listening");
        break;
      case "interrupted":
        if (this.soft) this.resolveSoft(true, "interrupted");
        this.out.stop();
        this.setDucked(false);
        break;
      case "transcript": {
        const mine = this.soft && this.soft.uid !== null && msg.uid === this.soft.uid;
        if (msg.ignored || msg.empty || !msg.text) {
          // echo / NYX-speaking / listening noise / nothing heard: NYX carries on, nothing to answer
          if (mine) this.resolveSoft(false, msg.why || (msg.empty ? "empty" : "ignored"));
          this.setState(this.speaking ? "speaking" : this.replyActive ? "thinking" : this.muted ? "muted" : "listening");
        } else {
          if (mine) this.resolveSoft(true, "accepted");
          this.setState("thinking");
        }
        break;
      }
      case "error":
        if (this.soft && this.soft.uid !== null && msg.uid === this.soft.uid) this.resolveSoft(false, "error");
        if (msg.code === "stt_unavailable") this.startRecognizer();
        if (this.state === "transcribing") this.setState(this.speaking ? "speaking" : "listening");
        break;
      default:
        break;
    }
    this.emit(msg.t, msg);
  }

  onPlayback(type, data) {
    if (data.playing) {
      if (!this.wasPlaying) {
        // NYX starts talking: the echo canceller needs a moment, so barge-in demands more for a bit
        this.playbackStartedAt = performance.now();
        this.warmupMs = this.playedOnce ? WARMUP_MS : FIRST_WARMUP_MS;
        this.playedOnce = true;
        if (this.duplex === "ignore" && this.inSpeech && this.mode !== "ptt") this.discardUtterance("nyx_speaking");
      }
      this.wasPlaying = true;
      this.setState("speaking");
      if (!this.soft) this.pauseRecognizer(true);
      this.preRoll = []; // never let NYX's voice leak into the next utterance's pre-roll
      // the server's echo guard remembers this sentence for as long as it is actually playing
      if (data.seq) this.sendJson({ t: "playing", id: this.replyId, seq: data.seq });
    } else {
      this.wasPlaying = false;
      this.playbackEndedAt = performance.now();
      this.preRoll = [];
      this.above = 0;
      this.evidence = [];
      // browser speech recognition resumes only after the echo tail
      clearTimeout(this.resumeTimer);
      this.resumeTimer = setTimeout(() => {
        if (!this.speaking && !this.muted) this.pauseRecognizer(false);
      }, ECHO_TAIL_MS);
      if (this.ducked && !this.soft) this.setDucked(false);
      if (!this.replyActive && !this.inSpeech) this.setState(this.muted ? "muted" : "listening");
    }
    this.emit("playback", data);
  }

  // ---------------------------------------------------------------- VAD
  onFrame(rms, pcm) {
    this.micLevel = this.micLevel * 0.7 + Math.min(1, rms * 12) * 0.3;
    if (this.muted || this.stopped) return;
    if (this.mode === "ptt") {
      this.preRoll.push(pcm);
      if (this.preRoll.length > PRE_ROLL_FRAMES) this.preRoll.shift();
      if (this.ptt) {
        this.chunks.push(pcm);
        this.voiced += 1;
        if (this.chunks.length > MAX_FRAMES) this.pttUp();
      }
      return;
    }
    this.trackLevels(rms, this.farLevel());
    const threshold = Math.max(0.012, this.noise * 3.2);
    const audible = this.aiAudible();
    if (audible && this.duplex === "ignore") {
      // strict half-duplex: every voice is ignored while NYX is audible (and during its echo tail)
      this.above = 0;
      this.bargeFrames = [];
      this.preRoll = [];
      if (this.inSpeech) this.discardUtterance("nyx_speaking");
      return;
    }
    // NYX's echo can be in the mic: while it plays, and in the echo tail until the echo has died away
    const echoNow = audible && (this.speaking || this.predictedEcho() >= threshold * 0.25);
    if (!this.inSpeech && echoNow) {
      this.detectBargeIn(rms, pcm, threshold);
      return;
    }
    if (!this.inSpeech) {
      this.preRoll.push(pcm);
      if (this.preRoll.length > PRE_ROLL_FRAMES) this.preRoll.shift();
      if (rms > threshold) this.above += 1;
      else {
        this.above = 0;
        this.noise = this.noise * 0.97 + rms * 0.03;
      }
      if (this.above >= START_FRAMES) {
        this.inSpeech = true;
        this.utteranceOverlap = audible; // started in NYX's echo tail: the server double-checks it
        this.chunks = this.preRoll.slice();
        this.preRoll = [];
        this.silence = 0;
        this.voiced = this.above;
        this.above = 0;
        this.setState("hearing");
        this.emit("speech", { active: true });
      }
      return;
    }
    this.chunks.push(pcm);
    let talking = rms >= threshold * 0.75;
    if (this.utteranceOverlap && echoNow && this.duplex !== "headphones") {
      // NYX is still audible (lowered): its echo must not count as you still talking, so only an
      // unmistakable voice keeps the utterance open. No learning here: with NYX lowered your voice
      // dominates the mic and would be mistaken for a louder echo.
      talking = this.echoView(rms, threshold).clearVoice;
    }
    if (!talking) this.silence += 1;
    else {
      this.silence = 0;
      this.voiced += 1;
    }
    const cap = this.utteranceOverlap ? OVERLAP_MAX_FRAMES : MAX_FRAMES;
    if (this.silence >= HANGOVER_FRAMES || this.chunks.length >= cap) this.endUtterance();
  }

  endUtterance() {
    const keep = this.chunks.length - Math.max(0, this.silence - 8);
    const frames = this.chunks.slice(0, keep);
    const voiced = this.voiced;
    const barge = this.utteranceBarge;
    this.inSpeech = false;
    this.chunks = [];
    this.silence = 0;
    this.voiced = 0;
    this.emit("speech", { active: false });
    if (voiced < MIN_VOICED_FRAMES || this.sttMode !== "server") {
      if (this.soft && barge) {
        if (this.sttMode === "server") this.resolveSoft(false, "blip"); // too short to be speech
        else this.armVerdictTimer(); // the browser recognizer delivers the words
      }
      this.utteranceOverlap = false;
      this.utteranceBarge = false;
      if (this.state === "hearing") this.setState(this.speaking ? "speaking" : "listening");
      return;
    }
    this.sendUtterance(frames);
  }

  sendUtterance(frames) {
    const samples = concatFrames(frames);
    if (!samples.length) return;
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.uid += 1;
      const overlap = this.utteranceOverlap || this.aiAudible();
      const barge = this.utteranceBarge && !!this.soft;
      if (barge) {
        this.soft.uid = this.uid;
        this.armVerdictTimer();
      }
      // tells the server's echo guard whether this was recorded while NYX was audible
      this.sendJson({ t: "utterance_meta", overlap, duplex: this.duplex, uid: this.uid, barge, images: this.pictures() });
      this.utteranceOverlap = false;
      this.utteranceBarge = false;
      this.ws.send(encodeWav(samples, TARGET_RATE));
      this.setState("transcribing");
      this.emit("utterance", { seconds: samples.length / TARGET_RATE, overlap, uid: this.uid });
    } else {
      if (this.soft) this.resolveSoft(false, "offline");
      this.emit("error", { code: "offline", message: "not connected - your words were not sent" });
    }
  }

  bargeIn() {
    if (this.out) this.out.stop();
    this.sendJson({ t: "interrupt" });
    this.emit("barge_in", {});
  }

  // ------------------------------------------------------- push-to-talk
  pttDown() {
    if (this.stopped || this.muted) return;
    const audible = this.aiAudible();
    if (this.soft) this.resolveSoft(false, "ptt");
    if (this.speaking) this.bargeIn(); // pressing the button is a deliberate interruption, in every mode
    this.ptt = true;
    this.utteranceOverlap = audible;
    this.chunks = audible ? [] : this.preRoll.slice(); // the pre-roll would contain NYX's echo
    this.voiced = 0;
    this.setState("hearing");
    this.emit("speech", { active: true });
  }

  pttUp() {
    if (!this.ptt) return;
    this.ptt = false;
    const frames = this.chunks;
    this.chunks = [];
    this.emit("speech", { active: false });
    if (this.voiced < MIN_VOICED_FRAMES / 2) {
      this.setState("listening");
      return;
    }
    if (this.sttMode === "server") this.sendUtterance(frames);
    else this.setState("listening");
  }

  setMode(mode) {
    this.mode = mode === "ptt" ? "ptt" : "vad";
    this.inSpeech = false;
    this.ptt = false;
    this.chunks = [];
    storage.set("live:mode", this.mode);
  }

  // --------------------------------------------- browser speech fallback
  startRecognizer() {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Recognition) {
      this.emit("error", { code: "no_stt", message: "No speech recognition available - type your message instead." });
      return;
    }
    if (this.recognizer) return;
    this.sttMode = "browser";
    const rec = new Recognition();
    rec.continuous = true;
    rec.interimResults = true;
    rec.lang = navigator.language || "en-US";
    rec.onresult = (event) => {
      for (let i = event.resultIndex; i < event.results.length; i += 1) {
        const result = event.results[i];
        const text = result[0].transcript.trim();
        if (!text) continue;
        if (result.isFinal) {
          const overlap = this.aiAudible() || !!this.soft;
          if (overlap && this.duplex === "ignore") continue; // NYX is still audible: ignored
          if (this.speaking && this.duplex === "headphones") this.bargeIn();
          this.uid += 1;
          if (this.soft) {
            this.soft.uid = this.uid; // smart: the server's verdict decides whether NYX stops
            this.armVerdictTimer();
          }
          this.sendText(text, "browser", overlap, this.uid);
        } else this.emit("interim", { text });
      }
    };
    rec.onend = () => {
      if (!this.stopped && !this.recognizerPaused && this.recognizer === rec) {
        try {
          rec.start();
        } catch {
          /* already started */
        }
      }
    };
    rec.onerror = (event) => {
      if (event.error === "not-allowed") this.emit("error", { code: "mic", message: "microphone permission denied" });
    };
    this.recognizer = rec;
    this.recognizerPaused = false;
    try {
      rec.start();
    } catch {
      /* ignore */
    }
    this.emit("stt", { mode: "browser" });
  }

  pauseRecognizer(paused) {
    if (!this.recognizer) return;
    this.recognizerPaused = paused;
    try {
      if (paused) this.recognizer.abort();
      else this.recognizer.start();
    } catch {
      /* state race */
    }
  }

  // ----------------------------------------------------------- commands
  sendText(text, source = "typed", overlap = false, uid = null) {
    const clean = String(text || "").trim();
    const images = this.pictures();
    if (!clean && !images.length) return false;
    const ok = this.sendJson({ t: "text", text: clean, source, overlap, duplex: this.duplex, uid, images });
    if (ok) this.emit("sent", { text: clean, source, images: images.length });
    return ok;
  }

  // show NYX the attached pictures right now (with an optional question)
  askAboutPictures(question = "") {
    return this.pictures().length ? this.sendText(question, "typed") : false;
  }

  // stop NYX now (button / Esc), whatever the mode
  interrupt() {
    if (this.soft) {
      clearTimeout(this.soft.timer);
      this.soft = null;
    }
    if (this.out) this.out.stop();
    this.setDucked(false);
    this.sendJson({ t: "interrupt" });
  }

  cancelAction() {
    this.sendJson({ t: "cancel_action" });
  }

  setCharacter(id) {
    this.characterId = id;
    this.sendJson({ t: "character", id });
  }

  setMuted(muted) {
    this.muted = muted;
    if (this.micNode && this.micNode.port) this.micNode.port.postMessage({ type: "enable", value: !muted });
    if (this.stream) this.stream.getAudioTracks().forEach((track) => {
      track.enabled = !muted;
    });
    if (muted && this.inSpeech) {
      this.inSpeech = false;
      this.chunks = [];
    }
    if (muted && this.soft) this.resolveSoft(false, "muted");
    this.pauseRecognizer(muted);
    this.setState(muted ? "muted" : this.speaking ? "speaking" : "listening");
  }

  setVoiceOutput(on) {
    if (this.outGain) this.outGain.gain.value = on ? 1 : 0;
    if (this.out) this.out.silent = !on;
  }

  levels() {
    let out = 0;
    if (this.outAnalyser && this.scratch) out = Math.min(1, rmsOf(this.outAnalyser, this.scratch) * 6);
    return { mic: this.micLevel, out };
  }

  stop() {
    this.stopped = true;
    clearInterval(this.pingTimer);
    if (this.soft) clearTimeout(this.soft.timer);
    this.soft = null;
    storage.set("live:coupling", this.coupling); // the room / speakers rarely change between sessions
    if (this.out) this.out.stop();
    if (this.recognizer) {
      const rec = this.recognizer;
      this.recognizer = null;
      try {
        rec.abort();
      } catch {
        /* ignore */
      }
    }
    if (this.ws) {
      try {
        this.ws.close(1000, "bye");
      } catch {
        /* ignore */
      }
    }
    if (this.stream) this.stream.getTracks().forEach((track) => track.stop());
    if (this.ctx) this.ctx.close().catch(() => null);
    this.stream = null;
    this.ws = null;
    this.ctx = null;
    this.setState("idle");
  }
}
