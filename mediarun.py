# -*- coding: utf-8 -*-
"""短剧出片 = 直接用「设置」里注册的那套视频工作流（和自由画布同一份 apis.json）。

为什么要有这一层：

以前短剧的视频工作流写死在技能脚本 drama.py 里（minimax-h3.ref2va.api.json，
节点 id 一个个人肉写进 H3_NODE）。用户在画布「设置」里换了自己的工作流，短剧这边
看不到、也用不上，参数面板上还挂着老工作流的开关（FP16 计算 / 显存分块加载）。

现在两边共用一份注册表：

    短剧只负责「这一段要什么」  →  提示词 / 参考图 / 参考音 / 时长 / 种子
    工作流本身 + 参数暴露 + 模型 + LoRA  →  全部来自 apis.json 里那套 API

于是「用户自己添加的 API，短剧也能用」这条自然成立：面板里选哪套就按哪套出片，
参数也是按那套工作流探测出来的 expose 生成，工作流里没有的东西不会出现在面板上。

对外三个函数：
    video_apis()                 注册表里的视频 API（参数面板用）
    pick_api(st)                 当前项目在用的那套（settings.videoApi → 默认）
    plan(proj, only)             不提交，只把每段的提示词 / 参考图 / 参数摊开（排查用）
    run_videos(proj, only, ...)  真出片：逐段 构建 → 提交 → 等 → 落盘 → 写回 drama.json
"""

import json
import os
import re
import shutil
import sys
import time

from . import freecanvas as FC

# 调试开关：每一步都打一行，排查「参数怎么没进去 / 参考图怎么没挂上」用。
# 交付给用户时不刷屏：只在 RUN 的日志区里看得到（bridge 会把 log 收进去）。
DEBUG = True

_MOD = {"drama": None, "err": ""}


def _dbg(tag, msg):
    if DEBUG:
        print("[mediarun] %-8s %s" % (tag, msg), flush=True)


# ------------------------------------------------------------------ 技能模块
def skill_path():
    """可选：旧短剧模式用的 drama.py。只认 config.json.skill，不猜用户目录。"""
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(here, "config.json"), encoding="utf-8") as f:
            p = str((json.load(f) or {}).get("skill") or "").strip()
    except Exception:
        p = ""
    return p if p and os.path.isfile(p) else ""


def skill_dir():
    p = skill_path()
    return os.path.dirname(p) if p else ""


def drama():
    """把用户显式配置的 drama.py 当库用（提示词编译 / 时长 / 种子 / 运镜 / 参考音）。

    节点包独立安装时默认没有这个脚本；自动短剧画布/自由画布不会走到这里。
    只借它的「文本与业务规则」，不借它的工作流。
    """
    if _MOD["drama"] is not None:
        return _MOD["drama"]
    d = skill_dir()
    if not d:
        raise RuntimeError("旧短剧模式需要 drama.py：请在插件 config.json.skill 里指定路径；自动/自由画布不需要它")
    if d not in sys.path:
        sys.path.insert(0, d)
    import drama as m                      # noqa: E402  （路径是运行时才定的）
    _MOD["drama"] = m
    _dbg("1 载入", "drama.py @ %s" % d)
    return m


# ------------------------------------------------------------------ 状态读写
def load_state(proj):
    path = os.path.join(proj, "drama.json")
    with open(path, encoding="utf-8") as f:
        st = json.load(f)
    st["_proj"] = proj                    # voice_binding 内部按这个拼绝对路径
    return st


def save_state(proj, st):
    st = dict(st)
    st.pop("_proj", None)
    st.setdefault("meta", {})["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    path = os.path.join(proj, "drama.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return st


# ------------------------------------------------------------------ API 选择
def video_apis():
    d = FC.load_apis()
    out = []
    for a in (d.get("apis") or {}).values():
        if a.get("kind") == "video":
            out.append(a)
    return out


def pick_api(st=None):
    """项目当前用的视频 API：settings.videoApi → 默认 → 第一套。"""
    d = FC.load_apis()
    apis = d.get("apis") or {}
    aid = str(((st or {}).get("settings") or {}).get("videoApi") or "").strip()
    if aid and aid in apis and apis[aid].get("kind") == "video":
        return apis[aid]
    return FC.api_default("video") or next((a for a in apis.values() if a.get("kind") == "video"), None)


# ------------------------------------------------------------------ 参数映射
# 短剧知道「这一段要多长、几号种子、什么画幅」，但不知道用户的工作流把这两样东西
# 叫什么。按标签认领，认不出来就老实跳过（面板里手改的值优先）。
_ROLES = (
    ("duration", r"时长|秒数|duration|seconds?"),
    ("seed", r"种子|随机种|seed"),
    ("ratio", r"画幅|比例|aspect"),
    ("mega", r"像素|分辨率|megapixel|resolution"),
    ("steps", r"步数|steps?"),
)


def role(e):
    lab = "%s %s" % (e.get("label") or "", e.get("key") or "")
    low = lab.lower()
    for name, rx in _ROLES:
        if re.search(rx, low):
            return name
    return ""


def _ratio_val(e, cur):
    """画幅：工作流的枚举常带后缀（9:16 (Portrait Widescreen)），按前缀对。"""
    opts = [str(x) for x in (e.get("options") or [])]
    cur = str(cur or "")
    if not opts or not cur:
        return cur
    if cur in opts:
        return cur
    for o in opts:
        if o.startswith(cur):
            return o
    return cur


def _coerce(e, v):
    t = e.get("type")
    try:
        if t == "int":
            return int(float(v))
        if t == "float":
            return float(v)
    except Exception:
        return e.get("value")
    if t == "bool":
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on", "是", "开", "启用")
        return bool(v)
    return v


def seg_sec(seg, st, dmod):
    """本段实传时长：卡片上那颗「时长」标签填过的（seg.genSec）优先，否则按分段时长折算。"""
    v = (seg or {}).get("genSec")
    if v not in (None, ""):
        try:
            return max(3, min(30, int(round(float(v)))))
        except (TypeError, ValueError):
            pass
    return dmod.gen_sec((seg or {}).get("sec"), dmod.sec_bounds(st))


def seg_values(api, st, seg, gsec, seed):
    """一段视频的参数：面板改过的（settings.h3p）优先，其余用工作流默认值；
    时长 / 种子 / 画幅 / 像素这几样短剧自己有数，按角色覆盖（本段填过的优先全局）。"""
    s = st.get("settings") or {}
    seg = seg or {}
    hp = s.get("h3p") if isinstance(s.get("h3p"), dict) else {}
    vals = {}
    for e in api.get("expose") or []:
        k = str(e.get("key"))
        if not k:
            continue
        v = hp.get(k, e.get("value"))
        r = role(e)
        if r == "duration":
            v = gsec
        elif r == "seed":
            v = seed
        elif r == "ratio":
            v = _ratio_val(e, seg.get("ratio") or s.get("ratio"))
        elif r == "mega":
            mv = seg.get("megapixels")
            if mv in (None, ""):
                mv = s.get("megapixels")
            if mv not in (None, ""):
                v = mv
        vals[k] = _coerce(e, v)
    if hp.get("_model"):
        vals["_model"] = hp["_model"]
    if isinstance(hp.get("_loras"), list):
        vals["_loras"] = hp["_loras"]
    return vals


def _local_loras(base):
    """本机 LoRA 清单（运镜 LoRA 只有真装了才挂）。"""
    try:
        d = FC._http_json(base + "/object_info/LoraLoaderModelOnly", timeout=8) or {}
        spec = ((((d.get("LoraLoaderModelOnly") or {}).get("input") or {})
                 .get("required") or {}).get("lora_name") or [])
        return [str(x) for x in (spec[0] if spec and isinstance(spec[0], list) else [])]
    except Exception:
        return []


def seg_refs(st, seg, proj):
    assets = {a.get("id"): a for a in (st.get("assets") or [])}
    files, missing = [], []
    for r in (seg.get("refs") or []):
        aid = r.get("asset") if isinstance(r, dict) else r
        a = assets.get(aid)
        if not a or not a.get("image"):
            missing.append(str(aid))
            continue
        files.append(os.path.join(proj, str(a["image"]).replace("/", os.sep)))
    return files, missing


def seg_prompt(st, seg, dmod):
    gb = (st.get("meta") or {}).get("globalBlock") or {}
    return dmod.seg_prompt(seg, gb)


def seg_workflow(api, st, seg, sid, gsec, seed, prompt, files, audios, dmod, base, loras):
    """一段 → 一份能直接提交的工作流。"""
    vals = seg_values(api, st, seg, gsec, seed)
    # 运镜 LoRA：本段声明了运镜、本机也真有这颗 LoRA，就接在主 LoRA 后面
    motion = None
    cmid = ""
    try:
        cmv = dmod.camera_of(seg) or {}
        cmid = str(cmv.get("move") or "").strip()
        if cmid:
            cpick = dmod.camera_lora_for(cmid, loras) if loras else None
            if cpick:
                motion = (cpick[0], cpick[1])
    except Exception as e:
        _dbg("4a 运镜", "跳过（%s）" % e)
    if motion and (api.get("lora") or {}).get("src"):
        base_list = vals.get("_loras")
        if not isinstance(base_list, list):
            base_list = [{"name": x.get("name"), "sm": x.get("sm", 1)}
                         for x in ((api.get("lora") or {}).get("items") or [])]
        vals["_loras"] = list(base_list) + [{"name": motion[0], "sm": motion[1]}]
    if motion:
        try:
            trig = dmod.motion_trigger_text(cmid, motion[0])
            if trig:
                prompt = trig + "\n\n" + prompt
        except Exception:
            pass

    node = {"id": sid, "type": "video", "params": vals, "apiId": api.get("id")}
    wf = FC.build_workflow(node, api, {"prompt": prompt, "images": files, "audios": audios})

    # 参考音是可选的：这一段没挂参考音，就把工作流里那串占位文件名清掉，
    # 否则会拿模板作者机器上的 mp3 去配音（参考图那边是直接拦死不跑，音不一样——音可以没有）。
    bind = api.get("bind") or {}
    if bind.get("audio") and not audios:
        nid, inp = str(bind["audio"]).split(":", 1)
        nd2 = wf.get(nid)
        if isinstance(nd2, dict) and isinstance(nd2.get("inputs"), dict) and inp in nd2["inputs"]:
            nd2["inputs"][inp] = "[]" if inp.endswith("_files") else ""
            _dbg("3b 清音", "%s（本段没挂参考音）" % bind["audio"])

    # 落盘名固定成 drama/<段号>，收结果时好认（节点本来就有这个口才写）
    oid = str(api.get("out") or "")
    nd = wf.get(oid) if oid else None
    if isinstance(nd, dict) and isinstance(nd.get("inputs"), dict) \
            and "filename_prefix" in nd["inputs"]:
        nd["inputs"]["filename_prefix"] = "drama/" + re.sub(r"[^0-9A-Za-z_\-]+", "_", sid)
    return wf, vals, motion


# ------------------------------------------------------------------ 提交 / 等待
def _submit(wf):
    return FC._submit(wf)


def _wait(pid, stop=None, tmo=7200, tick=None):
    base = FC._comfy_base()
    t0 = time.time()
    while True:
        if stop and stop():
            FC.interrupt_comfy()
            raise RuntimeError("已停止")
        time.sleep(0.8)
        h = FC._http_json(base + "/history/" + pid, timeout=20)
        if pid in h:
            return h[pid]
        if time.time() - t0 > tmo:
            raise RuntimeError("等太久了（超过 %d 秒）" % tmo)
        if tick:
            tick(time.time() - t0)


def _save_output(h, dest_dir, sid):
    """从 /history 抠出产物，落到项目 videos/ 下，返回相对路径（videos/xxx.mp4）。"""
    files = FC._scan_outputs(h.get("outputs"))
    if not files:
        raise RuntimeError("跑完了但没有产出文件（工作流里缺 SaveVideo / SaveImage？）")
    f = files[-1]
    src = FC._abs_of(f)
    if not os.path.isfile(src):
        raise RuntimeError("产物没落到磁盘：%s" % src)
    os.makedirs(dest_dir, exist_ok=True)
    ext = os.path.splitext(f.get("filename") or "")[1] or ".mp4"
    name = re.sub(r"[^0-9A-Za-z_\-]+", "_", sid) + ext
    dest = os.path.join(dest_dir, name)
    if os.path.abspath(src) != os.path.abspath(dest):
        shutil.copy2(src, dest)
    return "videos/" + name, f.get("filename") or name, os.path.getsize(dest)


# ------------------------------------------------------------------ 计划（不提交）
def plan(proj, only=""):
    """把每段要发的东西摊开：排查「参数没进去 / 参考图没挂上 / 时长不对」时看这个。"""
    dmod = drama()
    st = load_state(proj)
    api = pick_api(st)
    if not api:
        raise RuntimeError("注册表里没有视频 API（左边「设置」里加一套）")
    s = st.get("settings") or {}
    base = FC._comfy_base()
    loras = _local_loras(base)
    segs = [x for x in (st.get("segments") or []) if not only or x.get("id") == only]
    seeds, _ = dmod.pick_seeds(s.get("seed"), max(1, len(segs)), s.get("afterGenerate"))
    out = []
    for i, seg in enumerate(segs, 1):
        sid = seg.get("id") or ("seg%d" % i)
        prompt = seg_prompt(st, seg, dmod)
        files, missing = seg_refs(st, seg, proj)
        audios = dmod.seg_audio(st, seg)
        gsec = seg_sec(seg, st, dmod)
        wf, vals, motion = seg_workflow(api, st, seg, sid, gsec, seeds[i - 1],
                                        prompt, files, audios, dmod, base, loras)
        bind = api.get("bind") or {}
        actual = {}
        for role_key in ("prompt", "image", "audio"):
            k = str(bind.get(role_key) or "")
            if not k or ":" not in k:
                continue
            nid, inp = k.split(":", 1)
            actual[role_key] = ((wf.get(nid) or {}).get("inputs") or {}).get(inp)
        out.append({"sid": sid, "api": api.get("id"), "nodes": len(wf),
                    "promptChars": len(prompt), "sec": gsec, "seed": seeds[i - 1],
                    "refs": [os.path.basename(x) for x in files], "missing": missing,
                    "audios": [os.path.basename(x) for x in audios],
                    "motion": motion, "params": vals, "bind": bind, "actual": actual})
    return {"api": api.get("id"), "apiName": api.get("name"), "segments": out}


# ------------------------------------------------------------------ 真跑
def run_videos(proj, only="", log=None, stop=None, progress=None):
    """逐段出片。log/stop/progress 由 bridge 传进来（进度写进 RUN，停止键能掐断）。

    返回 {"done": n, "failed": n, "errors": [...]}；单段失败不耽误后面的段。
    """
    log = log or (lambda s: None)
    dmod = drama()
    st = load_state(proj)
    api = pick_api(st)
    if not api:
        raise RuntimeError("注册表里没有视频 API（左边「设置」里加一套）")
    s = st.get("settings") or {}
    vdir = os.path.join(proj, "videos")
    os.makedirs(vdir, exist_ok=True)
    base = FC._comfy_base()
    loras = _local_loras(base)

    segs = [x for x in (st.get("segments") or []) if not only or x.get("id") == only]
    if not segs:
        log("没有要生成的段（%s）" % (only or "全部"))
        return {"done": 0, "failed": 0, "errors": []}

    log("API：%s（%d 个节点）｜待生成 %d 段" % (api.get("name"), len(api.get("workflow") or {}), len(segs)))
    _dbg("2 选定", "%s  segs=%d  lora=%d" % (api.get("id"), len(segs), len(loras)))
    seeds, next_seed = dmod.pick_seeds(s.get("seed"), len(segs), s.get("afterGenerate"))

    done, failed, errors = 0, 0, []
    for i, seg in enumerate(segs, 1):
        sid = seg.get("id") or ("seg%d" % i)
        if progress:
            progress(sid, i, len(segs))
        prompt = seg_prompt(st, seg, dmod)
        if not prompt:
            seg["error"] = "没有提示词"
            seg["status"] = "error"
            failed += 1
            errors.append("%s：没有提示词" % sid)
            log("[%d/%d] %s 没有提示词，跳过" % (i, len(segs), sid))
            continue
        files, missing = seg_refs(st, seg, proj)
        if missing:
            seg["error"] = "参考图缺失：%s" % ", ".join(missing)
            seg["status"] = "error"
            failed += 1
            errors.append("%s：参考图缺失 %s" % (sid, ", ".join(missing)))
            log("[%d/%d] %s 参考图缺失：%s（先跑资产图）" % (i, len(segs), sid, ", ".join(missing)))
            save_state(proj, st)
            continue
        audios = dmod.seg_audio(st, seg)
        gsec = seg_sec(seg, st, dmod)
        log("[%d/%d] %s｜提示词 %d 字｜实传 %gs｜参考图 %d｜参考音 %d" % (
            i, len(segs), sid, len(prompt), gsec, len(files), len(audios)))
        _dbg("3 建图", "%s prompt=%d refs=%d audios=%d sec=%d seed=%s" % (
            sid, len(prompt), len(files), len(audios), gsec, seeds[i - 1]))

        try:
            wf, vals, motion = seg_workflow(api, st, seg, sid, gsec, seeds[i - 1],
                                            prompt, files, audios, dmod, base, loras)
            blocked = [nd for nd in wf.values() if isinstance(nd, dict) and nd.get("_drama_blocked")]
            if blocked:
                why = blocked[0].get("_drama_blocked")
                for nd in wf.values():
                    nd.pop("_drama_blocked", None)
                raise RuntimeError("%s 没接上（这套工作流要求必连）" % why)
            for nd in wf.values():
                nd.pop("_drama_blocked", None)
            if motion:
                log("      运镜 LoRA：%s @ %s" % (motion[0], motion[1]))
            _dbg("4 提交", "%s nodes=%d" % (sid, len(wf)))
            pid = _submit(wf)
            log("      已入队 %s" % pid[:8])
            t0 = time.time()
            h = _wait(pid, stop=stop)
            rel, fname, size = _save_output(h, vdir, sid)
            seg["video"] = rel
            seg["status"] = "done"
            seg["videoAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
            seg["genSecUsed"] = gsec
            # 这张卡跑了多久：卡片右上角显示的就是它（重新生成会覆盖）
            seg["costSec"] = round(time.time() - t0, 1)
            seg["seed"] = seeds[i - 1]
            seg["api"] = api.get("id")
            seg.pop("error", None)
            save_state(proj, st)
            done += 1
            log("  [✓] %s → %s（%.1fs，%.1fMB）" % (sid, rel, time.time() - t0, size / 1048576.0))
        except Exception as e:
            msg = str(e)[:400]
            if msg == "已停止":
                log("  [■] %s 已停止" % sid)
                save_state(proj, st)
                break
            seg["error"] = msg
            seg["status"] = "error"
            save_state(proj, st)
            failed += 1
            errors.append("%s：%s" % (sid, msg))
            log("  [×] %s：%s" % (sid, msg))

    if only == "":
        s["seed"] = next_seed
        save_state(proj, st)
    return {"done": done, "failed": failed, "errors": errors}
