// Immersive mode: a WebXR (VR + Quest 3 passthrough) room with the companion orb, live voice,
// floating transcript / character / proposal panels and 3D accept-decline buttons.
import * as THREE from "/static/vendor/three/three.module.min.js";
import { JobStream, api, errorToast, h, storage, toast } from "../core.js";
import { DUPLEX_LABELS, DUPLEX_MODES, LiveClient, savedDuplex } from "../live-core.js";
import { player } from "../player.js";
import { watchAction } from "../actions-ui.js";
import { allPages, cursorParam } from "../pager.js";
import { isTyping, register } from "../shortcuts.js";

const BLUE = 0x1793d1;
const CYAN = 0x34d6e8;
const STATE_HEX = {
  idle: 0x1793d1, connecting: 0x566373, listening: 0x34d6e8, hearing: 0x3fb950, transcribing: 0xe3b341,
  thinking: 0xa78bfa, speaking: 0x3fb2ef, muted: 0x566373, error: 0xf85149,
};

// ----------------------------------------------------------- canvas panels
class Panel {
  constructor(width, height, px = 1024) {
    this.canvas = document.createElement("canvas");
    this.canvas.width = px;
    this.canvas.height = Math.round((px * height) / width);
    this.ctx = this.canvas.getContext("2d");
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.anisotropy = 4;
    this.mesh = new THREE.Mesh(
      new THREE.PlaneGeometry(width, height),
      new THREE.MeshBasicMaterial({ map: this.texture, transparent: true, depthWrite: false }),
    );
    this.dirty = true;
  }

  frame(title) {
    const { ctx, canvas } = this;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = "rgba(10,14,19,0.86)";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.strokeStyle = "rgba(23,147,209,0.8)";
    ctx.lineWidth = 4;
    ctx.strokeRect(2, 2, canvas.width - 4, canvas.height - 4);
    ctx.fillStyle = "rgba(18,25,35,0.95)";
    ctx.fillRect(4, 4, canvas.width - 8, 54);
    ctx.fillStyle = "#3fb2ef";
    ctx.font = "600 28px 'JetBrains Mono', monospace";
    ctx.textBaseline = "middle";
    ctx.fillText(title, 22, 32);
    return 78;
  }

  update() {
    this.texture.needsUpdate = true;
    this.dirty = false;
  }
}

function wrap(ctx, text, maxWidth) {
  const lines = [];
  for (const paragraph of String(text || "").split("\n")) {
    let line = "";
    for (const word of paragraph.split(" ")) {
      const probe = line ? line + " " + word : word;
      if (ctx.measureText(probe).width > maxWidth && line) {
        lines.push(line);
        line = word;
      } else line = probe;
    }
    lines.push(line);
  }
  return lines;
}

function button(label, color) {
  const panel = new Panel(0.3, 0.1, 384);
  const draw = (hover) => {
    const { ctx, canvas } = panel;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = hover ? color : "rgba(10,14,19,0.92)";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.strokeStyle = color;
    ctx.lineWidth = 8;
    ctx.strokeRect(4, 4, canvas.width - 8, canvas.height - 8);
    ctx.fillStyle = hover ? "#06080c" : color;
    ctx.font = "700 46px 'JetBrains Mono', monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(label, canvas.width / 2, canvas.height / 2 + 2);
    panel.update();
  };
  draw(false);
  panel.mesh.userData.button = { draw, hover: false };
  return panel;
}

export async function init(main) {
  const host = main.querySelector("#xr-host");
  const els = {
    conn: main.querySelector("#xr-conn-text"), dot: main.querySelector("#xr-conn-dot"), support: main.querySelector("#xr-support"),
    character: main.querySelector("#xr-character"), voice: main.querySelector("#xr-voice"), vr: main.querySelector("#xr-enter-vr"),
    ar: main.querySelector("#xr-enter-ar"), talk: main.querySelector("#xr-talk"), https: main.querySelector("#xr-https"),
    duplex: main.querySelector("#xr-duplex"),
  };
  const secure = window.isSecureContext;
  if (!secure) els.https.classList.remove("hidden");

  // ------------------------------------------------------------- scene
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.xr.enabled = true;
  renderer.xr.setReferenceSpaceType("local-floor");
  host.append(renderer.domElement);
  renderer.domElement.classList.add("block", "h-full", "w-full", "touch-none");

  const scene = new THREE.Scene();
  const background = new THREE.Color(0x06080c);
  scene.background = background;
  scene.fog = new THREE.FogExp2(0x06080c, 0.045);
  const camera = new THREE.PerspectiveCamera(60, 1, 0.05, 200);
  camera.position.set(0, 1.6, 1.6);

  scene.add(new THREE.HemisphereLight(0x3fb2ef, 0x06080c, 0.9));
  const orbLight = new THREE.PointLight(BLUE, 6, 6, 1.6);
  orbLight.position.set(0, 1.55, -1.2);
  scene.add(orbLight);

  const floor = new THREE.GridHelper(40, 60, BLUE, 0x1c2632);
  floor.material.transparent = true;
  floor.material.opacity = 0.55;
  scene.add(floor);

  const starGeometry = new THREE.BufferGeometry();
  const starPositions = new Float32Array(1600 * 3);
  for (let i = 0; i < 1600; i += 1) {
    const theta = Math.random() * Math.PI * 2;
    const phi = Math.acos(2 * Math.random() - 1);
    const radius = 30 + Math.random() * 40;
    starPositions[i * 3] = radius * Math.sin(phi) * Math.cos(theta);
    starPositions[i * 3 + 1] = Math.abs(radius * Math.cos(phi)) * 0.8 + 2;
    starPositions[i * 3 + 2] = radius * Math.sin(phi) * Math.sin(theta);
  }
  starGeometry.setAttribute("position", new THREE.BufferAttribute(starPositions, 3));
  const stars = new THREE.Points(starGeometry, new THREE.PointsMaterial({ color: 0x3fb2ef, size: 0.09, transparent: true, opacity: 0.8 }));
  scene.add(stars);

  // orb ---------------------------------------------------------------------
  const orb = new THREE.Group();
  orb.position.set(0, 1.5, -1.2);
  scene.add(orb);
  const coreGeometry = new THREE.IcosahedronGeometry(0.22, 4);
  const basePositions = coreGeometry.attributes.position.array.slice();
  const coreMaterial = new THREE.MeshStandardMaterial({ color: BLUE, emissive: BLUE, emissiveIntensity: 0.7, roughness: 0.35, metalness: 0.15 });
  const core = new THREE.Mesh(coreGeometry, coreMaterial);
  orb.add(core);
  const shell = new THREE.Mesh(new THREE.IcosahedronGeometry(0.3, 1), new THREE.MeshBasicMaterial({ color: CYAN, wireframe: true, transparent: true, opacity: 0.25 }));
  orb.add(shell);
  const rings = [0, 1, 2].map((i) => {
    const ring = new THREE.Mesh(new THREE.TorusGeometry(0.38 + i * 0.07, 0.003, 8, 128), new THREE.MeshBasicMaterial({ color: CYAN, transparent: true, opacity: 0.5 - i * 0.12 }));
    ring.rotation.set(Math.PI / 2 + i * 0.5, i * 0.7, 0);
    orb.add(ring);
    return ring;
  });

  // panels -------------------------------------------------------------------
  const transcript = new Panel(1.0, 0.62);
  transcript.mesh.position.set(0.95, 1.45, -1.05);
  transcript.mesh.rotation.y = -0.55;
  scene.add(transcript.mesh);
  const card = new Panel(0.55, 0.7, 768);
  card.mesh.position.set(-0.92, 1.45, -1.05);
  card.mesh.rotation.y = 0.55;
  scene.add(card.mesh);
  const statusPanel = new Panel(0.7, 0.09, 896);
  statusPanel.mesh.position.set(0, 1.9, -1.2);
  scene.add(statusPanel.mesh);
  const actionGroup = new THREE.Group();
  actionGroup.position.set(0, 0.98, -0.95);
  actionGroup.rotation.x = -0.35;
  scene.add(actionGroup);
  const actionPanel = new Panel(0.9, 0.4);
  actionGroup.add(actionPanel.mesh);
  const acceptBtn = button("ACCEPT", "#3fb950");
  acceptBtn.mesh.position.set(0.2, -0.27, 0.01);
  const declineBtn = button("DECLINE", "#f85149");
  declineBtn.mesh.position.set(-0.2, -0.27, 0.01);
  actionGroup.add(acceptBtn.mesh, declineBtn.mesh);
  actionGroup.visible = false;
  const screen = new THREE.Mesh(new THREE.PlaneGeometry(1.6, 0.9), new THREE.MeshBasicMaterial({ color: 0x000000 }));
  screen.position.set(0, 1.6, -2.6);
  screen.visible = false;
  scene.add(screen);

  const buttons = [acceptBtn.mesh, declineBtn.mesh];
  const lines = [];
  let character = null;
  let state = "idle";
  let pending = null;
  let currentAction = null;
  let actionStream = null;
  let characters = [];
  let photo = null;
  let aiText = "";

  function drawTranscript() {
    const top = transcript.frame("~/live/transcript");
    const { ctx, canvas } = transcript;
    ctx.font = "26px 'JetBrains Mono', monospace";
    ctx.textBaseline = "top";
    const rendered = [];
    for (const item of lines.slice(-10)) {
      for (const line of wrap(ctx, `${item.who === "user" ? "you" : item.who === "ai" ? (character ? character.name : "nyx") : "sys"}> ${item.text}`, canvas.width - 50)) {
        rendered.push({ line, who: item.who });
      }
    }
    const visible = rendered.slice(-Math.floor((canvas.height - top - 10) / 34));
    visible.forEach((item, i) => {
      ctx.fillStyle = item.who === "user" ? "#a78bfa" : item.who === "ai" ? "#d4dbe4" : "#e3b341";
      ctx.fillText(item.line, 24, top + i * 34);
    });
    transcript.update();
  }

  function drawCard() {
    const top = card.frame("~/persona");
    const { ctx, canvas } = card;
    const size = canvas.width - 120;
    ctx.save();
    ctx.beginPath();
    ctx.arc(canvas.width / 2, top + size / 2 + 10, size / 2, 0, Math.PI * 2);
    ctx.clip();
    if (photo) {
      const scale = Math.max(size / photo.width, size / photo.height);
      ctx.drawImage(photo, canvas.width / 2 - (photo.width * scale) / 2, top + 10 + size / 2 - (photo.height * scale) / 2, photo.width * scale, photo.height * scale);
    } else {
      ctx.fillStyle = "#121923";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = "#3fb2ef";
      ctx.font = "700 120px 'JetBrains Mono', monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(character ? character.name.slice(0, 3).toUpperCase() : "NYX", canvas.width / 2, top + size / 2 + 10);
    }
    ctx.restore();
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillStyle = "#d4dbe4";
    ctx.font = "700 48px 'JetBrains Mono', monospace";
    ctx.fillText(character ? character.name : "NYX", canvas.width / 2, top + size + 30);
    ctx.fillStyle = "#8b98a8";
    ctx.font = "26px 'JetBrains Mono', monospace";
    const voice = character ? (character.has_voice ? "cloned voice" : `kokoro · ${character.kokoro_voice}`) : "";
    ctx.fillText(voice, canvas.width / 2, top + size + 92);
    ctx.textAlign = "left";
    card.update();
  }

  function drawStatus() {
    const { ctx, canvas } = statusPanel;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = "rgba(6,8,12,0.75)";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = `#${(STATE_HEX[state] || BLUE).toString(16).padStart(6, "0")}`;
    ctx.font = "600 44px 'JetBrains Mono', monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    const label = pending ? `⏳ ${pending.summary}` : `[ ${state} ]`;
    ctx.fillText(label.length > 34 ? label.slice(0, 33) + "…" : label, canvas.width / 2, canvas.height / 2);
    statusPanel.update();
  }

  function drawAction() {
    const top = actionPanel.frame(currentAction ? `~/actions/${currentAction.label || currentAction.kind}` : "~/actions");
    const { ctx, canvas } = actionPanel;
    ctx.font = "28px 'JetBrains Mono', monospace";
    ctx.textBaseline = "top";
    ctx.fillStyle = "#d4dbe4";
    const preview = currentAction && currentAction.preview ? currentAction.preview : {};
    const body = !currentAction ? "" : currentAction.status === "preparing" ? "preparing… (keeps going even if you take the headset off)"
      : currentAction.status === "accepted" ? "✓ accepted"
        : [currentAction.title, preview.subject ? `subject: ${preview.subject}` : "", preview.item ? `▶ ${preview.item.title}` : "",
          preview.filename ? `file: ${preview.filename}` : "", (preview.body || preview.markdown || "").slice(0, 220)].filter(Boolean).join("\n");
    wrap(ctx, body, canvas.width - 50).slice(0, 7).forEach((line, i) => ctx.fillText(line, 24, top + i * 36));
    ctx.fillStyle = "#e3b341";
    ctx.font = "22px 'JetBrains Mono', monospace";
    ctx.fillText("⚠ AI & speech accuracy is uncertain - review before accepting", 24, canvas.height - 40);
    actionPanel.update();
    const decidable = currentAction && currentAction.status === "proposed";
    acceptBtn.mesh.visible = !!decidable;
    declineBtn.mesh.visible = !!decidable;
  }

  function addLine(who, text) {
    lines.push({ who, text });
    if (lines.length > 60) lines.shift();
    transcript.dirty = true;
  }

  function setCharacter(c) {
    character = c || null;
    photo = null;
    if (c && c.photo_url) {
      const img = new Image();
      img.onload = () => {
        photo = img;
        card.dirty = true;
      };
      img.src = c.photo_url;
    }
    if (c && c.accent) {
      const accent = new THREE.Color(c.accent);
      coreMaterial.color = accent;
    }
    card.dirty = true;
  }

  // ------------------------------------------------------------- data
  try {
    let activeId = null;
    characters = await allPages((cursor) => api(`/api/characters?limit=200${cursorParam(cursor)}`), (data) => {
      activeId = data.active_id;
      return data.characters;
    });
    for (const c of characters) els.character.append(h("option", { value: String(c.id), selected: c.id === activeId }, c.name));
    setCharacter(characters.find((c) => c.id === activeId) || characters[0]);
  } catch (err) {
    errorToast(err, "characters");
  }
  els.character.addEventListener("change", () => {
    const c = characters.find((item) => String(item.id) === els.character.value);
    setCharacter(c);
    if (client && c) client.setCharacter(c.id);
  });

  function followAction(action) {
    currentAction = action;
    actionGroup.visible = true;
    actionPanel.dirty = true;
    watchAction(action);
    if (actionStream) actionStream.close();
    if (action.status === "preparing" && action.job_id) {
      actionStream = new JobStream(action.job_id, {
        action: (data) => {
          if (currentAction && data.id === currentAction.id) {
            currentAction = data;
            actionPanel.dirty = true;
          }
        },
      });
    }
  }

  async function decide(accept) {
    if (!currentAction || currentAction.status !== "proposed") return;
    const action = currentAction;
    try {
      const result = await api(`/api/actions/${action.id}/${accept ? "accept" : "decline"}`, { method: "POST", body: accept ? { edits: {} } : undefined });
      currentAction = result;
      if (accept && action.app === "player" && action.preview && action.preview.item) player.play(action.preview.item);
      addLine("sys", `${accept ? "accepted" : "declined"}: ${action.title}`);
      toast(`${action.label}: ${accept ? "accepted" : "declined"}`, accept ? "ok" : "info");
      setTimeout(() => {
        if (currentAction && currentAction.id === action.id) actionGroup.visible = false;
      }, 4000);
    } catch (err) {
      errorToast(err);
    }
    actionPanel.dirty = true;
  }

  // ------------------------------------------------------------- voice
  let client = null;
  function onEvent(type, msg) {
    switch (type) {
      case "state":
        state = msg.state;
        statusPanel.dirty = true;
        break;
      case "ready":
        els.conn.textContent = `voice live · stt ${msg.stt}`;
        els.dot.className = "nyx-dot is-ok";
        els.talk.disabled = false;
        break;
      case "conversation":
        storage.set("live:conversation", msg.id);
        break;
      case "transcript":
        if (msg.ignored) {
          if (msg.echo || msg.why === "echo") addLine("sys", "(ignored NYX's own echo)");
          else if (msg.why === "nyx_speaking") addLine("sys", "(mic ignored while NYX speaks)");
        } else if (msg.text) addLine("user", msg.text);
        break;
      case "echo_hint":
        addLine("sys", "NYX hears itself through the speakers - use headphones or the 'ignore every voice' mic mode (D)");
        break;
      case "duplex":
        if (els.duplex) els.duplex.value = msg.mode;
        break;
      case "assistant_start":
        aiText = "";
        if (!msg.canned) addLine("ai", "…");
        break;
      case "delta":
        aiText += msg.text;
        if (lines.length && lines[lines.length - 1].who === "ai") lines[lines.length - 1].text = aiText;
        else addLine("sys", aiText);
        transcript.dirty = true;
        break;
      case "action_pending":
        pending = msg;
        statusPanel.dirty = true;
        break;
      case "action_cancelled":
        pending = null;
        statusPanel.dirty = true;
        addLine("sys", "cancelled");
        break;
      case "action":
        pending = null;
        statusPanel.dirty = true;
        followAction(msg.action);
        break;
      case "error":
        addLine("sys", msg.message || "error");
        break;
      default:
        break;
    }
  }

  async function startVoice() {
    if (client) return client;
    if (!secure) {
      toast("voice needs HTTPS (or localhost)", "warn", 6000);
      return null;
    }
    client = new LiveClient({
      characterId: character ? character.id : null,
      conversationId: storage.get("live:conversation", null),
      mode: renderer.xr.isPresenting ? "ptt" : storage.get("live:mode", "vad"),
      onEvent,
    });
    await client.start();
    els.voice.textContent = "stop voice";
    return client;
  }

  function stopVoice() {
    if (client) client.stop();
    client = null;
    els.voice.textContent = "start voice";
    els.conn.textContent = "voice offline";
    els.dot.className = "nyx-dot";
    els.talk.disabled = true;
  }

  els.voice.addEventListener("click", () => (client ? stopVoice() : startVoice().catch((err) => errorToast(err, "voice"))));
  const talkDown = () => client && client.pttDown();
  const talkUp = () => client && client.pttUp();
  els.talk.addEventListener("pointerdown", () => {
    if (client) client.setMode("ptt");
    talkDown();
  });
  els.talk.addEventListener("pointerup", talkUp);
  els.talk.addEventListener("pointerleave", talkUp);
  // mic while NYX speaks (shared with the live page)
  function setDuplex(mode, announce = false) {
    const next = DUPLEX_MODES.includes(mode) ? mode : "smart";
    if (els.duplex) els.duplex.value = next;
    storage.set("live:duplex", next);
    if (client) client.setDuplex(next);
    if (announce) addLine("sys", `mic while NYX speaks: ${DUPLEX_LABELS[next]}`);
  }
  if (els.duplex) {
    els.duplex.value = savedDuplex();
    els.duplex.addEventListener("change", () => setDuplex(els.duplex.value));
  }
  const unbindKeys = register("Immersive", [
    { keys: "escape", label: "stop NYX talking", action: () => client.interrupt(), when: () => !!client },
    { keys: "d", label: "mic while NYX speaks: talk over → ignore → headphones", action: () => setDuplex(DUPLEX_MODES[(DUPLEX_MODES.indexOf(els.duplex ? els.duplex.value : savedDuplex()) + 1) % DUPLEX_MODES.length], true) },
    { keys: "space", label: "hold to talk", action: () => {}, when: () => false },
  ]);
  const onKey = (event) => {
    if (event.code !== "Space" || !client || isTyping(event.target)) return;
    event.preventDefault();
    if (event.type === "keydown" && !event.repeat) {
      client.setMode("ptt");
      talkDown();
    } else if (event.type === "keyup") talkUp();
  };
  document.addEventListener("keydown", onKey);
  document.addEventListener("keyup", onKey);

  // ---------------------------------------------------------------- XR
  let xrSession = null;
  async function enterXR(mode) {
    try {
      await startVoice();
      if (client) client.setMode("ptt");
      const session = await navigator.xr.requestSession(mode, {
        optionalFeatures: ["local-floor", "bounded-floor", "hand-tracking", "layers"],
      });
      xrSession = session;
      const passthrough = mode === "immersive-ar";
      scene.background = passthrough ? null : background;
      scene.fog = passthrough ? null : new THREE.FogExp2(0x06080c, 0.045);
      floor.visible = !passthrough;
      stars.visible = !passthrough;
      session.addEventListener("end", () => {
        xrSession = null;
        scene.background = background;
        scene.fog = new THREE.FogExp2(0x06080c, 0.045);
        floor.visible = true;
        stars.visible = true;
        if (client) client.setMode(storage.get("live:mode", "vad"));
      });
      await renderer.xr.setSession(session);
    } catch (err) {
      errorToast(err, "could not start XR");
    }
  }
  if (navigator.xr && secure) {
    const [vr, ar] = await Promise.all([
      navigator.xr.isSessionSupported("immersive-vr").catch(() => false),
      navigator.xr.isSessionSupported("immersive-ar").catch(() => false),
    ]);
    els.vr.hidden = !vr;
    els.ar.hidden = !ar;
    els.support.textContent = vr || ar ? `WebXR: ${[vr ? "VR" : "", ar ? "passthrough" : ""].filter(Boolean).join(" + ")}` : "WebXR: no headset — desktop 3D";
    els.vr.addEventListener("click", () => enterXR("immersive-vr"));
    els.ar.addEventListener("click", () => enterXR("immersive-ar"));
  } else {
    els.support.textContent = secure ? "WebXR not available — desktop 3D" : "WebXR needs HTTPS";
  }

  // ------------------------------------------------------- interaction
  const raycaster = new THREE.Raycaster();
  const tempMatrix = new THREE.Matrix4();
  const controllers = [0, 1].map((index) => {
    const controller = renderer.xr.getController(index);
    const ray = new THREE.Line(
      new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(0, 0, 0), new THREE.Vector3(0, 0, -1)]),
      new THREE.LineBasicMaterial({ color: CYAN, transparent: true, opacity: 0.7 }),
    );
    ray.scale.z = 3;
    controller.add(ray);
    controller.userData.pressed = null;
    controller.addEventListener("selectstart", () => {
      const hit = intersect(controller);
      if (hit) controller.userData.pressed = hit;
      else {
        controller.userData.talking = true;
        talkDown();
      }
    });
    controller.addEventListener("selectend", () => {
      if (controller.userData.pressed) {
        const pressed = controller.userData.pressed;
        controller.userData.pressed = null;
        if (intersect(controller) === pressed) decide(pressed === acceptBtn.mesh);
      } else if (controller.userData.talking) {
        controller.userData.talking = false;
        talkUp();
      }
    });
    scene.add(controller);
    return controller;
  });

  function intersect(controller) {
    tempMatrix.identity().extractRotation(controller.matrixWorld);
    raycaster.ray.origin.setFromMatrixPosition(controller.matrixWorld);
    raycaster.ray.direction.set(0, 0, -1).applyMatrix4(tempMatrix);
    const hits = raycaster.intersectObjects(buttons.filter((b) => b.visible && actionGroup.visible), false);
    return hits.length ? hits[0].object : null;
  }

  function setHover(mesh, hover) {
    const data = mesh.userData.button;
    if (data.hover !== hover) {
      data.hover = hover;
      data.draw(hover);
    }
  }

  // desktop orbit + click
  let yaw = 0;
  let pitch = 0.05;
  let distance = 2.8;
  const target = new THREE.Vector3(0, 1.45, -1.2);
  let dragging = null;
  const pointer = new THREE.Vector2();
  const canvas = renderer.domElement;
  canvas.addEventListener("pointerdown", (event) => {
    dragging = { x: event.clientX, y: event.clientY, moved: false };
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener("pointermove", (event) => {
    const rect = canvas.getBoundingClientRect();
    pointer.set(((event.clientX - rect.left) / rect.width) * 2 - 1, -((event.clientY - rect.top) / rect.height) * 2 + 1);
    if (!dragging) return;
    const dx = event.clientX - dragging.x;
    const dy = event.clientY - dragging.y;
    if (Math.abs(dx) + Math.abs(dy) > 3) dragging.moved = true;
    yaw -= dx * 0.005;
    pitch = Math.max(-0.6, Math.min(0.8, pitch + dy * 0.004));
    dragging.x = event.clientX;
    dragging.y = event.clientY;
  });
  canvas.addEventListener("pointerup", () => {
    if (dragging && !dragging.moved) {
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObjects(buttons.filter((b) => b.visible && actionGroup.visible), false);
      if (hits.length) decide(hits[0].object === acceptBtn.mesh);
    }
    dragging = null;
  });
  canvas.addEventListener("wheel", (event) => {
    event.preventDefault();
    distance = Math.max(1.4, Math.min(7, distance + event.deltaY * 0.002));
  }, { passive: false });

  // video playback from the global player shows up on a virtual screen
  let videoTexture = null;
  const offPlayer = player.onChange((item) => {
    if (item && item.kind === "video" && player.media) {
      if (videoTexture) videoTexture.dispose();
      videoTexture = new THREE.VideoTexture(player.media);
      videoTexture.colorSpace = THREE.SRGBColorSpace;
      screen.material.map = videoTexture;
      screen.material.color.set(0xffffff);
      screen.material.needsUpdate = true;
      screen.visible = true;
    } else if (!item || item.kind !== "video") {
      screen.visible = false;
    }
  });

  function resize() {
    const rect = host.getBoundingClientRect();
    renderer.setSize(Math.max(1, rect.width), Math.max(1, rect.height), false);
    camera.aspect = Math.max(1, rect.width) / Math.max(1, rect.height);
    camera.updateProjectionMatrix();
  }
  const observer = new ResizeObserver(resize);
  observer.observe(host);
  resize();

  // ----------------------------------------------------------- render loop
  const color = new THREE.Color(BLUE);
  const targetColor = new THREE.Color(BLUE);
  let level = 0;
  let lastPanels = 0;
  const clock = new THREE.Clock();
  renderer.setAnimationLoop(() => {
    const t = clock.getElapsedTime();
    const levels = client ? client.levels() : { mic: 0, out: 0 };
    const raw = state === "speaking" ? levels.out : state === "hearing" || state === "listening" ? levels.mic : 0;
    level += (raw - level) * (raw > level ? 0.35 : 0.08);
    targetColor.setHex(STATE_HEX[state] || BLUE);
    color.lerp(targetColor, 0.08);
    coreMaterial.emissive.copy(color);
    coreMaterial.emissiveIntensity = 0.55 + level * 1.6;
    orbLight.color.copy(color);
    orbLight.intensity = 4 + level * 14;
    const positions = coreGeometry.attributes.position.array;
    const amp = 0.04 + level * 0.28;
    for (let i = 0; i < positions.length; i += 3) {
      const x = basePositions[i];
      const y = basePositions[i + 1];
      const z = basePositions[i + 2];
      const wave = Math.sin(x * 9 + t * 1.6) * 0.5 + Math.sin(y * 11 - t * 2.1) * 0.3 + Math.sin(z * 13 + t * 2.7) * 0.2;
      const scale = 1 + amp * wave;
      positions[i] = x * scale;
      positions[i + 1] = y * scale;
      positions[i + 2] = z * scale;
    }
    coreGeometry.attributes.position.needsUpdate = true;
    coreGeometry.computeVertexNormals();
    const spin = state === "thinking" ? 3 : 1;
    shell.rotation.y += 0.002 * spin;
    shell.rotation.x += 0.001 * spin;
    rings.forEach((ring, i) => {
      ring.rotation.z += (0.003 + i * 0.002) * spin * (i % 2 ? -1 : 1);
    });
    orb.position.y = 1.5 + Math.sin(t * 0.8) * 0.03;
    stars.rotation.y += 0.00015;

    if (!renderer.xr.isPresenting) {
      const cosPitch = Math.cos(pitch);
      camera.position.set(target.x + Math.sin(yaw) * distance * cosPitch, target.y + Math.sin(pitch) * distance, target.z + Math.cos(yaw) * distance * cosPitch);
      camera.lookAt(target);
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObjects(buttons.filter((b) => b.visible && actionGroup.visible), false);
      buttons.forEach((b) => setHover(b, hits.length > 0 && hits[0].object === b));
    } else {
      const hovered = new Set(controllers.map((c) => intersect(c)).filter(Boolean));
      buttons.forEach((b) => setHover(b, hovered.has(b)));
    }
    if (t - lastPanels > 0.1) {
      lastPanels = t;
      if (transcript.dirty) drawTranscript();
      if (card.dirty) drawCard();
      if (statusPanel.dirty || pending) drawStatus();
      if (actionPanel.dirty) drawAction();
    }
    renderer.render(scene, camera);
  });

  addLine("sys", "welcome to the immersive kernel. start voice and talk.");
  return () => {
    unbindKeys();
    renderer.setAnimationLoop(null);
    if (xrSession) xrSession.end().catch(() => null);
    stopVoice();
    if (actionStream) actionStream.close();
    offPlayer();
    observer.disconnect();
    document.removeEventListener("keydown", onKey);
    document.removeEventListener("keyup", onKey);
    renderer.dispose();
  };
}
