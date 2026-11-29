# -*- coding: utf-8 -*-
"""HTTP 桥 + 运行器：无限画布页面的唯一后端。

页面（/drama/canvas）只用这些接口，不依赖 ComfyUI 前端：

  GET  /drama/canvas                 画布页面本体（单文件 HTML）
  GET  /drama/api/health             探活
  GET  /drama/api/agent              ★ 给 agent 看的接口说明书（含目录约定、步骤号语义）
  GET  /drama/api/project            当前项目
  POST /drama/api/project            绑定项目
  GET  /drama/api/projects           列出 output 下所有短剧项目（新建/打开对话框用）
  POST /drama/api/new                新建项目（output/<项目名>/ + 视频/资产/参考音频/）
  POST /drama/api/open               按项目名或路径打开项目
  POST /drama/api/save               保存整个画布 → <项目名>/整个画布保存.json
  GET  /drama/api/canvas             读回保存过的画布（版式 + 视图）
  GET  /drama/api/spec               卡片规格（前端摆位、连线、取图）
  GET  /drama/api/settings           全量参数（参数弹窗用）
  POST /drama/api/settings           改参数（部分字段）
  GET  /drama/api/models             本机可选模型（unet/lora/clip/vae）
  POST /drama/api/node_edit          卡片上改字 → 写回 drama.json
  POST /drama/api/queue              摆一整批任务进队列（顶栏「运行」/ 卡片上「运行」）
  POST /drama/api/run                单条任务排到队尾（卡片底部「生成 / 重跑」）
  POST /drama/api/run_from           ★ 从第 N 步开始往后跑（agent 用：{"n": 4}）
  GET  /drama/api/runstate           进度 + 队列（轮询，含当前卡片、百分比、用时、等待队列）
  POST /drama/api/stop               软停：不再排队，清掉等待中的，正在跑的那个跑完
  POST /drama/api/kill               硬停：连正在生成的那个一起掐掉
  GET  /drama/file                   取项目里的图片 / 视频
  GET  /drama/api/inputs             列 ComfyUI input 目录里能当素材的文件

任务怎么串：QUEUE 里永远一条一条跑（RUN["proc"] 同时只有一个子进程）。
一次只往 ComfyUI 传一个生成任务，下一个在队列里等着，上一个进程一退出立刻接上；
这样既不会把显卡队列塞满，也不会出现两个任务抢显存。

进度为什么能拿到：ComfyUI 的 executing/progress 只发给提交任务的 client_id，
旁观连接收不到。这里在 send_sync 上挂钩子，先把进度记进 RUN，再原样放行，
所以页面轮询 /runstate 就能看到百分比，和谁提交的无关。
"""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

from aiohttp import web
from server import PromptServer

from . import layout
from . import freecanvas as FC
from . import mediarun as MR

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, "config.json")
WEB = os.path.join(HERE, "web")
routes = PromptServer.instance.routes

# 旧短剧模式（drama.json 流水线）才需要外部 drama.py。
# 节点包必须能独立安装：默认不指向任何用户目录、不假设 WorkBuddy 技能库存在。
# 需要旧模式时在 config.json 里写 {"skill": "D:/.../auto-drama-video/scripts/drama.py"}。
DEFAULT_SKILL = ""

# 一个项目的固定目录约定（画布只管版式，图/视频/音频仍归技能写）：
#
#   output/<项目名>/
#       资产/            人物 · 场景 · 道具设定图
#       视频/            每段生成的 mp4
#       参考音频/         角色音色参考
#       整个画布保存.json  整张画布（卡片坐标 / 连线 / 视图）
#       drama.json       剧本 + 参数（技能的唯一事实源）
#
# 技能内部写死的是 assets/ videos/ voices/ 这三个英文目录，这里给它们各建一条
# 目录联接指到中文目录上，两边其实是同一个地方，谁都不用改代码。
DIR_PAIRS = (("资产", "assets"), ("视频", "videos"), ("参考音频", "voices"))
CANVAS_FILE = "整个画布保存.json"
CANVAS_VER = 3

RUN = {
    "proc": None, "task": "", "only": "", "project": "", "t0": 0.0,
    "block": "", "node": "", "value": 0, "max": 0, "nodeT0": 0.0,
    "done": 0, "total": 0, "logs": [], "rc": None, "phase": "",
    "label": "", "step": 0, "card": "",
    # 视频改成在进程内直接跑（不再起 drama.py 子进程）→ 用 inline 标记 + stop 开关
    "inline": False, "stop": False,
}

# 串行任务队列：同一时刻只跑一个（真正的生成由子进程丢给 ComfyUI），
# 队列里永远预留着「下一棒」，上一棒一结束立刻接上，不空转。
QUEUE = []
QLOCK = threading.Lock()
WK = {"thread": None}


# ------------------------------------------------------------------ 基础工具
def read_cfg():
    try:
        with io.open(CFG, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def write_cfg(data):
    tmp = CFG + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG)


def atomic_json(path, data):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    os.close(fd)
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _project():
    return (read_cfg().get("project") or "").strip()


def _ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return web.json_response(d)


def _err(msg, code=400):
    return web.json_response({"ok": False, "error": msg}, status=code)


def _drama_py():
    p = (read_cfg().get("skill") or "").strip()
    if p and os.path.isfile(p):
        return p
    return DEFAULT_SKILL   # 独立安装时为空；只有旧短剧模式会用到


def _log(line):
    RUN["logs"].append(line.rstrip("\n"))
    if len(RUN["logs"]) > 400:
        del RUN["logs"][:100]


# ------------------------------------------------------------ 项目目录（output）
def _out_root():
    """短剧项目的根目录：config.json 的 root → ComfyUI 自己的 output 目录。"""
    r = (read_cfg().get("root") or "").strip()
    if r:
        r = os.path.abspath(r)
        try:
            os.makedirs(r, exist_ok=True)
        except Exception:
            pass
        return r
    try:
        import folder_paths
        d = folder_paths.get_output_directory()
        if d and os.path.isdir(d):
            return os.path.abspath(d)
    except Exception:
        pass
    d = os.path.join(os.path.dirname(os.path.dirname(HERE)), "output")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.abspath(d)


def _safe_name(name):
    """项目名 → 文件夹名：去掉 Windows 非法字符，保留中文。"""
    import re
    t = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", str(name or "")).strip().strip(".")
    return t or "未命名短剧"


def _link(link, target):
    """把 link 指到 target（Windows 用目录联接，不需要管理员权限）。"""
    try:
        if os.name == "nt":
            subprocess.run('mklink /J "%s" "%s"' % (link, target), shell=True,
                           capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.symlink(target, link, target_is_directory=True)
    except Exception:
        pass
    return os.path.isdir(link)


def _ensure_dirs(proj):
    """保证中文三件套存在，并让技能的 assets/videos/voices 指到同一处。

    三种情况都兼容：只有中文目录、只有英文目录（老项目）、两个都没有。
    """
    out = []
    for cn, en in DIR_PAIRS:
        pc = os.path.join(proj, cn)
        pe = os.path.join(proj, en)
        c_ok, e_ok = os.path.isdir(pc), os.path.isdir(pe)
        alias = ""
        if c_ok and not e_ok:
            if _link(pe, pc):
                alias = en + " → " + cn
        elif e_ok and not c_ok:
            if _link(pc, pe):
                alias = cn + " → " + en
        elif not c_ok and not e_ok:
            try:
                os.makedirs(pc, exist_ok=True)
            except Exception:
                pass
            if _link(pe, pc):
                alias = en + " → " + cn
        out.append({"name": cn, "path": pc, "alias": alias})
    return out


def _new_state(title, source=""):
    """新项目的 drama.json：优先用技能自己的 new_state（参数跟工作台记忆走）。"""
    m = _skill()
    if m is not None:
        try:
            return m.new_state(title or "未命名短剧", source or "")
        except Exception as e:
            print("[DramaCanvas] 技能 new_state 失败，用最小结构：%s" % e)
    return {
        "meta": {"title": title or "未命名短剧", "source": source or "", "hook": "",
                 "synopsis": "", "styleLock": "", "globalBlock": {}, "stage": 1,
                 "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S")},
        "settings": {"ratio": "9:16", "megapixels": 0.7, "imgEngine": "qwen"},
        "voices": [], "assets": [], "segments": [],
    }


def _proj_info(proj, cur=""):
    """列表里一行：标题 / 资产数 / 段数 / 更新时间 / 有没有存过画布。"""
    st = layout._load(os.path.join(proj, "drama.json"))
    meta = st.get("meta") or {}
    assets = st.get("assets") or []
    segs = st.get("segments") or []
    try:
        mtime = os.path.getmtime(os.path.join(proj, "drama.json"))
    except OSError:
        mtime = 0
    return {
        "name": os.path.basename(proj.rstrip("\\/")),
        "project": proj,
        "title": meta.get("title") or os.path.basename(proj),
        "assets": len(assets),
        "segments": len(segs),
        "updatedAt": meta.get("updatedAt") or "",
        "mtime": int(mtime),
        "hasCanvas": os.path.isfile(os.path.join(proj, CANVAS_FILE)),
        "current": os.path.normcase(os.path.abspath(proj)) == os.path.normcase(os.path.abspath(cur or "")) if cur else False,
        "external": bool(cur) and not os.path.normcase(os.path.abspath(proj)).startswith(
            os.path.normcase(os.path.abspath(_out_root()) + os.sep)),
    }


def _bind(proj):
    write_cfg(dict(read_cfg(), project=proj))
    return proj


def _notify(proj=None):
    """告诉所有开着的画布：项目/剧本变了，立刻重画（agent 改完不用等 15s 轮询）。"""
    try:
        PromptServer.instance.send_sync("drama_reload", {"project": proj or _project()})
    except Exception:
        pass


# ------------------------------------------------------- 进度钩子（关键）
_orig_send_sync = PromptServer.send_sync


def _send_sync_hook(self, event, data, sid=None):
    try:
        if RUN["proc"] is not None or RUN.get("inline"):
            if event == "progress" and isinstance(data, dict):
                RUN["value"] = int(data.get("value") or 0)
                RUN["max"] = int(data.get("max") or 1) or 1
                if not RUN["nodeT0"]:
                    RUN["nodeT0"] = time.time()
            elif event == "executing" and isinstance(data, dict):
                nid = data.get("node")
                RUN["node"] = "" if nid is None else str(nid)
                RUN["nodeT0"] = time.time() if nid is not None else 0.0
                RUN["value"], RUN["max"] = 0, 0
            elif event == "executed":
                RUN["done"] = int(RUN.get("done") or 0)
    except Exception:
        pass
    return _orig_send_sync(self, event, data, sid)


if not getattr(PromptServer, "_drama_hooked", False):
    PromptServer.send_sync = _send_sync_hook
    PromptServer._drama_hooked = True


# ------------------------------------------------------------------ 页面
@routes.get("/drama/canvas")
async def drama_canvas_page(request):
    p = os.path.join(WEB, "canvas.html")
    if not os.path.isfile(p):
        return web.Response(text="canvas.html 丢了：%s" % p, status=500,
                            content_type="text/plain", charset="utf-8")
    with io.open(p, encoding="utf-8") as f:
        html = f.read()
    return web.Response(text=html, content_type="text/html", charset="utf-8",
                        headers={"Cache-Control": "no-store"})


@routes.get("/drama/file")
async def drama_file(request):
    """取图片 / 视频 / 音频。

    · 短剧模式：path 是项目内的相对路径；
    · 自由画布：path 是生成结果的绝对路径，只允许 output / input / temp 三个根之内。
    """
    raw = (request.query.get("path") or "").replace("\\", "/")
    if not raw:
        return _err("缺 path")
    if os.path.isabs(raw) or re.match(r"^[A-Za-z]:/", raw):
        full = os.path.realpath(raw)
        roots = []
        for fn in (FC.out_root, FC.input_root):
            try:
                roots.append(os.path.realpath(fn()))
            except Exception:
                pass
        try:
            import folder_paths
            roots.append(os.path.realpath(folder_paths.get_temp_directory()))
        except Exception:
            pass
        if not any(full.startswith(r + os.sep) or full == r for r in roots if r):
            return _err("越界：只允许 output / input / temp 里的文件", 403)
        if not os.path.isfile(full):
            return _err("文件不存在：%s" % raw, 404)
        return web.FileResponse(full)
    proj = _project()
    rel = raw.lstrip("/")
    if not proj or not rel:
        return _err("缺 path")
    full = os.path.realpath(os.path.join(proj, rel))
    if not full.startswith(os.path.realpath(proj) + os.sep) or not os.path.isfile(full):
        return _err("文件不存在或越界：%s" % rel, 404)
    return web.FileResponse(full)


# ------------------------------------------------------------------ 项目
@routes.get("/drama/api/health")
async def drama_health(request):
    return _ok(project=_project(), t=time.strftime("%Y-%m-%d %H:%M:%S"),
               running=RUN["proc"] is not None, skill=_drama_py())


@routes.get("/drama/api/project")
async def drama_get_project(request):
    return _ok(project=_project(), root=_out_root())


@routes.post("/drama/api/project")
async def drama_set_project(request):
    body = await request.json()
    proj = os.path.abspath((body.get("project") or "").strip())
    if not os.path.isfile(os.path.join(proj, "drama.json")):
        return _err("这个目录里没有 drama.json：%s" % proj)
    _bind(proj)
    return _ok(project=proj)


@routes.get("/drama/api/projects")
async def drama_projects(request):
    """output 根目录下所有短剧项目；当前项目即使不在根目录里也列出来（标 external）。"""
    root = _out_root()
    cur = _project()
    rows, seen = [], set()
    try:
        names = sorted(os.listdir(root))
    except Exception:
        names = []
    for nm in names:
        p = os.path.join(root, nm)
        if not os.path.isdir(p) or nm.startswith("."):
            continue
        if not os.path.isfile(os.path.join(p, "drama.json")):
            continue          # output 里的日期目录不是项目，跳过
        seen.add(os.path.normcase(p))
        rows.append(_proj_info(p, cur))
    if cur and os.path.isdir(cur) and os.path.normcase(os.path.abspath(cur)) not in seen:
        if os.path.isfile(os.path.join(cur, "drama.json")):
            rows.insert(0, _proj_info(cur, cur))
    rows.sort(key=lambda r: (not r["current"], -r["mtime"]))
    return _ok(root=root, project=cur, projects=rows)


@routes.post("/drama/api/new")
async def drama_new(request):
    """新建项目：output/<项目名>/ + 资产 视频 参考音频 整个画布保存.json + drama.json。"""
    body = await request.json()
    name = _safe_name(body.get("name"))
    title = str(body.get("title") or "").strip() or name
    source = str(body.get("source") or "").strip()
    root = _out_root()
    proj = os.path.join(root, name)
    if os.path.exists(proj) and os.listdir(proj) and not body.get("overwrite"):
        return _err("项目已存在：%s（换一个名字，或加 overwrite=true 覆盖）" % name)
    try:
        os.makedirs(proj, exist_ok=True)
    except Exception as e:
        return _err("建不了目录：%s" % e, 500)

    st = _new_state(title, source)
    st.setdefault("meta", {})["title"] = title
    atomic_json(os.path.join(proj, "drama.json"), st)
    dirs = _ensure_dirs(proj)
    atomic_json(os.path.join(proj, CANVAS_FILE), {
        "v": CANVAS_VER, "project": proj, "title": title,
        "savedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "view": {}, "layout": {"pos": {}, "removed": [], "extra": [], "lang": {}},
    })
    _bind(proj)
    _notify(proj)
    print("[DramaCanvas] 新建项目：%s" % proj, flush=True)
    return _ok(project=proj, root=root, title=title, dirs=dirs,
               canvas=os.path.join(proj, CANVAS_FILE))


@routes.post("/drama/api/open")
async def drama_open(request):
    """打开项目：{name} 按项目名在 output 下找，或直接给 {project} 绝对路径。"""
    body = await request.json()
    raw = str(body.get("project") or "").strip()
    if raw:
        proj = os.path.abspath(raw)
    else:
        proj = os.path.join(_out_root(), _safe_name(body.get("name")))
    if not os.path.isfile(os.path.join(proj, "drama.json")):
        return _err("这里不是短剧项目（缺 drama.json）：%s" % proj, 404)
    _bind(proj)
    dirs = _ensure_dirs(proj)
    _notify(proj)
    return _ok(dirs=dirs, **_proj_info(proj, proj))


@routes.post("/drama/api/save")
async def drama_save(request):
    """保存整个画布：卡片坐标 / 连线 / 视图 → <项目名>/整个画布保存.json。

    没传 layout 时用磁盘上的旧值（agent 只改标题之类也能安全调）。
    """
    proj = _project()
    if not proj or not os.path.isfile(os.path.join(proj, "drama.json")):
        return _err("还没绑定项目")
    try:
        body = await request.json()
    except Exception:
        body = {}
    path = os.path.join(proj, CANVAS_FILE)
    doc = layout._load(path) if os.path.isfile(path) else {}
    if not isinstance(doc, dict):
        doc = {}
    lay = body.get("layout")
    if isinstance(lay, dict):
        doc["layout"] = {"pos": lay.get("pos") or {}, "size": lay.get("size") or {},
                         "removed": lay.get("removed") or [],
                         "extra": lay.get("extra") or [], "lang": lay.get("lang") or {}}
    if isinstance(body.get("view"), dict):
        doc["view"] = body["view"]
    st = layout._load(os.path.join(proj, "drama.json"))
    doc.update({
        "v": CANVAS_VER, "project": proj,
        "title": (st.get("meta") or {}).get("title") or os.path.basename(proj),
        "savedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "snapshot": {"assets": len(st.get("assets") or []),
                     "segments": len(st.get("segments") or []),
                     "updatedAt": (st.get("meta") or {}).get("updatedAt") or ""},
    })
    atomic_json(path, doc)
    return _ok(path=path, rel=os.path.basename(path), savedAt=doc["savedAt"])


@routes.get("/drama/api/canvas")
async def drama_canvas_get(request):
    """读回保存过的画布；没有就返回 canvas=None。"""
    proj = (request.query.get("project") or _project()).strip()
    if not proj:
        return _ok(canvas=None, path="")
    path = os.path.join(proj, CANVAS_FILE)
    if not os.path.isfile(path):
        return _ok(canvas=None, path=path)
    return _ok(canvas=layout._load(path) or None, path=path)


@routes.get("/drama/api/agent")
async def drama_agent(request):
    """给 agent 的接口说明书：一次请求就知道目录怎么摆、怎么新建/打开/保存、怎么从第 N 步跑。"""
    proj = _project()
    order = []
    if proj:
        try:
            order = layout.build_spec(proj).get("order") or []
        except Exception:
            order = []
    return _ok(
        project=proj, root=_out_root(),
        layout={"项目": "output/<项目名>/", "资产": "资产/", "视频": "视频/",
                "参考音频": "参考音频/", "整个画布": CANVAS_FILE, "剧本参数": "drama.json"},
        endpoints=[
            {"method": "GET", "path": "/drama/api/health", "desc": "探活"},
            {"method": "GET", "path": "/drama/api/projects", "desc": "列出所有项目（含资产/段数、是否存过画布）"},
            {"method": "POST", "path": "/drama/api/new",
             "body": {"name": "项目名(文件夹名)", "title": "剧名", "source": "来源"},
             "desc": "新建项目并设为当前；自动建 资产/视频/参考音频"},
            {"method": "POST", "path": "/drama/api/open",
             "body": {"name": "项目名"}, "desc": "打开项目（也可传 project 绝对路径）"},
            {"method": "POST", "path": "/drama/api/save",
             "body": {"layout": {"pos": {}, "removed": [], "extra": [], "lang": {}}, "view": {"x": 0, "y": 0, "k": 1}},
             "desc": "保存整个画布到 <项目>/" + CANVAS_FILE},
            {"method": "GET", "path": "/drama/api/canvas", "desc": "读回保存过的画布"},
            {"method": "GET", "path": "/drama/api/spec", "desc": "卡片规格 + order（每一步的序号 n）"},
            {"method": "POST", "path": "/drama/api/run_from",
             "body": {"n": 4}, "desc": "从第 n 步往后跑（n 取 /drama/api/spec 的 order[].n）"},
            {"method": "POST", "path": "/drama/api/queue",
             "body": {"jobs": [{"n": 4, "task": "videos", "only": "P01", "label": "视频 P01"}]},
             "desc": "整批排队（一次只跑一个）"},
            {"method": "POST", "path": "/drama/api/run",
             "body": {"task": "images", "only": "c1"}, "desc": "单条排到队尾"},
            {"method": "GET", "path": "/drama/api/runstate", "desc": "进度 + 队列 + 日志"},
            {"method": "POST", "path": "/drama/api/stop", "desc": "软停：清等待，当前那个跑完"},
            {"method": "POST", "path": "/drama/api/kill", "desc": "硬停：连当前一起掐"},
            {"method": "POST", "path": "/drama/api/node_edit",
             "body": {"node": "A_c1:prompt", "widget": "prompt_en", "value": "..."},
             "desc": "改提示词/名字/时长，写回 drama.json"},
        ],
        order=[{"n": o["n"], "task": o["task"], "only": o["only"], "label": o["label"]} for o in order],
    )


@routes.get("/drama/api/spec")
async def drama_spec(request):
    proj = (request.query.get("project") or _project()).strip()
    if not proj:
        return _ok(project="", cards=[], links=[], title="", reason="还没绑定项目")
    try:
        return _ok(**layout.build_spec(proj))
    except Exception as e:
        import traceback
        traceback.print_exc()
        return _err("生成画布规格失败：%s" % e, 500)


# ------------------------------------------------------------------ 参数
_SKILL = {"mod": None, "err": "", "path": ""}


def _skill():
    """懒加载可选的技能主脚本，借用它的「两套生图参数」逻辑（imgPacks / apply / capture）。

    节点包独立安装时默认没有这个脚本：只影响旧短剧模式，自动/自由画布完全不需要。
    缺脚本时静默降级为直存扁平值，不猜用户目录、不在启动时报错。
    """
    path = _drama_py()
    if not path:
        if not _SKILL["err"]:
            _SKILL["err"] = "未配置旧短剧技能脚本（config.json.skill）；自动/自由画布不需要它"
            print("[DramaCanvas] %s，参数切套降级为直存" % _SKILL["err"], flush=True)
        return None
    if _SKILL["mod"] is not None and _SKILL["path"] == path:
        return _SKILL["mod"]
    if _SKILL["err"] and _SKILL["path"] == path:
        return None
    _SKILL["err"] = ""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("drama_skill_core", path)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _SKILL["mod"] = m
        _SKILL["path"] = path
        print("[DramaCanvas] 已加载旧短剧技能脚本：%s" % path, flush=True)
        return m
    except Exception as e:
        _SKILL["mod"] = None
        _SKILL["err"] = "%s" % e
        _SKILL["path"] = path
        print("[DramaCanvas] 旧短剧技能脚本加载失败（参数切套降级为直存）：%s" % e, flush=True)
        return None


def _img_engines():
    m = _skill()
    if m is not None:
        try:
            return [str(x) for x in m.IMG_ENGINE_ORDER]
        except Exception:
            pass
    return ["qwen", "moss"]


@routes.get("/drama/api/settings")
async def drama_settings(request):
    proj = _project()
    if not proj:
        return _err("还没绑定项目")
    st = layout._load(os.path.join(proj, "drama.json"))
    s = st.get("settings") or {}
    # 视频参数面板现在是「跟着工作流走」：这里把注册表里的视频 API 全发下去，
    # 面板按选中那套的 expose 生成字段 —— 工作流里没有的参数不会出现。
    try:
        vids = [a for a in FC.api_public().get("apis") or [] if a.get("kind") == "video"]
    except Exception as e:
        print("[DramaCanvas] 读 API 注册表失败：%s" % e, flush=True)
        vids = []
    # 面板要照着 expose 铺控件：下拉参数得带着整份选项下来，不然只能给个文本框。
    # 老 apis.json 里存的是猜出来的 text，这里当场按 object_info 补一遍（不写盘）。
    try:
        reg = FC.load_apis().get("apis") or {}
        for a in vids:
            wf = (reg.get(a.get("id")) or {}).get("workflow")
            if not wf:
                continue
            smap = await _wf_schema(wf)
            _apply_schema(a.get("expose"), smap)
            _apply_schema(a.get("cand"), smap)
    except Exception as e:
        print("[DramaCanvas] 视频参数类型补齐失败：%s" % e, flush=True)
    cur = str(s.get("videoApi") or "")
    if not cur or cur not in [x.get("id") for x in vids]:
        cur = str((FC.load_apis().get("defaults") or {}).get("video") or
                  (vids[0].get("id") if vids else ""))
    return _ok(settings=s, meta=st.get("meta") or {},
               imgEngines=_img_engines(),
               videoApis=vids, videoApi=cur)


@routes.get("/drama/api/videos/plan")
async def drama_videos_plan(request):
    """不提交，只把每段的提示词 / 参考图 / 参数摊开（排查参数没进去用它）。"""
    proj = _project()
    if not proj:
        return _err("还没绑定项目")
    only = (request.query.get("only") or "").strip()
    try:
        return _ok(**MR.plan(proj, only))
    except Exception as e:
        return _err(str(e)[:400], 500)


@routes.post("/drama/api/settings")
async def drama_set_settings(request):
    proj = _project()
    body = await request.json()
    patch = body.get("settings") or {}
    if not proj or not isinstance(patch, dict):
        return _err("缺 settings")
    path = os.path.join(proj, "drama.json")
    st = layout._load(path)
    if not st:
        return _err("读不到 drama.json", 500)

    s = st.setdefault("settings", {})
    mod = _skill()
    old_eng = str(s.get("imgEngine") or "").strip()
    patch_eng = str(patch.get("imgEngine") or "").strip()
    switching = bool(patch_eng) and patch_eng != old_eng
    rest = {k: v for k, v in patch.items() if k != "imgEngine"}

    if mod is not None:
        try:
            # 先把扁平 img* 对齐到「当前这套」的 pack：老项目里扁平值常常是上一套留下的脏值，
            # 不对齐就直接 capture，会把它写进当前套，越切越乱。
            mod.apply_img_pack(st)
            if switching:
                # 换引擎：旧套的未保存改动先收进旧抽屉，再整套铺出新的那套
                if old_eng:
                    s.update(rest)
                    mod.capture_img_pack(st)
                s["imgEngine"] = patch_eng
                mod.apply_img_pack(st)
            else:
                s.update(patch)
                mod.capture_img_pack(st)      # 改的值进当前引擎的抽屉
                mod.apply_img_pack(st)        # 再铺平，保证扁平 == pack
        except Exception as e:
            print("[DramaCanvas] 参数切套失败，按直存处理：%s" % e)
            s.update(patch)
    else:
        s.update(patch)

    st.setdefault("meta", {})["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    atomic_json(path, st)
    return _ok(settings=st["settings"], imgEngines=_img_engines())


@routes.get("/drama/api/models")
async def drama_models(request):
    """本机可选模型：直接问 ComfyUI 自己的 object_info。"""
    port = getattr(PromptServer.instance, "port", 8188)
    base = "http://127.0.0.1:%d" % port
    out = {"unet": [], "lora": [], "clip": [], "vae": [], "ckpt": []}
    try:
        import aiohttp
        keys = {"UNETLoader": ("unet_name", "unet"), "LoraLoaderModelOnly": ("lora_name", "lora"),
                "CLIPLoader": ("clip_name", "clip"), "VAELoader": ("vae_name", "vae"),
                "CheckpointLoaderSimple": ("ckpt_name", "ckpt")}
        async with aiohttp.ClientSession() as s:
            for node, (field, slot) in keys.items():
                async with s.get(base + "/object_info/" + node, timeout=8) as r:
                    d = await r.json()
                spec = ((((d.get(node) or {}).get("input") or {}).get("required") or {}).get(field) or [])
                out[slot] = [str(x) for x in (spec[0] if spec and isinstance(spec[0], list) else [])]
    except Exception as e:
        out["error"] = str(e)[:200]
    return _ok(**out)


# ------------------------------------------------------------------ 编辑
@routes.post("/drama/api/node_edit")
async def drama_node_edit(request):
    body = await request.json()
    proj = _project()
    node = (body.get("node") or "").strip()
    field = (body.get("widget") or "").strip()
    value = body.get("value")
    if not proj or not node or not field:
        return _err("缺 project / node / widget")
    path = os.path.join(proj, "drama.json")
    st = layout._load(path)
    if not st:
        return _err("读不到 drama.json", 500)

    hit = None
    if node.startswith("A_"):
        aid = node.split(":")[0][2:]
        hit = next((a for a in (st.get("assets") or []) if a.get("id") == aid), None)
    elif node.startswith("V_"):
        sid = node.split(":")[0][2:]
        hit = next((x for x in (st.get("segments") or []) if x.get("id") == sid), None)
    if hit is None:
        return _err("找不到对应资产/分段：%s" % node)

    if field == "prompt_en":
        if "promptSegs" in hit:
            hit["promptSegs"] = [{"en": str(value), "zh": str(value), "edited": True}]
        else:
            hit["prompt"] = str(value)
    elif field == "prompt_zh":
        if "promptSegs" in hit:
            hit["promptSegs"] = [{"en": str(value), "zh": str(value), "edited": True}]
        else:
            hit["promptZh"] = str(value)
    elif field == "name":
        hit["name"] = str(value)
    elif field == "ratio":
        # 卡片上那颗「比例」标签：写本段/本资产自己的画幅，不动全局设置
        v = str(value or "").strip()
        if not v:
            return _err("比例不能为空")
        hit["ratio"] = v
    elif field == "megapixels":
        # 「分辨率」标签：百万像素，只给这一段/这张图用
        try:
            v = round(float(value), 2)
        except Exception:
            return _err("分辨率不是数字")
        hit["megapixels"] = max(0.1, min(4.0, v))
    elif field == "genSec":
        # 「时长」标签：本段实传多少秒（mediarun.seg_sec 优先读它）
        try:
            v = int(round(float(value)))
        except Exception:
            return _err("时长不是整数")
        hit["genSec"] = max(3, min(30, v))
    elif field == "sec":
        try:
            hit["sec"] = int(value)
            hit["genSec"] = max(5, min(15, round(int(value) * 5 / 6)))
        except Exception:
            return _err("sec 不是整数")
    else:
        return _err("不认识的可编辑字段：%s" % field)

    st.setdefault("meta", {})["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    atomic_json(path, st)
    return _ok(updatedAt=st["meta"]["updatedAt"])


# ------------------------------------------------------------------ 运行
TASKS = ("images", "videos", "merge", "build", "check")


def _norm_job(raw, project):
    """一条任务 = 一次子进程（images/videos 靠 --only 精确到单个资产/分段）。"""
    if not isinstance(raw, dict):
        return None
    task = str(raw.get("task") or "").strip()
    if task not in TASKS:
        return None
    only = str(raw.get("only") or "").strip()
    if task in ("images", "videos"):
        if not only:
            return None            # 不带 --only 的整批任务会把进度弄成一个黑盒，这里不要
    else:
        only = ""
    try:
        n = int(raw.get("n") or 0)
    except Exception:
        n = 0
    lab = str(raw.get("label") or "").strip()
    if not lab:
        lab = ("资产 %s" % only) if task == "images" else (
            ("视频 %s" % only) if task == "videos" else "合片")
    return {"task": task, "only": only, "n": n,
            "card": str(raw.get("card") or ""), "label": lab,
            "project": project}


def _queue_snapshot():
    with QLOCK:
        return [{"n": j["n"], "task": j["task"], "only": j["only"],
                 "card": j["card"], "label": j["label"]} for j in QUEUE]


def _busy():
    if RUN.get("inline"):
        return True
    p = RUN["proc"]
    if p is not None and p.poll() is None:
        return True
    t = WK["thread"]
    if t is not None and t.is_alive():
        return True
    with QLOCK:
        return bool(QUEUE)


def _kick():
    t = WK["thread"]
    if t is not None and t.is_alive():
        return
    t = threading.Thread(target=_worker_loop, daemon=True, name="drama-queue")
    WK["thread"] = t
    t.start()


def _enqueue(jobs, project, replace=True):
    clean = [j for j in (_norm_job(x, project) for x in jobs) if j]
    if not clean:
        return 0, "没有可跑的任务"
    with QLOCK:
        if replace:
            QUEUE.clear()      # 新批次顶掉旧的「等待」，正在跑的那一个不动
        QUEUE.extend(clean)
    _kick()
    return len(clean), ""


def _clear_queue():
    with QLOCK:
        n = len(QUEUE)
        del QUEUE[:]
    return n


def _worker_loop():
    while True:
        with QLOCK:
            if not QUEUE:
                WK["thread"] = None
                break
            job = QUEUE.pop(0)
        try:
            _run_one(job)
        except Exception as e:
            import traceback
            traceback.print_exc()
            RUN["proc"] = None
            RUN["phase"] = "出错"
            RUN["rc"] = -1
            _log("执行异常：%s" % e)
    # 退出前再确认一次：可能刚好有任务进来，而 _kick 看到本线程还活着就没另起一条
    with QLOCK:
        rest = bool(QUEUE)
    if rest:
        _kick()


def _run_one(job):
    proj = job["project"]
    task, only = job["task"], job["only"]
    card = job["card"]
    if not card and only:
        card = ("V_%s:gen" if only.startswith("P") else "A_%s:gen") % only

    # 独立节点包默认不带 drama.py；旧短剧模式必须显式配置，不能回退到用户目录猜。
    skill = _drama_py()
    if not skill:
        RUN.update(proc=None, task=task, only=only, project=proj, t0=time.time(),
                   block=(card.replace(":gen", "") if card else ""),
                   node="", value=0, max=0, nodeT0=time.time(), done=0,
                   rc=-1, phase="失败", killed=False,
                   label=job["label"], step=job["n"], card=card)
        _log("旧短剧模式未配置 drama.py：请在 config.json 的 skill 里指定；自动/自由画布不受影响")
        return

    cmd = [sys.executable, skill, task, "--project", proj]
    if only:
        cmd += ["--only", only]
    if task in ("images", "videos"):
        cmd += ["--skip-review"]

    RUN.update(proc=None, task=task, only=only, project=proj, t0=time.time(),
               block=(card.replace(":gen", "") if card else ""),
               node="", value=0, max=0, nodeT0=time.time(), done=0,
               rc=None, phase="运行中", killed=False,
               label=job["label"], step=job["n"], card=card)

    # 清掉上一次的失败痕迹：不清的话画布上会一直挂着旧的红字
    if only:
        try:
            path = os.path.join(proj, "drama.json")
            st = layout._load(path)
            pool = (st.get("segments") if only.startswith("P") else st.get("assets")) or []
            dirty = False
            for it in pool:
                if it.get("id") == only and it.pop("error", None) is not None:
                    dirty = True
            if dirty:
                atomic_json(path, st)
        except Exception:
            pass

    # 视频：不再起 drama.py 子进程。短剧和画布共用 apis.json 里那套工作流，
    # 用户自己加的 API 在这一条路径上直接可用（mediarun 负责建图 / 提交 / 收结果）。
    if task == "videos":
        _run_videos_api(job, card)
        return

    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    _log("$ " + " ".join(cmd))
    t_start = time.time()
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             encoding="utf-8", errors="replace", bufsize=1, env=env,
                             cwd=os.path.dirname(skill),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        RUN["phase"] = "启动失败"
        RUN["rc"] = -1
        _log("起不来：%s" % e)
        return
    RUN["proc"] = p
    _reader(p)                 # 在本线程里阻塞读完，读完再接下一条
    RUN["proc"] = None
    _stamp_cost(proj, task, only, time.time() - t_start, RUN.get("rc"))


def _stamp_cost(proj, task, only, sec, rc=None):
    """把这一趟的真实耗时写回 drama.json —— 卡片右上角「跑了多久」就读这个。

    视频那条路（mediarun）自己写，这里只管生图子进程。没出图 / 返回码不是 0 的
    不写，免得卡片上挂着一次失败的时间。
    """
    if task != "images" or not only or rc != 0:
        return
    try:
        path = os.path.join(proj, "drama.json")
        st = layout._load(path)
        for it in st.get("assets") or []:
            if it.get("id") == only and it.get("image"):
                it["costSec"] = round(float(sec), 1)
                atomic_json(path, st)
                break
    except Exception as e:
        print("[DramaCanvas] 写耗时失败：%s" % e, flush=True)


def _run_videos_api(job, card):
    """短剧单段视频：在进程内直接跑注册表里那套工作流（和自由画布同一个来源）。

    进度照样写进 RUN：block 是该段卡片，step/total 是第几段，value/max 来自 ComfyUI 的
    progress 事件（bridge 顶上的 send_sync 钩子全局生效，不用额外接）。
    """
    proj, only = job["project"], job["only"]
    RUN["inline"] = True
    RUN["stop"] = False
    RUN["block"] = (card or "").replace(":gen", "")
    RUN["phase"] = "运行中"

    def _prog(sid, i, n):
        RUN["block"] = "V_%s" % sid
        RUN["card"] = "V_%s:gen" % sid
        RUN["step"], RUN["total"] = i, n
        RUN["nodeT0"] = time.time()
        RUN["value"], RUN["max"] = 0, 0

    def _stop():
        return bool(RUN.get("stop"))

    try:
        r = MR.run_videos(proj, only=only, log=_log, stop=_stop, progress=_prog)
        RUN["done"] = int(RUN.get("done") or 0) + int(r.get("done") or 0)
        if RUN.get("stop"):
            RUN["phase"] = "已强制终止"
            RUN["rc"] = -1
        elif r.get("failed"):
            RUN["phase"] = "出错"
            RUN["rc"] = -1
            for e in (r.get("errors") or [])[:3]:
                _log("  [×] " + e)
        else:
            RUN["phase"] = "完成"
            RUN["rc"] = 0
    except Exception as e:
        import traceback
        traceback.print_exc()
        RUN["rc"] = -1
        RUN["phase"] = "出错"
        _log("执行异常：%s" % e)
    finally:
        RUN["inline"] = False
        _log("—— 视频任务结束，返回码 %s ——" % RUN["rc"])


def _reader(proc):
    for line in proc.stdout:
        _log(line)
        s = line.strip()
        if s.startswith("[") and "/" in s[:6]:
            # [1/3] c1｜character  /  [1/3] P01｜...
            try:
                tag = s.split("]", 1)[1].strip().split("｜")[0].strip()
                if tag.startswith("P"):
                    RUN["block"] = "V_%s" % tag
                elif tag:
                    RUN["block"] = "A_%s" % tag
                RUN["nodeT0"] = time.time()
                RUN["value"], RUN["max"] = 0, 0
            except Exception:
                pass
        elif s.startswith("已入队"):
            try:
                tag = s.split("已入队", 1)[1].split("（")[0].strip()
                RUN["block"] = ("V_%s" if tag.startswith("P") else "A_%s") % tag
                RUN["nodeT0"] = time.time()
            except Exception:
                pass
        elif s.startswith("[✓]") or s.startswith("  [✓]"):
            RUN["done"] = int(RUN.get("done") or 0) + 1
    proc.wait()
    RUN["rc"] = proc.returncode
    if RUN.get("killed"):
        RUN["phase"] = "已强制终止"
    else:
        RUN["phase"] = "完成" if proc.returncode == 0 else "出错"
    _log("—— 进程结束，返回码 %s ——" % proc.returncode)


@routes.post("/drama/api/queue")
async def drama_queue(request):
    """下一批任务：整批摆进队列（一次只跑一个，跑完自动接下一个）。

    jobs = [{n, task, only, card, label}, ...]，按数组顺序执行。
    只给 from（步骤号）也行 → 按 drama.json 里的运行顺序，从第 from 步往后全排上。
    已有任务在跑时不打断它，新的等待队列直接顶替旧的等待队列。
    """
    body = await request.json()
    proj = (body.get("project") or _project()).strip()
    if not proj or not os.path.isfile(os.path.join(proj, "drama.json")):
        return _err("项目不对：%s" % proj)
    jobs = body.get("jobs")
    if not isinstance(jobs, list):
        frm = body.get("from", body.get("n", body.get("step")))
        if frm is not None and str(frm).strip() != "":
            try:
                frm = int(float(frm))
            except Exception:
                return _err("from 不是数字：%s" % frm)
            order = layout.build_spec(proj).get("order") or []
            jobs = [o for o in order if o["n"] >= frm]
            if not jobs:
                return _err("第 %d 步之后没有可跑的节点（共 %d 步）"
                            % (frm, order[-1]["n"] if order else 0))
        else:
            jobs = [{"task": body.get("task"), "only": body.get("only"),
                     "n": body.get("n") or 1, "label": body.get("label") or ""}]
    n, msg = _enqueue(jobs, proj)
    if not n:
        return _err(msg or "没有可跑的任务")
    return _ok(queued=n, pending=_queue_snapshot(),
               running=bool(RUN["proc"] is not None and RUN["proc"].poll() is None))


@routes.post("/drama/api/run_from")
async def drama_run_from(request):
    """从第 N 步开始往后跑（agent 最常用的一条：{"n": 4}）。"""
    body = await request.json()
    proj = (body.get("project") or _project()).strip()
    if not proj or not os.path.isfile(os.path.join(proj, "drama.json")):
        return _err("项目不对：%s" % proj)
    try:
        frm = int(float(body.get("n")))
    except Exception:
        return _err("缺 n（第几步开始）")
    order = layout.build_spec(proj).get("order") or []
    jobs = [o for o in order if o["n"] >= frm]
    if not jobs:
        return _err("第 %d 步之后没有可跑的节点（共 %d 步）"
                    % (frm, order[-1]["n"] if order else 0))
    n, msg = _enqueue(jobs, proj)
    if not n:
        return _err(msg or "没有可跑的任务")
    return _ok(queued=n, **{"from": frm}, pending=_queue_snapshot())


@routes.post("/drama/api/run")
async def drama_run(request):
    """单条提交（卡片底部的「重跑」用它）。"""
    body = await request.json()
    proj = (body.get("project") or _project()).strip()
    if not proj or not os.path.isfile(os.path.join(proj, "drama.json")):
        return _err("项目不对：%s" % proj)
    n, msg = _enqueue([body], proj, replace=False)   # 单条：排到队尾，不动已有队列
    if not n:
        return _err(msg or "没有可跑的任务")
    return _ok(queued=n, pending=_queue_snapshot())


@routes.get("/drama/api/runstate")
async def drama_runstate(request):
    p = RUN["proc"]
    alive = bool(p is not None and p.poll() is None) or bool(RUN.get("inline"))
    now = time.time()
    q = _queue_snapshot()
    return _ok(
        running=alive, busy=_busy(), inline=bool(RUN.get("inline")),
        task=RUN["task"], only=RUN["only"], block=RUN["block"],
        card=RUN["card"], step=RUN["step"], label=RUN["label"],
        node=RUN["node"], value=RUN["value"], max=RUN["max"],
        elapsed=round(now - RUN["t0"], 1) if (alive and RUN["t0"]) else 0,
        nodeElapsed=round(now - RUN["nodeT0"], 1) if (alive and RUN["nodeT0"]) else 0,
        done=RUN["done"], phase=RUN["phase"], rc=RUN["rc"],
        queue=q, queued=len(q),
        logs=RUN["logs"][-14:],
    )


@routes.post("/drama/api/stop")
async def drama_stop(request):
    """软停：不再往队列里加，清掉等待中的；正在跑的那一个照常跑完。"""
    n = _clear_queue()
    alive = bool(RUN["proc"] is not None and RUN["proc"].poll() is None)
    if not alive and not n:
        return _ok(cancelled=0, running=False, reason="没有在跑的任务")
    return _ok(cancelled=n, running=alive)


@routes.post("/drama/api/kill")
async def drama_kill(request):
    """硬停：连正在生成的那一个一起掐掉（画布左下角的停止键）。"""
    _clear_queue()
    if RUN.get("inline"):
        # 视频是进程内跑的：打停止标记，再让 ComfyUI 中断当前那一条（进程内中断，不发 HTTP）
        RUN["killed"] = True
        RUN["stop"] = True
        FC.interrupt_comfy()
        RUN["phase"] = "已强制终止"
        return _ok(stopped=True, inline=True)
    p = RUN["proc"]
    if p is None or p.poll() is not None:
        return _ok(stopped=False, reason="没有正在生成的任务")
    RUN["killed"] = True          # 先打标记：_reader 那边结束时会据此把 phase 写成「已强制终止」
    try:
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"],
                       capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        p.terminate()
    RUN["phase"] = "已强制终止"
    return _ok(stopped=True, pid=p.pid)


@routes.post("/drama/api/reload")
async def drama_reload(request):
    try:
        PromptServer.instance.send_sync("drama_reload", {"project": _project()})
    except Exception:
        pass
    return _ok(project=_project())


# ------------------------------------------------- 本地全自动短剧 SKILL 控制设置
@routes.get("/drama/api/skill-settings")
async def drama_skill_settings_get(request):
    """技能搭画布前先读这套；跟具体项目无关，存在插件目录里。"""
    return _ok(settings=FC.load_skill_settings(), ratios=FC.RATIOS)


@routes.post("/drama/api/skill-settings")
async def drama_skill_settings_post(request):
    try:
        body = await request.json()
    except Exception:
        return _err("缺 JSON body")
    patch = body.get("settings") if isinstance(body, dict) else None
    if not isinstance(patch, dict):
        return _err("缺 settings")
    return _ok(settings=FC.save_skill_settings(patch))


# ====================================================================
# 自由画布：可单独使用，节点自己摆，生成走用户自己配的 API 工作流
# ====================================================================
@routes.get("/drama/api/free/list")
async def free_list(request):
    return _ok(root=FC.out_root(), trash=FC._trash_dir(),
               canvases=FC.list_canvases(),
               current=read_cfg().get("canvas") or "")


@routes.post("/drama/api/free/new")
async def free_new(request):
    body = await request.json()
    name = FC.safe_name(body.get("name"), "画布-" + time.strftime("%m%d-%H%M%S"))
    if os.path.isfile(FC._cpath(name)) and not body.get("overwrite"):
        return _err("画布已存在：%s（换个名字，或加 overwrite=true）" % name)
    doc = FC.blank_canvas(name, name, body.get("kind") or "free")
    if body.get("kind") == "auto":
        doc["kind"] = "auto"          # 技能搭的「自动短剧画布」
    if body.get("nodes"):
        doc["nodes"] = body["nodes"]
    if body.get("links"):
        doc["links"] = body["links"]
    FC.save_canvas(doc)
    write_cfg(dict(read_cfg(), canvas=name))
    _notify("")
    print("[DramaCanvas] 新建画布：%s" % name, flush=True)
    return _ok(canvas=doc, root=FC.canvas_dir())


@routes.post("/drama/api/free/open")
async def free_open(request):
    body = await request.json()
    cid = FC.safe_name(body.get("id") or body.get("name"), "")
    doc = FC.load_canvas(cid) if cid else None
    if not doc:
        return _err("找不到画布：%s" % (cid or "（没给名字）"), 404)
    write_cfg(dict(read_cfg(), canvas=cid))
    _notify("")
    return _ok(canvas=doc)


@routes.post("/drama/api/free/save")
async def free_save(request):
    body = await request.json()
    cid = FC.safe_name(body.get("id") or body.get("name") or read_cfg().get("canvas"), "")
    if not cid:
        return _err("先给画布起个名字")
    doc = FC.load_canvas(cid) or FC.blank_canvas(cid, cid)
    for k in ("name", "nodes", "links", "view"):
        if k in body:
            doc[k] = body[k]
    if body.get("kind") in ("auto", "free"):
        doc["kind"] = body["kind"]
    doc["id"] = cid
    doc = FC.save_canvas(doc)
    write_cfg(dict(read_cfg(), canvas=cid))
    return _ok(canvas=doc, path=FC._cpath(cid), rel=os.path.basename(FC._cpath(cid)))


@routes.post("/drama/api/free/delete")
async def free_delete(request):
    """从画布列表里移除。只挪走画布 json（到 output/画布回收站/），产物图 / 视频不删。"""
    body = await request.json()
    cid = FC.safe_name(body.get("id") or body.get("name"), "")
    if not cid:
        return _err("缺 id")
    # 挪文件是同步 IO，放线程里跑，前端不卡、ComfyUI 也不卡
    import asyncio
    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(None, FC.delete_canvas, cid)
    if ok and (read_cfg().get("canvas") or "") == cid:
        write_cfg(dict(read_cfg(), canvas=""))
    return _ok(deleted=ok, id=cid, trash=FC._trash_dir())


@routes.post("/drama/api/free/import")
async def free_import(request):
    """导入画布：{path: 本机 json 路径} 或 {doc: 前端选文件读出的 JSON}。

    同名画布已存在会改名（-2、-3…）；给 path 时同目录的图 / 视频一起复制过来。
    """
    body = await request.json()
    path = (body.get("path") or "").strip()
    doc = body.get("doc")
    if not path and not isinstance(doc, dict):
        return _err("填一个画布 json 的路径，或者选个文件")
    import asyncio
    loop = asyncio.get_running_loop()

    def _do():
        return FC.import_canvas(path=path or None, doc=doc)

    try:
        r = await loop.run_in_executor(None, _do)
    except Exception as e:
        return _err(str(e))
    write_cfg(dict(read_cfg(), canvas=r["name"]))
    return _ok(name=r["name"], renamed=r["renamed"], files=r["files"],
               path=r["path"], canvas=r["canvas"])


@routes.get("/drama/api/free")
async def free_get(request):
    cid = FC.safe_name(request.query.get("id") or read_cfg().get("canvas"), "")
    if not cid:
        return _ok(canvas=None, reason="还没有打开画布")
    doc = FC.load_canvas(cid)
    if not doc:
        return _ok(canvas=None, reason="画布文件不在了：%s" % cid)
    return _ok(canvas=doc, apis=FC.api_public())


# ------------------------------------------------------- 参数真实类型 / 下拉全表
# 工作流 JSON 里只留「当前值」，看不出这个输入其实是个下拉框，更看不出下拉里有哪些项
# —— 于是 clip_name / type / device / aspect_ratio 这些全被当成文本框让人手敲。
# 下拉项只有 ComfyUI 自己的 /object_info 知道，这里去问一遍，把整份列表带上。
_OI_CACHE = {}      # class_type → (取的时刻, 输入声明或 None)
_OI_TTL = 600.0


def _spec_schema(spec):
    """object_info 里的一条输入声明 → {type, options?, min?, max?, step?}。"""
    if not isinstance(spec, (list, tuple)) or not spec:
        return None
    t = spec[0]
    opt = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if isinstance(t, (list, tuple)):          # 老格式：直接把选项列表当类型
        return {"type": "enum", "options": [str(x) for x in t][:400]}
    if not isinstance(t, str):
        return None
    kind = t.upper()
    if kind == "COMBO":                        # 新格式：["COMBO", {"options": [...]}]
        opts = opt.get("options")
        if not isinstance(opts, (list, tuple)):
            return None
        return {"type": "enum", "options": [str(x) for x in opts][:400]}
    if kind == "INT":
        return {"type": "int", "min": opt.get("min"), "max": opt.get("max"),
                "step": opt.get("step", 1)}
    if kind == "FLOAT":
        return {"type": "float", "min": opt.get("min"), "max": opt.get("max"),
                "step": opt.get("step", 0.01)}
    if kind == "BOOLEAN":
        return {"type": "bool"}
    if kind == "STRING":
        return {"type": "text"}
    return None


async def _wf_schema(wf):
    """{ "节点:输入": schema } —— 每个标量输入的真实类型 + 整份下拉表。"""
    wf = wf if isinstance(wf, dict) else {}
    base = "http://127.0.0.1:%d" % getattr(PromptServer.instance, "port", 8188)
    cts = sorted({str((v or {}).get("class_type") or "") for v in wf.values()
                  if isinstance(v, dict)})
    cts = [c for c in cts if c]
    specs = {}
    if cts:
        try:
            import asyncio
            import aiohttp
            now = time.time()

            async def one(ct, sess):
                hit = _OI_CACHE.get(ct)
                if hit and now - hit[0] < _OI_TTL:
                    return hit[1]
                spec = None
                try:
                    async with sess.get(base + "/object_info/" + ct, timeout=8) as r:
                        d = await r.json(content_type=None)
                    i = ((d or {}).get(ct) or {}).get("input") or {}
                    spec = {"required": i.get("required") or {},
                            "optional": i.get("optional") or {}}
                except Exception:
                    spec = None
                _OI_CACHE[ct] = (now, spec)
                return spec

            async with aiohttp.ClientSession() as sess:
                got = await asyncio.gather(*[one(c, sess) for c in cts],
                                           return_exceptions=True)
            for ct, sp in zip(cts, got):
                if isinstance(sp, dict):
                    specs[ct] = sp
        except Exception as e:
            print("[DramaCanvas] 取 object_info 失败，参数只能按值猜类型：%s" % e, flush=True)
    out = {}
    for nid, nd in wf.items():
        if not isinstance(nd, dict):
            continue
        spec = specs.get(str(nd.get("class_type") or "")) or {}
        req = spec.get("required") or {}
        optd = spec.get("optional") or {}
        ins = nd.get("inputs") or {}
        if not isinstance(ins, dict):
            continue
        for k, v in ins.items():
            if isinstance(v, (list, dict)):
                continue
            sp = _spec_schema(req.get(k) if k in req else optd.get(k))
            if sp:
                out["%s:%s" % (nid, k)] = sp
    return out


def _apply_schema(items, smap):
    """把真实类型 / 整份下拉表铺回 expose、cand。返回改了几项。"""
    n = 0
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        sp = smap.get(str(it.get("key") or ""))
        if not sp:
            continue
        it["type"] = sp.get("type") or it.get("type") or "text"
        opts = sp.get("options")
        if opts:
            it["options"] = list(opts)
        elif sp.get("type") != "enum":
            it.pop("options", None)
        n += 1
    return n


@routes.post("/drama/api/apis/schema")
async def apis_schema(request):
    """按工作流问一遍 object_info：每个输入到底是什么类型、下拉里有哪几项。"""
    body = await request.json()
    wf = body.get("workflow")
    if isinstance(wf, str):
        try:
            wf = json.loads(wf)
        except Exception as e:
            return _err("JSON 解析失败：%s" % e)
    if isinstance(wf, dict) and isinstance(wf.get("prompt"), dict):
        wf = wf["prompt"]
    if not isinstance(wf, dict) or not wf:
        return _err("不是一份工作流")
    smap = await _wf_schema(wf)
    return _ok(schema=smap, count=len(smap))


@routes.post("/drama/api/apis/upload")
async def apis_upload(request):
    """工作流设置页的上传：把读出来的 JSON 直接存成一套 API（探测 + 补类型）。"""
    body = await request.json()
    wf = body.get("workflow")
    if isinstance(wf, str):
        try:
            wf = json.loads(wf)
        except Exception as e:
            return _err("不是合法 JSON：%s" % e)
    if isinstance(wf, dict) and isinstance(wf.get("prompt"), dict):
        wf = wf["prompt"]
    if not isinstance(wf, dict) or not wf:
        return _err("这份文件不像 ComfyUI 的 API 工作流")
    det = FC.detect(wf)
    kind = str(body.get("kind") or "").strip()
    # 2026-11-29：以用户点的那一组为准，只有没带类型时才按工作流自己认。
    # 以前只认 "other"、其余一律丢掉重猜 —— 视频工作流只要不是原生 SaveVideo 收尾，
    # 就会被判成图、塞进「图生图 / 文生图」，用户还以为自己点错了柜子。
    if kind not in FC.API_KINDS:
        kind = ""
    warn = ""
    if not kind:
        if det.get("outKind") == "video":
            kind = "video"
        elif (det.get("bind") or {}).get("image"):
            kind = "i2i"
        else:
            kind = "t2i"
    elif kind in ("video", "t2i", "i2i") and det.get("outKind"):
        want = "video" if kind == "video" else "image"
        if det["outKind"] != want:
            warn = ("识别到这套工作流的产出是%s，跟所选的「%s」不一致；"
                    "已按所选存下来，可以在「工作流设置」里改类型。"
                    % ("视频" if det["outKind"] == "video" else "图片",
                       FC.API_KIND_LABELS.get(kind, kind)))
    name = str(body.get("name") or "").strip() or os.path.splitext(
        str(body.get("filename") or "工作流"))[0]
    smap = await _wf_schema(wf)
    _apply_schema(det.get("expose"), smap)
    _apply_schema(det.get("cand"), smap)
    d = FC.load_apis()
    apis = d.setdefault("apis", {})
    base = re.sub(r"[^a-z0-9\-]+", "-", name.lower()).strip("-") or "api"
    aid = base + "-" + time.strftime("%H%M%S")
    api = {"id": aid, "name": name, "kind": kind, "workflow": wf,
           "expose": det["expose"], "cand": det.get("cand") or [],
           "bind": det["bind"], "out": det["out"], "outKind": det.get("outKind"),
           "model": det.get("model"), "lora": det.get("lora"), "builtin": False}
    apis[aid] = api
    FC.save_apis(d)
    print("[DramaCanvas] 上传工作流：%s（%s，%d 节点）"
          % (name, kind, len(wf)), flush=True)
    return _ok(api=api, apis=FC.api_public().get("apis") or [], warn=warn)


@routes.post("/drama/api/upload")
async def drama_upload(request):
    """预览区选图/选音/选视频 → 落到 ComfyUI 的 input 目录，回文件名。

    画布的「选文件」带 ?sub=_drama：收进 input/_drama/，不跟 input 根目录里的
    现成素材混在一起（老进程不认这个参数时会退回 input 根目录，照样能用）。
    """
    root = FC.input_root()
    sub = FC.safe_name(str(request.query.get("sub") or "").strip(), "")
    if sub:
        root = os.path.join(root, sub)
    os.makedirs(root, exist_ok=True)
    out = []
    try:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name != "files" or not part.filename:
                continue
            nm = os.path.basename(part.filename.replace("\\", "/"))
            stem, ext = os.path.splitext(nm)
            stem = FC.safe_name(stem, "upload")
            fn, i = stem + ext, 1
            while os.path.exists(os.path.join(root, fn)):
                fn = "%s-%d%s" % (stem, i, ext)
                i += 1
            path = os.path.join(root, fn)
            with open(path, "wb") as fh:
                while True:
                    chunk = await part.read_chunk()
                    if not chunk:
                        break
                    fh.write(chunk)
            out.append({"filename": fn, "comfy_name": fn, "path": path,
                        "kind": FC._kind_of_file(fn)})
    except Exception as e:
        return _err("上传失败：%s" % e, 500)
    if not out:
        return _err("没收到文件")
    return _ok(files=out)


def _test_run(api, values):
    """跑一次试运行（阻塞，在线程里调）：按今天的值填工作流 → 提交 → 等结果。"""
    bind = api.get("bind") or {}
    bimg, baud = bind.get("image") or "", bind.get("audio") or ""
    params, imgs, auds = {}, [], []
    for e in (api.get("expose") or []):
        k = str(e.get("key") or "")
        v = values.get(k)
        if v is None or v == "":
            continue
        t = str(e.get("type") or "")
        if k == bimg or t in ("image", "images"):
            imgs.append(str(v))
        elif k == baud or t in ("audio", "audios"):
            auds.append(str(v))
        elif t == "bool":
            params[k] = bool(v)
        else:
            params[k] = v
    node = {"params": params}
    wf = FC.build_workflow(node, api, {"prompt": None, "images": imgs, "audios": auds})
    blocked = [nd for nd in wf.values()
               if isinstance(nd, dict) and nd.get("_drama_blocked")]
    if blocked:
        nm = blocked[0].get("_drama_blocked") or "必连输入"
        raise RuntimeError("%s 没接上：在工作流里勾上那个参考图/音的输入，并选一个文件" % nm)
    for nd in wf.values():
        nd.pop("_drama_blocked", None)
    pid = FC._submit(wf)
    h = FC._wait(pid, 1800)
    files = FC._scan_outputs(h.get("outputs"))
    if not files:
        raise RuntimeError("跑完了但没有产出（工作流里要有 SaveImage / SaveVideo）")
    f = files[-1]
    return {"file": f["filename"], "kind": FC._kind_of_file(f["filename"]),
            "path": FC._abs_of(f)}


@routes.post("/drama/api/apis/test")
async def apis_test(request):
    """工作流设置页的「运行测试」：用预览区当前的值真跑一遍。"""
    body = await request.json()
    aid = str(body.get("id") or "")
    values = body.get("values") or {}
    api = FC.api_get(aid)
    if not api:
        return _err("没有这套 API：%s" % aid, 404)
    if not isinstance(values, dict):
        return _err("values 不对")
    try:
        import asyncio
        loop = asyncio.get_running_loop()
        out = await loop.run_in_executor(None, _test_run, api, values)
    except Exception as e:
        return _err(str(e)[:400], 500)
    return _ok(**out, name=api.get("name"))


# ------------------------------------------------------------------ API 管理
@routes.get("/drama/api/apis")
async def apis_list(request):
    d = FC.load_apis()
    pub = FC.api_public()
    aid = request.query.get("id") or ""
    if aid:
        a = (d.get("apis") or {}).get(aid)
        if not a:
            return _err("没有这套 API：%s" % aid, 404)
        try:
            smap = await _wf_schema(a.get("workflow") or {})
            _apply_schema(a.get("expose"), smap)
            _apply_schema(a.get("cand"), smap)
        except Exception as e:
            print("[DramaCanvas] 参数类型补齐失败（照旧显示）：%s" % e, flush=True)
        pub["api"] = a
    return _ok(**pub)


@routes.post("/drama/api/apis")
async def apis_upsert(request):
    """新增 / 更新一套 API。

    {id?, name, kind, workflow?, expose?, bind?, out?}
    没给 expose 但有 workflow → 自动探测；改 workflow 时也自动重探。
    """
    body = await request.json()
    d = FC.load_apis()
    apis = d.setdefault("apis", {})
    aid = str(body.get("id") or "").strip()
    if not aid:
        base = re.sub(r"[^a-z0-9\-]+", "-", str(body.get("name") or "api").lower()).strip("-")
        aid = (base or "api") + "-" + time.strftime("%H%M%S")
    old = apis.get(aid) or {}
    kind = str(body.get("kind") or old.get("kind") or "t2i")
    if kind not in FC.API_KINDS:
        return _err("kind 只能是 t2i / i2i / video / other")
    wf = body.get("workflow")
    if wf is None:
        wf = old.get("workflow")
    if not isinstance(wf, dict) or not wf:
        return _err("没有工作流：把 ComfyUI 导出的 API 格式 JSON 贴进来")

    api = dict(old)
    api.update({"id": aid, "name": str(body.get("name") or old.get("name") or aid),
                "kind": kind, "workflow": wf,
                "builtin": bool(old.get("builtin")) and wf == old.get("workflow")})
    wf_changed = body.get("workflow") is not None and body["workflow"] != old.get("workflow")
    if wf_changed or not old.get("expose"):
        det = FC.detect(wf)
        api["expose"] = det["expose"]
        api["cand"] = det.get("cand") or []
        api["bind"] = det["bind"]
        api["out"] = det["out"]
        api["outKind"] = det["outKind"]
        api["model"] = det.get("model")
        api["lora"] = det.get("lora")
    elif "model" not in api or "lora" not in api or "cand" not in api:
        det = FC.detect(wf)
        api["model"] = det.get("model")
        api["lora"] = det.get("lora")
        if "cand" not in api:
            api["cand"] = det.get("cand") or []
    if isinstance(body.get("expose"), list):
        keep = [e for e in body["expose"] if isinstance(e, dict)]
        kept = {str(e.get("key")) for e in keep}
        # 被取消勾选的旧参数退回候选列表，下次进编辑页还能勾回来
        cand = [c for c in (api.get("cand") or []) if str(c.get("key")) not in kept]
        have = {str(c.get("key")) for c in cand}
        for e in (old.get("expose") or []):
            k = str(e.get("key"))
            if k and k not in kept and k not in have:
                it = dict(e)
                it["on"] = False
                cand.append(it)
                have.add(k)
        api["cand"] = cand
        api["expose"] = keep
    # 前端节点图上没勾的那些（连同改过的显示名）一并存回来，
    # 下次进编辑页还照旧显示自己起的名字，不用重新探测
    if isinstance(body.get("cand"), list):
        api["cand"] = [c for c in body["cand"] if isinstance(c, dict) and c.get("key")]
    for k in ("bind", "out"):
        if isinstance(body.get(k), dict if k == "bind" else str):
            api[k] = body[k]
    # 存盘前把真实类型 / 整份下拉表补齐：以后画布参数面板直接就是下拉，不用再手敲
    try:
        smap = await _wf_schema(wf)
        _apply_schema(api.get("expose"), smap)
        _apply_schema(api.get("cand"), smap)
    except Exception as e:
        print("[DramaCanvas] 保存时补参数类型失败（照旧存）：%s" % e, flush=True)
    apis[aid] = api

    # 改了类型：把旧类型上「这条是默认」的指针清掉，否则它会继续占着旧柜子的默认位
    # （api_public 算 default 是拿 defaults[kind] 比 id，旧条目留着不会报错，但会误导）
    old_kind = str(old.get("kind") or "")
    dm = d.setdefault("defaults", {})
    if old_kind and old_kind != kind and dm.get(old_kind) == aid:
        dm.pop(old_kind, None)
    if body.get("makeDefault") or not dm.get(kind):
        dm[kind] = aid
    FC.save_apis(d)
    print("[DramaCanvas] 保存 API：%s（%s，%d 个节点）" % (api["name"], kind, len(wf)), flush=True)
    return _ok(api=api, defaults=d.get("defaults"))


@routes.post("/drama/api/apis/delete")
async def apis_delete(request):
    body = await request.json()
    d = FC.load_apis()
    aid = str(body.get("id") or "")
    if aid not in (d.get("apis") or {}):
        return _err("没有这套 API：%s" % aid, 404)
    kind = d["apis"][aid].get("kind")
    d["apis"].pop(aid, None)
    if (d.get("defaults") or {}).get(kind) == aid:
        rest = [a["id"] for a in d["apis"].values() if a.get("kind") == kind]
        d.setdefault("defaults", {})[kind] = rest[0] if rest else ""
    FC.save_apis(d)
    return _ok(deleted=aid, defaults=d.get("defaults"))


@routes.post("/drama/api/apis/default")
async def apis_default(request):
    body = await request.json()
    d = FC.load_apis()
    aid = str(body.get("id") or "")
    a = (d.get("apis") or {}).get(aid)
    if not a:
        return _err("没有这套 API：%s" % aid, 404)
    d.setdefault("defaults", {})[a["kind"]] = aid
    FC.save_apis(d)
    return _ok(defaults=d["defaults"])


@routes.post("/drama/api/apis/detect")
async def apis_detect(request):
    """只探测不保存：前端加 API 时先看看能露出哪些参数。"""
    body = await request.json()
    wf = body.get("workflow")
    if isinstance(wf, str):
        try:
            wf = json.loads(wf)
        except Exception as e:
            return _err("JSON 解析失败：%s" % e)
    if isinstance(wf, dict) and isinstance(wf.get("prompt"), dict):
        wf = wf["prompt"]           # 有人直接贴 /prompt 的整包
    if not isinstance(wf, dict) or not wf:
        return _err("不是一份工作流")
    det = FC.detect(wf)
    det["nodes"] = len(wf)
    det["classes"] = sorted({str((v or {}).get("class_type")) for v in wf.values()
                             if isinstance(v, dict)})
    return _ok(**det)


@routes.post("/drama/api/apis/import")
async def apis_import(request):
    """从磁盘上的 .json 导入一份工作流（粘贴不方便时用）。"""
    body = await request.json()
    p = os.path.abspath(str(body.get("path") or "").strip())
    if not p or not os.path.isfile(p):
        return _err("文件不存在：%s" % p, 404)
    wf = FC.read_json(p, None)
    if not isinstance(wf, dict):
        return _err("不是合法的 JSON 对象")
    if isinstance(wf.get("prompt"), dict):
        wf = wf["prompt"]
    det = FC.detect(wf)
    det["nodes"] = len(wf)
    det["path"] = p
    det["suggestName"] = os.path.splitext(os.path.basename(p))[0]
    return _ok(**det)


# ------------------------------------------------------------------ 素材
@routes.get("/drama/api/inputs")
async def inputs_list(request):
    """input 目录里能当素材的文件（加载图片 / 加载音频节点选文件用）。"""
    root = FC.input_root()
    sub = (request.query.get("dir") or "").replace("\\", "/").strip("/")
    base = os.path.realpath(os.path.join(root, sub)) if sub else root
    if not base.startswith(os.path.realpath(root)):
        return _err("越界")
    imgs, auds, vids = [], [], []
    try:
        for nm in sorted(os.listdir(base)):
            p = os.path.join(base, nm)
            if os.path.isdir(p):
                continue
            k = FC._kind_of_file(nm)
            rel = (sub + "/" + nm).lstrip("/") if sub else nm
            if k == "image":
                imgs.append({"name": nm, "path": rel})
            elif k == "audio":
                auds.append({"name": nm, "path": rel})
            elif k == "video":
                vids.append({"name": nm, "path": rel})
    except Exception as e:
        return _err("读不了 input 目录：%s" % e, 500)
    return _ok(root=root, images=imgs, audios=auds, videos=vids)


# ------------------------------------------------------- 原生节点库（画布左侧）
# 画布左侧那个「节点」按钮列的清单就是这里给的：直接抄 ComfyUI 自己的 /object_info，
# 但只留画布用得上的几项（列表里不带 input，省得几 MB）。
# 落卡时再按 ct 单独取一次完整定义，连同卡片一起存档 —— 之后运行时「现用现转」，
# 不需要再把这份定义写进 apis.json。
_OI_ALL = {"t": 0.0, "d": None, "zh": 0.0}
_OI_ALL_TTL = 600.0

# 中文名：跟着插件目录里的 zh.json 走。改词表不用重启，下一次重建节点表就读到新的。
_ZH = {"d": None, "t": -1.0}


def _zh_dict():
    """{cats:{分类段小写:中文}, nodes:{类名:中文}}。文件没有 / 读坏了都退回空表。
    词表放在 web/zh.json：前端也直接取这一份（Ctrl+F5 就能换，不用重启）。"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "zh.json")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return {"cats": {}, "nodes": {}}
    if _ZH["d"] is not None and _ZH["t"] == mt:
        return _ZH["d"]
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f) or {}
        d = {"cats": {str(k).strip().lower(): str(v) for k, v in (raw.get("cats") or {}).items()},
             "nodes": {str(k): str(v) for k, v in (raw.get("nodes") or {}).items()}}
    except Exception:
        d = {"cats": {}, "nodes": {}}
    _ZH["d"], _ZH["t"] = d, mt
    return d


def _zh_cat(cat, cats):
    """分类名逐段翻译：image/upscaling → 图像/放大；没收录的段保留原文。"""
    if not cat:
        return "其他"
    segs = [s.strip() for s in str(cat).split("/") if s.strip()]
    return "/".join(cats.get(s.lower(), s) for s in segs) or "其他"


def _slim_spec(sp):
    """输入声明瘦身：tooltip / python_module 这些不参与画布渲染，但一份工作流能带十几万字。
    卡片定义要跟着画布存档走，只留画布真会用到的键。"""
    if isinstance(sp, (list, tuple)) and len(sp) >= 2 and isinstance(sp[1], dict):
        keep = ("default", "min", "max", "step", "multiline", "forceInput", "round",
                "control_after_generate", "options")
        return [sp[0], {k: v for k, v in sp[1].items() if k in keep}]
    return sp


def _slim_decls(d):
    if not isinstance(d, dict):
        return {}
    return {k: _slim_spec(v) for k, v in d.items()}


async def _object_info_all():
    """整份 object_info 的精简版：{ct: {name, cat, input, input_order, output, output_name, node}}"""
    now = time.time()
    zh = _zh_dict()
    zh_t = _ZH["t"]
    if (_OI_ALL["d"] is not None and now - _OI_ALL["t"] < _OI_ALL_TTL
            and _OI_ALL["zh"] == zh_t):
        return _OI_ALL["d"]
    base = "http://127.0.0.1:%d" % getattr(PromptServer.instance, "port", 8188)
    import aiohttp
    async with aiohttp.ClientSession() as sess:
        async with sess.get(base + "/object_info", timeout=45) as r:
            raw = await r.json(content_type=None)
    out = {}
    for ct, inf in (raw or {}).items():
        if not isinstance(inf, dict):
            continue
        # 画布内部收尾节点，不放进节点库（拖进来也没用）
        if str(ct) in ("DramaCanvasCollect",):
            continue
        inp = inf.get("input") or {}
        iorder = inf.get("input_order")
        if not isinstance(iorder, dict):
            iorder = {k: list((v or {}).keys()) for k, v in inp.items() if isinstance(v, dict)}
        out[str(ct)] = {
            "ct": str(ct),
            "name": zh["nodes"].get(str(ct)) or str(inf.get("display_name") or ct),
            "cat": _zh_cat(inf.get("category"), zh["cats"]),
            "input": {"required": _slim_decls(inp.get("required")),
                      "optional": _slim_decls(inp.get("optional"))},
            "input_order": iorder,
            "output": inf.get("output") or [],
            "output_name": inf.get("output_name") or [],
            "node": bool(inf.get("output_node")),
        }
    if out:
        _OI_ALL["d"] = out
        _OI_ALL["t"] = now
        _OI_ALL["zh"] = zh_t
    return out


@routes.get("/drama/api/nodes")
async def nodes_list(request):
    """节点清单（轻量）：只给搜索/分组要用的字段。"""
    try:
        allnodes = await _object_info_all()
    except Exception as e:
        return _err("取不到 ComfyUI 的节点表：%s" % e, 500)
    items = []
    for ct, d in allnodes.items():
        items.append({"ct": ct, "name": d["name"], "cat": d["cat"],
                      "out": d.get("output") or [], "node": d.get("node")})
    items.sort(key=lambda x: (x["cat"], x["name"].lower()))
    return _ok(total=len(items), nodes=items)


@routes.get("/drama/api/node")
async def node_one(request):
    """单个节点的完整定义（落卡时取一次，跟卡片一起存）。"""
    ct = str(request.query.get("ct") or "").strip()
    if not ct:
        return _err("要给 ct")
    try:
        allnodes = await _object_info_all()
    except Exception as e:
        return _err("取不到 ComfyUI 的节点表：%s" % e, 500)
    d = allnodes.get(ct)
    if not d:
        return _err("没有这个节点：%s" % ct, 404)
    return _ok(node=d)


# ------------------------------------------------------------------ 跑图
@routes.post("/drama/api/free/run")
async def free_run(request):
    """跑自由画布的节点图。

    {id, nodes:[...], links:[...], targets:[nodeId]?, focus:nodeId?}
    targets 空 = 全部生成节点；focus = 从这张卡在计划里的位置往后整条排
    （自动短剧画布的「从这里继续运行」）。
    前端每次都把整张图发过来，跑的就是屏幕上看到的那一份。
    """
    body = await request.json()
    cid = FC.safe_name(body.get("id") or read_cfg().get("canvas"), "")
    nodes, links, targets = body.get("nodes"), body.get("links"), body.get("targets")
    if not isinstance(nodes, list):
        doc = FC.load_canvas(cid) if cid else None
        if not doc:
            return _err("没给 nodes，也读不到画布")
        nodes, links = doc.get("nodes") or [], doc.get("links") or []
    n, msg = FC.start(cid, targets or [], nodes, links or [],
                      from_here=bool(body.get("fromHere")),
                      focus=(body.get("focus") or None))
    if not n:
        return _err(msg or "没有可跑的节点")
    return _ok(queued=n, plan=msg, state=FC.runstate())


@routes.get("/drama/api/free/runstate")
async def free_runstate(request):
    return _ok(**FC.runstate())


@routes.post("/drama/api/free/stop")
async def free_stop(request):
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    # stop 里有文件/HTTP 动作，丢线程跑：别占住 aiohttp 的事件循环（占住会把自己发的
    # 请求一起堵死，等到超时才返回，删除画布就卡在这儿）。
    import asyncio
    loop = asyncio.get_running_loop()
    n = await loop.run_in_executor(
        None, lambda: FC.stop(hard=bool(body.get("hard")), clear=bool(body.get("clear"))))
    return _ok(cancelled=n, hard=bool(body.get("hard")),
               clear=bool(body.get("clear")))


@routes.get("/drama/api/free/agent")
async def free_agent(request):
    """给 agent 的自由画布说明书。"""
    d = FC.load_apis()
    pub = FC.api_public()
    return _ok(
        root=FC.canvas_dir(),
        canvas_format={"id": "画布名", "nodes": [{"id": "n1", "type": "t2i|i2i|video|prompt|image|audio",
                                                  "x": 0, "y": 0, "params": {}, "apiId": "qwen-t2i"}],
                       "links": [{"id": "l1", "from": "n1", "to": "n2"}]},
        node_types={"prompt": "提示词", "image": "加载图片", "audio": "加载音频",
                    "t2i": "文生图", "i2i": "图生图", "video": "MiniMax H3 视频",
                    "out": "输出（收尾展示）", "cfy": "ComfyUI 原生节点（现用现转）",
                    "script": "完整剧本文本（只读展示，不跑）"},
        canvas_kinds={"free": "自由画布：一点一个，用户自己排队",
                      "auto": "自动短剧画布：一点全部按序排队，停止连队列一起清"},
        apis=[{"id": a["id"], "name": a["name"], "kind": a["kind"], "default": a["default"],
               "expose": [e["key"] for e in a["expose"]]} for a in pub["apis"]],
        endpoints=[
            {"method": "GET", "path": "/drama/api/free/list", "desc": "画布列表（含回收站路径 trash）"},
            {"method": "POST", "path": "/drama/api/free/new", "body": {"name": "画布名"}, "desc": "新建画布"},
            {"method": "POST", "path": "/drama/api/free/import",
             "body": {"path": "F:/.../xxx.json"}, "desc": "导入画布（也给 {doc: {...}}；同名自动加 -2）"},
            {"method": "POST", "path": "/drama/api/free/delete", "body": {"id": "画布名"},
             "desc": "从列表移除：只挪走画布 json 到 output/画布回收站/，产物不删"},
            {"method": "POST", "path": "/drama/api/free/open", "body": {"id": "画布名"}, "desc": "打开画布"},
            {"method": "POST", "path": "/drama/api/free/save",
             "body": {"id": "画布名", "nodes": [], "links": [], "view": {}}, "desc": "保存整张画布"},
            {"method": "GET", "path": "/drama/api/free?id=画布名", "desc": "读画布 + 可用 API"},
            {"method": "POST", "path": "/drama/api/free/run",
             "body": {"id": "画布名", "targets": ["n1"]}, "desc": "跑（targets 空=全部生成节点）"},
            {"method": "GET", "path": "/drama/api/free/runstate", "desc": "进度 + 结果"},
            {"method": "POST", "path": "/drama/api/free/stop", "desc": "停止排队（hard=true 连当前一起掐）"},
            {"method": "GET", "path": "/drama/api/nodes", "desc": "ComfyUI 节点清单（画布左侧节点库）"},
            {"method": "GET", "path": "/drama/api/node?ct=KSampler", "desc": "单个节点的完整输入/输出声明"},
            {"method": "GET", "path": "/drama/api/apis", "desc": "所有生成 API"},
            {"method": "POST", "path": "/drama/api/apis/detect", "body": {"workflow": {}},
             "desc": "探测一份工作流能露哪些参数"},
            {"method": "POST", "path": "/drama/api/apis",
             "body": {"name": "名字", "kind": "t2i|i2i|video", "workflow": {}, "expose": []},
             "desc": "新增/更新一套 API"},
            {"method": "POST", "path": "/drama/api/apis/default", "body": {"id": "api id"},
             "desc": "设为某类的默认"},
        ],
    )
