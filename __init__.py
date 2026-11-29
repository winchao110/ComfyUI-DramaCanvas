# -*- coding: utf-8 -*-
"""ComfyUI-DramaCanvas · 短剧无限画布

同一张画布，两种用法：

节点包独立性：
  · 整个插件只依赖 ComfyUI 自身 + Python 标准库，不依赖 WorkBuddy 技能库
  · 旧短剧模式（drama.json 流水线）可选：要启用就在 config.json 里写 skill 指向 drama.py；
    没配也能正常加载，自动短剧画布 / 自由画布完全不受影响

一、旧短剧模式（可选，需要 config.json.skill 指向 drama.py）
  · 顶栏「🎬 短剧画布」按钮 → 打开 /drama/canvas（ComfyUI 内的浮动子窗口）
  · 项目统一放在 ComfyUI 的 output 目录：output/<项目名>/{资产,视频,参考音频} + 整个画布保存.json
  · 外部脚本写完 drama.json → POST /drama/api/reload → 画布按剧本重排
  · 画布上改提示词/参数 → /drama/api/node_edit、/drama/api/settings → 写回 drama.json
  · 出片和画布共用同一份 API 注册表（apis.json）：视频按「参数 → 视频」里选中的那套工作流跑，
    参数面板就是那套工作流的 expose，工作流里没有的参数不会出现；用户在「设置」里加的 API
    短剧直接能用。执行层在 mediarun.py（建图 → 提交 /prompt → 等 → 落盘 → 写回 drama.json），
    进度照旧由 /drama/api/runstate 轮询。资产图（生图）仍走技能里那套 Qwen / Moss 内置引擎。

二、画布（两种，画布 json 和它生成的图 / 视频一起存成 output/<名字>/<名字>.json 同目录）
  · 自由画布（kind=free）：用户自己新建，点哪张卡片就只跑哪张，自己往队列里加
  · 自动短剧画布（kind=auto）：技能搭的那张。点「运行」按「先图片资产、后视频」分两组排队：
    图片资产整组先入 ComfyUI 队列，这一组跑完再整组排视频；卡片上点「继续运行」从它往后
    整条排队（比如从第 3 张资产图起 = 第 3 张起的资产图跑完再排全部视频）；
    「停止」终止并清空任务队列
  · 左侧「设置」最上面是「本地全自动短剧SKILL控制设置」：资产图 / 视频各自的提示词语言、
    画面比例、分辨率；技能搭画布时读这套（skill_settings.json），用户手动建的画布不受影响
  · 右键任意节点卡片 → 重命名标题（只改显示名）；右键空白处加节点，Del 删，Ctrl+C/V 复制粘贴
  · 节点：提示词 / 完整剧本（只读文本卡）/ 加载图片 / 加载音频 / 文生图 / 图生图 /
    MiniMax H3 Star7 视频 / 输出 / 原生节点
    （「输出」是收尾展示卡：上游连过来的提示词、图、视频、音频它会按类型铺出来，自己不跑；
    原生节点跑出的文本也会铺在这里，节点卡自己也直接显示，可选中复制。
    它左边只留一条线——再连一条会自动顶掉旧线；右边也能拉出去，把收到的内容转给下游。
    提示词卡同理：接了上游就把上游文字同步进卡片，执行时也以上游为准）
  · 左侧「节点」按钮打开 ComfyUI 自己的节点库（读 /object_info），点一下或拖到画布就落成一张卡。
    面板跟 ComfyUI 的节点库一个样子：最上面一组是「已添加的 API」（点一套落一张对应类型的卡，
    卡片认这一套），下面按 category 分组成可折叠的树；名字是中文，词表在插件根目录的 zh.json
    （cats 分类 / nodes 节点名，改完三十秒内生效，不用重启）。
    卡片记的是节点本身（class_type + 参数 + 输入声明），运行时才把这张卡和它连到的上游拼成一份
    工作流提交（native.py）—— 现用现转，不往 apis.json 里写。链尾缺保存节点时自动补：
    有 IMAGE 补 SaveImage 落盘；纯文本/数字补 DramaCanvasCollect（collect.py 的内部节点，
    节点库里不显示），让上游那条链真的跑起来，再把值从 /history 收回画布，不落盘。
  · 选中卡片按 Delete 删（连线选中时按 Delete 断线；打字时不受影响）
  · 生成走 apis.json 里登记的 API 工作流（POST /prompt），上游产出的图/音自动喂给下游
  · 左侧「设置」里可以加自己的工作流（贴 JSON 或从文件读）、勾选要暴露的参数、换默认用哪套；
    类别有 文生图 / 图生图 / 视频 / 其他，「其他」用来存音频、放大、抠图这类别的工作流
    探测时会分两栏：规则认得的默认勾上，其余标量参数放「其余可暴露的参数」里，勾上即生效
  · 节点参数里除了暴露的参数，还带「模型」下拉和「LoRA」列表（可点 + 加一项 / − 删一项，
    保存时才写进节点，没动就沿用工作流原本那套）
  · 整张画布存成 output/<名字>/<名字>.json，它生成的图 / 视频也在同一个目录；
    顶栏最右「删除」只把画布从列表里移除 —— 画布 json 挪到 output/画布回收站/，图 / 视频原地保留；
    左侧「列表」里能打开任意画布，也能导入别人的项目或自己删掉的那个（同名自动改名 xxx-2）
  · 每个节点跑完就把产物路径写回画布 json（res），重开画布 / 重启 ComfyUI 后卡片还是上次那张图；
    老存档 res 是空的，打开时按 PNG 里内嵌的工作流反查归属、把产物认回对应卡片（认不准就留空，不瞎配）

给 agent 的说明书：GET /drama/api/agent、GET /drama/api/free/agent
"""

from . import bridge  # noqa: F401  注册 HTTP 路由 & 进度钩子
from .collect import NODE_CLASS_MAPPINGS, NODE_DISPLAY_NAME_MAPPINGS  # noqa: F401

print("[DramaCanvas] 路由已注册：/drama/canvas、/drama/api/*", flush=True)

WEB_DIRECTORY = "./web"

__all__ = ["WEB_DIRECTORY"]
