# -*- coding: utf-8 -*-
"""原生节点卡：把 ComfyUI 的原生节点直接放到画布上，**现用现转**。

跟 apis.json 那套的区别
----------------------
  · apis.json 存的是「整套工作流」，卡片只记一个 apiId；
  · 这里的卡片自己带着节点定义（class_type + 参数 + object_info 的输入声明），
    运行时才把「这张卡 + 它连到的上游原生卡」拼成一份 API 工作流提交，
    不往 apis.json 里写任何东西，画布存盘也不会多出一份 workflow 副本。

为什么要收上游闭包
------------------
单个 KSampler 是没有执行语义的（缺 model / latent / conditioning）。所以「跑一张卡」
实际跑的是它和它上游整片连通区域。缺必填输入时直接报清楚缺哪个，不猜。
闭包里没有任何保存节点时，自动补一个 SaveImage（图片输出），否则 ComfyUI 跑完不留文件。
"""

import os


# --------------------------------------------------------------- 输入声明
def spec_info(spec):
    """object_info 的一条输入声明 → {kind: widget|port, type, default}。

    规则跟 ComfyUI 前端一致：类型是标量（INT/FLOAT/STRING/BOOLEAN）或下拉，
    就是卡片上能直接填的 widget；其余（MODEL/CLIP/LATENT/IMAGE…）要连线。
    例外：STRING 带 forceInput 的，前端也只给一个圆点，不给输入框。
    """
    if not isinstance(spec, (list, tuple)) or not spec:
        return {"kind": "port", "type": "?"}
    t = spec[0]
    opt = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if isinstance(t, (list, tuple)):              # 老格式：选项列表本身就是类型
        opts = [str(x) for x in t]
        return {"kind": "widget", "type": "combo",
                "options": opts[:400], "default": opts[0] if opts else ""}
    if not isinstance(t, str):
        return {"kind": "port", "type": "?"}
    k = t.upper()
    if k == "COMBO":
        opts = [str(x) for x in (opt.get("options") or [])]
        return {"kind": "widget", "type": "combo",
                "options": opts[:400], "default": opts[0] if opts else ""}
    if k in ("INT", "FLOAT", "STRING", "BOOLEAN"):
        if opt.get("forceInput"):
            return {"kind": "port", "type": k}
        return {"kind": "widget", "type": k.lower(), "default": opt.get("default")}
    return {"kind": "port", "type": k}


def node_ports(ndef):
    """一张卡左边 / 右边各有哪些口：ins=[(name, type)]，outs=[(name, type)]。"""
    ndef = ndef or {}
    decl = ndef.get("input") or {}
    order = ndef.get("input_order") or {}
    ins = []
    for sect in ("required", "optional"):
        decls = decl.get(sect) or {}
        seq = order.get(sect) or list(decls.keys())
        for k in seq:
            sp = decls.get(k)
            if sp is None:
                continue
            si = spec_info(sp)
            if si["kind"] == "port":
                ins.append((str(k), si["type"]))
    out_types = ndef.get("output") or []
    names = ndef.get("output_name") or []
    outs = []
    for i, t in enumerate(out_types):
        nm = names[i] if i < len(names) and names[i] else (t if isinstance(t, str) else "out")
        outs.append((str(nm), str(t)))
    return ins, outs


def _titles(ndef, ct):
    ndef = ndef or {}
    return str(ndef.get("display_name") or ndef.get("name") or ct), \
        str(ndef.get("category") or "")


# --------------------------------------------------------------- 组装
SAVE_CLASSES = ("SaveImage", "SaveVideo", "SaveAudio", "PreviewImage")
# 链尾这些类型不落盘，但值得收回来给画布看（文本类）
TEXTY = ("STRING", "TEXT", "WILDCARD", "PROMPT")
# 注入节点自带的输出类型（没有 ndef 可查）
INJECTED = {
    "LoadImage": ["IMAGE", "MASK"],
    "LoadAudio": ["AUDIO"],
    "SaveImage": [],
}


def collector_ct():
    """收尾用哪个节点：(class_type, 输入名)。

    优先插件自己的 DramaCanvasCollect（ui.drama，干净、不弹 ComfyUI 的预览窗），
    万一它没加载成功，退回内置的 PreviewAny（ui.text）。
    两个都没有就返回空，调用方报一条看得懂的错。
    """
    try:
        import nodes as _n
        m = getattr(_n, "NODE_CLASS_MAPPINGS", {}) or {}
    except Exception:
        m = {}
    if "DramaCanvasCollect" in m:
        return "DramaCanvasCollect", "value"
    if "PreviewAny" in m:
        return "PreviewAny", "source"
    return "", ""


IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")


def _to_input(path):
    from . import freecanvas
    return freecanvas._to_input(path)


def _refs(wf):
    """wf 里被引用到的节点 id。"""
    got = set()
    for nd in wf.values():
        ins = nd.get("inputs") if isinstance(nd, dict) else None
        if not isinstance(ins, dict):
            continue
        for v in ins.values():
            if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str):
                got.add(v[0])
    return got


def _next(wf):
    mx = 0
    for k in wf:
        try:
            mx = max(mx, int(str(k)))
        except Exception:
            pass
    n = mx + 1
    while str(n) in wf:
        n += 1
    return str(n)


def build_graph(cards, links, target_id):
    """把 target 这张原生卡 + 它连到的上游 → 一份可提交的 workflow。

    返回 (wf, meta)；meta["labels"] 是给日志看的人话。
    """
    byid = {c["id"]: c for c in (cards or []) if c.get("id")}
    tgt = byid.get(target_id)
    if not tgt or tgt.get("type") != "cfy":
        raise RuntimeError("这张卡不是原生节点卡")

    up = {}
    for l in (links or []):
        up.setdefault(l.get("to"), []).append(l)

    # 上游闭包：只沿 cfy 卡往上游走，提示词 / 加载图音 卡只当输入源
    used, order = set(), []

    def walk(cid):
        if cid in used:
            return
        used.add(cid)
        for l in up.get(cid, []):
            s = byid.get(l.get("from"))
            if not s:
                continue
            if s.get("type") == "cfy":
                walk(s["id"])
            elif s.get("type") == "out":
                # 输出卡能往外接了：它本身不产东西，继续往它的上游找 cfy
                for ll in up.get(s["id"], []):
                    ss = byid.get(ll.get("from"))
                    if ss and ss.get("type") == "cfy":
                        walk(ss["id"])
        order.append(cid)

    walk(target_id)

    idmap = {cid: str(i + 1) for i, cid in enumerate(order)}
    wf = {}

    for cid in order:
        c = byid[cid]
        ndef = c.get("ndef") or {}
        ct = str(c.get("class_type") or ndef.get("ct") or "")
        if not ct:
            raise RuntimeError("有一张节点卡没记住节点类型，删掉重拖一次")
        label, _cat = _titles(ndef, ct)
        decl = ndef.get("input") or {}
        req = decl.get("required") or {}
        optd = decl.get("optional") or {}
        ins_order = ndef.get("input_order") or {}

        inputs = {}
        # 1) 卡片上能直接填的 widget
        for sect, decls in (("required", req), ("optional", optd)):
            seq = ins_order.get(sect) or list(decls.keys())
            for k in seq:
                sp = decls.get(k)
                if sp is None:
                    continue
                si = spec_info(sp)
                if si["kind"] != "widget":
                    continue
                v = (c.get("params") or {}).get(k)
                if v is None:
                    v = si.get("default")
                if v is not None:
                    inputs[k] = v

        # 2) 连线覆盖
        ports, _outs = node_ports(ndef)
        mlinks = up.get(cid) or []
        for idx, (k, typ) in enumerate(ports):
            lk = None
            for l in mlinks:
                if l.get("toPort"):
                    if str(l.get("toPort")) == k:
                        lk = l
                        break
                elif int(l.get("toSlot") or 0) == idx:
                    lk = l
                    break
            if not lk:
                continue
            s = byid.get(lk.get("from"))
            if not s:
                continue
            st = s.get("type")
            if st == "cfy":
                up_id = idmap.get(s["id"])
                if not up_id:
                    continue
                inputs[k] = [up_id, int(lk.get("fromSlot") or 0)]
            elif st == "out":
                # 输出卡只做中转：拿它上游那张 cfy 卡的对应输出往下传
                for ll in up.get(s["id"], []):
                    ss = byid.get(ll.get("from"))
                    if not ss or ss.get("type") != "cfy":
                        continue
                    up_id = idmap.get(ss["id"])
                    if up_id:
                        inputs[k] = [up_id, int(ll.get("fromSlot") or 0)]
                    break
            elif st == "prompt":
                txt = str((s.get("params") or {}).get("text") or "")
                if typ in ("STRING", "TEXT", "WILDCARD", "PROMPT"):
                    inputs[k] = txt
                else:
                    raise RuntimeError("%s 的「%s」要的是 %s，接不了提示词" % (label, k, typ))
            elif st in ("image", "audio"):
                p = (s.get("params") or {}).get("file")
                if not p:
                    raise RuntimeError("上游「加载%s」还没选文件" % ("图片" if st == "image" else "音频"))
                rel = _to_input(p)
                lid = _next(wf)
                if st == "image":
                    wf[lid] = {"class_type": "LoadImage", "inputs": {"image": rel},
                               "_meta": {"title": "参考图"}}
                else:
                    wf[lid] = {"class_type": "LoadAudio", "inputs": {"audio": rel},
                               "_meta": {"title": "参考音频"}}
                inputs[k] = [lid, 0]

        # 3) 必填但没接上 → 直接说清楚，别等 ComfyUI 报一大堆
        missing = [k for k, _t in ports if k in req and k not in inputs]
        if missing:
            raise RuntimeError("%s 缺输入：%s（左边对应圆点要连一条线）"
                               % (label, "、".join(missing)))

        wf[idmap[cid]] = {"class_type": ct, "inputs": inputs,
                          "_meta": {"title": label}}

    # 4) 链尾既没有保存节点、也不是输出节点 → 补一个收尾
    #    有图 → SaveImage 落盘；纯文本/数字 → 收集节点把值带回画布
    has_save = any(str(nd.get("class_type")) in SAVE_CLASSES for nd in wf.values())
    meta = {"auto_save": "", "auto_collect": "", "labels": {}}
    if not has_save:
        refs = _refs(wf)
        tail, slot, mode = "", 0, ""
        for cid in reversed(order):
            nid = idmap[cid]
            if nid in refs:
                continue
            _ins, outs = node_ports(byid[cid].get("ndef"))
            if not outs:
                continue
            types = [(t or "").upper() for _n, t in outs]
            if "IMAGE" in types:
                tail, slot, mode = nid, types.index("IMAGE"), "image"
                break
            if "VIDEO" in types or "AUDIO" in types:
                raise RuntimeError("这条链最后是视频/音频，画布上还没有对应的保存节点；"
                                   "请把 SaveVideo / SaveAudio 节点也拖进来接在末端")
            # 文本 / 数字 / 开关：槽位优先挑 TEXTY，没有再退回第一个
            best = 0
            for i, t in enumerate(types):
                if t in TEXTY:
                    best = i
                    break
            tail, slot, mode = nid, best, "value"
            break
        if not tail:
            raise RuntimeError("这条链末端没有任何输出，没东西可跑")
        if mode == "image":
            sid = _next(wf)
            wf[sid] = {"class_type": "SaveImage",
                       "inputs": {"images": [tail, slot], "filename_prefix": "drama/native"},
                       "_meta": {"title": "自动保存"}}
            meta["auto_save"] = sid
        else:
            ct, key = collector_ct()
            if not ct:
                raise RuntimeError("这条链输出的是文本，画布需要一个收集节点，"
                                   "但 ComfyUI 里既没有 DramaCanvasCollect 也没有 PreviewAny；"
                                   "重启一次 ComfyUI 让插件注册上再试")
            sid = _next(wf)
            wf[sid] = {"class_type": ct, "inputs": {key: [tail, slot]},
                       "_meta": {"title": "画布·收集结果"}}
            meta["auto_collect"] = sid
    return wf, meta
