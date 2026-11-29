# ComfyUI-DramaCanvas · 画布怎么写

仓库地址：https://github.com/winchao110/ComfyUI-DramaCanvas

一张画布就是一份 JSON。装好插件（放进 `custom_nodes` 重启 ComfyUI），把 JSON 传给接口，画布页  
`/drama/canvas?mode=free` 就能打开、运行。

```json
{"v": 1, "id": "剧名", "name": "剧名", "kind": "auto",
 "view": {"x": 0, "y": 0, "k": 1},
 "nodes": [], "links": []}
```

`kind`：`auto` = 自动短剧画布（点一次运行按组全排）；`free` = 自由画布（一张一张点）。

## 节点

通用字段：`id`（画布内唯一）、`type`、`x` / `y`（左上角坐标，可负）、`w` / `h`、`title`、`params`。

| type                    | 干什么                 | params                                          |
| ----------------------- | ------------------- | ----------------------------------------------- |
| `script`                | 完整剧本，只读展示           | `{"text": "…"}`                                 |
| `prompt`                | 提示词卡                | `{"text": "…"}`                                 |
| `image`                 | 加载图片                | `{"file": "F:/…/x.png"}`（绝对路径，或 `input/` 里的文件名） |
| `audio`                 | 加载音频                | `{"file": "F:/…/x.wav"}`                        |
| `t2i` / `i2i` / `video` | 生成卡，另需 `apiId`      | `{"<expose key>": 值}`                           |
| `out`                   | 收尾展示卡，把上游内容铺出来，自己不跑 | 无                                               |
| `cfy`                   | ComfyUI 原生节点卡       | 别手写，画布里拖                                        |

生成卡的 `params` 键来自这套 API 的 `expose`，先读：

```
GET /drama/api/apis              # 每套 API 的 id、expose[{key,label,type,value}]、bind
GET /drama/api/skill-settings    # 语言 / 画幅 / 像素 / 人物前置词
```

三条容易错的：

- 画幅写**完整枚举**：`"4:3 (Standard)"`，不是 `"4:3"`。
- 像素 `"1.5MP"` → 数字 `1.5`。
- 视频时长 = 提示词里的秒数 × 5/6，比如 10 秒 → `8.33`。

**没写进 `params` 的键，后端一律不碰**，跑工作流原值。所以只写核对过的 key，宁可少写。

## 连线

```json
{"id": "l1", "from": "p2", "to": "g3", "fromSlot": 0, "toPort": ""}
```

- `fromSlot`：源节点第几路输出，0 起；`toPort` 留空。
- `prompt → 生成卡` 连线后，生成卡里的提示词键不再生效，以连过来的为准。
- 参考图按**连线顺序**进槽位，这个顺序就是提示词里 `<Picture 1..N>` 的编号，必须一一对应。

## 提交

```bash
# 新建 / 覆盖同名画布
curl -X POST http://127.0.0.1:8188/drama/api/free/new \
  -H "Content-Type: application/json" \
  -d '{"name":"剧名","kind":"auto","overwrite":true,"nodes":[...],"links":[...]}'

# 从本地 json 导入（同名自动改名，不覆盖）
curl -X POST http://127.0.0.1:8188/drama/api/free/import \
  -H "Content-Type: application/json" -d '{"path":"F:/tmp/剧名.json"}'

# 改已有画布（只换传进来的字段）
curl -X POST http://127.0.0.1:8188/drama/api/free/save \
  -H "Content-Type: application/json" -d '{"id":"剧名","nodes":[...],"links":[...]}'
```

## 示例

一个资产 + 一段视频：剧本卡 → 人物提示词卡 → 生图卡；H3 提示词卡 → 视频卡，生图卡再接给视频卡当参考图。

```json
{"v": 1, "id": "试搭", "name": "试搭", "kind": "auto",
 "view": {"x": 0, "y": 0, "k": 1},
 "nodes": [
   {"id": "s1", "type": "script", "x": -620, "y": 40, "w": 520, "h": 600, "title": "完整剧本",
    "params": {"text": "01 · 秦琼开口\n\n00:00–00:10  聚义厅\n秦琼抱拳：「子烈啊，这个王位你有些不适合。」"}},

   {"id": "p2", "type": "prompt", "x": -60, "y": 40, "w": 380, "h": 300, "title": "秦琼提示词",
    "params": {"text": "画面比例 4：3 ，专业影棚写实肖像，干净浅灰白色纯色背景……一位三十四岁的中国男，深褐色窄袖交领战袍，黑色长发束成发髻，戴一顶黑色小铁冠。"}},

   {"id": "g3", "type": "t2i", "x": 360, "y": 40, "w": 340, "h": 430, "title": "秦琼",
    "apiId": "mossimageapi-112727",
    "params": {"54:text": "画面比例 4：3 ，专业影棚写实肖像……一位三十四岁的中国男，深褐色窄袖交领战袍。",
               "56:aspect_ratio": "4:3 (Standard)", "56:megapixels": 1.5}},

   {"id": "p4", "type": "prompt", "x": -60, "y": 380, "w": 380, "h": 320, "title": "Minimax H3提示词",
    "params": {"text": "subject_definitions:\n<Picture 1>（人物外观参考）：fully_preserved - 保持该图人物的脸型五官、发型、服装。\n<Subject 1>（秦琼）：fully_preserved - 外貌衣着严格参考<Picture 1>的人物，站在聚义厅左侧交椅前抱拳。\n\nsummary:\n……\n\ndetailed_description:\n……"}},

   {"id": "v5", "type": "video", "x": 360, "y": 500, "w": 340, "h": 470, "title": "商议已定 · 秦琼开口",
    "apiId": "h3-video",
    "params": {"334:prompt": "subject_definitions:\n<Picture 1>（人物外观参考）……",
               "115:aspect_ratio": "16:9 (Widescreen)", "115:megapixels": 0.8, "135:value": 8.33}},

   {"id": "o6", "type": "out", "x": 740, "y": 500, "w": 300, "h": 300, "title": "成片"}
 ],
 "links": [
   {"id": "l1", "from": "p2", "to": "g3", "fromSlot": 0, "toPort": ""},
   {"id": "l2", "from": "p4", "to": "v5", "fromSlot": 0, "toPort": ""},
   {"id": "l3", "from": "g3", "to": "v5", "fromSlot": 0, "toPort": ""},
   {"id": "l4", "from": "v5", "to": "o6", "fromSlot": 0, "toPort": ""}
 ]}
```

存成 `试搭.json` 后：

```bash
curl -X POST http://127.0.0.1:8188/drama/api/free/import \
  -H "Content-Type: application/json" -d '{"path":"F:/tmp/试搭.json"}'
```

然后打开 `http://127.0.0.1:8188/drama/canvas?mode=free`：左侧剧本、中间两张提示词卡、右边生成卡，  
连线已经接好。点「运行」= 先跑生图，再跑视频。

## 跑

```bash
curl -X POST http://127.0.0.1:8188/drama/api/free/run \
  -H "Content-Type: application/json" -d '{"id":"试搭","targets":[]}'   # 空 = 全部生成节点
curl -s http://127.0.0.1:8188/drama/api/free/runstate                   # 进度
curl -X POST http://127.0.0.1:8188/drama/api/free/stop -d '{"hard":false}'
```

接口全表见 [AGENT.md](AGENT.md)。
