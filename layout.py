# -*- coding: utf-8 -*-
"""把 drama.json 翻译成「无限画布」上的卡片规格。

和上一版的区别：这里不再产出 ComfyUI 原生节点（116 个小方块），
而是产出草图上的语义卡片：

    剧名/剧本 → 资产提示词 → 「文生图 + 资产图」合并卡
                                    ↘
    分段提示词 ──────────────→ 「MiniMax H3 + 视频」合并卡

合并卡的版式（与用户的草图一致）：
    抬头：左「文生图」/「MiniMax H3」   右「名字 / 段号」
    中间：结果（图或视频；没生成时是占位格）
    底部：左「重跑」  右「参数」

前端只拿这份 JSON 摆位、连线、显示进度，不依赖 ComfyUI 前端的任何 API。
位置全部是「世界坐标」，用户可以自由拖动，前端会把拖动结果记在 localStorage。
"""

import io
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))

# 各列的 x 坐标（世界坐标，不是像素）
X_META = 0
X_PROMPT = 400
X_GENIMG = 940
X_VPROMPT = 1480
X_GENVID = 2020

GAP_Y = 64


def _load(p):
    try:
        with io.open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _img_summary(s):
    eng = (s.get("imgEngine") or "qwen").lower()
    pack = (s.get("imgPacks") or {}).get(eng) or {}
    label = "Qwen-Image 2.1" if eng == "qwen" else "Moss Image"
    return {
        "engine": eng,
        "label": label,
        "unet": pack.get("imgUnet") or "",
        "clip": pack.get("imgClip") or "",
        "vae": pack.get("imgVae") or "",
        "steps": pack.get("imgSteps"),
        "cfg": pack.get("imgCfg"),
        "sampler": pack.get("imgSampler"),
        "scheduler": pack.get("imgScheduler"),
    }


def _ex_entry(api, pats):
    """在这套工作流的 expose 里按标签/键找一类参数，返回那条 expose 记录。"""
    for e in ((api or {}).get("expose") or []):
        lab = ("%s %s" % (e.get("label") or "", e.get("key") or "")).lower()
        if any(p in lab for p in pats):
            return e
    return None


def _ratio_txt(v):
    """`9:16 (Portrait Widescreen)` → `9:16`"""
    s = str(v if v is not None else "").strip()
    m = re.match(r"\s*(\d+\s*[:：]\s*\d+)", s)
    return m.group(1).replace("：", ":") if m else s


def _mp_txt(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v if v is not None else "")
    return ("%g" % round(f, 2)) + "MP"


def _video_ctx(s):
    """当前这套视频工作流 + 面板上改过的值（settings.h3p）。"""
    api = None
    try:
        from . import freecanvas as FC
        d = FC.load_apis()
        aid = str(s.get("videoApi") or (d.get("defaults") or {}).get("video") or "")
        api = (d.get("apis") or {}).get(aid)
    except Exception:
        api = None
    hp = s.get("h3p") if isinstance(s.get("h3p"), dict) else {}
    return api, hp


def _video_chips(api, hp, seg, gsec):
    """H3 卡片下面那排能直接改的小标签：比例（下拉）/ 分辨率（填数）/ 时长（填数）。"""
    seg = seg if isinstance(seg, dict) else {}
    chips = []

    e = _ex_entry(api, ("比例", "宽高", "画幅", "aspect"))
    if e:
        k = e.get("key") or ""
        cur = seg.get("ratio") or hp.get(k, e.get("value"))
        opts = [{"v": str(o), "t": _ratio_txt(o)} for o in (e.get("options") or [])]
        chips.append({"k": "比例", "v": _ratio_txt(cur), "role": "ratio", "raw": cur,
                      "key": k, "opts": opts,
                      "t": "%s：%s（点一下选）" % (e.get("label") or "画幅", cur)})

    e = _ex_entry(api, ("像素", "分辨率", "megapixel"))
    if e:
        k = e.get("key") or ""
        cur = seg.get("megapixels")
        if cur in (None, ""):
            cur = hp.get(k, e.get("value"))
        chips.append({"k": "分辨率", "v": _mp_txt(cur), "role": "mega", "raw": cur, "key": k,
                      "min": 0.1, "max": 4, "step": 0.1,
                      "t": "%s：%s（点一下填数值）" % (e.get("label") or "百万像素", cur)})

    chips.append({"k": "时长", "v": "%ss" % gsec, "role": "sec", "raw": gsec,
                  "min": 3, "max": 30, "step": 1, "acc": True,
                  "t": "本段实传时长：%s 秒（点一下填数值）" % gsec})
    return chips


def _img_chips(a, s):
    """生图卡片：比例（下拉）+ 分辨率（填数）。"""
    ratio = a.get("ratio") or s.get("ratio") or "9:16"
    mp = a.get("megapixels") or s.get("megapixels") or 0.7
    return [
        {"k": "比例", "v": _ratio_txt(ratio), "role": "ratio", "raw": ratio,
         "opts": [{"v": x, "t": x} for x in ("9:16", "16:9", "4:3", "3:4", "1:1", "21:9")],
         "t": "画幅比例：%s（点一下选）" % ratio},
        {"k": "分辨率", "v": _mp_txt(mp), "role": "mega", "raw": mp,
         "min": 0.1, "max": 4, "step": 0.1,
         "t": "百万像素：%s（点一下填数值）" % mp},
    ]


def _h3_summary(s):
    """卡片上那行「模型 / 步数」：现在跟着「设置」里选中的那套视频工作流走。

    短剧和画布共用一份 API 注册表，所以这里读的是注册表里的模型 / 暴露参数默认值，
    老的 settings.h3Model 只当兜底（老项目没选过 API 时还能显示点东西）。
    """
    api, hp = _video_ctx(s)
    model = hp.get("_model") or ((api or {}).get("model") or {}).get("value") or s.get("h3Model") or ""
    steps = None
    for e in ((api or {}).get("expose") or []):
        lab = ("%s %s" % (e.get("label") or "", e.get("key") or "")).lower()
        if "步数" in lab or "steps" in lab:
            steps = hp.get(e.get("key"), e.get("value"))
            break
    if steps in (None, ""):
        steps = s.get("steps", 5)
    loras = hp.get("_loras")
    if not isinstance(loras, list):
        loras = [[x.get("name"), x.get("sm", 1)] for x in (((api or {}).get("lora") or {}).get("items") or [])]

    # 卡片下面那排小标签：每段自己的值由 build_spec 用 _video_chips() 补（含时长）
    return {
        "api": (api or {}).get("id") or "",
        "apiName": (api or {}).get("name") or "MiniMax H3",
        "model": model,
        "clip": ((api or {}).get("clip") or "") if isinstance((api or {}).get("clip"), str) else s.get("h3Clip") or "",
        "vaes": [s.get("h3VideoVae") or "", s.get("h3AudioVae") or ""],
        "steps": steps,
        "loras": loras,
        "ratio": s.get("ratio") or "9:16",
        "megapixels": s.get("megapixels", 0.7),
        "seed": s.get("seed"),
    }


def _file_state(project, rel):
    """返回 (存在, 相对路径, 修改时间戳)。路径为空或文件不存在都算没生成。"""
    if not rel:
        return False, "", 0
    p = os.path.join(project, rel.replace("/", os.sep))
    if not os.path.isfile(p):
        return False, rel, 0
    try:
        return True, rel, int(os.path.getmtime(p))
    except OSError:
        return False, rel, 0


def build_spec(project):
    st = _load(os.path.join(project, "drama.json"))
    if not st:
        raise RuntimeError("drama.json 读不出来：%s" % project)
    meta = st.get("meta") or {}
    s = st.get("settings") or {}
    assets = st.get("assets") or []
    segs = st.get("segments") or []

    cards = []
    links = []
    # 运行顺序：一次子进程一个节点，按数组顺序串联。
    # 序号只发给「要生成东西」的节点（生图 / 视频 / 合片），其余卡片不显示序号。
    order = []
    prompt_step = {}    # 提示词卡 → 它后面那张生成节点的序号（点提示词卡的运行就靠它）

    stats = {"assets": len(assets), "assetsDone": 0, "segments": len(segs),
             "videosDone": 0, "totalSec": 0}

    # ---------- 左列：剧名 + 剧本梗概 ----------
    cards.append({
        "key": "meta:title", "kind": "title", "title": meta.get("title") or "未命名短剧",
        "pos": [X_META, 0], "size": [320, 148],
        "data": {"title": meta.get("title") or "", "stage": meta.get("stage") or 1,
                 "hook": meta.get("hook") or "", "updatedAt": meta.get("updatedAt") or ""},
    })
    cards.append({
        "key": "meta:synopsis", "kind": "synopsis", "title": "剧本 / 梗概",
        "pos": [X_META, 176], "size": [320, 290],
        "data": {"source": meta.get("source") or "", "synopsis": meta.get("synopsis") or "",
                 "styleLock": meta.get("styleLock") or ""},
    })

    # ---------- 资产：提示词 → 「文生图 + 结果」一张卡 ----------
    y = 0
    for a in assets:
        aid = a.get("id") or ""
        kind = a.get("type") or "character"
        label = {"character": "人物资产", "scene": "场景资产", "prop": "道具资产"}.get(kind, "资产")
        name = a.get("name") or aid
        ok, rel, mtime = _file_state(project, a.get("image") or "")
        if ok:
            stats["assetsDone"] += 1
        cards.append({
            "key": "A_%s:prompt" % aid, "kind": "prompt",
            "title": "%s · %s" % (label, name),
            "pos": [X_PROMPT, y], "size": [460, 348],
            "data": {"assetId": aid, "assetType": kind, "name": name,
                     "prompt_en": a.get("prompt") or "", "prompt_zh": a.get("promptZh") or a.get("prompt") or "",
                     "ratio": a.get("ratio") or s.get("ratio") or "9:16",
                     "megapixels": a.get("megapixels") or s.get("megapixels") or 0.7},
        })
        # 生图节点与结果合并成一张卡：抬头「文生图 + 名字」，中间是图，底部「重跑 / 参数」
        n = len(order) + 1
        order.append({"n": n, "card": "A_%s:gen" % aid, "task": "images",
                      "only": aid, "label": "资产 %s · %s" % (aid, name)})
        prompt_step["A_%s:prompt" % aid] = n
        cards.append({
            "key": "A_%s:gen" % aid, "kind": "genimage", "title": "文生图",
            "pos": [X_GENIMG, y + 6], "size": [420, 400],
            "data": dict(_img_summary(s), assetId=aid, name=name, assetType=kind,
                         ratio=a.get("ratio") or s.get("ratio") or "9:16",
                         megapixels=a.get("megapixels") or s.get("megapixels") or 0.7,
                         chips=_img_chips(a, s),
                         path=rel, exists=ok, mtime=mtime,
                         cost=a.get("costSec") or 0,
                         status=a.get("status") or "", error=a.get("error") or ""),
        })
        links.append({"id": "A_%s:p2t" % aid, "from": "A_%s:prompt" % aid, "to": "A_%s:gen" % aid})
        y += 400 + GAP_Y

    # ---------- 分段：视频提示词 → 「H3 + 视频」一张卡 ----------
    vy = 0
    h3 = _h3_summary(s)
    _vapi, _vhp = _video_ctx(s)
    for sg in segs:
        sid = sg.get("id") or ""
        sec = int(sg.get("sec") or 12)
        stats["totalSec"] += sec
        ok, rel, mtime = _file_state(project, sg.get("video") or "")
        if ok:
            stats["videosDone"] += 1
        segs_text = sg.get("promptSegs") or []
        en = " ".join([(p.get("en") or "") for p in segs_text]).strip()
        zh = " ".join([(p.get("zh") or "") for p in segs_text]).strip()
        cast = sg.get("cast") or []
        cards.append({
            "key": "V_%s:prompt" % sid, "kind": "vprompt",
            "title": "%s · %s" % (sid, sg.get("title") or ""),
            "pos": [X_VPROMPT, vy], "size": [460, 348],
            "data": {"segId": sid, "title": sg.get("title") or "", "sec": sec,
                     "genSec": sg.get("genSec") or sec, "cast": cast,
                     "prompt_en": en, "prompt_zh": zh,
                     "camera": (sg.get("camera") or {}).get("move") or ""},
        })
        n = len(order) + 1
        order.append({"n": n, "card": "V_%s:gen" % sid, "task": "videos",
                      "only": sid, "label": "视频 %s · %s" % (sid, sg.get("title") or "")})
        prompt_step["V_%s:prompt" % sid] = n
        # 本段实传时长：卡片上「时长」标签填过的优先，其次技能算出来的，最后按分段时长估
        gsec = sg.get("genSec")
        if gsec in (None, ""):
            gsec = sg.get("genSecUsed") or sec
        try:
            gsec = int(round(float(gsec)))
        except (TypeError, ValueError):
            gsec = sec
        # 卡片下的小标签：比例 / 分辨率 / 本段实传时长（都能点开就地改）
        chips = _video_chips(_vapi, _vhp, sg, gsec)
        cards.append({
            "key": "V_%s:gen" % sid, "kind": "genvideo", "title": "MiniMax H3",
            "pos": [X_GENVID, vy + 26], "size": [340, 580],
            "data": dict(h3, segId=sid, name=sid, segTitle=sg.get("title") or "",
                         sec=sec, genSec=gsec, chips=chips, cast=cast,
                         path=rel, exists=ok, mtime=mtime,
                         cost=sg.get("costSec") or 0,
                         status=sg.get("status") or "", error=sg.get("error") or ""),
        })
        links.append({"id": "V_%s:p2h" % sid, "from": "V_%s:prompt" % sid, "to": "V_%s:gen" % sid})
        # 参考图连线：资产卡 → 视频卡
        for cid in cast:
            links.append({"id": "V_%s:ref-%s" % (sid, cid),
                          "from": "A_%s:gen" % cid, "to": "V_%s:gen" % sid})
        vy += 580 + GAP_Y

    # ---------- 收尾：合片（没有画布卡片，挂在最后一步） ----------
    if segs:
        order.append({"n": len(order) + 1, "card": "", "task": "merge",
                      "only": "", "label": "合片"})

    # 序号只给要生成的节点：生图 1..N、视频接着排、合片收尾
    numbers = {}
    for st in order:
        if st["card"]:
            numbers[st["card"]] = {"n": st["n"], "run": True}

    return {
        "project": project,
        "title": meta.get("title") or os.path.basename(project),
        "stage": meta.get("stage") or 1,
        "updatedAt": meta.get("updatedAt") or "",
        "cards": cards,
        "links": links,
        "order": order,
        "numbers": numbers,
        "promptStep": prompt_step,
        "settings": s,
        "stats": stats,
    }
