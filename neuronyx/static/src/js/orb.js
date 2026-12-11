// Ambient orb visualizer for live talk: a breathing blob around the character portrait that reacts to
// the microphone (listening) and to the AI's voice (speaking). Pure canvas 2D, pauses when hidden.
// Follows the UI theme: neon on dark, deeper inks with a pale portrait disk on light.
import { isLight, onThemeChange } from "./theme.js";

const DARK_COLORS = {
  idle: [23, 147, 209],
  connecting: [86, 99, 115],
  listening: [52, 214, 232],
  hearing: [63, 185, 80],
  transcribing: [227, 179, 65],
  thinking: [167, 139, 250],
  speaking: [63, 178, 239],
  muted: [86, 99, 115],
  error: [248, 81, 73],
};
const LIGHT_COLORS = {
  idle: [15, 116, 173],
  connecting: [94, 106, 123],
  listening: [8, 106, 124],
  hearing: [26, 127, 55],
  transcribing: [138, 92, 0],
  thinking: [110, 64, 201],
  speaking: [10, 99, 153],
  muted: [94, 106, 123],
  error: [201, 37, 45],
};

function hexToRgb(hex) {
  const value = String(hex || "").startsWith("#") ? hex.slice(1) : "";
  if (value.length !== 6) return null;
  const n = Number.parseInt(value, 16);
  return Number.isNaN(n) ? null : [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

export class Orb {
  constructor(canvas, { photoUrl = null, accent = "#1793d1", name = "NYX", levels = null } = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.levels = levels;
    this.light = isLight(canvas);
    this.palette = this.light ? LIGHT_COLORS : DARK_COLORS;
    this.offTheme = onThemeChange(() => {
      this.light = isLight(this.canvas);
      this.palette = this.light ? LIGHT_COLORS : DARK_COLORS;
      this.target = this.palette[this.state] || this.palette.idle;
    });
    this.state = "idle";
    this.level = 0;
    this.color = [...this.palette.idle];
    this.target = [...this.palette.idle];
    this.reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    this.particles = Array.from({ length: this.reduced ? 0 : 70 }, () => ({
      angle: Math.random() * Math.PI * 2,
      radius: 1.35 + Math.random() * 1.1,
      speed: (0.0006 + Math.random() * 0.0018) * (Math.random() < 0.5 ? -1 : 1),
      size: 0.6 + Math.random() * 1.6,
      phase: Math.random() * Math.PI * 2,
    }));
    this.photo = null;
    this.setCharacter({ photoUrl, accent, name });
    this.running = true;
    this.frame = 0;
    this.resize = this.resize.bind(this);
    this.draw = this.draw.bind(this);
    this.observer = new ResizeObserver(this.resize);
    this.observer.observe(canvas);
    this.onVisibility = () => {
      if (!document.hidden && this.running) this.frame = requestAnimationFrame(this.draw);
    };
    document.addEventListener("visibilitychange", this.onVisibility);
    this.resize();
    this.frame = requestAnimationFrame(this.draw);
  }

  setCharacter({ photoUrl = null, accent = "#1793d1", name = "NYX" } = {}) {
    this.name = name || "NYX";
    this.accent = hexToRgb(accent) || [23, 147, 209];
    this.photo = null;
    if (photoUrl) {
      const img = new Image();
      img.decoding = "async";
      img.onload = () => {
        this.photo = img;
      };
      img.src = photoUrl;
    }
  }

  setState(state) {
    this.state = state;
    this.target = this.palette[state] || this.palette.idle;
  }

  setLevel(level) {
    this.externalLevel = level;
  }

  resize() {
    const rect = this.canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.width = Math.max(1, rect.width);
    this.height = Math.max(1, rect.height);
    this.canvas.width = Math.floor(this.width * dpr);
    this.canvas.height = Math.floor(this.height * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  currentLevel() {
    if (typeof this.externalLevel === "number") return this.externalLevel;
    if (!this.levels) return 0;
    const { mic, out } = this.levels();
    if (this.state === "speaking") return out;
    if (this.state === "hearing" || this.state === "listening") return mic;
    return 0;
  }

  draw(time) {
    if (!this.running || document.hidden) return;
    this.frame = requestAnimationFrame(this.draw);
    const ctx = this.ctx;
    const w = this.width;
    const h = this.height;
    const cx = w / 2;
    const cy = h * 0.46;
    const R = Math.max(40, Math.min(w, h) * 0.17);
    const t = time / 1000;
    for (let i = 0; i < 3; i += 1) this.color[i] += (this.target[i] - this.color[i]) * 0.06;
    const raw = this.currentLevel();
    this.level += (raw - this.level) * (raw > this.level ? 0.35 : 0.08);
    const level = this.reduced ? this.level * 0.4 : this.level;
    const [r, g, b] = this.color.map((v) => Math.round(v));
    ctx.clearRect(0, 0, w, h);

    // glow
    const glow = ctx.createRadialGradient(cx, cy, R * 0.6, cx, cy, R * (2.6 + level * 1.4));
    glow.addColorStop(0, `rgba(${r},${g},${b},${0.22 + level * 0.25})`);
    glow.addColorStop(0.5, `rgba(${r},${g},${b},${0.06 + level * 0.08})`);
    glow.addColorStop(1, `rgba(${r},${g},${b},0)`);
    ctx.fillStyle = glow;
    ctx.fillRect(0, 0, w, h);

    // orbiting particles
    const spin = this.state === "thinking" ? 4 : this.state === "speaking" ? 2 : 1;
    for (const p of this.particles) {
      p.angle += p.speed * spin * 16;
      const wobble = 1 + 0.05 * Math.sin(t * 1.3 + p.phase) + level * 0.25;
      const px = cx + Math.cos(p.angle) * R * p.radius * wobble;
      const py = cy + Math.sin(p.angle) * R * p.radius * wobble * 0.92;
      ctx.fillStyle = `rgba(${r},${g},${b},${0.25 + 0.35 * Math.abs(Math.sin(t + p.phase))})`;
      ctx.beginPath();
      ctx.arc(px, py, p.size, 0, Math.PI * 2);
      ctx.fill();
    }

    // dashed rings
    ctx.lineWidth = 1.2;
    for (let i = 0; i < 3; i += 1) {
      const radius = R * (1.32 + i * 0.16);
      const rot = t * (0.15 + i * 0.07) * (i % 2 ? -1 : 1) * spin;
      ctx.strokeStyle = `rgba(${r},${g},${b},${0.32 - i * 0.08})`;
      ctx.setLineDash([4 + i * 3, 10 + i * 6]);
      ctx.beginPath();
      ctx.arc(cx, cy, radius, rot, rot + Math.PI * (1.4 + 0.25 * i));
      ctx.stroke();
    }
    ctx.setLineDash([]);

    // living blob
    const amp = 0.025 + level * 0.16;
    const points = 120;
    ctx.beginPath();
    for (let i = 0; i <= points; i += 1) {
      const a = (i / points) * Math.PI * 2;
      const wave = 0.55 * Math.sin(3 * a + t * 1.4) + 0.3 * Math.sin(5 * a - t * 1.9) + 0.15 * Math.sin(8 * a + t * 2.6);
      const rr = R * (1.08 + amp * wave);
      const x = cx + Math.cos(a) * rr;
      const y = cy + Math.sin(a) * rr;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.closePath();
    const fill = ctx.createRadialGradient(cx, cy, R * 0.2, cx, cy, R * 1.25);
    fill.addColorStop(0, `rgba(${r},${g},${b},0.05)`);
    fill.addColorStop(1, `rgba(${r},${g},${b},${0.28 + level * 0.3})`);
    ctx.fillStyle = fill;
    ctx.fill();
    ctx.shadowColor = `rgba(${r},${g},${b},0.9)`;
    ctx.shadowBlur = 18 + level * 30;
    ctx.strokeStyle = `rgba(${r},${g},${b},0.85)`;
    ctx.lineWidth = 2;
    ctx.stroke();
    ctx.shadowBlur = 0;

    // portrait
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, R * 0.92, 0, Math.PI * 2);
    ctx.clip();
    if (this.photo) {
      const img = this.photo;
      const scale = Math.max((R * 1.84) / img.width, (R * 1.84) / img.height);
      const iw = img.width * scale;
      const ih = img.height * scale;
      ctx.drawImage(img, cx - iw / 2, cy - ih / 2, iw, ih);
    } else {
      const bg = ctx.createLinearGradient(cx - R, cy - R, cx + R, cy + R);
      if (this.light) {
        bg.addColorStop(0, "#f8f9fb");
        bg.addColorStop(1, `rgb(${232 + (this.accent[0] >> 4)},${232 + (this.accent[1] >> 4)},${232 + (this.accent[2] >> 4)})`);
      } else {
        bg.addColorStop(0, "#0e131a");
        bg.addColorStop(1, `rgb(${this.accent[0] >> 2},${this.accent[1] >> 2},${this.accent[2] >> 2})`);
      }
      ctx.fillStyle = bg;
      ctx.fillRect(cx - R, cy - R, R * 2, R * 2);
      ctx.fillStyle = `rgba(${r},${g},${b},0.95)`;
      ctx.font = `700 ${Math.round(R * 0.5)}px "JetBrains Mono", monospace`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(this.name.slice(0, 3).toUpperCase(), cx, cy);
    }
    ctx.restore();
    ctx.strokeStyle = `rgba(${r},${g},${b},0.6)`;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.arc(cx, cy, R * 0.92, 0, Math.PI * 2);
    ctx.stroke();
  }

  destroy() {
    this.running = false;
    cancelAnimationFrame(this.frame);
    if (this.offTheme) this.offTheme();
    this.observer.disconnect();
    document.removeEventListener("visibilitychange", this.onVisibility);
  }
}
