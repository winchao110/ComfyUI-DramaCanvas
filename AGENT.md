# AGENT.md · 接口速查

画布 JSON 怎么写、节点与连线怎么排，见 **[README.md](README.md)**。这里只列接口和读设置的规矩。

## 先读设置（顺序不能反）

```
GET /drama/api/skill-settings
```

```json
{"settings": {
   "asset": {"lang": "zh", "ratio": "4:3 (Standard)", "mp": "1.5MP", "personPrefix": "画面比例 4：3 ，专业影棚写实肖像……"},
   "video": {"lang": "zh", "ratio": "16:9 (Widescreen)", "mp": "0.8MP"}},
 "ratios": ["1:1 (Square)", "2:3 (Portrait Photo)", "3:2 (Photo)", "3:4 (Portrait Standard)",
            "4:3 (Standard)", "9:16 (Portrait Widescreen)", "16:9 (Widescreen)", "21:9 (Ultrawide)"]}
```

| 字段 | 落到哪 |
|---|---|
| `asset.lang` | 资产提示词语言：`zh` / `en` |
| `asset.ratio` | 生图卡画幅，原样写，必须是 `ratios` 里的某一项 |
| `asset.mp` | `"1.5MP"` → `1.5` |
| `asset.personPrefix` | 人物提示词最前面原样拼上 |
| `video.ratio` / `video.mp` | 视频卡画幅与像素 |
| `video.lang` | 只影响人工查看；H3 提示词用中文六段式正文，块名与 `<Subject N>` 等标签保持英文 |

设置只影响这一次装配，已经画在画布上的卡片不会跟着变。

## 再读 API

```
GET /drama/api/apis
```

`params` 的键 = `expose[].key`。**按 label 找，不要背节点号**：

| 要什么 | label 里含 |
|---|---|
| 画幅 | 比例 / 画幅 / aspect |
| 像素 | 百万像素 / 分辨率 / megapixel |
| 时长 | 时长 / 秒数 / duration |
| 提示词 | `bind.prompt` |

`default: 1` 的那套是该 `kind` 的默认 API。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/drama/api/skill-settings` | 读设置 |
| GET | `/drama/api/apis` | 所有 API 与可用参数 |
| GET | `/drama/api/free/list` | 画布列表 |
| POST | `/drama/api/free/new` | `{name, kind:"auto"\|"free", nodes, links, overwrite?}` 新建并设为当前 |
| POST | `/drama/api/free/import` | `{path}` 或 `{doc}`，同名自动加 `-2` |
| POST | `/drama/api/free/save` | `{id, nodes, links}` 只换传进来的字段 |
| GET | `/drama/api/free?id=名` | 读画布 |
| POST | `/drama/api/free/run` | `{id, targets:[]}`，空 = 全部生成节点 |
| GET | `/drama/api/free/runstate` | 进度 + 结果 |
| POST | `/drama/api/free/stop` | `{hard:false}`；`true` 连正在跑的一起掐 |
| POST | `/drama/api/free/delete` | `{id}` 挪进 `output/画布回收站/`，产物不删 |
| GET | `/drama/api/free/agent` | 机器可读自述，冲突时以它为准 |

## 排队规则

`auto` 画布：图片资产（`t2i` / `i2i`）整组先入队，整组跑完再排 `video` 组；组内并行、组间串行。
`free` 画布：点哪张跑哪张。
