# -*- coding: utf-8 -*-
"""自由画布：可单独使用的无限画布 + 用户自定义的生成 API。

跟短剧模式的区别
----------------
  · 短剧模式的卡片由 drama.json 生成，结构只读，跑的是技能子进程（drama.py）；
  · 自由画布里的节点是用户自己右键加的，存在 <output>/画布/<名字>.json，
    跑的是这里直接提交给 ComfyUI 的 API 格式工作流（POST /prompt）。

一个「API」= 一份 ComfyUI 的 API 格式工作流 + 一份「暴露了哪些参数」的清单
（apis.json）。用户可以随时加自己的工作流、改哪几个参数露在节点上、换默认用哪个。

节点图怎么跑：拓扑排序 + 分组优先 → 图片资产（文生图 / 图生图）整组一起提交给
ComfyUI，这一组全部出结果之后，再把视频组整组排进去；组与组严格串行，组内并行排队。
上游产出的图片/音频会先复制到 input/_drama/ 再喂给下游。
"""

import io
import json
import os
import random
import re
import shutil
import struct
import subprocess
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TPL = os.path.join(HERE, "templates")
CFG = os.path.join(HERE, "config.json")
APIS = os.path.join(HERE, "apis.json")
SKILL_CFG = os.path.join(HERE, "skill_settings.json")   # 本地全自动短剧 SKILL 控制设置
CANVAS_SUB = "画布"          # <output>/画布/<名字>.json（老存档）
TRASH_SUB = "画布回收站"      # 删掉的画布 json 挪到这里；产物目录不动

CANVAS_VER = 1
APIS_VER = 1

# 技能写画布时读这套；语言 zh/en，比例用下面的完整枚举，mp 形如 "1.5MP"
PERSON_PREFIX_DEFAULT = (
    "画面比例 4：3 ，专业影棚写实肖像，干净浅灰白色纯色背景，拼接构图：画面左侧是大幅脸部特写，"
    "中间是同一个人物的无头全身像，颈部平整截断，无头，从肩膀到脚。画面右侧是同一人物的无头背面照，"
    "无头，从肩膀到脚。光影色调完全统一。超高清，8K，锐利对焦，写实人像摄影，干净背景。"
)

SKILL_DEFAULT = {
    "asset": {"lang": "zh", "ratio": "4:3 (Standard)", "mp": "1.5MP",
              "personPrefix": PERSON_PREFIX_DEFAULT},
    "video": {"lang": "zh", "ratio": "16:9 (Widescreen)", "mp": "0.8MP"},
}

# ResolutionSelector 的 aspect_ratio 是逐字枚举，写错 ComfyUI 直接验证失败
RATIOS = ["1:1 (Square)", "2:3 (Portrait Photo)", "3:2 (Photo)", "3:4 (Portrait Standard)",
          "4:3 (Standard)", "9:16 (Portrait Widescreen)", "16:9 (Widescreen)", "21:9 (Ultrawide)"]
SHORT_RATIO = {"1:1": RATIOS[0], "2:3": RATIOS[1], "3:2": RATIOS[2], "3:4": RATIOS[3],
               "4:3": RATIOS[4], "9:16": RATIOS[5], "16:9": RATIOS[6], "21:9": RATIOS[7]}

# 节点类型 → 它跑哪一类 API
GEN_KINDS = ("t2i", "i2i", "video")

# 排队分组：同一组一起入 ComfyUI 队列，跑完一组再排下一组。
# 顺序 = rank 从小到大：先把图片资产全排进去，等它们全跑完，再排视频。
GROUP_LABEL = {0: "图片资产", 1: "其他节点", 2: "视频生成"}
GROUP_BATCH_MAX = 24       # 一组最多同时丢多少个给 ComfyUI，防止一次塞太多
# 多图 / 多音载入节点的输出路数上限（跟 MiniMax H3 条件节点的 ref 槽位一致）
MAX_REF_IMAGES = 9
MAX_REF_AUDIOS = 3
# API 注册表能收的类别：前三个对应画布上会跑的生成节点，
# other 是「其他」那一组 —— 音频 / 放大 / 抠图之类先存着，画布上还没有对应节点
API_KINDS = ("t2i", "i2i", "video", "other")
API_KIND_LABELS = {"t2i": "文生图", "i2i": "图生图", "video": "H3 视频", "other": "其他"}


# ------------------------------------------------------------------ 基础工具
def read_cfg():
    try:
        with io.open(CFG, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def out_root():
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


def input_root():
    try:
        import folder_paths
        d = folder_paths.get_input_directory()
        if d and os.path.isdir(d):
            return os.path.abspath(d)
    except Exception:
        pass
    d = os.path.join(os.path.dirname(os.path.dirname(HERE)), "input")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.abspath(d)


def safe_name(name, dflt="未命名画布"):
    t = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", str(name or "")).strip().strip(".")
    return t or dflt


def atomic_json(path, data):
    d = os.path.dirname(path)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_skill_settings():
    """「本地全自动短剧SKILL控制设置」；文件缺/坏都退回默认值，不抛错。"""
    out = json.loads(json.dumps(SKILL_DEFAULT))       # 深拷贝，调用方随便改
    raw = read_json(SKILL_CFG, None)
    if not isinstance(raw, dict):
        return out
    for grp in ("asset", "video"):
        src = raw.get(grp)
        if isinstance(src, dict):
            for k in ("lang", "ratio", "mp"):
                if k in src:
                    out[grp][k] = src[k]
    src = raw.get("asset")
    if isinstance(src, dict) and "personPrefix" in src:
        out["asset"]["personPrefix"] = str(src["personPrefix"] or "")
    return out


def save_skill_settings(patch):
    """只收认识的字段；比例存完整枚举，语言归一到 zh/en。"""
    s = load_skill_settings()
    for grp in ("asset", "video"):
        src = (patch or {}).get(grp)
        if not isinstance(src, dict):
            continue
        if "lang" in src:
            s[grp]["lang"] = "en" if str(src["lang"]).strip().lower() in \
                ("en", "english", "英文") else "zh"
        if "ratio" in src:
            v = str(src["ratio"]).strip()
            if v in RATIOS:
                s[grp]["ratio"] = v
            else:
                # 允许只传 "4:3" 这种短写
                s[grp]["ratio"] = SHORT_RATIO.get(v, s[grp]["ratio"])
        if "mp" in src:
            v = str(src["mp"]).strip()
            if v:
                s[grp]["mp"] = v if v.lower().endswith("mp") else (v + "MP")
    src = (patch or {}).get("asset")
    if isinstance(src, dict) and "personPrefix" in src:
        s["asset"]["personPrefix"] = str(src["personPrefix"] or "").strip()
    atomic_json(SKILL_CFG, s)
    return s


def read_json(path, dflt=None):
    try:
        with io.open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return dflt


def _nkey(nid):
    return (0, int(nid)) if str(nid).isdigit() else (1, str(nid))


# ------------------------------------------------------------- API 注册表
def _tpl(name):
    return read_json(os.path.join(TPL, name), {}) or {}


def builtin_apis():
    """出厂四套：文生图 / 图生图（Qwen 原图编辑）/ MiniMax H3 Star7 视频 / Moss 文生图。

    模型名、节点 id 全部取本机真在用的那几份工作流，开箱即用。
    """
    return {
        "qwen-t2i": {
            "id": "qwen-t2i", "name": "Qwen-Image 2.1 文生图", "kind": "t2i",
            "builtin": True, "workflow": _tpl("qwen-image21.t2i.api.json"),
        },
        "qwen-i2i": {
            "id": "qwen-i2i", "name": "Qwen-Image 2.1 原图编辑", "kind": "i2i",
            "builtin": True, "workflow": _tpl("qwen-image21.edit.api.json"),
        },
        "h3-video": {
            "id": "h3-video", "name": "MiniMax H3 Star7（参考生视频）", "kind": "video",
            "builtin": True, "workflow": _tpl("h3-star7chunk.api.json"),
        },
        "moss-t2i": {
            "id": "moss-t2i", "name": "Moss Image 文生图（TE-Speed）", "kind": "t2i",
            "builtin": True, "workflow": _tpl("moss-image.api.json"),
        },
    }


def ensure_apis():
    """第一次跑：把内置工作流探测一遍，生成 apis.json。"""
    if os.path.isfile(APIS):
        d = read_json(APIS, None)
        if isinstance(d, dict) and isinstance(d.get("apis"), dict):
            return d
    d = {"v": APIS_VER, "apis": {}, "defaults": {}}
    for aid, a in builtin_apis().items():
        if not a["workflow"]:
            continue
        det = detect(a["workflow"])
        a.update(expose=det["expose"], cand=det.get("cand") or [], bind=det["bind"],
                 out=det["out"], outKind=det["outKind"],
                 model=det.get("model"), lora=det.get("lora"))
        d["apis"][aid] = a
    d["defaults"] = {"t2i": "qwen-t2i", "i2i": "qwen-i2i", "video": "h3-video"}
    atomic_json(APIS, d)
    print("[DramaCanvas] 已生成 apis.json（%d 套工作流）" % len(d["apis"]), flush=True)
    return d


def load_apis():
    d = ensure_apis()
    # 内置那几套的 workflow 以模板为准：模板换了（比如换了模型）自动跟上，
    # 但用户自己改过的 expose 保留。用户加的 API 原样不动。
    built = builtin_apis()
    dirty = False
    for aid, a in list(d.get("apis", {}).items()):
        if a.get("builtin"):
            b = built.get(aid) or {}
            tpl = b.get("workflow")
            if tpl and tpl != a.get("workflow"):
                a["workflow"] = tpl
                det = detect(tpl)
                a["expose"] = det["expose"]
                a["cand"] = det.get("cand") or []
                a["bind"] = det["bind"]
                a["out"] = det["out"]
                a["outKind"] = det["outKind"]
                a["model"] = det.get("model")
                a["lora"] = det.get("lora")
                # 内置项换模板时，名字/类型也跟着模板走（用户自定义的不动）
                if b.get("name"):
                    a["name"] = b["name"]
                if b.get("kind"):
                    a["kind"] = b["kind"]
                dirty = True
        # 老 apis.json 没有 model/lora/cand 字段 → 补一次探测（只补这些，绝不动用户改过的 expose）
        if "model" not in a or "lora" not in a or "cand" not in a:
            det = detect(a.get("workflow") or {})
            a["model"] = det.get("model")
            a["lora"] = det.get("lora")
            if "cand" not in a:
                a["cand"] = det.get("cand") or []
            dirty = True
    if dirty:
        atomic_json(APIS, d)
    return d


def save_apis(d):
    d["v"] = APIS_VER
    atomic_json(APIS, d)
    return d


def api_get(aid):
    return (load_apis().get("apis") or {}).get(aid)


def api_default(kind):
    d = load_apis()
    aid = (d.get("defaults") or {}).get(kind)
    apis = d.get("apis") or {}
    if aid in apis and apis[aid].get("kind") == kind:
        return apis[aid]
    for a in apis.values():
        if a.get("kind") == kind:
            return a
    return None


def _expose_live(a):
    """expose 项的值换成工作流当前值：面板上看到的就是这次真会用的数。

    apis.json 里的 value 是生成时的快照，工作流改过之后就会和真实值对不上；
    面板若照旧显示快照，用户会以为参数是 A，实际跑的是 B。
    例外是勾了「随机数」(random) 的项：真正用的值每次提交现抽，这里的数只是占位。
    """
    wf = a.get("workflow") or {}
    out = []
    for e in (a.get("expose") or []):
        it = dict(e)
        nid, _, inp = str(it.get("key") or "").partition(":")
        ins = ((wf.get(nid) or {}).get("inputs") or {})
        if isinstance(ins, dict) and inp in ins and _scalar(ins[inp]):
            it["value"] = ins[inp]
        out.append(it)
    return out


def api_public():
    """给前端：不带 workflow 全文（那玩意几十 KB，列表里没人看），只带元信息。"""
    d = load_apis()
    out = []
    for a in (d.get("apis") or {}).values():
        out.append({
            "id": a.get("id"), "name": a.get("name"), "kind": a.get("kind"),
            "builtin": bool(a.get("builtin")),
            "nodes": len(a.get("workflow") or {}),
            "expose": _expose_live(a),
            "cand": a.get("cand") or [],
            "bind": a.get("bind") or {},
            "model": a.get("model"),
            "lora": a.get("lora"),
            "out": a.get("out") or "",
            "default": (d.get("defaults") or {}).get(a.get("kind")) == a.get("id"),
        })
    out.sort(key=lambda x: (x["kind"], not x["default"], x["name"]))
    return {"apis": out, "defaults": d.get("defaults") or {}}


# --------------------------------------------------------------- 参数探测
TEXT_CLASSES = {"PrimitiveStringMultiline", "PrimitiveString", "String Literal",
                "Text Multiline", "PrimitiveStringMultilineTrimmed"}
SAMP_CLASSES = {"KSampler", "KSamplerAdvanced"}

# 模型加载：class_type → (输入名, 文件列表所属目录)
MODEL_CLASSES = {
    "CheckpointLoaderSimple": ("ckpt_name", "checkpoints"),
    "CheckpointLoader": ("ckpt_name", "checkpoints"),
    "UNETLoader": ("unet_name", "diffusion_models"),
    "UnetLoaderGGUF": ("unet_name", "unet_gguf"),
    # H3 Star7 系列自带的增强载入节点，字段同样叫 unet_name
    "MiniMaxH3ChunkEnhancedLoaderStar7": ("unet_name", "diffusion_models"),
}
LORA_CLASSES = ("LoraLoader", "LoraLoaderModelOnly")

# 专门用来装主提示词的节点（名字里带这些，就把它的 prompt/文本口当主提示词）
PROMPT_NODE_HINTS = ("PromptImport", "PromptLoader", "Prompt (", "PromptNode")

# 候选参数里不列的输入：这些是文件名/连线口/长文本，露出来只会添乱
CAND_SKIP_INPUTS = {
    "filename_prefix", "unet_name", "ckpt_name", "lora_name", "vae_name", "clip_name",
    "clip_name1", "clip_name2", "clip_name3", "image_files", "audio_files", "trims",
    "model", "clip", "vae", "video_vae", "audio_vae", "images", "audio", "prompt", "text",
    "expression", "sigmas", "noise", "guider", "sampler", "latent_image", "samples",
    "av_latent", "sampled_av_latent", "h3_context", "refine_context", "format", "codec",
    "format.codec", "positive", "negative", "conditioning", "mask",
}


def _scalar(v):
    return isinstance(v, (str, int, float, bool))


def _is_link(v):
    return isinstance(v, list) and len(v) == 2 and isinstance(v[0], str)


def _neg_title(t):
    t = str(t or "").lower()
    return ("negative" in t) or ("反向" in t) or ("负面" in t)


def _short_title(t):
    """候选参数用的短标题：去掉 MiniMax H3 前缀和 Star7 后缀，列表里才放得下。"""
    s = str(t or "")
    s = re.sub(r"^MiniMax\s*H3\s*", "", s)
    s = re.sub(r"\s*[-·]\s*Star7\s*$", "", s)
    return s.strip() or str(t or "")


def _clip_source(wf, src):
    """LoRA 要串在 CLIP 上时，CLIP 从哪接。checkpoint 自带 CLIP，UNET 要靠单独的 CLIPLoader。"""
    nd = wf.get(src) or {}
    if str(nd.get("class_type") or "").startswith("Checkpoint"):
        return [str(src), 1]
    for nid, n in wf.items():
        if str(n.get("class_type") or "") in ("CLIPLoader", "DualCLIPLoader", "CLIPLoaderGGUF",
                                              "TripleCLIPLoader"):
            return [str(nid), 0]
    for nid, n in wf.items():
        for k, v in (n.get("inputs") or {}).items():
            if k == "clip" and isinstance(v, list) and len(v) == 2 and isinstance(v[0], str):
                return [v[0], int(v[1])]
    return None


def _lora_chain(wf, src):
    """从模型节点顺着 MODEL 输出往下走，把串起来的 LoraLoader 按顺序记下来。"""
    pool = {str(nid): nd for nid, nd in wf.items()
            if str(nd.get("class_type") or "") in LORA_CLASSES}
    chain, cur, guard = [], str(src), 0
    while guard < 64:
        guard += 1
        nxt = None
        for lid, ld in pool.items():
            m = (ld.get("inputs") or {}).get("model")
            if isinstance(m, list) and len(m) == 2 and str(m[0]) == cur and lid not in chain:
                nxt = lid
                break
        if not nxt:
            break
        chain.append(nxt)
        cur = nxt
    return chain


# 落盘输出节点。判「这条是视频工作流还是图工作流」时，认不出来就会被当成图，
# 上传后归到「图生图 / 文生图」柜子里 —— 所以 VHS 这类第三方收尾也算上。
# 注意不收 SaveAnimatedWEBP / SaveAnimatedPNG：它们出的是 .webp / .png，
# 按 _kind_of_file 算图片，归成视频会让卡片拿图片当视频播。
VIDEO_OUT_CLASSES = {"SaveVideo", "SaveWebM", "SaveVideoKJ", "DecodeAndSaveVideo",
                     "VHS_VideoCombine"}
VIDEO_OUT_HINTS = ("VideoCombine", "SaveVideo", "VideoSave", "SaveWebM")


def _out_kind(ct):
    """这个 class_type 是不是落盘输出节点：是 → "video" / "image"，不是 → ""。"""
    c = str(ct or "")
    if c in VIDEO_OUT_CLASSES or any(h in c for h in VIDEO_OUT_HINTS):
        return "video"
    if (c.startswith("Save") and "Image" in c) or c == "ImageSave":
        return "image"
    return ""


def detect(wf):
    """把一份 API 工作流翻成「能露在节点上的参数 + 三个必连口 + 输出节点」。

    expose 里每项： {key:"517:value", node, input, type, label, value}
      type: text / int / float / bool / enum / image / images / audio
    cand：规则没命中、但可以暴露的标量输入（默认 on=False，设置页里勾）
    bind： {prompt, image, audio} → 各自写进哪个 "node:input"

    主提示词的挑法有讲究：优先独立的文本节点（PrimitiveString*），
    TextEncode 里的只作兜底 —— 否则 moss 那套会先撞上反向提示词节点。
    """
    wf = wf or {}
    expose, bind = [], {"prompt": None, "image": None, "audio": None}
    out, out_kind = "", ""
    vid_out, img_out = "", ""     # 分开记，最后视频优先（见循环后）
    model = None
    seen = set()
    text_cand = []      # (优先级, key, 标题)

    def add(nid, inp, typ, label, val=None, options=None):
        key = "%s:%s" % (nid, inp)
        if key in seen or val is None or _is_link(val):
            return False
        if isinstance(val, list):
            val = json.dumps(val, ensure_ascii=False)
        if not _scalar(val):
            return False
        seen.add(key)
        it = {"key": key, "node": nid, "input": inp, "type": typ,
              "label": label, "value": val}
        if options:
            it["options"] = options
        expose.append(it)
        return True

    for nid in sorted(wf.keys(), key=_nkey):
        nd = wf.get(nid) or {}
        ct = str(nd.get("class_type") or "")
        ti = str((nd.get("_meta") or {}).get("title") or ct)
        ins = nd.get("inputs") or {}
        if not isinstance(ins, dict):
            ins = {}

        # ---- 输出节点 ----
        # 只记节点号，谁算「这条工作流的产出」等循环结束再定：视频工作流常常顺手
        # 存一张帧图，按节点号先到先得会把视频判成图（2026-11-29 修）。
        # 原生那两个照旧只当输出、不露参数；第三方收尾节点（VHS 之类）继续往下走，
        # 它们的帧率 / 格式还能在「另有 N 项可勾」里勾出来。
        ok = _out_kind(ct)
        if ok == "video":
            if not vid_out:
                vid_out = nid
        elif ok == "image":
            if not img_out:
                img_out = nid
        if ct in ("SaveImage", "SaveVideo"):
            continue

        # ---- 模型加载（不透到 expose，单独给前端做下拉） ----
        if ct in MODEL_CLASSES:
            inp, lst = MODEL_CLASSES[ct]
            v = ins.get(inp)
            if model is None and _scalar(v) and str(v):
                model = {"key": "%s:%s" % (nid, inp), "node": nid, "input": inp,
                         "type": lst, "value": v, "class": ct}
            continue
        # ---- LoRA 节点：链在循环外统一算 ----
        if ct in LORA_CLASSES:
            continue

        # ---- 三个必连口 ----
        if ct in ("LoadImage", "LoadImageMask"):
            if add(nid, "image", "image", "参考图", ins.get("image")):
                bind["image"] = bind["image"] or ("%s:image" % nid)
            continue
        if ct == "TaiYangMultiImageLoader":
            if add(nid, "image_files", "images", "参考图（可多张）", ins.get("image_files")):
                bind["image"] = bind["image"] or ("%s:image_files" % nid)
            continue
        if ct in ("LoadAudio", "LoadAudioUpload"):
            if add(nid, "audio", "audio", "参考音频", ins.get("audio")):
                bind["audio"] = bind["audio"] or ("%s:audio" % nid)
            continue
        if ct == "TaiYangMultiAudioLoader":
            if add(nid, "audio_files", "audios", "参考音频", ins.get("audio_files")):
                bind["audio"] = bind["audio"] or ("%s:audio_files" % nid)
            continue

        # ---- 专用提示词节点（MiniMax H3 Star7 的「提示词载入」这类）----
        if any(h in ct for h in PROMPT_NODE_HINTS):
            for k in ("prompt", "text", "value"):
                if k in ins:
                    if add(nid, k, "text", "提示词", ins.get(k)):
                        text_cand.append((0, "%s:%s" % (nid, k), ti))
                    break
            continue

        # ---- 提示词 ----
        if ct in TEXT_CLASSES:
            lab = "反向提示词" if _neg_title(ti) else "提示词"
            if add(nid, "value", "text", lab if lab != "提示词" else
                   ("提示词" if not expose else (ti or "文本")), ins.get("value")):
                text_cand.append((3 if _neg_title(ti) else 0, "%s:value" % nid, ti))
            continue
        if ct in ("COMBO", "PrimitiveNode"):
            continue
        if "TextEncode" in ct or ct in ("CLIPTextEncode", "CLIPTextEncodeSDXL"):
            for k in ("prompt", "text", "negative_prompt"):
                if k not in ins:
                    continue
                lab = "反向提示词" if (k == "negative_prompt" or _neg_title(ti)) else "提示词"
                if add(nid, k, "text", lab, ins.get(k)):
                    if k != "negative_prompt" and not _neg_title(ti):
                        text_cand.append((1, "%s:%s" % (nid, k), ti))
            continue

        # ---- 采样 / 步数 / 种子 ----
        if ct in SAMP_CLASSES:
            for k, typ, lab in (("seed", "int", "随机种"), ("noise_seed", "int", "随机种"),
                                ("steps", "int", "步数"), ("cfg", "float", "CFG"),
                                ("denoise", "float", "降噪")):
                if k in ins:
                    add(nid, k, typ, lab, ins.get(k))
            for k in ("sampler_name", "scheduler"):
                if k in ins:
                    add(nid, k, "enum", "采样器" if k == "sampler_name" else "调度", ins.get(k))
            continue
        if ct in ("Seed (rgthree)", "Seed", "SeedNode"):
            for k in ("seed", "int"):
                if k in ins:
                    add(nid, k, "int", "随机种", ins.get(k))
                    break
            continue
        if ct == "KSamplerSelect":
            if "sampler_name" in ins:
                add(nid, "sampler_name", "enum", "采样器", ins.get("sampler_name"))
            continue
        if ct == "RandomNoise":
            add(nid, "noise_seed", "int", "随机种", ins.get("noise_seed"))
            continue
        if ct == "PrimitiveFloat":
            lab = str(ti)
            if "duration" in lab.lower() or "时长" in lab:
                lab = "视频时长（秒）"
            add(nid, "value", "float", lab, ins.get("value"))
            continue
        if ct == "PrimitiveInt":
            add(nid, "value", "int", ti, ins.get("value"))
            continue
        if ct == "BasicScheduler":
            for k, typ, lab in (("steps", "int", "步数"), ("denoise", "float", "降噪")):
                if k in ins:
                    add(nid, k, typ, lab, ins.get(k))
            if "scheduler" in ins:
                add(nid, "scheduler", "enum", "调度", ins.get("scheduler"))
            continue
        if ct == "ResolutionSelector":
            if "aspect_ratio" in ins:
                add(nid, "aspect_ratio", "enum", "画幅比例", ins.get("aspect_ratio"), RATIOS)
            if "megapixels" in ins:
                add(nid, "megapixels", "float", "百万像素", ins.get("megapixels"))
            continue
        if ct in ("EmptyLatentImage", "EmptySD3LatentImage"):
            for k, lab in (("width", "宽度"), ("height", "高度"), ("batch_size", "张数")):
                if _scalar(ins.get(k)):
                    add(nid, k, "int", lab, ins.get(k))
            continue
        if ct in ("CreateVideo",):
            if "fps" in ins:
                add(nid, "fps", "int", "帧率", ins.get("fps"))
            continue

    # 视频优先：有视频输出就按视频算，别被同一条链里顺手存的帧图抢走
    if vid_out:
        out, out_kind = vid_out, "video"
    elif img_out:
        out, out_kind = img_out, "image"

    # 主提示词：独立文本节点优先（0）→ TextEncode 的非反向口（1）→ 反向口兜底（3）
    if not bind["prompt"] and text_cand:
        text_cand.sort(key=lambda x: x[0])
        bind["prompt"] = text_cand[0][1]

    # LoRA：记下链起点、现有链、风格（要不要连 CLIP），前端据此增减
    lora = None
    if model:
        src = str(model["node"])
        chain = _lora_chain(wf, src)
        if chain:
            style = "full" if any(str(wf[c].get("class_type") or "") == "LoraLoader"
                                  for c in chain) else "model_only"
        else:
            style = "full" if _clip_source(wf, src) else "model_only"
        clip_ref = None
        if style == "full":
            if chain:
                c0 = (wf[chain[0]].get("inputs") or {}).get("clip")
                if isinstance(c0, list) and len(c0) == 2:
                    clip_ref = [str(c0[0]), int(c0[1])]
            if not clip_ref:
                clip_ref = _clip_source(wf, src)
        items = []
        for c in chain:
            ins = wf[c].get("inputs") or {}
            try:
                sm = round(float(ins.get("strength_model") if ins.get("strength_model") is not None else 1.0), 3)
            except Exception:
                sm = 1.0
            try:
                sc = round(float(ins.get("strength_clip") if ins.get("strength_clip") is not None else sm), 3)
            except Exception:
                sc = sm
            items.append({"name": str(ins.get("lora_name") or ""), "sm": sm, "sc": sc})
        lora = {"src": src, "src_out": 0, "chain": chain, "style": style,
                "clip": clip_ref, "items": items}

    # 候选参数：规则没命中的标量输入。默认不暴露，只摆在「设置 → 编辑」里让人勾，
    # 这样自定义工作流（Star7 那种一堆自家节点）也能自己挑要露哪几项。
    cand = []
    for nid in sorted(wf.keys(), key=_nkey):
        nd = wf.get(nid) or {}
        ct = str(nd.get("class_type") or "")
        ti = str((nd.get("_meta") or {}).get("title") or ct)
        ins = nd.get("inputs") or {}
        if not isinstance(ins, dict):
            continue
        if ct in MODEL_CLASSES or ct in LORA_CLASSES:
            continue
        for k, v in ins.items():
            if len(cand) >= 90:
                break
            if k in CAND_SKIP_INPUTS or ("%s:%s" % (nid, k)) in seen:
                continue
            if isinstance(v, bool):
                typ = "bool"
            elif isinstance(v, int):
                typ = "int"
            elif isinstance(v, float):
                typ = "float"
            elif isinstance(v, str):
                if not v.strip() or len(v) > 160:
                    continue
                typ = "text"
            else:
                continue
            lab = "%s · %s" % (_short_title(ti), k)
            if len(lab) > 34:
                lab = lab[:33] + "…"
            cand.append({"key": "%s:%s" % (nid, k), "node": nid, "input": k, "type": typ,
                         "label": lab, "value": v, "on": False})
        if len(cand) >= 90:
            break

    return {"expose": expose, "cand": cand, "bind": bind, "out": out, "outKind": out_kind,
            "model": model, "lora": lora}


# ------------------------------------------------------------------ 画布
def canvas_dir():
    d = os.path.join(out_root(), CANVAS_SUB)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def project_dir(cid):
    """每个画布一个项目目录：<output>/<画布名>/，画布 json 和它生成的图 / 视频都放这里。"""
    return os.path.join(out_root(), safe_name(cid, "画布"))


def _cpath(cid):
    """新存档路径（写）：<output>/<画布名>/<画布名>.json。"""
    name = safe_name(cid, "画布")
    return os.path.join(project_dir(name), name + ".json")


def _legacy_cpath(cid):
    """老存档路径（只读兼容）：<output>/画布/<画布名>.json。"""
    return os.path.join(canvas_dir(), safe_name(cid, "画布") + ".json")


def _existing_cpath(cid):
    p = _cpath(cid)
    if os.path.isfile(p):
        return p
    return _legacy_cpath(cid)


# ------------------------------------------------ 结果落盘 / 老画布回填
# 结果原来只活在内存的 FRUN["results"] 里：ComfyUI 一重启、换台机器打开画布，
# 卡片就全变成「未生成」，可图其实还躺在 output/<画布名>/ 里。这里做两件事：
#   1. 每跑完一个节点，立刻把它的 res 写回画布 json；
#   2. 打开老画布时，按 PNG 里内嵌的工作流反查「这张图是哪张卡跑的」，认回来。
FLOCK = threading.RLock()
RECOVER_CACHE = {}
RECOVER_MIN_TEXT = 24      # 少于这个长度的字符串（"1"、文件名之类）不拿来当指纹


def _has_res(n):
    r = (n or {}).get("res") or {}
    return bool(r.get("path") or r.get("text"))


def _res_owned(path, cid):
    """这张卡上记的产物，是不是落在这个画布自己的项目目录里。

    每张画布一个目录，产物只该来自自己的目录。节点 id 在每张自动短剧画布里都是
    g3 / g6 / v21 这种流水号，一换画布就撞号 —— 后端的结果表是按节点 id 记账的，
    不做归属判断就会把上一张画布的图贴到新画布的同号卡片上。
    """
    p = str(path or "")
    if not p:
        return True                       # 纯文本结果没有路径，不归这一套管
    try:
        d = os.path.abspath(project_dir(safe_name(cid, "画布")))
        a = os.path.abspath(p)
    except Exception:
        return True                       # 判断不了就别乱清
    pre = os.path.normcase(d.rstrip("\\/")) + os.sep
    return os.path.normcase(a).startswith(pre)


def save_node_res(cid, node_id, res):
    """把一个节点的结果写进画布存档（跑完就写，重开画布还在）。"""
    cid, node_id = str(cid or ""), str(node_id or "")
    if not cid or not node_id or not isinstance(res, dict):
        return False
    p = _existing_cpath(cid)
    if not os.path.isfile(p):
        return False
    with FLOCK:
        doc = read_json(p, None)
        if not isinstance(doc, dict):
            return False
        hit = False
        for nd in (doc.get("nodes") or []):
            if str(nd.get("id")) == node_id:
                nd["res"] = dict(res)
                hit = True
                break
        if not hit:
            return False
        doc["v"] = CANVAS_VER
        doc["savedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
        atomic_json(p, doc)
    return True


def _validate_res(doc, cid=None):
    """清掉卡片上不该属于这张画布的产物。

    两种都要清：
    1. 文件被删了 —— 卡片挂着半截破图；
    2. 文件还在，但不在本画布目录里 —— 换画布串号留下的毒数据（节点 id 撞号）。
    """
    cid = cid or doc.get("id") or doc.get("name") or ""
    n = 0
    for nd in (doc.get("nodes") or []):
        r = nd.get("res")
        if not isinstance(r, dict):
            nd["res"] = {}
            continue
        p = str(r.get("path") or "")
        bad = bool(p) and (not os.path.isfile(p) or not _res_owned(p, cid))
        if bad:
            r["path"] = ""
            r["file"] = ""
            r["sec"] = 0
            if not str(r.get("text") or "").strip():
                r["kind"] = ""
            n += 1
    return n


def _media_files(d):
    out = []
    try:
        names = os.listdir(d)
    except Exception:
        return out
    for nm in names:
        p = os.path.join(d, nm)
        k = _kind_of_file(nm)
        if os.path.isfile(p) and k in ("image", "video", "audio"):
            out.append((p, k, os.path.getmtime(p)))
    out.sort(key=lambda t: t[2])
    return out


def _png_workflow(path):
    """ComfyUI 会把整份 API 工作流写进 PNG 的 tEXt(prompt) 里，读出来当指纹。"""
    try:
        with open(path, "rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return None
            while True:
                head = f.read(4)
                if len(head) < 4:
                    return None
                size = struct.unpack(">I", head)[0]
                typ = f.read(4)
                body = f.read(size)
                f.read(4)                      # crc
                if typ == b"tEXt":
                    key, _, val = body.partition(b"\x00")
                    if key == b"prompt":
                        try:
                            return json.loads(val.decode("utf-8", "replace"))
                        except Exception:
                            return None
                elif typ in (b"IDAT", b"IEND"):
                    return None
    except Exception:
        return None


def _wf_texts(wf):
    """工作流里的长文本（提示词就是最长的那几条），拿来比对归属。"""
    sig = set()
    for v in (wf or {}).values():
        if not isinstance(v, dict):
            continue
        for val in (v.get("inputs") or {}).values():
            if isinstance(val, str):
                s = " ".join(val.split())
                if len(s) >= RECOVER_MIN_TEXT:
                    sig.add(s)
    return sig


def _node_wf_for_match(node, doc):
    """离线拼一份这张卡会提交的工作流（不发给 ComfyUI），用来取指纹。"""
    nodes, links = doc.get("nodes") or [], doc.get("links") or []
    order = _topo(nodes, links)
    if node.get("type") == "cfy":
        from . import native
        wf, _m = native.build_graph(order, links, node["id"])
        return wf
    api = api_get(node.get("apiId")) or api_default(node.get("type"))
    if api is None:
        return None
    return build_workflow(node, api, _collect_inputs(node, order, links, {}))


def _media_kind_of_node(node):
    t = (node or {}).get("type")
    if t in ("t2i", "i2i"):
        return "image"
    if t == "video":
        return "video"
    if t == "audio":
        return "audio"
    return ""            # 原生节点卡：产什么都有可能，不限定


def _assign_res(node, path):
    node["res"] = {
        "path": os.path.abspath(path),
        "kind": _kind_of_file(path),
        "file": os.path.basename(path),
        "sec": 0,                     # 0 = 不是这一趟跑的，别显示成耗时
        "text": "",
    }


def recover_results(cid, doc):
    """老画布没有 res：按文件名/PNG 内嵌工作流把产物认回对应的卡片。

    只认对得上的：两张卡提示词一模一样、分不清是谁的就放着，绝不瞎猜。
    """
    nodes = doc.get("nodes") or []
    miss = [n for n in nodes
            if (n.get("type") in GEN_KINDS or n.get("type") == "cfy") and not _has_res(n)]
    if not miss:
        return 0
    d = project_dir(safe_name(cid, "画布"))
    if not os.path.isdir(d):
        return 0
    claimed = {os.path.abspath(str(((n.get("res") or {}).get("path")) or ""))
               for n in nodes if (n.get("res") or {}).get("path")}
    pool = [(p, k) for p, k, _mt in _media_files(d) if os.path.abspath(p) not in claimed]
    if not pool:
        return 0

    sig_cache = {}

    def file_sig(p, k):
        if p not in sig_cache:
            wf = _png_workflow(p) if k == "image" else None
            sig_cache[p] = _wf_texts(wf) if wf else set()
        return sig_cache[p]

    used = 0
    # 1) 图片：提示词唯一命中才认（同一条提示词的多张卡不会互相抢）
    plan = []
    for n in miss:
        try:
            wf = _node_wf_for_match(n, doc)
        except Exception:
            wf = None
        sig = _wf_texts(wf) if wf else set()
        if sig:
            plan.append((n, sig))
    for n, sig in plan:
        want = _media_kind_of_node(n)
        best, best_n, tie = None, 0, False
        for p, k in pool:
            if want and k != want:
                continue
            sc = len(sig & file_sig(p, k))
            if sc > best_n:
                best, best_n, tie = (p, k), sc, False
            elif sc and sc == best_n:
                tie = True
        if not best or best_n < 1 or tie:
            continue
        _assign_res(n, best[0])
        pool = [t for t in pool if t[0] != best[0]]
        used += 1

    # 2) 兜底（视频没有内嵌工作流可用）：这一类只剩一张空卡 + 一个文件，才敢配
    for n in miss:
        if _has_res(n):
            continue
        want = _media_kind_of_node(n)
        left_nodes = [x for x in miss if not _has_res(x)
                      and (not want or _media_kind_of_node(x) == want)]
        left_files = [t for t in pool if not want or t[1] == want]
        if len(left_nodes) == 1 and len(left_files) == 1:
            _assign_res(n, left_files[0][0])
            pool = [t for t in pool if t[0] != left_files[0][0]]
            used += 1
    return used


def _merge_res_to_disk(p, mapping):
    """把回填结果合并进磁盘存档（只补空 res，不动用户这期间改过的其它东西）。"""
    if not mapping:
        return False
    with FLOCK:
        doc = read_json(p, None)
        if not isinstance(doc, dict):
            return False
        hit = False
        for nd in (doc.get("nodes") or []):
            r = mapping.get(str(nd.get("id")))
            if r and not _has_res(nd):
                nd["res"] = dict(r)
                hit = True
        if not hit:
            return False
        doc["v"] = CANVAS_VER
        atomic_json(p, doc)
    return True


def _recover_once(cid, doc, p):
    try:
        mt = os.path.getmtime(p)
    except Exception:
        mt = 0
    key = (cid, mt)
    if RECOVER_CACHE.get("key") == key:
        return 0
    RECOVER_CACHE["key"] = key
    before = {str(n.get("id")): dict(n.get("res") or {}) for n in (doc.get("nodes") or [])}
    n = recover_results(cid, doc)
    if n:
        mapping = {}
        for nd in (doc.get("nodes") or []):
            nid = str(nd.get("id"))
            if _has_res(nd) and not (before.get(nid) or {}).get("path"):
                mapping[nid] = dict(nd.get("res") or {})
        _merge_res_to_disk(p, mapping)
        print("[DramaCanvas] 画布「%s」回填了 %d 个节点的上次结果" % (cid, n))
    return n


def blank_canvas(name, cid=None, kind="free"):
    cid = cid or safe_name(name, "画布")
    return {
        "v": CANVAS_VER, "id": cid, "name": name or cid,
        # free = 用户自己建的「自由画布」；auto = 技能搭的「自动短剧画布」
        "kind": "auto" if str(kind) == "auto" else "free",
        "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "savedAt": "", "view": {"x": 0, "y": 0, "k": 1},
        "nodes": [], "links": [], "snapshot": None,
    }


def list_canvases():
    out, seen = [], set()

    def add(p):
        doc = read_json(p, None)
        if not isinstance(doc, dict):
            return
        cid = doc.get("id") or os.path.basename(p)[:-5]
        if cid in seen:
            return
        seen.add(cid)
        nodes = doc.get("nodes") or []
        out.append({
            "id": cid,
            "name": doc.get("name") or cid,
            "kind": "auto" if doc.get("kind") == "auto" else "free",
            "path": p,
            "nodes": len(nodes),
            "gens": len([n for n in nodes if n.get("type") in GEN_KINDS or n.get("type") == "cfy"]),
            "savedAt": doc.get("savedAt") or "",
            "mtime": int(os.path.getmtime(p)) if os.path.isfile(p) else 0,
        })

    # 新布局：output/<画布名>/<画布名>.json（先看，id 冲突时优先）
    root = out_root()
    try:
        dirs = sorted(os.listdir(root))
    except Exception:
        dirs = []
    for d in dirs:
        if d in (CANVAS_SUB, TRASH_SUB):
            continue
        p = os.path.join(root, d, d + ".json")
        if os.path.isfile(p):
            add(p)
    # 老布局：output/画布/<画布名>.json
    try:
        names = sorted(os.listdir(canvas_dir()))
    except Exception:
        names = []
    for nm in names:
        if nm.lower().endswith(".json"):
            add(os.path.join(canvas_dir(), nm))
    out.sort(key=lambda r: -r["mtime"])
    return out


def load_canvas(cid):
    p = _existing_cpath(cid)
    doc = read_json(p, None)
    if not isinstance(doc, dict):
        return None
    doc.setdefault("id", cid)
    doc.setdefault("name", cid)
    doc.setdefault("kind", "free")
    doc.setdefault("nodes", [])
    doc.setdefault("links", [])
    doc.setdefault("view", {"x": 0, "y": 0, "k": 1})
    doc["_path"] = p
    # 打开画布时把上次的结果带回来：存过的直接用；老存档 res 空着就按产物反查一次
    dirty = _validate_res(doc, cid)
    if dirty:
        # 清掉的都是不属于这张画布的（或文件已没），顺手把存档也洗干净，
        # 不然下次打开还得再清一遍，前端一保存又会把毒数据写回来
        try:
            keep = doc.get("_path")
            doc.pop("_path", None)
            with FLOCK:
                atomic_json(p, doc)
            doc["_path"] = keep
            print("[DramaCanvas] 画布「%s」清掉 %d 条不属于它的产物记录" % (cid, dirty))
        except Exception as e:
            print("[DramaCanvas] 画布「%s」清洗回写失败（不影响打开）：%s" % (cid, e))
    try:
        _recover_once(cid, doc, p)
    except Exception as e:
        print("[DramaCanvas] 画布结果回填失败（不影响打开）：%s" % e)
    return doc


def _keep_sec(doc, p):
    """同一张产物，前端没带耗时就把存档里已有的留住。

    页面刷新过、或者结果表还没回填时，前端提交的 res.sec 是 0；直接存会把「这张卡
    跑了多久」冲掉，一刷新右上角的时间就没了。只补 sec，别的字段一概不碰。
    """
    try:
        with FLOCK:
            old = read_json(p, None)
    except Exception:
        return 0
    if not isinstance(old, dict):
        return 0
    omap = {}
    for nd in (old.get("nodes") or []):
        r = nd.get("res") or {}
        if r.get("path"):
            omap[str(nd.get("id"))] = (r.get("path"), +r.get("sec") or 0)
    kept = 0
    for nd in (doc.get("nodes") or []):
        r = nd.get("res") or {}
        if not r.get("path") or (+r.get("sec") or 0):
            continue
        op, osec = omap.get(str(nd.get("id")), ("", 0))
        if op and op == r.get("path") and osec:
            r["sec"] = osec
            kept += 1
    return kept


def save_canvas(doc):
    cid = safe_name(doc.get("id") or doc.get("name"), "画布")
    doc["id"] = cid
    doc["v"] = CANVAS_VER
    doc["savedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    doc.pop("_path", None)
    # 前端可能把别的画布的产物当成本画布的结果提上来（节点 id 撞号），存盘前再挡一道
    _validate_res(doc, cid)
    nodes = doc.get("nodes") or []
    doc["snapshot"] = {"nodes": len(nodes),
                       "gens": len([n for n in nodes if n.get("type") in GEN_KINDS or n.get("type") == "cfy"])}
    p = _cpath(cid)
    _keep_sec(doc, p)
    with FLOCK:                      # 跟「跑完把结果写回」抢同一份文件时别写花
        atomic_json(p, doc)
    # 老存档保存一次就迁到项目目录下，避免同一个画布两处都有
    old = _legacy_cpath(cid)
    if old != p and os.path.isfile(old):
        try:
            os.remove(old)
        except Exception:
            pass
    return doc


def _trash_dir():
    d = os.path.join(out_root(), TRASH_SUB)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def delete_canvas(cid):
    """把画布从列表里移除 —— 只挪走画布 json，output 里的图 / 视频原地保留。

    画布文件挪到 <output>/画布回收站/<名字>__<时间戳>.json，随时能在「列表 → 导入」
    里选它找回来；同名目录不动，所以找回来的画布，图还在。真要腾空间，用户自己去
    删 output 下的项目文件夹（我们不再替用户删产物）。
    """
    name = safe_name(cid, "画布")
    hit = False
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for p in (_cpath(cid), _legacy_cpath(cid)):
        if not os.path.isfile(p):
            continue
        dst = os.path.join(_trash_dir(), "%s__%s.json" % (name, stamp))
        n = 2
        while os.path.exists(dst):
            dst = os.path.join(_trash_dir(), "%s__%s-%d.json" % (name, stamp, n))
            n += 1
        try:
            shutil.move(p, dst)
            hit = True
        except Exception as e:
            # 挪不动（被占用等）才退一步直接删，至少列表里干净
            _flog("  [!] 画布文件挪进回收站失败（%s），改为直接删除" % e)
            try:
                os.remove(p)
                hit = True
            except Exception:
                pass
    return hit


# ------------------------------------------------------- 导入画布
def _canvas_name_taken(name):
    n = safe_name(name, "画布")
    if os.path.isfile(_cpath(n)):
        return True
    for c in list_canvases():
        if c.get("id") == n or c.get("name") == n:
            return True
    return False


def unique_name(name):
    """同名画布已经存在时改名：xxx → xxx-2 → xxx-3…（不覆盖别人的）"""
    base = safe_name(name, "导入的画布")
    if not _canvas_name_taken(base):
        return base
    i = 2
    while i <= 999:
        cand = "%s-%d" % (base, i)
        if not _canvas_name_taken(cand):
            return cand
        i += 1
    return "%s-%d" % (base, int(time.time()))


def _adopt_res(doc, name, src_dir):
    """把画布里引用的图 / 视频搬进新项目目录，res 路径跟着改，返回搬了几个。

    导入的来源多半是回收站或别人的机器，json 里的绝对路径经常已经不通：
    先按原路径找 → 找不到就在 json 同目录按文件名找 → 都没有就留空（别挂破图）。
    """
    d = project_dir(name)
    moved = 0
    for nd in (doc.get("nodes") or []):
        r = nd.get("res")
        if not isinstance(r, dict):
            continue
        p = str(r.get("path") or "")
        fn = str(r.get("file") or (os.path.basename(p) if p else ""))
        src = ""
        if p and os.path.isfile(p):
            src = p
        elif src_dir and fn and os.path.isfile(os.path.join(src_dir, fn)):
            src = os.path.join(src_dir, fn)
        if not src:
            r["path"] = ""
            continue
        if os.path.dirname(os.path.abspath(src)) == os.path.abspath(d):
            r["path"] = src
            continue
        try:
            os.makedirs(d, exist_ok=True)
            dst = os.path.join(d, os.path.basename(src))
            if (not os.path.isfile(dst)) or os.path.getsize(dst) != os.path.getsize(src):
                shutil.copy2(src, dst)
            r["path"] = dst
            r["file"] = os.path.basename(dst)
            r["subfolder"] = name
            moved += 1
        except Exception:
            r["path"] = ""
    return moved


def import_canvas(path=None, doc=None):
    """导入一张画布：别人的项目，或者自己删掉的那个。

    path：本机画布 json 的路径（绝对路径；写 output 下的相对路径也行）。
          同一个目录里的图 / 视频会被一起认领复制过来。
    doc：前端「选文件」读出来的 json 内容 —— 只带结构，带不带图取决于 json 里的路径还通不通。
    同名画布已存在时自动改名（-2、-3…），绝不覆盖。
    """
    src_dir = ""
    if path:
        p = str(path).strip().strip('"').strip("'")
        if p and not os.path.isabs(p):
            p = os.path.join(out_root(), p)     # 允许「画布回收站/xx.json」这种写法
        p = os.path.abspath(os.path.expanduser(p))
        if not os.path.isfile(p):
            raise RuntimeError("找不到这个文件：%s" % p)
        doc = read_json(p, None)
        src_dir = os.path.dirname(p)
    if not isinstance(doc, dict):
        raise RuntimeError("这不是画布文件（读不出 JSON）")
    if not isinstance(doc.get("nodes"), list):
        raise RuntimeError("这不是画布文件（里面没有 nodes 列表）")

    want = doc.get("name") or (os.path.splitext(os.path.basename(path or ""))[0] or "")
    name = unique_name(want)
    doc = json.loads(json.dumps(doc))          # 深拷贝，别改调用方传进来的对象
    doc["id"] = name
    doc["name"] = name
    doc["kind"] = "auto" if doc.get("kind") == "auto" else "free"
    doc.setdefault("links", [])
    doc.setdefault("view", {"x": 0, "y": 0, "k": 1})
    doc.pop("_path", None)
    files = _adopt_res(doc, name, src_dir)
    doc["v"] = CANVAS_VER
    doc["savedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    atomic_json(_cpath(name), doc)
    return {"canvas": doc, "name": name,
            "renamed": name != safe_name(want, "导入的画布"),
            "files": files, "path": _cpath(name)}


# ------------------------------------------------------------------ 执行
FRUN = {
    "busy": False, "canvas": "", "phase": "空闲", "t0": 0.0,
    "node": "", "label": "", "step": 0, "total": 0,
    "value": 0, "max": 0, "nodeT0": 0.0,
    "queue": [], "batch": [], "groups": [],
    "logs": [], "rc": None, "results": {}, "res_cid": {}, "pid": "",
    "stop": False, "seeds": [],
}
FQ = []
FQLOCK = threading.Lock()
FTH = {"t": None}


def _flog(line):
    FRUN["logs"].append(str(line).rstrip("\n"))
    if len(FRUN["logs"]) > 400:
        del FRUN["logs"][:150]


def _comfy_base():
    import server
    port = getattr(server.PromptServer.instance, "port", 8188)
    host = getattr(server.PromptServer.instance, "address", "127.0.0.1") or "127.0.0.1"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    return "http://%s:%d" % (host, port)


def _http_json(url, payload=None, timeout=30):
    import urllib.error
    import urllib.request
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            j = json.loads(body)
        except Exception:
            j = {"error": body[:400]}
        j["_status"] = e.code
        return j


def _to_input(path):
    """把生成结果复制到 ComfyUI 的 input/_drama/，返回工作流里能直接用的相对名。

    LoadImage / TaiYangMultiImageLoader 只认 input 目录下的相对路径，output 里的绝对
    路径它们不认，所以下游要用的图/音先搬一份过去（同名不重复搬）。
    """
    src = os.path.abspath(path)
    if not os.path.isfile(src):
        # 也接受 input 目录下的相对名（手填路径、agent 直接传文件名时）
        alt = os.path.join(input_root(), str(path).replace("\\", "/").lstrip("/"))
        if os.path.isfile(alt):
            src = alt
        else:
            raise RuntimeError("文件不见了：%s" % path)
    dst_dir = os.path.join(input_root(), "_drama")
    os.makedirs(dst_dir, exist_ok=True)
    base = os.path.basename(src)
    dst = os.path.join(dst_dir, base)
    try:
        if not os.path.isfile(dst) or os.path.getsize(dst) != os.path.getsize(src):
            shutil.copy2(src, dst)
    except Exception:
        shutil.copyfile(src, dst)
    return "_drama/" + base


def _set_param(wf, key, val):
    if not key or ":" not in str(key):
        return False
    nid, inp = str(key).split(":", 1)
    nd = wf.get(nid)
    if not isinstance(nd, dict):
        return False
    ins = nd.get("inputs")
    if not isinstance(ins, dict):
        return False
    ins[inp] = val
    return True


def _set_ref(wf, key, paths):
    """把一个或多个文件塞进「参考图 / 参考音」口。

    image_files / audio_files 这类是 JSON 字符串数组；LoadImage.image 是单个字符串。
    """
    if not key:
        return False
    nid, inp = str(key).split(":", 1)
    nd = wf.get(nid) or {}
    ins = nd.get("inputs") or {}
    cur = ins.get(inp)
    names = [_to_input(p) for p in paths if p]
    if not names:
        return False
    if inp.endswith("_files") or (isinstance(cur, str) and cur.strip().startswith("[")):
        ins[inp] = json.dumps(names, ensure_ascii=False)
    else:
        ins[inp] = names[0]
    return True


def _fanout_refs(wf, key, count, kind):
    """多图 / 多音载入节点：把第 2..N 路输出也接到下游的参考槽位上。

    模板里只写了 `ref_images.ref_image_0 = [载入节点, 0]`，也就是只接了第 1 张。
    于是「画布上连了 3 张参考图、参数里也确实是 3 个文件名」，模型却只看得到 1 张 ——
    多图载入节点的其它输出根本没人用。这里按实际张数把后面几路补齐。
    key 是 bind 里的那一项（如 429:image_files）；只有「多图 / 多音载入」节点才有多路输出。
    """
    if not key or count is None or count <= 1 or ":" not in str(key):
        return 0
    loader_id = str(key).split(":", 1)[0]
    cls = str(((wf.get(loader_id) or {}).get("class_type")) or "")
    if kind == "image" and cls != "TaiYangMultiImageLoader":
        return 0
    if kind == "audio" and cls != "TaiYangMultiAudioLoader":
        return 0
    pat = re.compile(r"^(.*ref_image_)(\d+)$") if kind == "image" \
        else re.compile(r"^(.*ref_audio_)(\d+)$")
    cap = MAX_REF_IMAGES if kind == "image" else MAX_REF_AUDIOS
    made = 0
    for nd in wf.values():
        ins = nd.get("inputs") if isinstance(nd, dict) else None
        if not isinstance(ins, dict):
            continue
        hits = []
        for k, v in list(ins.items()):
            if not (isinstance(v, list) and len(v) == 2):
                continue
            if str(v[0]) != loader_id or not isinstance(v[1], int):
                continue
            mm = pat.match(str(k))
            if mm and int(mm.group(2)) == v[1]:
                hits.append((mm.group(1), v[1]))
        for base, idx in hits:
            for i in range(idx + 1, min(count, cap)):
                slot = "%s%d" % (base, i)
                if slot in ins and not _is_link(ins[slot]):
                    continue
                ins[slot] = [loader_id, i]
                made += 1
    return made


def _log_fanout(what, total, added):
    """记一条「补接了几路」。build_workflow 可能被离线调用，日志失败不影响出活。"""
    try:
        _flog("  %s 共 %d 张，补接 %d 路参考槽位" % (what, total, added))
    except Exception:
        pass


def _blocked(wf, key, why):
    nid = str(key).split(":", 1)[0]
    nd = wf.get(nid)
    if isinstance(nd, dict):
        nd["_drama_blocked"] = why


def _next_id(wf):
    """给新插进来的节点分配一个不撞车的数字 id（ComfyUI 的 id 是字符串数字）。"""
    mx = 0
    for k in wf.keys():
        try:
            mx = max(mx, int(str(k)))
        except Exception:
            pass
    n = mx + 1
    while str(n) in wf:
        n += 1
    return str(n)


def _apply_loras(wf, lora, items):
    """按节点上选的 LoRA 列表重建整条 LoRA 链。

    做法：先把旧链拆掉，再从头串一遍，最后把「原来引用旧链的地方」重新指到新链末端。
    这样既支持改强度、也支持加一个 / 删一个，链以外的节点完全不碰。
    """
    src = str(lora.get("src") or "")
    if not src or src not in wf:
        return False
    old_chain = [str(x) for x in (lora.get("chain") or []) if str(x) in wf]
    style = lora.get("style") or "model_only"
    clip_ref = lora.get("clip")
    try:
        src_out = int(lora.get("src_out") or 0)
    except Exception:
        src_out = 0

    keep = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        nm = str(it.get("name") or "").strip()
        if not nm:
            continue
        try:
            sm = round(float(it.get("sm", it.get("strength_model", 1.0))), 4)
        except Exception:
            sm = 1.0
        try:
            sc = round(float(it.get("sc", it.get("strength_clip", sm))), 4)
        except Exception:
            sc = sm
        keep.append({"name": nm, "sm": sm, "sc": sc})

    # 1) 记下所有引用「旧链节点」的位置（含直接引用模型节点的、以及引用 CLIP 源的）
    olds = set(old_chain) | {src}
    use_clip = bool(style == "full" and clip_ref)
    clip_src = str(clip_ref[0]) if use_clip else ""
    refs = []
    for nid, nd in wf.items():
        ins = nd.get("inputs") if isinstance(nd, dict) else None
        if not isinstance(ins, dict):
            continue
        for k, v in list(ins.items()):
            if not (isinstance(v, list) and len(v) == 2 and isinstance(v[0], str)):
                continue
            try:
                slot = int(v[1])
            except Exception:
                slot = 0
            if v[0] in olds:
                refs.append((nid, k, "link", slot))
            elif clip_src and v[0] == clip_src:
                # 下游是从 CLIPLoader（或 checkpoint 的 CLIP 口）直接接的，要改接新链末端
                refs.append((nid, k, "clip", slot))

    # 2) 拆旧链
    for cid in old_chain:
        wf.pop(cid, None)

    # 3) 重建
    cur_model = [src, src_out]
    cur_clip = [str(clip_ref[0]), int(clip_ref[1])] if use_clip else None
    for it in keep:
        nid = _next_id(wf)
        if use_clip:
            wf[nid] = {"class_type": "LoraLoader",
                       "inputs": {"model": list(cur_model), "clip": list(cur_clip),
                                  "lora_name": it["name"],
                                  "strength_model": it["sm"], "strength_clip": it["sc"]},
                       "_meta": {"title": "LoRA · " + it["name"].split("\\")[-1].split("/")[-1]}}
        else:
            wf[nid] = {"class_type": "LoraLoaderModelOnly",
                       "inputs": {"model": list(cur_model), "lora_name": it["name"],
                                  "strength_model": it["sm"]},
                       "_meta": {"title": "LoRA · " + it["name"].split("\\")[-1].split("/")[-1]}}
        cur_model = [nid, 0]
        if use_clip:
            cur_clip = [nid, 1]

    # 4) 引用改到新末端
    #    link 是原来接在 LoRA 链上的（slot 0 = MODEL，slot 1 = CLIP）；
    #    clip 是原来直接接 CLIP 源的，统一改到新链的 CLIP 输出（slot 1）。
    for nid, k, kind, slot in refs:
        nd = wf.get(nid)
        if not isinstance(nd, dict) or not isinstance(nd.get("inputs"), dict):
            continue
        if kind == "clip":
            if use_clip:
                nd["inputs"][k] = list(cur_clip)
            continue
        if slot == 0:
            nd["inputs"][k] = list(cur_model)
        elif slot == 1 and use_clip:
            nd["inputs"][k] = list(cur_clip)
        # 其余（model_only 下指向 checkpoint 的 CLIP）：那个源节点没删，原样保留
    return True


SEED_INPUTS = ("seed", "noise_seed", "seed_int", "noise_seed_int",
               "rand_seed", "random_seed")
MAX_SEED = 0xFFFFFFFFFFFFFFFF


def _rand_span(e):
    """「随机数」参数的取值区间。

    种子类一律 0 .. 2^64-1（ComfyUI 种子控件的上限）；前端存的 max 被 JS 双精度
    吃掉几位会写成 18446744073709552000，这里夹回真上限。
    普通数字用 expose 里记的 min/max，没记就 0..2^32-1。
    """
    try:
        lo = int(e.get("min")) if e.get("min") is not None else None
        hi = int(e.get("max")) if e.get("max") is not None else None
    except Exception:
        lo = hi = None
    if str(e.get("input") or "") in SEED_INPUTS:
        lo = 0 if lo is None or lo < 0 else lo
        hi = MAX_SEED if hi is None else min(hi, MAX_SEED)
    else:
        lo = 0 if lo is None else lo
        hi = 0xFFFFFFFF if hi is None or hi <= lo else hi
    if hi <= lo:
        lo, hi = 0, MAX_SEED
    return lo, hi


def _draw_random(e):
    lo, hi = _rand_span(e)
    if str(e.get("type")) == "float":
        try:
            step = abs(float(e.get("step")))
        except Exception:
            step = 0.0
        v = random.uniform(lo, hi)
        if step > 0:
            v = round(v / step) * step
        return min(max(round(v, 6), float(lo)), float(hi))
    return random.randint(lo, hi)


def _apply_random(wf, api):
    """勾了「随机数」的参数，每次提交现抽一个新值（种子类最常见）。

    这个勾以前只落在 expose 里，全插件没有一处读它 —— 种子永远用工作流里那个
    固定数，勾了等于没勾（2026-11-30 用户反馈：勾了随机数，两条片子还是同一个种）。
    现在统一在提交前抽，抽到的值挂在 FRUN["seeds"] 上，由 runstate 拼到日志尾部，
    长跑也不会被中间几百行日志挤掉；想要同一版就照抄回去当固定种子。
    """
    lines = []
    for e in list(api.get("expose") or []) + list(api.get("cand") or []):
        if not e.get("random") or str(e.get("type")) not in ("int", "float"):
            continue
        v = _draw_random(e)
        if _set_param(wf, e.get("key"), v):
            lines.append("  [随机] %s %s = %s" % (e.get("label") or "", e.get("key"), v))
    if lines:
        # 批量出片时一整批都记着（key 里带节点号，能分清是哪张卡），最多留 8 行
        FRUN["seeds"] = (list(FRUN.get("seeds") or []) + lines)[-8:]
        for line in lines:
            _flog(line)


def build_workflow(node, api, upstream):
    """节点 + API 定义 + 上游产物 → 一份能直接提交的完整工作流。"""
    wf = json.loads(json.dumps(api.get("workflow") or {}))
    if not wf:
        raise RuntimeError("这套 API 没有工作流")

    # 1) 节点上存的值（优先）→ 覆盖工作流里的默认值
    #    没在节点上存过的参数一律不动工作流 —— 面板展示的就是工作流当前值，
    #    用户没改就说明他要的就是工作流里的值，插件不许拿一份旧快照去盖它。
    #    expose = 这套 API 人人都能看到的参数；cand = 用户在卡片上临时勾的，
    #    两边都是「用户显式设过才生效」。
    params = node.get("params") or {}
    for e in list(api.get("expose") or []) + list(api.get("cand") or []):
        if e["key"] not in params:
            continue
        v = params[e["key"]]
        if e["type"] in ("int", "float"):
            try:
                v = float(v) if e["type"] == "float" else int(float(v))
            except Exception:
                continue
        elif e["type"] == "bool":
            v = bool(v)
        _set_param(wf, e["key"], v)

    # 1b) 模型 / LoRA。模型（如 391:unet_name）已作为普通参数暴露，面板上只有
    #     「暴露的参数 → UNet 模型」一个入口；此时不再吃老存档里的 _model，
    #     免得旧值静默覆盖用户在参数里改的模型（2026-11-26 用户要求去掉独立模型下拉）。
    mo = api.get("model") or {}
    ex_keys = {e.get("key") for e in (api.get("expose") or [])}
    if mo.get("key") and mo.get("node") in wf and mo["key"] not in ex_keys:
        mv = params.get("_model") or mo.get("value")
        if mv:
            _set_param(wf, mo["key"], mv)
    lo = api.get("lora") or {}
    if lo.get("src") and isinstance(params.get("_loras"), list):
        _apply_loras(wf, lo, params["_loras"])

    # 1c) 勾了「随机数」的参数：每次提交现抽一个新值，盖掉上面那个固定数
    _apply_random(wf, api)

    # 2) 上游连线覆盖（提示词 / 图 / 音）；节点自己选的参考图也一起算
    bind = api.get("bind") or {}
    if upstream.get("prompt") is not None and bind.get("prompt"):
        _set_param(wf, bind["prompt"], str(upstream["prompt"]))
    imgs = list(upstream.get("images") or [])
    auds = list(upstream.get("audios") or [])
    own = node.get("params") or {}
    if own.get("_img"):
        imgs.append(own["_img"])
    if own.get("_aud"):
        auds.append(own["_aud"])
    if imgs and bind.get("image"):
        _set_ref(wf, bind["image"], imgs)
        n = _fanout_refs(wf, bind["image"], len(imgs), "image")
        if n:
            _log_fanout("参考图", len(imgs), n)
    if auds and bind.get("audio"):
        _set_ref(wf, bind["audio"], auds)
        n = _fanout_refs(wf, bind["audio"], len(auds), "audio")
        if n:
            _log_fanout("参考音频", len(auds), n)

    # 3) 参考图接不上 → 不给提交，直接说清楚
    #    「接不上」= 没有上游图、节点上也没选，而模板里那个参考图口还留着默认文件名。
    #    这些默认值基本都是别人机器上的占位图（i2i 的「文字高清放大.png」），哪怕本机
    #    恰好有同名文件也不能算用户选了图，否则会拿别人的图跑出结果还不知道。
    #    多图载入节点（H3 的多图参考）现在默认是空数组，但它是「参考生视频」，
    #    一张参考图都没有就是错的 —— 以前这里放行，结果 prompt 里写着 <Picture 2>
    #    却只喂了 1 张（甚至 0 张），2026-11-26 实测翻车。
    k = bind.get("image")
    if k and not imgs:
        nid, inp = k.split(":", 1)
        cls = str(((wf.get(nid) or {}).get("class_type")) or "")
        cur = ((wf.get(nid) or {}).get("inputs") or {}).get(inp)
        names = cur
        if isinstance(cur, str) and cur.strip().startswith("["):
            try:
                names = json.loads(cur)
            except Exception:
                names = []
        if isinstance(names, str):
            names = [names]
        names = [x for x in (names or []) if isinstance(x, str) and x.strip()]
        if cls == "TaiYangMultiImageLoader":
            _blocked(wf, k, "参考图")
        elif names:
            _blocked(wf, k, "参考图")
    return wf


SAVE_PREFIX_CLASSES = ("SaveImage", "SaveVideo", "SaveAudio",
                       "SaveAnimatedWEBP", "SaveAnimatedPNG")

# 工作流里常见的「按日期分目录」前缀：2026-11-24/ 、2026.11.24/ 、20261124/
DATE_DIR_SEG = re.compile(r"^\d{4}[-_.]?\d{2}[-_.]?\d{2}/")


def _redirect_outputs(wf, cid):
    """把工作流的保存节点指到 <output>/<画布名>/，让图和视频跟画布存一起。

    工作流自带的「按日期分目录」前缀（2026-11-24/minimax-h3）要剥掉：留着就变成
    <output>/<画布名>/2026-11-24/，产物先落子目录、再被 _finish_job 复制一份到画布
    根目录 —— 每次出片写两份占双倍空间，用户清掉那个子目录时「原件」就没了。
    """
    name = safe_name(cid or FRUN.get("canvas") or "画布", "画布")
    for nd in (wf or {}).values():
        if not isinstance(nd, dict) or str(nd.get("class_type")) not in SAVE_PREFIX_CLASSES:
            continue
        ins = nd.get("inputs")
        if not isinstance(ins, dict):
            continue
        cur = str(ins.get("filename_prefix") or "drama").strip().replace("\\", "/").lstrip("/")
        while True:
            m = DATE_DIR_SEG.match(cur)
            if not m:
                break
            cur = cur[m.end():]
        if not cur:
            ins["filename_prefix"] = name
            continue
        if cur.startswith(name + "/"):
            continue
        ins["filename_prefix"] = name + "/" + cur


def _scan_outputs(out):
    """从 /history 的 outputs 里捞出所有落盘文件（图片/视频/音频都算）。"""
    files = []
    for _nid, o in (out or {}).items():
        if not isinstance(o, dict):
            continue
        for slot in ("images", "videos", "gifs", "audio", "files"):
            for f in (o.get(slot) or []):
                if not isinstance(f, dict) or not f.get("filename"):
                    continue
                files.append({
                    "filename": f["filename"],
                    "subfolder": f.get("subfolder") or "",
                    "type": f.get("type") or "output",
                })
    return files


def _scan_collect(out, only_id=""):
    """从 /history outputs 里捞收集节点回传的文本。

    DramaCanvasCollect 走 ui.drama；兜底的 PreviewAny 走 ui.text。
    only_id 有值时只看那一个节点（我们自己补的那个 id），免得把链里
    其它 ShowText / PrintInfo 之类调试节点的输出也当成结果。
    """
    got = []
    for _nid, o in (out or {}).items():
        if not isinstance(o, dict):
            continue
        if only_id and str(_nid) != str(only_id):
            continue
        hit = False
        for it in (o.get("drama") or []):
            if isinstance(it, dict) and it.get("kind") == "text":
                t = str(it.get("text") or "")
                if t.strip():
                    got.append(t)
                    hit = True
        if hit:
            continue
        for t in (o.get("text") or []):
            if isinstance(t, str) and t.strip():
                got.append(t)
    return got


def _exec_error(h):
    """执行出错时把 ComfyUI 记的那句原话挖出来（比「没有产出」有用得多）。"""
    st = (h or {}).get("status") or {}
    if str(st.get("status_str") or "") != "error":
        return ""
    for m in (st.get("messages") or []):
        if not isinstance(m, (list, tuple)) or len(m) < 2:
            continue
        if m[0] != "execution_error" or not isinstance(m[1], dict):
            continue
        d = m[1]
        who = str(d.get("node_type") or d.get("node_id") or "节点")
        msg = " ".join(str(d.get("exception_message") or "").split())
        return "%s 报错：%s" % (who, msg[:300] or "(没给原因)")
    return ""


def _abs_of(f):
    base = out_root() if f["type"] == "output" else os.path.join(out_root(), "..", f["type"])
    return os.path.abspath(os.path.join(base, f.get("subfolder") or "", f["filename"]))


def _kind_of_file(name):
    e = os.path.splitext(name)[1].lower()
    if e in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        return "image"
    if e in (".mp4", ".webm", ".mov", ".mkv", ".gif"):
        return "video"
    if e in (".wav", ".mp3", ".flac", ".m4a", ".ogg"):
        return "audio"
    return "file"


def _submit(wf):
    base = _comfy_base()
    j = _http_json(base + "/prompt", {"prompt": wf, "client_id": "dramacanvas-free"})
    pid = j.get("prompt_id") or ""
    if not pid:
        err = j.get("error") or j
        det = ""
        ne = j.get("node_errors") or {}
        for nid, info in list(ne.items())[:3]:
            det += " 节点%s：%s" % (nid, (info or {}).get("errors") or info)
        raise RuntimeError("ComfyUI 拒收这份工作流：%s%s" % (
            str(err)[:300], det[:400]))
    return pid


def _wait(pid, tmo=7200):
    base = _comfy_base()
    t0 = time.time()
    while True:
        if FRUN.get("stop"):
            interrupt_comfy()
            raise RuntimeError("已停止")
        time.sleep(0.6)
        h = _http_json(base + "/history/" + pid, timeout=20)
        if pid in h:
            return h[pid]
        if time.time() - t0 > tmo:
            raise RuntimeError("等太久了（超过 %d 秒）" % tmo)


def _exec_span(h):
    """从 /history 的 status.messages 里取出这一份工作流真正的起止毫秒。

    「本张卡跑了多久」只能看 ComfyUI 自己记的时间：一批任务是一起入队的，
    ComfyUI 却是排队一个个跑，用提交时间算会越累计越长（第 3 段显示成 26 分钟）。
    """
    st, ed = None, None
    for it in ((h or {}).get("status") or {}).get("messages") or []:
        try:
            name, data = it[0], it[1]
        except Exception:
            continue
        ts = (data or {}).get("timestamp")
        if not isinstance(ts, (int, float)):
            continue
        if name == "execution_start" and st is None:
            st = ts
        elif name in ("execution_success", "execution_error", "execution_interrupted"):
            ed = ts
    return st, ed


def _node_label(n):
    t = n.get("type") or ""
    p = n.get("params") or {}
    if t == "prompt":
        return "提示词"
    if t == "image":
        return "加载图片"
    if t == "audio":
        return "加载音频"
    if t == "cfy":
        return str(n.get("display_name") or n.get("class_type") or "原生节点")
    name = n.get("apiName") or ""
    return ("图生图" if t == "i2i" else ("MiniMax H3" if t == "video" else "文生图")) + \
        (" · " + name if name else "")


def _topo(nodes, links):
    byid = {n["id"]: n for n in nodes if n.get("id")}
    deps = {nid: set() for nid in byid}
    for l in (links or []):
        a, b = l.get("from"), l.get("to")
        if a in byid and b in byid:
            deps[b].add(a)
    out, done = [], set()
    while len(done) < len(byid):
        lay = [nid for nid in byid if nid not in done and deps[nid] <= done]
        if not lay:
            lay = [nid for nid in byid if nid not in done]   # 有环：按原顺序收尾
        for nid in sorted(lay, key=lambda x: str(x)):
            out.append(byid[nid])
            done.add(nid)
    return out


def _group_rank(n):
    """这个节点属于哪一组：0 图片资产 → 1 其他（原生节点）→ 2 视频生成。"""
    t = (n or {}).get("type")
    if t in ("t2i", "i2i"):
        return 0
    if t == "video":
        return 2
    return 1


def _vis_key(n):
    """画布上的视觉先后：先上后下、同一行从左到右。用户说的「第 3 张资产图」就是它。"""
    try:
        return (float(n.get("y") or 0), float(n.get("x") or 0))
    except Exception:
        return (0.0, 0.0)


def _plan_order(gen, links):
    """拓扑排序 + 分组优先：不破坏依赖的前提下，把同组的排到一起。

    自动短剧画布的运行顺序靠它：
      · 依赖永远是硬约束（视频卡等资产图，资产图一定排在它前面）；
      · 都就绪时先出图片组，再出其他，最后视频组；
      · 同组内按画布上的位置从上往下（同一行从左往右），也就是用户眼里的第 1/2/3 张。
    """
    byid = {n["id"]: n for n in gen if n.get("id")}
    ids = set(byid)
    deps = {nid: set() for nid in byid}
    for l in (links or []):
        a, b = l.get("from"), l.get("to")
        if a in ids and b in ids and a != b:
            deps[b].add(a)
    seq = sorted(byid, key=lambda x: (_vis_key(byid[x]), str(x)))
    pos = {nid: i for i, nid in enumerate(seq)}
    out, done = [], set()
    while len(done) < len(byid):
        ready = [nid for nid in byid if nid not in done and deps[nid] <= done]
        if not ready:                       # 有环：按原顺序收尾，别把节点丢了
            ready = [nid for nid in byid if nid not in done]
        nid = min(ready, key=lambda x: (_group_rank(byid[x]), pos[x]))
        out.append(byid[nid])
        done.add(nid)
    return out


def _take_batch(limit=GROUP_BATCH_MAX):
    """从队列头取一批同组、互不依赖的 job（调用方要持 FQLOCK）。

    批内是一次性全提交给 ComfyUI 的，所以彼此不能有依赖；遇到依赖就断在这里，
    剩下的等这一批跑完再取（顺序不会乱）。
    """
    if not FQ:
        return []
    grp = _group_rank(FQ[0]["node"])
    batch, ids = [], set()
    while FQ and len(batch) < limit and _group_rank(FQ[0]["node"]) == grp:
        j = FQ[0]
        jid = j["node"]["id"]
        ups = {l.get("from") for l in (j.get("links") or []) if l.get("to") == jid}
        if ups & ids:
            break
        ids.add(jid)
        batch.append(FQ.pop(0))
    return batch


def _collect_inputs(node, order, links, results, depth=0):
    """把上游连过来的提示词 / 图 / 音汇总成一个 dict。

    「加载图片 / 加载音频」节点自己选的文件也算它的产物，直接往下游喂。
    输出卡可以往外接了：它自己不产东西，遇到 type=out 的上游就递归看它收的那一路。
    """
    if depth > 4:
        return {"prompt": None, "images": [], "audios": []}
    byid = {n["id"]: n for n in order}
    src = [l.get("from") for l in (links or []) if l.get("to") == node["id"]]
    texts, imgs, auds = [], [], []
    for sid in src:
        s = byid.get(sid)
        if not s:
            continue
        t = s.get("type")
        sp = s.get("params") or {}
        if t == "prompt":
            # 提示词卡接了上游就以上游为准：画布上连线即覆盖卡片文字，
            # 执行时也不能再用卡片里那句旧的
            up = _collect_inputs(s, order, links, results, depth + 1)
            v = up["prompt"] or sp.get("text") or ""
            if v:
                texts.append(v)
            continue
        if t == "image":
            if sp.get("file"):
                imgs.append(sp["file"])
            continue
        if t == "audio":
            if sp.get("file"):
                auds.append(sp["file"])
            continue
        if t == "out":
            got = _collect_inputs(s, order, links, results, depth + 1)
            if got["prompt"]:
                texts.append(got["prompt"])
            imgs.extend(got["images"])
            auds.extend(got["audios"])
            continue
        r = results.get(sid) or {}
        if r.get("kind") == "text" and r.get("text"):
            texts.append(str(r["text"]))
        if r.get("path"):
            k = r.get("kind") or _kind_of_file(r["path"])
            if k == "image":
                imgs.append(r["path"])
            elif k == "audio":
                auds.append(r["path"])
            elif k == "video":
                imgs.append(r["path"])      # 视频帧也能当参考图，交给工作流自己解
    return {"prompt": "\n".join(texts) if texts else None,
            "images": imgs, "audios": auds}


def _worker():
    while True:
        with FQLOCK:
            if not FQ:
                FTH["t"] = None
                FRUN["busy"] = False
                FRUN["batch"] = []
                if FRUN["phase"] not in ("已停止", "出错"):
                    FRUN["phase"] = "完成"
                FRUN["node"] = ""
                return
            batch = _take_batch()
            FRUN["queue"] = [{"node": j["node"]["id"], "label": j["label"]} for j in FQ]
            FRUN["batch"] = [j["node"]["id"] for j in batch]
        try:
            _run_batch(batch)
        except Exception as e:
            if FRUN.get("stop"):
                FRUN["phase"] = "已停止"
            else:
                FRUN["rc"] = -1
                FRUN["phase"] = "出错"
                _flog("[×] %s" % e)
        with FQLOCK:
            FRUN["queue"] = [{"node": j["node"]["id"], "label": j["label"]} for j in FQ]
            FRUN["batch"] = []


def _run_batch(jobs):
    """跑一批：先把这一批全部入 ComfyUI 队列，再一个个等结果。

    同组节点之间没有依赖（_take_batch 已保证），所以可以一起提交 —— 这就是
    「图片资产一次性全排进去，等这组跑完，再排视频组」的实现。
    """
    if not jobs:
        return
    grp = _group_rank(jobs[0]["node"])
    if len(jobs) > 1:
        _flog("▶ %s 这一组 %d 个任务一起入队" % (GROUP_LABEL.get(grp, "任务"), len(jobs)))

    subs, failed = [], []
    for job in jobs:
        if FRUN.get("stop"):
            return
        node = job["node"]
        FRUN.update(node=node["id"], label=job["label"], step=job["step"],
                    total=job["total"], value=0, max=0, nodeT0=time.time(),
                    phase="运行中", rc=None)
        _flog("[%d/%d] %s" % (job["step"], job["total"], job["label"]))
        t0 = time.time()
        pid, meta = _prepare_job(job)
        subs.append((job, pid, meta, t0))

    for job, pid, meta, t0 in subs:
        if FRUN.get("stop"):
            return
        node = job["node"]
        FRUN.update(node=node["id"], label=job["label"], nodeT0=time.time(), value=0)
        try:
            _finish_job(job, pid, meta, t0)
        except Exception as e:
            if str(e) == "已停止":
                raise
            failed.append("%s：%s" % (job["label"], e))
            _flog("[×] %s：%s" % (job["label"], e))

    if failed:
        # 这一组有失败：后面的组先不排，免得资产缺图还硬跑视频，白白烧额度
        with FQLOCK:
            left = len(FQ)
            del FQ[:]
            FRUN["queue"] = []
        raise RuntimeError("%s%s" % (
            failed[0],
            ("；后面 %d 个任务没排（先修好再点运行）" % left) if left else ""))


def _prepare_job(job):
    """拼工作流 + 提交给 ComfyUI，返回 (prompt_id, meta)。等待结果交给 _finish_job。"""
    node, api = job["node"], job["api"]
    meta = {}
    if node.get("type") == "cfy":
        # 原生节点卡：现用现转 —— 把这张卡和它连到的上游拼成一份工作流，不查 apis.json
        from . import native
        wf, meta = native.build_graph(job.get("all") or [], job.get("links") or [], node["id"])
        name = str(node.get("display_name") or node.get("class_type") or "原生节点")
        for nd in wf.values():
            nd.pop("_drama_blocked", None)
        _flog("  现拼 %d 个节点（%s）%s" % (
            len(wf), name,
            "，已自动补保存节点" if meta.get("auto_save")
            else ("，跑完把结果收回画布" if meta.get("auto_collect") else "")))
    else:
        if api is None:
            raise RuntimeError("还没有可用的 API（左边「设置」里加一个）")
        # 上游结果要等它们跑完才有，所以到这一刻才汇总
        upstream = _collect_inputs(node, job.get("all") or [], job.get("links") or [],
                                   FRUN["results"])
        if upstream["prompt"]:
            _flog("  接上提示词 %d 字" % len(upstream["prompt"]))
        if upstream["images"]:
            _flog("  接上参考图 %d 张" % len(upstream["images"]))
        if upstream["audios"]:
            _flog("  接上参考音频 %d 条" % len(upstream["audios"]))
        wf = build_workflow(node, api, upstream)

        blocked = [nd for nd in wf.values() if isinstance(nd, dict) and nd.get("_drama_blocked")]
        if blocked:
            for nd in wf.values():
                nd.pop("_drama_blocked", None)
            raise RuntimeError("%s 没接上（节点上没有选文件，也没从上游连过来）"
                               % (blocked[0].get("_drama_blocked") or "必连输入"))
        for nd in wf.values():
            nd.pop("_drama_blocked", None)

        # 免得把整份工作流刷进日志
        _flog("  提交 %d 个节点的工作流（%s）" % (len(wf), api.get("name")))

    # 产物落到画布自己的项目目录，跟画布 json 待在一起
    _redirect_outputs(wf, job.get("cid"))
    pid = _submit(wf)
    FRUN["pid"] = pid
    _flog("  已入队 %s" % pid)
    return pid, meta


def _finish_job(job, pid, meta, t0):
    """等这一份跑完，把产物收进画布。"""
    node = job["node"]
    h = _wait(pid)
    # 自己的耗时：优先用 ComfyUI 记的 execution_start→success，
    # 拿不到才退回「从提交算到现在」（同批一起入队时会偏长，所以只当兜底）
    st, ed = _exec_span(h)
    if st and ed and ed >= st:
        spent = (ed - st) / 1000.0
    else:
        spent = time.time() - t0
    outs = h.get("outputs")
    files = _scan_outputs(outs)
    cid = job.get("cid") or FRUN.get("canvas")
    if cid and files:
        # 少数自定义保存节点不认 filename_prefix，跑完兜底复制进项目目录
        d = project_dir(cid)
        try:
            os.makedirs(d, exist_ok=True)
            for f in files:
                src = _abs_of(f)
                if not os.path.isfile(src):
                    # 以前这里静默 continue，res 会写成一个不存在的路径，卡片挂着空结果，
                    # 用户只看到「跑完了什么都没变」。现在留痕 + 下面直接报错。
                    f["missing"] = True
                    _flog("  [!] 产物没找到：%s" % src)
                    continue
                pd = os.path.abspath(d)
                sd = os.path.dirname(os.path.abspath(src))
                if sd == pd:
                    continue
                dst = os.path.join(pd, os.path.basename(src))
                if sd.startswith(pd + os.sep) and not os.path.isfile(dst):
                    # 落进了画布目录的子目录（工作流自带 drama/asset、日期目录这类）：
                    # 搬上来而不是复制 —— 复制会让每次出片留两份，用户清掉子目录时
                    # 还会把「原件」删了，卡片结果跟着废掉。
                    shutil.move(src, dst)
                    try:
                        os.rmdir(sd)          # 空子目录顺手收掉，非空就留着
                    except OSError:
                        pass
                else:
                    shutil.copy2(src, dst)
                f["subfolder"] = safe_name(cid, "画布")
                f["type"] = "output"
        except Exception as e:
            _flog("  [!] 产物归档失败：%s" % e)
    texts = _scan_collect(outs, str(meta.get("auto_collect") or ""))
    text = "\n".join(texts) if texts else ""
    lost = [x for x in files if x.get("missing")]
    files = [x for x in files if not x.get("missing")]
    if lost and not files and not text:
        raise RuntimeError("产物没找到：ComfyUI 说存在 %s，但磁盘上没有（被清理 / 杀软拦了？）"
                           % _abs_of(lost[-1]))
    if not files and not text:
        why = _exec_error(h)
        if why:
            raise RuntimeError(why)
        raise RuntimeError("跑完了但没有产出（链尾既没有保存节点，也没有能回传的内容）")
    res = {"path": "", "kind": "", "file": "", "sec": round(spent, 1)}
    f = None
    if files:
        f = files[-1]
        res.update(path=_abs_of(f), kind=_kind_of_file(f["filename"]), file=f["filename"])
    if text:
        res["text"] = text
        if not files:
            res["kind"] = "text"
    FRUN["results"][node["id"]] = res
    # 记下这条结果属于哪张画布：节点 id 每张画布都从 g3 这种流水号开始，不标记就会串
    FRUN.setdefault("res_cid", {})[node["id"]] = cid or FRUN.get("canvas") or ""
    try:
        save_node_res(cid or FRUN.get("canvas"), node.get("id"), res)
    except Exception as e:
        _flog("  [!] 结果写回画布失败：%s" % e)
    FRUN["value"] = FRUN["max"] or 0
    FRUN["node"] = ""
    FRUN["rc"] = 0
    if f:
        _flog("  [✓] %s（%.1fs）" % (f["filename"], spent))
    else:
        _flog("  [✓] 取回 %d 字（%.1fs）" % (len(text), spent))


def start(canvas_id, targets, nodes, links, from_here=False, focus=None):
    """把一批节点排进画布队列。targets = 节点 id 列表。

    执行是「一组一组来」的：图片资产（文生图 / 图生图）先整组入 ComfyUI 队列，
    这一组全部跑完，再把视频组整组排进去；原生节点卡单独算「其他」组。
    组内一次提交多个，组间严格等上一组结束 —— 顺序永远是「先图后视频」。

    targets 空：全部生成节点，按「拓扑 + 分组优先 + 画布上的先后」排 —— 自动短剧画布的「运行」。
    focus：自动短剧画布「从这里继续运行」传这一张的 id —— 从它在计划里的位置往后整条排，
    所以「从第 3 张资产图继续」= 第 3 张起的资产图先排完，再排全部视频（前面已有结果的
    资产图自动当上游产物，不重跑）。
    from_here=True：只排 targets 本身，不再自动补上游生成节点；上游产物从画布
    节点的 res 里读。自由画布点某张卡片的「运行」= 只有这一张。
    """
    byid = {n["id"]: n for n in nodes if n.get("id")}
    order = _topo(nodes, links)
    all_gen = [n for n in order if n.get("type") in GEN_KINDS or n.get("type") == "cfy"]
    all_plan = _plan_order(all_gen, links)
    if focus:
        ids = [n["id"] for n in all_plan]
        if focus not in ids:
            return 0, "「%s」不在这次的计划里（它可能是提示词卡或已完成的卡）" % focus
        gen = all_plan[ids.index(focus):]
    elif targets:
        want = [n for n in order if n["id"] in set(targets)]
        if from_here:
            gen = want
        else:
            # 只跑目标节点，但它们依赖的上游也得先跑完（上游是生成节点时）
            seen, plan = set(), []

            def need(n):
                if n["id"] in seen:
                    return
                seen.add(n["id"])
                for l in (links or []):
                    if l.get("to") == n["id"]:
                        s = byid.get(l.get("from"))
                        if s and s.get("type") in GEN_KINDS:
                            need(s)
                plan.append(n)
            for n in want:
                need(n)
            gen = plan
    else:
        gen = all_plan
    if not gen:
        return 0, "没有可跑的节点（先加一个文生图 / 图生图 / 视频 / 原生节点卡）"

    # 分组优先重排：依赖不动，只是把同组的排到一起（图片 → 其他 → 视频）
    if not focus:
        gen = _plan_order(gen, links)
    groups = []
    for n in gen:
        r = _group_rank(n)
        if groups and groups[-1]["rank"] == r:
            groups[-1]["n"] += 1
        else:
            groups.append({"rank": r, "label": GROUP_LABEL.get(r, "任务"), "n": 1})
    for i, g in enumerate(groups, 1):
        g["idx"] = i

    # 画布上已经出过结果的节点直接当上游产物用，继续运行就不必重跑资产图了。
    # 只认落在本画布目录里的产物 —— 存档里万一留着别的画布的图，别拿来当参考图喂模型。
    seed = {}
    for nd in nodes:
        r = nd.get("res")
        if isinstance(r, dict) and (r.get("path") or r.get("text")):
            if r.get("path") and not _res_owned(r["path"], canvas_id):
                continue
            seed[nd.get("id")] = dict(r)

    jobs = []
    for i, n in enumerate(gen, 1):
        api = api_get(n.get("apiId")) or api_default(n.get("type"))
        jobs.append({"node": n, "api": api, "step": i, "total": len(gen),
                     "label": _node_label(n), "all": nodes, "links": links,
                     "cid": canvas_id})

    live = bool(FTH["t"] is not None and FTH["t"].is_alive())
    if not live:
        FRUN.update(t0=time.time(), logs=[], results=seed, total=len(gen),
                    phase="运行中", step=0, rc=None, stop=False, value=0, max=0,
                    batch=[], seeds=[])
        FRUN["res_cid"] = {k: canvas_id for k in seed}     # 换画布重排：结果表只留这一张的
    else:
        for k, v in seed.items():
            FRUN["results"].setdefault(k, v)   # 不盖掉本批次刚跑出来的新结果
            FRUN.setdefault("res_cid", {}).setdefault(k, canvas_id)
    FRUN["canvas"] = canvas_id
    FRUN["groups"] = groups
    with FQLOCK:
        if live:
            del FQ[:]          # 新批次顶掉还在等的；正在跑的那一批不打断
        FQ.extend(jobs)
        FRUN["queue"] = [{"node": j["node"]["id"], "label": j["label"]} for j in FQ]
    FRUN["busy"] = True
    if not live:
        t = threading.Thread(target=_worker, daemon=True, name="drama-free")
        FTH["t"] = t
        t.start()

    plan = " → ".join("%s %d 个" % (g["label"], g["n"]) for g in groups)
    if len(groups) > 1:
        msg = "按组排队：%s（上一组跑完再排下一组）" % plan
    else:
        msg = "%s %d 个任务" % (groups[0]["label"], groups[0]["n"])
    return len(jobs), msg


def run_node(canvas_id, nodes, links, node_id):
    """只跑一个节点（上游要用画布上已有的结果，不自动补跑）。"""
    return start(canvas_id, [node_id], nodes, links, from_here=True)


def _comfy_queue_obj():
    """ComfyUI 自己的队列对象（进程内拿，不走 HTTP）。"""
    try:
        import server
        return getattr(server.PromptServer.instance, "prompt_queue", None)
    except Exception:
        return None


def clear_comfy_queue():
    """清掉 ComfyUI 等待队列（不打断正在跑的那条）。

    以前是 POST 自己的 /queue：这个函数是在 aiohttp 的 handler 里同步调的，而 handler
    就占着事件循环 —— 请求发出去没人接，只能干等 urllib 超时（8 秒）。删一张画布要卡
    这么久就是这个原因。现在直接操作队列对象，微秒级返回。
    """
    q = _comfy_queue_obj()
    if q is not None:
        try:
            if getattr(q, "wipe_queue", None):
                q.wipe_queue()
            else:
                with q.mutex:
                    q.queue = []
                    q.server.queue_updated()
            return True
        except Exception as e:
            _flog("  [!] 清 ComfyUI 队列失败：%s" % e)
    # 兜底：真拿不到队列对象才发 HTTP，超时压到 3 秒
    try:
        _http_json(_comfy_base() + "/queue", {"clear": True}, timeout=3)
        return True
    except Exception as e:
        _flog("  [!] 清 ComfyUI 队列失败：%s" % e)
        return False


def interrupt_comfy():
    """掐掉正在跑的那一条（进程内中断，不回 HTTP）。"""
    try:
        import nodes
        nodes.interrupt_processing()
        return True
    except Exception:
        pass
    try:
        import comfy.model_management as mm
        mm.interrupt_current_processing()
        return True
    except Exception:
        pass
    try:
        _http_json(_comfy_base() + "/interrupt", {}, timeout=3)
        return True
    except Exception as e:
        _flog("  [!] 中断当前生成失败：%s" % e)
        return False


def stop(hard=False, clear=False):
    """hard=连当前生成一起掐；clear=连 ComfyUI 等待队列一起清（自动短剧画布的「停止」）。"""
    n = 0
    with FQLOCK:
        n = len(FQ)
        del FQ[:]
        FRUN["queue"] = []
    FRUN["batch"] = []
    FRUN["stop"] = True
    FRUN["phase"] = "已停止"
    if clear:
        clear_comfy_queue()
    if hard and FRUN.get("pid"):
        interrupt_comfy()
        FRUN["pid"] = ""
    return n


def runstate():
    alive = bool(FTH["t"] is not None and FTH["t"].is_alive())
    now = time.time()
    cur = FRUN.get("canvas") or ""
    # 结果表是按节点 id 全局记账的，而每张画布都是 g3 / g6 / v21 这种流水号，一换画布就撞号。
    # 只回「这个画布自己的」：优先看记账时打的画布标记，没有标记的退回目录归属判断。
    own = FRUN.get("res_cid") or {}
    res = {}
    for k, v in FRUN["results"].items():
        c = own.get(k)
        if (c == cur if c is not None else bool(cur)) and _res_owned((v or {}).get("path"), cur):
            res[k] = v
    seeds = list(FRUN.get("seeds") or [])
    tail = [x for x in FRUN["logs"][-14:] if x not in seeds]
    return {
        "busy": bool(alive or FRUN["busy"]),
        "phase": FRUN["phase"],
        "canvas": cur,
        "node": FRUN["node"], "label": FRUN["label"],
        "step": FRUN["step"], "total": FRUN["total"],
        "value": FRUN["value"], "max": FRUN["max"],
        "elapsed": round(now - FRUN["t0"], 1) if FRUN["t0"] else 0,
        "nodeElapsed": round(now - FRUN["nodeT0"], 1) if (alive and FRUN["nodeT0"]) else 0,
        "queue": list(FRUN["queue"]), "queued": len(FRUN["queue"]),
        "batch": list(FRUN.get("batch") or []),
        "groups": list(FRUN.get("groups") or []),
        # 抽到的随机种子钉在日志末尾：中间几百行日志会把开头那行挤掉
        "logs": tail + seeds, "rc": FRUN["rc"],
        "results": res,
    }
