// Ambient "neural field" background: drifting nodes linked by faint edges. Pauses when hidden and
// recolours itself when the UI theme changes (dark: glowing cyan-blue, light: ink-blue on paper).
import { isLight, onThemeChange } from "./theme.js";

const PALETTES = {
  dark: { link: [23, 147, 209], linkAlpha: 0.16, node: [63, 187, 239], nodeAlpha: 1 },
  light: { link: [15, 116, 173], linkAlpha: 0.22, node: [15, 116, 173], nodeAlpha: 0.7 },
};

export function startAmbient(canvas, { density = 0.000045, color = null } = {}) {
  if (!canvas || !canvas.getContext) return () => {};
  if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return () => {};
  const ctx = canvas.getContext("2d");
  const pick = () => {
    const base = isLight() ? PALETTES.light : PALETTES.dark;
    return color ? { ...base, link: color, node: color.map((v) => Math.min(255, v + 40)) } : base;
  };
  let palette = pick();
  const offTheme = onThemeChange(() => {
    palette = pick();
  });
  let width = 0;
  let height = 0;
  let nodes = [];
  let frame = 0;
  let running = true;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);

  function resize() {
    width = window.innerWidth;
    height = window.innerHeight;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    canvas.style.width = width + "px";
    canvas.style.height = height + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const count = Math.max(18, Math.min(90, Math.floor(width * height * density)));
    nodes = Array.from({ length: count }, () => ({
      x: Math.random() * width,
      y: Math.random() * height,
      vx: (Math.random() - 0.5) * 0.18,
      vy: (Math.random() - 0.5) * 0.18,
      r: 0.6 + Math.random() * 1.4,
      phase: Math.random() * Math.PI * 2,
    }));
  }

  function draw(time) {
    if (!running) return;
    frame = requestAnimationFrame(draw);
    ctx.clearRect(0, 0, width, height);
    const [r, g, b] = palette.link;
    const [nr, ng, nb] = palette.node;
    const linkDist = 130;
    for (let i = 0; i < nodes.length; i += 1) {
      const n = nodes[i];
      n.x += n.vx;
      n.y += n.vy;
      if (n.x < -20) n.x = width + 20;
      if (n.x > width + 20) n.x = -20;
      if (n.y < -20) n.y = height + 20;
      if (n.y > height + 20) n.y = -20;
      for (let j = i + 1; j < nodes.length; j += 1) {
        const m = nodes[j];
        const dx = n.x - m.x;
        const dy = n.y - m.y;
        const dist = Math.hypot(dx, dy);
        if (dist < linkDist) {
          ctx.strokeStyle = `rgba(${r},${g},${b},${(1 - dist / linkDist) * palette.linkAlpha})`;
          ctx.lineWidth = 0.6;
          ctx.beginPath();
          ctx.moveTo(n.x, n.y);
          ctx.lineTo(m.x, m.y);
          ctx.stroke();
        }
      }
      const glow = 0.45 + 0.35 * Math.sin(time / 1400 + n.phase);
      ctx.fillStyle = `rgba(${nr},${ng},${nb},${glow * palette.nodeAlpha})`;
      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  const onVisibility = () => {
    if (document.hidden) {
      running = false;
      cancelAnimationFrame(frame);
    } else if (!running) {
      running = true;
      frame = requestAnimationFrame(draw);
    }
  };
  window.addEventListener("resize", resize);
  document.addEventListener("visibilitychange", onVisibility);
  resize();
  frame = requestAnimationFrame(draw);
  return () => {
    running = false;
    cancelAnimationFrame(frame);
    offTheme();
    window.removeEventListener("resize", resize);
    document.removeEventListener("visibilitychange", onVisibility);
  };
}
