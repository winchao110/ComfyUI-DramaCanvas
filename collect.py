# -*- coding: utf-8 -*-
"""画布内部节点：把链尾的值捞回来（文本 / 数字 / 开关）。

为什么需要它
------------
ComfyUI 只执行「输出节点」（OUTPUT_NODE=True）所在的子图。像
「Qwen image 2.1 提示词优化」这种输出 STRING 的节点，本身不是输出节点
（object_info 里 output_node=false），单独提交会被 /prompt 判成
"Prompt has no outputs"，一个节点都不跑，history 里当然也没有东西。

所以画布在「链尾既不是图片，也不是视频/音频」时补上本节点：它当输出节点，
把上游整条链真的拉起来跑一遍，同时把自己收到的值塞进 ui.drama。
history 的 outputs[<id>].drama 就能读回来 —— 不用额外的进程内状态，
也不怕同时跑好几张卡。

约定
----
  · 只在画布内部用，节点库里会被过滤掉，别往正常工作流里拖；
  · 只往回带能 JSON 化的短摘要，IMAGE / LATENT 这类大对象一律不塞进 history
    （真要看图请接 SaveImage，画布会自动补）。
"""

import json


def _payload(v):
    """一个值 → {"kind": "text"|"other", "text": "..."}。绝不抛异常。"""
    try:
        if v is None:
            return {"kind": "text", "text": ""}
        if isinstance(v, bool):
            return {"kind": "text", "text": "true" if v else "false"}
        if isinstance(v, (int, float)):
            return {"kind": "text", "text": str(v)}
        if isinstance(v, str):
            return {"kind": "text", "text": v}
        if isinstance(v, (list, tuple)):
            if all(isinstance(x, str) for x in v):
                return {"kind": "text", "text": "\n".join(v)}
            return {"kind": "other", "text": "<%s[%d]>" % (type(v).__name__, len(v))}
        if isinstance(v, dict):
            if v.get("waveform") is not None:
                return {"kind": "other",
                        "text": "音频（%s Hz）" % (v.get("sample_rate") or "?")}
            if "samples" in v or "latent" in v:
                return {"kind": "other", "text": "<latent>"}
            try:
                return {"kind": "text",
                        "text": json.dumps(v, ensure_ascii=False, indent=2)[:4000]}
            except Exception:
                return {"kind": "other", "text": "<dict>"}
        return {"kind": "other", "text": "<%s>" % type(v).__name__}
    except Exception:
        return {"kind": "other", "text": "<unreadable>"}


class DramaCanvasCollect:
    """收下上游的值，写进 ui.drama 给画布读。"""

    CATEGORY = "DramaCanvas/内部"
    FUNCTION = "collect"
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    DESCRIPTION = "画布内部用：收链尾的值（文本等），不在节点库里出现。"

    @classmethod
    def INPUT_TYPES(cls):
        # "*" = ANY：字符串、数字、布尔、图片… 都接得住
        return {"required": {"value": ("*", {"forceInput": True})}}

    def collect(self, value=None):
        return {"ui": {"drama": [_payload(value)]}}


NODE_CLASS_MAPPINGS = {
    "DramaCanvasCollect": DramaCanvasCollect,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "DramaCanvasCollect": "画布·结果收集（内部）",
}
