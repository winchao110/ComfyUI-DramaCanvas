import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

/**
 * 在 ComfyUI 顶栏加一颗「短剧画布」按钮，点开的是 ComfyUI 内部的一个浮动子窗口
 * （同源 iframe 指向 /drama/canvas），不再另开浏览器标签页。
 *
 * 为什么用 iframe 而不是侧栏 tab：
 *   画布本身要 1400px 以上的宽度才看得清整条管线，侧栏/底部面板都会把卡片压扁。
 *   iframe 同源（CSP 已允许 frame-src 'self'），画布代码一行不用改。
 *
 * 窗口能力：拖动标题栏移动、右下角改尺寸、双击标题栏最大化、右上角最大化/关闭，
 * 位置尺寸记在 localStorage；关闭时给 iframe 发 drama:pause 让它停掉轮询。
 */

const BTN_ID = "drama-canvas-btn";
const WIN_ID = "drama-win";
const LS_KEY = "drama.win.v2";   // 布局改版就升版本，旧坐标自动作废

/* ---------------- 窗口状态 ---------------- */

function readSt() {
  try {
    const s = JSON.parse(localStorage.getItem(LS_KEY) || "{}");
    if (typeof s.w === "number" && typeof s.h === "number") return s;
  } catch (e) {}
  return null;
}

function writeSt(s) {
  try { localStorage.setItem(LS_KEY, JSON.stringify(s)); } catch (e) {}
}

function clampBox(box) {
  const vw = window.innerWidth, vh = window.innerHeight;
  box.w = Math.max(560, Math.min(box.w, vw - 16));
  box.h = Math.max(380, Math.min(box.h, vh - 16));
  box.x = Math.max(4, Math.min(box.x, vw - 140));
  box.y = Math.max(4, Math.min(box.y, vh - 60));
  return box;
}

const TOP_SAFE = 86;   // ComfyUI 顶部工具栏的高度，窗口默认不要压住它

function defaultBox() {
  const vw = window.innerWidth, vh = window.innerHeight;
  const w = Math.min(1400, Math.max(760, vw - 140));
  const h = Math.min(900, Math.max(420, vh - TOP_SAFE - 40));
  const y = Math.max(TOP_SAFE, Math.round((vh - h) / 2));
  return { x: Math.round((vw - w) / 2), y, w, h, max: false };
}

/* ---------------- 窗口 DOM ---------------- */

let winEl = null;
let frame = null;
let box = null;

function styleWindow(el) {
  el.style.cssText = [
    "position:fixed", "z-index:99990",
    "display:flex", "flex-direction:column",
    "border-radius:16px", "overflow:hidden",
    "background:linear-gradient(180deg,#2a2a2a,#151515)",
    "border:1px solid #55554f",
    "box-shadow:0 0 0 1px rgba(0,0,0,.7),0 18px 40px rgba(0,0,0,.62),0 50px 110px -20px rgba(0,0,0,.9)",
    "font:12px/1.5 system-ui,'Segoe UI',sans-serif", "color:#dcdcd4",
  ].join(";");
}

function applyBox(el, b) {
  if (b.max) {
    el.style.left = "8px"; el.style.top = TOP_SAFE + "px";
    el.style.width = "calc(100vw - 16px)";
    el.style.height = "calc(100vh - " + (TOP_SAFE + 8) + "px)";
  } else {
    el.style.left = b.x + "px"; el.style.top = b.y + "px";
    el.style.width = b.w + "px"; el.style.height = b.h + "px";
  }
}

function buildWindow() {
  const el = document.createElement("div");
  el.id = WIN_ID;
  styleWindow(el);

  /* 标题栏 */
  const bar = document.createElement("div");
  bar.style.cssText = [
    "flex:0 0 auto", "height:42px", "display:flex", "align-items:center", "gap:10px",
    "padding:0 9px 0 13px", "cursor:move", "user-select:none",
    "background:linear-gradient(180deg,#42423d 0%,#33332f 55%,#26261f 100%)",
    "border-bottom:1px solid #121212",
    "box-shadow:inset 0 1px 0 rgba(255,255,255,.14)",
  ].join(";");

  const dot = document.createElement("span");
  dot.style.cssText = "width:8px;height:8px;border-radius:50%;background:#c9d94e;box-shadow:0 0 10px rgba(201,217,78,.9);flex:0 0 auto";
  bar.appendChild(dot);

  const title = document.createElement("span");
  title.textContent = "短剧画布";
  title.style.cssText = "font-size:13px;font-weight:650;letter-spacing:.02em;color:#f0f0e6";
  bar.appendChild(title);

  const sub = document.createElement("span");
  sub.className = "dw-sub";
  sub.textContent = "";
  sub.style.cssText = "font-size:11px;color:#8a8a7e;max-width:44%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap";
  bar.appendChild(sub);

  const sp = document.createElement("span");
  sp.style.cssText = "flex:1 1 auto";
  bar.appendChild(sp);

  const mkBtn = (txt, tip, fn) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = txt;
    b.title = tip;
    b.style.cssText = [
      "width:28px", "height:26px", "display:grid", "place-items:center",
      "border-radius:7px", "border:1px solid transparent",
      "background:transparent", "color:#b3b3a7", "font-size:13px",
      "cursor:pointer", "padding:0", "line-height:1",
    ].join(";");
    const danger = tip.indexOf("关闭") === 0;
    b.onmouseenter = () => {
      b.style.background = danger ? "#8c3232" : "#4a4a44";
      b.style.color = danger ? "#ffe9e9" : "#f2f2e8";
    };
    b.onmouseleave = () => { b.style.background = "transparent"; b.style.color = "#b3b3a7"; };
    b.onclick = (ev) => { ev.stopPropagation(); fn(); };
    bar.appendChild(b);
    return b;
  };

  mkBtn("⤢", "最大化 / 还原（双击标题栏同效）", () => toggleMax());
  mkBtn("✕", "关闭窗口（画布状态保留）", () => hideWindow());
  el.appendChild(bar);

  /* 内容区 */
  const body = document.createElement("div");
  body.style.cssText = "flex:1 1 auto;position:relative;background:#191919;min-height:0";
  const fr = document.createElement("iframe");
  fr.src = "/drama/canvas";
  fr.style.cssText = "position:absolute;inset:0;width:100%;height:100%;border:0;display:block;background:#191919";
  fr.setAttribute("allow", "clipboard-write");
  body.appendChild(fr);
  el.appendChild(body);
  frame = fr;

  /* 右下角改尺寸 */
  const rs = document.createElement("div");
  rs.style.cssText = [
    "position:absolute", "right:0", "bottom:0", "width:16px", "height:16px",
    "cursor:nwse-resize", "z-index:3",
    "background:linear-gradient(135deg,transparent 46%,#5a5a52 46%,#5a5a52 56%,transparent 56%,transparent 70%,#5a5a52 70%,#5a5a52 80%,transparent 80%)",
  ].join(";");
  el.appendChild(rs);

  /* ---- 拖动 ---- */
  let drag = null;
  bar.addEventListener("pointerdown", (e) => {
    if (e.target.closest("button")) return;
    drag = { mode: "move", px: e.clientX, py: e.clientY, x: box.x, y: box.y };
    bar.setPointerCapture(e.pointerId);
    e.preventDefault();
  });
  bar.addEventListener("dblclick", (e) => {
    if (e.target.closest("button")) return;
    toggleMax();
  });
  rs.addEventListener("pointerdown", (e) => {
    if (box.max) return;
    drag = { mode: "size", px: e.clientX, py: e.clientY, w: box.w, h: box.h };
    rs.setPointerCapture(e.pointerId);
    e.preventDefault();
  });
  const onMove = (e) => {
    if (!drag) return;
    if (drag.mode === "move") {
      box.x = drag.x + (e.clientX - drag.px);
      box.y = drag.y + (e.clientY - drag.py);
    } else {
      box.w = drag.w + (e.clientX - drag.px);
      box.h = drag.h + (e.clientY - drag.py);
    }
    clampBox(box);
    applyBox(el, box);
  };
  const onUp = () => {
    if (!drag) return;
    drag = null;
    writeSt(box);
  };
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
  window.addEventListener("pointercancel", onUp);

  /* 视口变化时别让窗口跑出去 */
  window.addEventListener("resize", () => {
    if (!winEl || winEl.style.display === "none") return;
    if (box.max) applyBox(el, box);
    else { clampBox(box); applyBox(el, box); }
  });

  return el;
}

function toggleMax() {
  if (!winEl) return;
  box.max = !box.max;
  applyBox(winEl, box);
  writeSt(box);
}

function markBtn(on) {
  const b = document.getElementById(BTN_ID);
  if (!b) return;
  b.dataset.on = on ? "1" : "0";
  b.style.background = on ? "linear-gradient(180deg,#3d5a94,#2b4270)" : "linear-gradient(180deg,#2b4a86,#223a6b)";
  b.style.borderColor = on ? "rgba(201,217,78,.6)" : "rgba(255,255,255,.16)";
  b.style.color = on ? "#f0f5da" : "#dce8ff";
}

function sendFrame(type) {
  try { frame && frame.contentWindow && frame.contentWindow.postMessage({ type }, "*"); } catch (e) {}
}

function showWindow() {
  if (!winEl) {
    box = clampBox(readSt() || defaultBox());
    winEl = buildWindow();
    document.body.appendChild(winEl);
    applyBox(winEl, box);
  }
  winEl.style.display = "flex";
  markBtn(true);
  sendFrame("drama:resume");
}

function hideWindow() {
  if (!winEl) return;
  winEl.style.display = "none";
  markBtn(false);
  sendFrame("drama:pause");
}

function toggleWindow() {
  if (winEl && winEl.style.display !== "none") hideWindow();
  else showWindow();
}

/* ---------------- 顶栏按钮 ---------------- */

function mountButton() {
  const old = document.getElementById(BTN_ID);
  if (old) return true;
  const btns = [...document.querySelectorAll("button")];
  const run = btns.find((b) => /^(运行|Run)$/.test((b.textContent || "").trim()) && b.offsetParent);
  if (!run || !run.parentElement) return false;

  const cs = getComputedStyle(run);
  const b = document.createElement("button");
  b.id = BTN_ID;
  b.type = "button";
  b.title = "在 ComfyUI 内打开短剧无限画布";
  b.dataset.on = "0";
  b.innerHTML = '<span style="font-size:14px">🎬</span><span>短剧画布</span>';
  b.style.cssText = [
    "display:inline-flex", "align-items:center", "gap:6px",
    "height:" + (cs.height === "auto" ? "32px" : cs.height),
    "padding:0 12px", "margin-right:6px",
    "border-radius:" + (cs.borderRadius || "8px"),
    "border:1px solid rgba(255,255,255,.16)",
    "background:linear-gradient(180deg,#2b4a86,#223a6b)",
    "color:#dce8ff", "font-size:12.5px", "font-weight:600",
    "cursor:pointer", "white-space:nowrap", "line-height:1",
  ].join(";");
  b.onmouseenter = () => { b.style.filter = "brightness(1.16)"; };
  b.onmouseleave = () => { b.style.filter = ""; };
  b.onclick = (e) => {
    e.preventDefault();
    e.stopPropagation();
    toggleWindow();
  };
  run.parentElement.insertBefore(b, run);
  console.log("[DramaCanvas] 顶栏按钮已挂载");
  return true;
}

app.registerExtension({
  name: "Drama.CanvasWindow",
  async setup() {
    if (!mountButton()) {
      let tries = 0;
      const t = setInterval(() => {
        if (mountButton() || ++tries > 60) clearInterval(t);
      }, 500);
    }
    /* 顶栏重渲染会把按钮冲掉，盯着补回来 */
    new MutationObserver(() => {
      if (!document.getElementById(BTN_ID)) mountButton();
    }).observe(document.body, { childList: true, subtree: true });

    /* 书签直达：http://127.0.0.1:8188/?drama=1 打开就带出子窗口 */
    setTimeout(() => {
      if (/[?&]drama=1/.test(location.search) || /drama-canvas/.test(location.hash)) {
        console.log("[DramaCanvas] 自动打开子窗口", location.href);
        showWindow();
      }
    }, 1500);

    /* agent / 技能改了项目（/drama/api/open、/api/new、/api/reload）→ 立刻让画布重读，
       不用等 iframe 里那 15 秒轮询 */
    api.addEventListener("drama_reload", () => {
      if (winEl && winEl.style.display !== "none") sendFrame("drama:resume");
    });
  },
});
