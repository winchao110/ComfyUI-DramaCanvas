/* ================== 工作流设置页 ==================
   照 E:\网盘会员最新版 的「工作流设置」做的：
     左边 = 工作流列表 + 上传 + 画布节点预览（能填、能跑）
     右边 = 节点图（点节点开浮窗勾参数）+ 完整节点列表
   （那版里的「ComfyUI 后端地址」一块按用户要求删了：插件本来就跑在 ComfyUI 里）

   数据仍是我们自己的 apis.json：expose = 已勾的，cand = 能勾没勾的。
   界面上给人选的「类型」是 ui 的那套（文本/多行/数字/滑块/下拉/图片/视频/音频/开关），
   存盘时再换算回运行层认的 type（text/enum/int/float/bool/image/images…），
   这样短剧和画布那边取值逻辑一点不用改。 */

const WF_TYPES = [
  { v: "text",     t: "文本" },
  { v: "textarea", t: "多行文本" },
  { v: "number",   t: "数字" },
  { v: "slider",   t: "滑块" },
  { v: "dropdown", t: "下拉框" },
  { v: "image",    t: "图片" },
  { v: "video",    t: "视频" },
  { v: "audio",    t: "音频" },
  { v: "boolean",  t: "开关" },
];
const WF_KIND = { t2i: "文生图", i2i: "图生图", video: "视频" };

const WF_LABELS = {
  text: "提示词文本", prompt: "提示词", positive: "正向条件", negative: "负向条件",
  seed: "随机种子", noise_seed: "噪声种子", steps: "采样步数", cfg: "CFG 引导系数",
  sampler_name: "采样方法", scheduler: "调度器", denoise: "重绘强度",
  width: "宽度", height: "高度", batch_size: "批量大小", megapixels: "百万像素",
  strength_model: "模型强度", strength_clip: "CLIP 强度", lora_name: "LoRA 模型",
  ckpt_name: "主模型", vae_name: "VAE 模型", clip_name: "CLIP 模型",
  clip_name1: "CLIP 模型 1", clip_name2: "CLIP 模型 2", unet_name: "UNet 模型",
  image: "图片", images: "图片", image_files: "图片（可多张）", audio: "音频",
  audio_files: "音频（可多条）", mask: "蒙版", value: "数值", string: "字符串",
  strength: "强度", guidance: "引导系数", aspect_ratio: "画幅比例",
  resolution: "分辨率", fps: "帧率", filename_prefix: "文件名前缀",
  upscale_method: "放大方式", crop: "裁剪方式", task_type: "任务类型", device: "设备",
  type: "类型", format: "格式", codec: "编码",
};

/* 节点分类：给节点图上色用（跟参考页一样的思路，只是换成暗色） */
function wfCat(ct){
  const s = String(ct || "");
  if (/Save|Preview/i.test(s)) return "output";
  if (/Sampler|Scheduler|Guider|Sigma|Noise|CFG/i.test(s)) return "sampler";
  if (/Lora|LoRA/.test(s)) return "lora";
  if (/VAEDecode|VAEEncode|EmptyLatent|Latent/i.test(s)) return "latent";
  if (/LoadImage|LoadAudio|MultiImage|MultiAudio/.test(s)) return "image";
  if (/Loader|Checkpoint|UNET|CLIP|VAE|LoaderSimple/i.test(s)) return "loader";
  if (/Text|Prompt|String|Conditioning/i.test(s)) return "prompt";
  return "misc";
}
function wfIcon(ct){
  const c = wfCat(ct);
  return { output: "◉", sampler: "⚙", lora: "⚡", latent: "▦", image: "🖼",
           loader: "📦", prompt: "✎", misc: "◆" }[c] || "◆";
}
function wfNum(id){ const n = parseFloat(id); return isNaN(n) ? 9999 : n; }
function wfCut(s, n){
  s = String(s == null ? "" : s);
  return s.length > n ? s.slice(0, n) + "…" : s;
}
function wfGuessType(v){
  if (typeof v === "boolean") return "bool";
  if (typeof v === "number") return Number.isInteger(v) ? "int" : "float";
  return "text";
}

let WF = null, WF_POPUP = null, WF_DRAG = null, WF_MOVED = false;

function wfState(){
  if (!WF){
    WF = { id: "", name: "", kind: "t2i", workflow: null, fields: [], bind: {},
           builtin: false, sel: "", tab: "graph", view: { k: 1, x: 0, y: 0 },
           vals: {}, media: {}, result: null, pan: null, layout: null };
  }
  return WF;
}

/* ---------------- 页面骨架 ---------------- */
function wfEnsurePage(){
  if ($("#wfpage")) return;
  const d = document.createElement("div");
  d.id = "wfpage";
  d.innerHTML = `<div class="wfs">
      <header class="wfs-head">
        <div>
          <h1 class="h1">工作流设置</h1>
          <div class="h2">选择本地 ComfyUI 工作流，配置可暴露到画布的输入参数。</div>
        </div>
        <div class="st" id="wfSt"></div>
        <button class="wbtn" id="wfClose" style="align-self:center">关闭</button>
      </header>
      <div class="wfs-grid">
        <aside class="wfs-side">
          <section class="sc">
            <div class="sct">工作流列表</div>
            <div class="wflist" id="wfList"></div>
            <button class="upbtn" id="wfUp">↑ 上传工作流</button>
            <input type="file" id="wfFile" accept=".json,application/json" style="display:none">
          </section>
          <section class="sc">
            <div class="sct">画布节点预览<em>实时</em></div>
            <div class="scd">这个工作流在画布 Comfy 节点上显示出的控件，可直接填写并点「运行测试」。</div>
            <div id="wfPrev"></div>
          </section>
        </aside>
        <main class="wfs-main" id="wfMain"></main>
      </div>
    </div>`;
  document.body.appendChild(d);
  $("#wfClose").onclick = wfClose;
  $("#wfUp").onclick = () => { const f = $("#wfFile"); if (f) f.click(); };
  $("#wfFile").onchange = (ev) => {
    const f = ev.target.files && ev.target.files[0];
    ev.target.value = "";
    if (f) wfUploadFile(f).catch(e => toast(String(e.message || e), true));
  };
}

function wfClose(){
  const p = $("#wfpage");
  if (p) p.classList.remove("show");
  document.body.style.overflow = "";
  WF_POPUP = null;
}

function wfStatus(t, bad){
  const el = $("#wfSt");
  if (!el) return;
  el.textContent = t || "";
  el.classList.toggle("bad", !!bad);
}

/* ---------------- 入口：打开设置页 ---------------- */
async function apiEditor(kind, id){
  wfEnsurePage();
  const p = $("#wfpage");
  p.classList.add("show");
  document.body.style.overflow = "hidden";
  wfState();
  wfStatus("读取中…");
  try {
    if (!APIS || !(APIS.apis || []).length) APIS = await jget("/drama/api/apis");
    wfRenderList();
    if (id) await wfSelect(id);
    else {
      Object.assign(WF, { id: "", name: "", kind: kind || "t2i", workflow: null,
                          fields: [], bind: {}, builtin: false, sel: "", tab: "graph",
                          vals: {}, media: {}, result: null });
      wfRenderAll();
      wfStatus("从左边选一套，或上传一份工作流");
    }
  } catch(e){
    wfStatus("读不到工作流列表：" + (e.message || e), true);
  }
}

async function wfSelect(id){
  wfStatus("载入中…");
  try {
    const r = await jget("/drama/api/apis?id=" + encodeURIComponent(id));
    if (!r.api) throw new Error("没有这套 API");
    wfLoadApi(r.api);
    wfRenderAll();
    wfStatus("");
    wfPrimeSchema();
  } catch(e){
    wfStatus("打开失败：" + (e.message || e), true);
  }
}

function wfLoadApi(a){
  Object.assign(WF, {
    id: a.id, name: a.name, kind: a.kind,
    workflow: JSON.parse(JSON.stringify(a.workflow || {})),
    bind: a.bind || {}, builtin: !!a.builtin,
    sel: "", tab: "graph", vals: {}, media: {}, result: null, layout: null,
  });
  WF.view = { k: 1, x: 0, y: 0 };
  WF.fields = wfBuildFields(a);
}

/* ---------------- expose/cand/工作流 → 字段表 ---------------- */
function wfBuildFields(a){
  const wf = WF.workflow || {}, out = [], seen = new Set();
  const add = (e, on) => {
    const key = String((e && e.key) || "");
    if (!key || seen.has(key)) return;
    seen.add(key);
    const parts = key.split(":");
    const nid = String(e.node || parts[0] || ""), inp = e.input || parts[1] || "";
    const raw = ((wf[nid] || {}).inputs || {})[inp];
    out.push(wfMakeField(nid, inp, key, raw, e, on));
  };
  for (const e of (a.expose || [])) add(e, e.on !== false);
  for (const c of (a.cand || [])) add(c, false);
  for (const nid of Object.keys(wf)){
    const ins = (wf[nid] || {}).inputs || {};
    for (const k in ins){
      const v = ins[k], key = nid + ":" + k;
      if (seen.has(key)) continue;
      if (Array.isArray(v) || (v !== null && typeof v === "object")) continue;
      seen.add(key);
      out.push(wfMakeField(nid, k, key, v, null, false));
    }
  }
  return out;
}

function wfMakeField(nid, inp, key, raw, item, on){
  const type = (item && item.type) || wfGuessType(raw);
  const num = typeof raw === "number" ? raw : parseFloat(raw);
  const finite = isFinite(num);
  return {
    id: "w" + Math.random().toString(36).slice(2, 8),
    key, node: String(nid), input: inp, type,
    ui: wfPickUi(item, raw, inp, type),
    name: (item && (item.label || item.name)) || (WF_LABELS[inp] || inp),
    value: raw,
    on: !!on,
    options: (item && Array.isArray(item.options)) ? item.options.slice() : [],
    min: (item && item.min != null) ? item.min : (finite ? 0 : null),
    max: (item && item.max != null) ? item.max : (finite ? Math.max(num * 2, 10) : null),
    step: (item && item.step != null) ? item.step : (Number.isInteger(num) ? 1 : 0.1),
    random: !!(item && item.random),
  };
}

function wfPickUi(item, raw, inp, type){
  if (item && item.ui && WF_TYPES.some(t => t.v === item.ui)) return item.ui;
  if (type === "enum") return "dropdown";
  if (type === "bool") return "boolean";
  if (type === "image" || type === "images") return "image";
  if (type === "audio" || type === "audios") return "audio";
  if (type === "video" || type === "videos") return "video";
  if (type === "int" || type === "float")
    return /cfg|denoise|strength|guidance|rate/i.test(inp) ? "slider" : "number";
  const s = typeof raw === "string" ? raw : "";
  if (/prompt|text|描述|提示/i.test(inp) || s.length > 80) return "textarea";
  return "text";
}

/* ui 类型 → 运行层认的 type（短剧/画布那边照旧吃这套） */
function wfRType(f){
  switch (f.ui){
    case "number":
    case "slider": {
      const st = Number(f.step);
      return (st && st < 1) || f.type === "float" ? "float" : "int";
    }
    case "dropdown": return "enum";
    case "boolean": return "bool";
    case "image": return f.type === "images" ? "images" : "image";
    case "audio": return f.type === "audios" ? "audios" : "audio";
    case "video": return f.type === "videos" ? "videos" : "video";
    default: return "text";
  }
}

function wfFieldFor(node, input){
  return WF.fields.find(f => f.node === String(node) && f.input === input);
}
function wfFieldByKey(key){ return WF.fields.find(f => f.key === key); }

/* 类型/下拉全表：工作流 JSON 里只有当前值，从 object_info 补一遍 */
let WF_SCHEMA_SIG = "";
async function wfPrimeSchema(){
  if (!WF || !WF.workflow) return;
  const sig = Object.keys(WF.workflow).sort()
    .map(id => id + "=" + String((WF.workflow[id] || {}).class_type || "")).join("|");
  if (sig === WF_SCHEMA_SIG) return;
  WF_SCHEMA_SIG = sig;
  try {
    const r = await jpost("/drama/api/apis/schema", { workflow: WF.workflow });
    const map = (r && r.schema) || {};
    let n = 0;
    for (const f of WF.fields){
      const sp = map[f.key];
      if (!sp) continue;
      if (sp.type === "enum" && sp.options && sp.options.length){
        f.type = "enum";
        if (!f.options.length) f.options = sp.options.slice();
        if (f.ui === "text" || f.ui === "number") f.ui = "dropdown";
      } else if (sp.type){
        if (f.type !== "images" && f.type !== "audios" && f.type !== "videos") f.type = sp.type;
      }
      if (sp.min != null) f.min = sp.min;
      if (sp.max != null) f.max = sp.max;
      if (sp.step != null) f.step = sp.step;
      n++;
    }
    if (n){
      wfRenderMain();
      if (WF.tab === "canvas") wfRenderCanvas();
      else wfRenderGraph();
      wfRenderPreview();
      wfRenderNlist();
    }
  } catch(e){ /* 拿不到就按值猜，不影响用 */ }
}

/* ---------------- 左侧工作流列表 ---------------- */
function wfRenderList(){
  const box = $("#wfList");
  if (!box) return;
  const list = (APIS && APIS.apis) || [];
  box.innerHTML = list.length ? list.map(a => `
    <button class="wfcard${a.id === WF.id ? " on" : ""}" data-id="${esc(a.id)}">
      <span class="ic">${a.builtin ? "▤" : "▦"}</span>
      <span class="txt">
        <div class="nm">${esc(a.name)}</div>
        <div class="mt">${(a.expose || []).length} 个字段 · ${a.nodes || 0} 节点 · ${WF_KIND[a.kind] || a.kind}</div>
      </span>
      ${a.builtin ? '<span class="bd">内置</span>' : ""}
    </button>`).join("")
    : `<div class="scd">还没有工作流。点下面「上传工作流」，选 ComfyUI「导出（API）」的 JSON。</div>`;
  box.querySelectorAll(".wfcard").forEach(el => {
    el.onclick = () => wfSelect(el.dataset.id);
  });
}

/* ---------------- 右侧主体 ---------------- */
function wfRenderAll(){
  wfRenderList();
  wfRenderMain();
  wfRenderPreview();
  wfRenderNlist();
}

function wfRenderMain(){
  const m = $("#wfMain");
  if (!m) return;
  if (!WF.workflow || !Object.keys(WF.workflow).length){
    m.innerHTML = `<section class="wcard">
      <div class="empty">还没有选工作流。<br>
        左边点一套，或点「上传工作流」把 ComfyUI 里「导出（API）」得到的 JSON 传进来。</div>
    </section>`;
    return;
  }
  const nNodes = Object.keys(WF.workflow).length;
  const nOn = WF.fields.filter(f => f.on).length;
  m.innerHTML = `<section class="wcard">
    <div class="whead">
      <div style="min-width:0;flex:1">
        <input class="wname" id="wfName" value="${esc(WF.name)}" placeholder="工作流名称">
        <div class="wsub">${nNodes} 个节点 · 已暴露 <b style="color:#fff">${nOn}</b> 个字段${
          WF.builtin ? " · 内置（改了保存会变成自定义）" : ""}</div>
      </div>
      <div class="wact">
        <button class="wbtn dan" id="wfDel"${WF.builtin ? " disabled title=\"内置的删不掉\"" : ""}>删除</button>
        <button class="wbtn pri" id="wfSave">保存配置</button>
      </div>
    </div>
    <div class="wtabs">
      <button id="wfTabG">工作流</button>
      <button id="wfTabC">测试画布</button>
    </div>
    <div class="gwrap" id="gWrap">
      <svg id="gSvg"></svg>
      <div class="gctl">
        <button id="gOut" title="缩小">−</button>
        <span class="pct" id="gPct">100%</span>
        <button id="gIn" title="放大">+</button>
        <button id="gFit" title="适应窗口">⤢</button>
      </div>
      <div class="pback" id="pBack" style="display:none"></div>
      <div class="ppanel" id="pPanel" style="display:none"></div>
    </div>
    <div id="wfCanvasHost" style="display:none"></div>
  </section>
  <button class="ntog" id="wfNtog">≡ 显示完整节点列表</button>
  <div class="nlist" id="wfNlist" style="display:none"></div>`;

  const nm = $("#wfName");
  if (nm) nm.oninput = () => { WF.name = nm.value; wfRenderList(); };
  const sv = $("#wfSave");
  if (sv) sv.onclick = () => wfSave().catch(e => toast(String(e.message || e), true));
  const dl = $("#wfDel");
  if (dl) dl.onclick = () => wfDelete().catch(e => toast(String(e.message || e), true));
  $("#wfTabG").onclick = () => wfSetTab("graph");
  $("#wfTabC").onclick = () => wfSetTab("canvas");

  const nt = $("#wfNtog");
  nt.onclick = () => {
    const l = $("#wfNlist");
    const hid = l.style.display === "none";
    l.style.display = hid ? "flex" : "none";
    nt.textContent = hid ? "≡ 隐藏完整节点列表" : "≡ 显示完整节点列表";
    if (hid) wfRenderNlist();
  };
  const go = $("#gOut"), gi = $("#gIn"), gf = $("#gFit");
  if (go) go.onclick = () => wfZoom(1 / 1.2);
  if (gi) gi.onclick = () => wfZoom(1.2);
  if (gf) gf.onclick = () => wfFit();
  wfBindGraph();
  wfSetTab(WF.tab || "graph");
}

function wfSetTab(tab, noRender){
  WF.tab = tab === "canvas" ? "canvas" : "graph";
  const g = $("#wfTabG"), c = $("#wfTabC");
  if (g) g.classList.toggle("on", WF.tab === "graph");
  if (c) c.classList.toggle("on", WF.tab === "canvas");
  const wrap = $("#gWrap"), host = $("#wfCanvasHost"), nt = $("#wfNtog");
  if (wrap) wrap.style.display = WF.tab === "canvas" ? "none" : "";
  if (nt) nt.style.display = WF.tab === "canvas" ? "none" : "";
  if (host) host.style.display = WF.tab === "canvas" ? "" : "none";
  if (noRender) return;
  if (WF.tab === "canvas") wfRenderCanvas();
  else { wfRenderGraph(); wfFit(); }
}

/* ---------------- 节点图 ---------------- */
const WF_NW = 152, WF_NH = 52, WF_GX = 56, WF_GY = 14;

function wfLayout(pw, ph){
  const wf = WF.workflow || {}, ids = Object.keys(wf);
  const parents = {}, kids = {}, edges = [];
  ids.forEach(id => { parents[id] = []; kids[id] = []; });
  for (const id of ids){
    const ins = (wf[id] || {}).inputs || {};
    for (const k in ins){
      const v = ins[k];
      if (!Array.isArray(v) || v.length < 2) continue;
      const p = String(v[0]);
      if (!wf[p] || p === id) continue;
      edges.push({ a: p, b: id });
      if (parents[id].indexOf(p) < 0) parents[id].push(p);
      if (kids[p].indexOf(id) < 0) kids[p].push(id);
    }
  }
  /* 从末端往回深搜，先父后子：一条链上的步骤在网格里挨着，线就短；
     并列的加载器会贴着自己的消费者 —— 按「层=一列」排 26 个节点会拉成三千像素窄带 */
  const order = [], seen = new Set();
  const dfs = (id) => {
    if (seen.has(id)) return;
    seen.add(id);
    for (const p of parents[id]) dfs(p);
    order.push(id);
  };
  ids.filter(id => !kids[id].length).sort((a, b) => wfNum(b) - wfNum(a)).forEach(dfs);
  ids.slice().sort((a, b) => wfNum(a) - wfNum(b)).forEach(dfs);

  const n = Math.max(1, order.length);
  const ar = (pw && ph) ? Math.max(0.6, pw / ph) : 1.5;
  let cols = Math.round(Math.sqrt(n * ar * (WF_NH + WF_GY) / (WF_NW + WF_GX)));
  cols = Math.max(2, Math.min(6, cols || 2));
  cols = Math.min(cols, n);
  const rows = Math.ceil(n / cols), pos = {};
  order.forEach((id, i) => {
    const r = Math.floor(i / cols);
    const c = (r % 2 === 0) ? (i % cols) : (cols - 1 - (i % cols));
    pos[id] = { x: 18 + c * (WF_NW + WF_GX), y: 18 + r * (WF_NH + WF_GY) };
  });
  return { ids: order, edges, pos,
           w: cols * (WF_NW + WF_GX) - WF_GX + 36,
           h: rows * (WF_NH + WF_GY) - WF_GY + 36 };
}

function wfRenderGraph(){
  const svg = $("#gSvg"), wrap = $("#gWrap");
  if (!svg || !WF.workflow) return;
  const r = wrap.getBoundingClientRect();
  const L = wfLayout(r.width, r.height);
  WF.layout = L;
  const used = {};
  for (const f of WF.fields) if (f.on) used[f.node] = (used[f.node] || 0) + 1;

  const paths = L.edges.map(e => {
    const a = L.pos[e.a], b = L.pos[e.b];
    if (!a || !b) return "";
    const ax = a.x + WF_NW / 2, ay = a.y + WF_NH / 2;
    const bx = b.x + WF_NW / 2, by = b.y + WF_NH / 2;
    let d;
    if (Math.abs(bx - ax) >= WF_NW * 0.75){
      const rt = bx > ax;
      const x1 = rt ? a.x + WF_NW : a.x, x2 = rt ? b.x : b.x + WF_NW;
      const dx = Math.max(22, Math.abs(x2 - x1) * 0.45) * (rt ? 1 : -1);
      d = "M" + x1 + "," + ay + " C" + (x1 + dx) + "," + ay + " " +
          (x2 - dx) + "," + by + " " + x2 + "," + by;
    } else {
      const dn = by > ay;
      const y1 = dn ? a.y + WF_NH : a.y, y2 = dn ? b.y : b.y + WF_NH;
      const dy = Math.max(16, Math.abs(y2 - y1) * 0.5) * (dn ? 1 : -1);
      d = "M" + ax + "," + y1 + " C" + ax + "," + (y1 + dy) + " " +
          bx + "," + (y2 - dy) + " " + bx + "," + y2;
    }
    return '<path class="gedge" data-b="' + esc(e.b) + '" d="' + d + '"/>';
  }).join("");

  const nodes = L.ids.map(id => {
    const n = WF.workflow[id] || {}, p = L.pos[id];
    const ct = String(n.class_type || "");
    const lab = String((n._meta || {}).title || ct || id);
    const u = used[id] || 0;
    return '<g class="gnode c-' + wfCat(ct) + (u ? " has-used" : "") +
        (id === WF.sel ? " sel" : "") + '" data-nid="' + esc(id) + '"' +
        ' transform="translate(' + p.x + ',' + p.y + ')">' +
      '<rect width="' + WF_NW + '" height="' + WF_NH + '" rx="9"></rect>' +
      '<text class="i" x="10" y="21">' + wfIcon(ct) + '</text>' +
      '<text class="t" x="28" y="20">' + esc(wfCut(lab, 12)) + '</text>' +
      '<text class="s" x="28" y="35">' + esc(wfCut(ct, 18)) + '</text>' +
      '<text class="n" x="' + (WF_NW - 8) + '" y="20" text-anchor="end">#' + esc(id) + '</text>' +
      (u ? '<text class="b" x="' + (WF_NW - 8) + '" y="43" text-anchor="end">用 ' + u + '</text>' : "") +
      '</g>';
  }).join("");

  svg.setAttribute("viewBox", "0 0 " + Math.max(1, r.width) + " " + Math.max(1, r.height));
  svg.innerHTML = '<g id="gView" transform="translate(' + WF.view.x + ',' + WF.view.y +
    ') scale(' + WF.view.k + ')">' + paths + nodes + '</g>';
  const pct = $("#gPct");
  if (pct) pct.textContent = Math.round(WF.view.k * 100) + "%";
}

function wfApplyView(){
  const g = $("#gView");
  if (g) g.setAttribute("transform",
    "translate(" + WF.view.x + "," + WF.view.y + ") scale(" + WF.view.k + ")");
  const pct = $("#gPct");
  if (pct) pct.textContent = Math.round(WF.view.k * 100) + "%";
}

function wfFit(){
  const wrap = $("#gWrap"), L = WF.layout;
  if (!wrap || !L) return;
  const r = wrap.getBoundingClientRect();
  if (!r.width || !r.height) return;
  const k = Math.max(0.28, Math.min(1.25,
    Math.min((r.width - 44) / L.w, (r.height - 44) / L.h)));
  WF.view = { k, x: Math.round((r.width - L.w * k) / 2), y: Math.round((r.height - L.h * k) / 2) };
  wfApplyView();
}

function wfZoom(f, ev){
  const wrap = $("#gWrap");
  if (!wrap) return;
  const k2 = Math.max(0.25, Math.min(2.2, WF.view.k * f));
  if (k2 === WF.view.k) return;
  const r = wrap.getBoundingClientRect();
  const cx = ev ? ev.clientX - r.left : r.width / 2;
  const cy = ev ? ev.clientY - r.top : r.height / 2;
  WF.view.x = cx - (cx - WF.view.x) * (k2 / WF.view.k);
  WF.view.y = cy - (cy - WF.view.y) * (k2 / WF.view.k);
  WF.view.k = k2;
  wfApplyView();
}

function wfBindGraph(){
  const wrap = $("#gWrap"), svg = $("#gSvg");
  if (!wrap || !svg || wrap.dataset.bound) return;
  wrap.dataset.bound = "1";
  wrap.addEventListener("wheel", (e) => {
    if (e.target.closest(".ppanel")) return;
    e.preventDefault();
    wfZoom(e.deltaY < 0 ? 1.12 : 1 / 1.12, e);
  }, { passive: false });
  wrap.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || e.target.closest(".gnode") || e.target.closest(".ppanel")) return;
    WF_MOVED = false;
    WF_DRAG = { sx: e.clientX, sy: e.clientY, ox: WF.view.x, oy: WF.view.y };
    wrap.classList.add("drag");
  });
  document.addEventListener("mousemove", (e) => {
    if (!WF_DRAG) return;
    const dx = e.clientX - WF_DRAG.sx, dy = e.clientY - WF_DRAG.sy;
    if (Math.abs(dx) + Math.abs(dy) > 3) WF_MOVED = true;
    WF.view.x = WF_DRAG.ox + dx;
    WF.view.y = WF_DRAG.oy + dy;
    wfApplyView();
  });
  document.addEventListener("mouseup", () => {
    if (!WF_DRAG) return;
    WF_DRAG = null;
    const w = $("#gWrap");
    if (w) w.classList.remove("drag");
  });
  svg.addEventListener("click", (e) => {
    if (WF_MOVED) return;
    const g = e.target.closest(".gnode");
    if (g) wfOpenNode(g.dataset.nid, g);
  });
}

/* ---------------- 节点浮窗：勾参数 / 改类型 / 编下拉项 ---------------- */
function wfOpenNode(nid, gEl){
  const wrap = $("#gWrap"), panel = $("#pPanel"), back = $("#pBack");
  if (!wrap || !panel || !WF.workflow) return;
  const node = WF.workflow[nid];
  if (!node) return;
  WF_POPUP = nid;
  WF.sel = nid;
  wrap.querySelectorAll(".gnode").forEach(g => g.classList.toggle("sel", g.dataset.nid === nid));
  wrap.querySelectorAll(".gedge").forEach(p => p.classList.toggle("hot", p.dataset.b === nid));
  const ct = String(node.class_type || "");
  const lab = String((node._meta || {}).title || ct || nid);
  const keys = Object.keys(node.inputs || {}).filter(k => {
    const v = node.inputs[k];
    return !Array.isArray(v) && (v === null || typeof v !== "object");
  });
  const links = Object.keys(node.inputs || {}).filter(k => Array.isArray(node.inputs[k]));
  panel.innerHTML =
    '<div class="pphead"><span class="ic">' + wfIcon(ct) + '</span>' +
      '<div class="txt"><div class="tt">' + esc(lab) + '</div>' +
        '<div class="sb">' + esc(wfCut(ct, 32)) + ' · #' + esc(nid) +
        ' · ' + keys.length + ' 个可设参数</div></div>' +
      '<button class="x" id="ppClose">✕</button></div>' +
    '<div class="ppbody" id="ppBody">' +
      (keys.length ? keys.map(k => wfRow(wfFieldFor(nid, k), node.inputs[k])).join("")
        : '<div class="scd" style="text-align:center;padding:18px">这个节点没有可设参数（输入都是连线进来的）</div>') +
      (links.length ? '<div class="scd" style="padding:2px 4px 6px">连线进来的：' +
        links.map(k => esc(k) + ' ← #' + esc(String(node.inputs[k][0]))).join("、") + '</div>' : "") +
    '</div>';
  const pb = $("#pBack") || back;
  pb.style.display = "block";
  panel.style.display = "flex";
  panel.style.maxHeight = Math.min(wrap.clientHeight - 20, 560) + "px";

  /* 贴着节点放：右边放不下就放左边，上下超了就夹回来 */
  const wr = wrap.getBoundingClientRect();
  const gr = (gEl || {}).getBoundingClientRect ? gEl.getBoundingClientRect() : wr;
  const PW = 400, PH = Math.min(wrap.clientHeight - 20, 560);
  let left = gr.right - wr.left + 12;
  if (left + PW > wr.width - 6) left = gr.left - wr.left - PW - 12;
  if (left < 6) left = Math.max(6, Math.min(wr.width - PW - 6, (wr.width - PW) / 2));
  let top = gr.top - wr.top;
  if (top + PH > wr.height - 6) top = Math.max(6, wr.height - PH - 6);
  if (top < 6) top = 6;
  panel.style.left = Math.round(left) + "px";
  panel.style.top = Math.round(top) + "px";
  panel.onwheel = (e) => e.stopPropagation();

  $("#ppClose").onclick = wfCloseNode;
  pb.onclick = wfCloseNode;
  wfBindRows(panel);
}

function wfCloseNode(){
  WF_POPUP = null;
  const panel = $("#pPanel"), back = $("#pBack");
  if (panel) panel.style.display = "none";
  if (back) back.style.display = "none";
  const wrap = $("#gWrap");
  if (wrap) wrap.querySelectorAll(".gnode").forEach(g => g.classList.remove("sel"));
}

/* 一行参数：勾选 + 名字 + 类型 + 额外设置（min/max/step/下拉项） */
function wfRow(f, raw){
  if (!f) return "";
  const ex = f.ui === "number" || f.ui === "slider" || f.ui === "dropdown";
  const vs = raw == null ? "" : String(raw);
  const friendly = WF_LABELS[f.input] || f.input;
  const showOrig = friendly !== f.input;
  return '<div class="irow' + (f.on ? " on" : "") + (ex ? " ex" : "") + '" data-fid="' + f.id + '">' +
    '<div class="ick' + (f.on ? " on" : "") + '" data-act="tog">' + (f.on ? "✓" : "") + '</div>' +
    '<div class="iinfo"><div class="ikey">' + esc(friendly) +
      (showOrig ? ' <span style="font-size:9.5px;color:#6f7a8e">' + esc(f.input) + '</span>' : '') +
      '</div><div class="ival" title="' + esc(vs) + '">默认 ' + esc(wfCut(vs, 44)) + '</div></div>' +
    '<input type="text" data-act="name" placeholder="显示名" value="' +
      esc(f.on ? f.name : friendly) + '"' + (f.on ? "" : " disabled") + '>' +
    '<select data-act="ui"' + (f.on ? "" : " disabled") + '>' +
      WF_TYPES.map(t => '<option value="' + t.v + '"' +
        (f.ui === t.v ? " selected" : "") + '>' + t.t + '</option>').join("") +
    '</select>' +
    '<div class="iwrap">' + wfExtras(f) + '</div></div>';
}

function wfExtras(f){
  if (f.ui === "number" || f.ui === "slider"){
    const rnd = f.ui === "number"
      ? '<label class="pair"><input type="checkbox" data-act="rnd"' +
        (f.random ? " checked" : "") + ' style="width:13px;height:13px"> 随机数</label>' : "";
    return '<label class="pair">min<input type="number" data-act="min" value="' +
        (f.min == null ? "" : f.min) + '"' + (f.on ? "" : " disabled") + '"></label>' +
      '<label class="pair">max<input type="number" data-act="max" value="' +
        (f.max == null ? "" : f.max) + '"' + (f.on ? "" : " disabled") + '"></label>' +
      '<label class="pair">step<input type="number" data-act="step" value="' +
        (f.step == null ? "" : f.step) + '"' + (f.on ? "" : " disabled") + '"></label>' +
      '<label class="pair">默认<input type="number" data-act="def" value="' +
        (f.value == null ? "" : f.value) + '"' + (f.on ? "" : " disabled") + '"></label>' + rnd;
  }
  if (f.ui === "dropdown"){
    const opts = f.options || [];
    return '<div style="width:100%;display:flex;flex-direction:column;gap:6px">' +
      '<div class="spill2">下拉选项 · 整份列表都在这儿（点勾后画布上就是下拉，不用手敲）</div>' +
      opts.map((o, i) =>
        '<div class="optrow"><span class="ix">' + (i + 1) + '</span>' +
          '<input type="text" data-opt="' + i + '" value="' + esc(o) + '">' +
          '<span class="spill' + (String(o).trim() !== "" && !isNaN(Number(o)) ? " num" : "") + '">' +
            (String(o).trim() !== "" && !isNaN(Number(o)) ? "数字" : "文本") + '</span>' +
          '<button class="minibtn" type="button" data-optdel="' + i + '">✕</button></div>').join("") +
      '<button class="optadd" type="button" data-optadd="1">+ 添加选项</button></div>';
  }
  return "";
}

function wfBindRows(root){
  if (!root) return;
  root.querySelectorAll(".irow").forEach(row => {
    const fid = row.dataset.fid;
    const fd = WF.fields.find(x => x.id === fid);
    if (!fd) return;
    const tog = row.querySelector('[data-act="tog"]');
    if (tog) tog.onclick = (e) => {
      e.stopPropagation();
      fd.on = !fd.on;
      if (fd.on && !fd.name) fd.name = WF_LABELS[fd.input] || fd.input;
      wfAfterFieldChange(fd);
    };
    const nm = row.querySelector('[data-act="name"]');
    if (nm) nm.oninput = () => { fd.name = nm.value; };
    const ui = row.querySelector('[data-act="ui"]');
    if (ui) ui.onchange = () => {
      fd.ui = ui.value;
      if (fd.ui === "dropdown" && !fd.options.length)
        fd.options = [String(fd.value == null ? "" : fd.value)];
      if ((fd.ui === "number" || fd.ui === "slider") && fd.min == null){
        const n = Number(fd.value);
        fd.min = isFinite(n) ? 0 : null;
        fd.max = isFinite(n) ? Math.max(n * 2, 10) : null;
        fd.step = Number.isInteger(n) ? 1 : 0.1;
      }
      wfAfterFieldChange(fd, true);
    };
    ["min", "max", "step", "def"].forEach(k => {
      const el = row.querySelector('[data-act="' + k + '"]');
      if (!el) return;
      el.oninput = () => {
        const v = el.value === "" ? null : Number(el.value);
        if (k === "def") fd.value = v; else fd[k] = v;
        wfRenderPreview();
      };
    });
    const rnd = row.querySelector('[data-act="rnd"]');
    if (rnd) rnd.onchange = () => { fd.random = rnd.checked; };
    row.querySelectorAll("[data-opt]").forEach(inp => {
      inp.oninput = () => {
        const i = Number(inp.dataset.opt);
        fd.options[i] = inp.value;
        const tag = inp.parentElement.querySelector(".spill");
        if (tag){
          const isNum = inp.value.trim() !== "" && !isNaN(Number(inp.value));
          tag.textContent = isNum ? "数字" : "文本";
          tag.classList.toggle("num", isNum);
        }
        wfRenderPreview();
      };
    });
    row.querySelectorAll("[data-optdel]").forEach(b => {
      b.onclick = (e) => {
        e.stopPropagation();
        fd.options.splice(Number(b.dataset.optdel), 1);
        wfAfterFieldChange(fd, true);
      };
    });
    const add = row.querySelector("[data-optadd]");
    if (add) add.onclick = (e) => {
      e.stopPropagation();
      fd.options.push("");
      wfAfterFieldChange(fd, true);
    };
  });
}

/* 参数改完：图上的「用 N」、预览、节点列表都要跟着动 */
function wfAfterFieldChange(fd, rebuildRows){
  wfRenderGraph();
  if (WF.tab === "graph") wfApplyView();
  wfRenderPreview();
  wfRenderNlist();
  const sub = $("#wfSub");
  if (sub){
    const nOn = WF.fields.filter(f => f.on).length;
    sub.innerHTML = Object.keys(WF.workflow || {}).length + " 个节点 · 已暴露 <b style=\"color:#fff\">" +
      nOn + "</b> 个字段" + (WF.builtin ? " · 内置（改了保存会变成自定义）" : "");
  }
  wfRenderList();
  if (rebuildRows && WF_POPUP){
    const g = document.querySelector('.gnode[data-nid="' + CSS.escape(WF_POPUP) + '"]');
    wfOpenNode(WF_POPUP, g);
  }
  wfStatus("已改，记得点「保存配置」");
}

/* ---------------- 左侧画布节点预览 ---------------- */
function wfPreviewField(f){
  const v = (f.key in WF.vals) ? WF.vals[f.key] : f.value;
  const key = esc(f.key);
  const lab = '<div class="pfl">' + esc(f.name || WF_LABELS[f.input] || f.input) + '</div>';
  if (f.ui === "textarea")
    return '<div class="pfield">' + lab + '<textarea class="pft" data-k="' + key + '">' +
      esc(v == null ? "" : v) + '</textarea></div>';
  if (f.ui === "number")
    return '<div class="pfield">' + lab + '<input class="pfi" type="number" data-k="' + key +
      '" value="' + esc(v == null ? "" : v) + '"></div>';
  if (f.ui === "slider")
    return '<div class="pfield">' + lab + '<div class="pslider">' +
      '<input type="range" data-k="' + key + '" min="' + (f.min == null ? 0 : f.min) +
      '" max="' + (f.max == null ? 100 : f.max) + '" step="' + (f.step || 1) +
      '" value="' + esc(v == null ? 0 : v) + '"><span class="v" data-v="' + key + '">' +
      esc(v == null ? 0 : v) + '</span></div></div>';
  if (f.ui === "dropdown"){
    const opts = (f.options && f.options.length) ? f.options : [v];
    return '<div class="pfield">' + lab + '<select class="pfs" data-k="' + key + '">' +
      opts.map(o => '<option' + (String(o) === String(v) ? " selected" : "") + '>' +
        esc(o) + '</option>').join("") + '</select></div>';
  }
  if (f.ui === "boolean")
    return '<div class="pfield">' + lab + '<div class="pbool' + (v ? " on" : "") +
      '" data-k="' + key + '" data-bool="1"><i></i></div></div>';
  if (f.ui === "image" || f.ui === "video" || f.ui === "audio"){
    const m = WF.media[f.key] || {};
    const url = m.url || "";
    const inner = !url ? (f.ui === "image" ? "点击上传图片" : f.ui === "video" ? "点击上传视频" : "点击上传音频")
      : (f.ui === "audio" ? '<audio src="' + esc(url) + '" controls></audio>'
        : (f.ui === "video" ? '<video src="' + esc(url) + '" muted controls></video>'
          : '<img src="' + esc(url) + '">'));
    return '<div class="pfield">' + lab + '<div class="pdrop" data-k="' + key +
      '" data-media="' + f.ui + '">' + inner + '</div></div>';
  }
  return '<div class="pfield">' + lab + '<input class="pfi" type="text" data-k="' + key +
    '" value="' + esc(v == null ? "" : v) + '"></div>';
}

function wfRenderPreview(){
  const box = $("#wfPrev");
  if (!box) return;
  const fs = WF.fields.filter(f => f.on);
  if (!fs.length){
    box.innerHTML = '<div class="empty" style="padding:24px 12px">勾选节点输入字段后<br>预览将出现在这里</div>';
    return;
  }
  const res = WF.result
    ? '<div class="rres">' + (WF.result.kind === "video"
        ? '<video src="' + esc(WF.result.url) + '" controls></video>'
        : (WF.result.kind === "audio" ? '<audio src="' + esc(WF.result.url) + '" controls></audio>'
          : '<img src="' + esc(WF.result.url) + '">')) +
      '<div class="rs">测试结果 · ' + esc(WF.result.file || "") + '</div></div>' : "";
  box.innerHTML = fs.map(wfPreviewField).join("") +
    '<button class="runbtn" id="wfRun">▶ 运行测试</button>' + res;
  wfBindPreview(box);
}

function wfBindPreview(root){
  root.querySelectorAll("[data-k]").forEach(el => {
    const k = el.dataset.k;
    if (el.dataset.bool){
      el.onclick = () => {
        const now = !el.classList.contains("on");
        el.classList.toggle("on", now);
        WF.vals[k] = now;
      };
      return;
    }
    if (el.dataset.media){
      el.onclick = () => wfPickFile(k, el.dataset.media);
      return;
    }
    if (el.tagName === "SELECT" || el.type === "number" || el.type === "range"){
      el.onchange = el.oninput = () => {
        WF.vals[k] = el.type === "number" || el.type === "range" ? Number(el.value) : el.value;
        const sv = root.querySelector('[data-v="' + CSS.escape(k) + '"]');
        if (sv) sv.textContent = el.value;
        if (el.tagName === "SELECT") wfRunDirty();
      };
      return;
    }
    el.oninput = () => { WF.vals[k] = el.value; };
  });
  const run = $("#wfRun");
  if (run) run.onclick = () => wfRun().catch(e => toast(String(e.message || e), true));
}

function wfRunDirty(){}

async function wfPickFile(key, kind){
  const inp = document.createElement("input");
  inp.type = "file";
  inp.accept = kind === "video" ? "video/*" : (kind === "audio" ? "audio/*" : "image/*");
  inp.onchange = async () => {
    const file = inp.files && inp.files[0];
    if (!file) return;
    const local = URL.createObjectURL(file);
    WF.media[key] = { url: local, name: file.name };
    WF.vals[key] = file.name;
    wfRenderPreview();
    try {
      const fd = new FormData();
      fd.append("files", file);
      const r = await fetch("/drama/api/upload", { method: "POST", body: fd }).then(x => x.json());
      if (r && r.ok && r.files && r.files[0]){
        WF.vals[key] = r.files[0].comfy_name;
        WF.media[key] = { url: "/drama/file?path=" + encodeURIComponent(r.files[0].path), name: r.files[0].comfy_name };
        wfRenderPreview();
      } else {
        toast("上传失败：" + ((r && r.error) || "未知原因"), true);
      }
    } catch(e){ toast("上传失败：" + (e.message || e), true); }
  };
  inp.click();
}

async function wfRun(){
  if (!WF.id) return wfStatus("先点「保存配置」，再运行测试", true);
  const btn = $("#wfRun");
  if (btn){ btn.disabled = true; btn.textContent = "运行中…（出图要等一会）"; }
  wfStatus("已提交，等待出图…");
  const values = {};
  for (const f of WF.fields){
    if (!f.on) continue;
    const v = (f.key in WF.vals) ? WF.vals[f.key] : f.value;
    if (v !== undefined) values[f.key] = v;
  }
  try {
    const r = await jpost("/drama/api/apis/test", { id: WF.id, values });
    WF.result = { url: "/drama/file?path=" + encodeURIComponent(r.path),
                  kind: r.kind, file: r.file };
    wfRenderPreview();
    if (WF.tab === "canvas") wfRenderCanvas();
    wfStatus("测试完成：" + (r.file || ""));
  } catch(e){
    wfStatus("测试失败：" + (e.message || e), true);
    toast(String(e.message || e), true);
  } finally {
    const b = $("#wfRun");
    if (b){ b.disabled = false; b.textContent = "▶ 运行测试"; }
  }
}

/* ---------------- 测试画布（工作流 / 测试画布 两个 tab 的第二个） ---------------- */
function wfRenderCanvas(){
  const host = $("#wfCanvasHost");
  if (!host) return;
  const fs = WF.fields.filter(f => f.on);
  const promptFs = fs.filter(f => f.ui === "textarea");
  const rest = fs.filter(f => f.ui !== "textarea");
  const res = WF.result
    ? (WF.result.kind === "video"
        ? '<video src="' + esc(WF.result.url) + '" controls style="width:100%"></video>'
        : '<img src="' + esc(WF.result.url) + '" style="width:100%">')
    : '<div class="scd" style="text-align:center;padding:12px">结果出在这里</div>';
  host.innerHTML = '<div class="gcanv">' +
    '<div class="mcard"><div class="mh">✎ 提示词</div><div class="mb">' +
      (promptFs.length ? promptFs.map(f => '<div style="width:100%">' + wfPreviewField(f) + '</div>').join("")
        : '<div class="scd">这套工作流没有多行文本参数</div>') + '</div></div>' +
    '<div class="mlink">→</div>' +
    '<div class="mcard" style="width:300px"><div class="mh">⚙ ' + esc(wfCut(WF.name, 16)) + ' · Comfy</div>' +
      '<div class="mb">' + (rest.length ? rest.map(f => '<div style="width:100%">' + wfPreviewField(f) + '</div>').join("")
        : '<div class="scd">参数都填在左边</div>') +
        '<button class="runbtn" id="wfRun2">▶ 运行测试</button></div></div>' +
    '<div class="mlink">→</div>' +
    '<div class="mcard" style="width:240px"><div class="mh">◉ 输出</div><div class="mb">' + res + '</div></div>' +
    '</div>';
  wfBindPreview(host);
  const b = $("#wfRun2");
  if (b) b.onclick = () => wfRun().catch(e => toast(String(e.message || e), true));
}

/* ---------------- 完整节点列表 ---------------- */
function wfRenderNlist(){
  const box = $("#wfNlist");
  if (!box || !WF.workflow) return;
  if (box.style.display === "none") return;
  const ids = Object.keys(WF.workflow).sort((a, b) => wfNum(a) - wfNum(b));
  box.innerHTML = ids.map(id => {
    const n = WF.workflow[id] || {}, ct = String(n.class_type || "");
    const keys = Object.keys(n.inputs || {}).filter(k => {
      const v = n.inputs[k];
      return !Array.isArray(v) && (v === null || typeof v !== "object");
    });
    const used = keys.filter(k => { const f = wfFieldFor(id, k); return f && f.on; }).length;
    return '<div class="ncard' + (used ? " open" : "") + '" data-nid="' + esc(id) + '">' +
      '<div class="nhead" data-act="head"><span class="ic">' + wfIcon(ct) + '</span>' +
        '<span class="txt"><div class="ncls">' + esc(String((n._meta || {}).title || ct || id)) +
        '</div><div class="nid">' + esc(wfCut(ct, 34)) + ' · #' + esc(id) + ' · ' +
        keys.length + ' 个可设参数</div></span>' +
        (used ? '<span class="use">已暴露 ' + used + '</span>' : "") +
        '<span style="color:#6f7a8e">▾</span></div>' +
      '<div class="nbody">' + (keys.length
        ? keys.map(k => wfRow(wfFieldFor(id, k), n.inputs[k])).join("")
        : '<div class="scd">这个节点没有可设参数</div>') + '</div></div>';
  }).join("");
  box.querySelectorAll(".nhead").forEach(h => {
    h.onclick = () => h.parentElement.classList.toggle("open");
  });
  wfBindRows(box);
}

/* ---------------- 存盘 / 删除 / 上传 ---------------- */
async function wfSave(){
  if (!WF.workflow) return toast("还没有工作流", true);
  const name = ($("#wfName") ? $("#wfName").value : WF.name).trim();
  if (!name) return toast("给这套工作流起个名字", true);
  const expose = [], cand = [];
  for (const f of WF.fields){
    const rec = {
      key: f.key, node: f.node, input: f.input, type: wfRType(f),
      label: String(f.name || "").trim() || (WF_LABELS[f.input] || f.input),
      value: f.value, ui: f.ui,
    };
    if (f.options && f.options.length) rec.options = f.options.slice();
    if (f.min != null) rec.min = f.min;
    if (f.max != null) rec.max = f.max;
    if (f.step != null) rec.step = f.step;
    if (f.random) rec.random = true;
    (f.on ? expose : cand).push(rec);
  }
  const body = { id: WF.id || "", name, kind: WF.kind, workflow: WF.workflow,
                 expose, cand };
  if (WF.id) body.bind = WF.bind || {};
  wfStatus("保存中…");
  const r = await jpost("/drama/api/apis", body);
  APIS = await jget("/drama/api/apis");
  if (r && r.api && r.api.id) WF.id = r.api.id;
  WF.name = name;
  wfRenderList();
  wfRenderMain();
  wfRenderPreview();
  wfStatus("已保存：" + name + "（暴露 " + expose.length + " 项）");
  toast("已保存：" + name + "（暴露 " + expose.length + " 项）");
  if (isFree() && F.id) buildFree();
}

async function wfDelete(){
  if (!WF.id) return;
  if (WF.builtin) return toast("内置工作流删不掉，可以先另存一份再改", true);
  if (!confirm("删掉这套工作流？\n" + WF.name)) return;
  await jpost("/drama/api/apis/delete", { id: WF.id });
  APIS = await jget("/drama/api/apis");
  Object.assign(WF, { id: "", workflow: null, fields: [], name: "" });
  wfRenderList();
  wfRenderMain();
  wfRenderPreview();
  wfRenderNlist();
  const first = (APIS.apis || [])[0];
  if (first) await wfSelect(first.id);
  wfStatus("已删除");
}

async function wfUploadFile(file){
  const txt = await file.text();
  let wf;
  try { wf = JSON.parse(txt); }
  catch(e){ return toast("这个文件不是合法 JSON", true); }
  const nm = prompt("这套工作流叫什么？", file.name.replace(/\.json$/i, ""));
  if (!nm) return;
  wfStatus("上传中…");
  const r = await jpost("/drama/api/apis/upload", { name: nm, workflow: wf, filename: file.name });
  APIS = await jget("/drama/api/apis");
  if (r && r.api && r.api.id) await wfSelect(r.api.id);
  wfStatus("已上传：" + nm);
  toast("已上传：" + nm);
}
