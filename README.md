# 上下文图片窗口（astrbot_plugin_context_image_window）

> 让「上面那张图」在群聊/私聊里真的看得到。
>
> 多模态直传时，AstrBot 只会把**当前这条消息**自带的图片送进模型；历史消息里的图
> 在上下文里只剩 `[图片]` / `[图片(未识别)]` 占位。于是用户用关键词或 @ 追问
> “刚才那张图是啥”时，模型其实什么都没看到，只能回“我这边看不到图”。
>
> 本插件独立记录每个会话最近出现的图片引用，在模型请求前按需补进请求，
> 不改 `group_chat_plus`、不改核心、不写额外数据库。

---

## 它解决什么问题

典型场景（任何使用 `astrbot_plugin_group_chat_plus` 多模态直传的部署都会遇到）：

1. 群里有人发了一张图，机器人没有回复（概率筛选/读空气没通过），图被留在历史里；
2. 过了一会儿有人 @ 机器人或喊触发词：“上面那张图是什么？”
3. 这条追问本身没有图片，请求里 `image_urls` 为空；
4. 模型只能看到上下文里的 `[图片]` 占位，回答“我看不到图/没有识图功能”。

本插件把第 1 步的图片引用记下来，在第 3 步按需补进请求，让第 4 步变成真正的看图回答。

## 工作原理

```
消息到达
  └─ on_message (priority=sys.maxsize，早于 group_chat_plus)
       图片消息：只记录 Image 组件引用（不下载、不调模型）
                 每个会话一个窗口：TTL 默认 300s，最多 8 张
       纯文本消息：命中指代词（图/上面/那张/看看/评价…）且窗口有图
                 → 直接把最近 N 张（默认 2）作为 Image 组件挂到当前消息链
                 → 标记 event extra，group_chat_plus 的决策 AI 也能看到图

LLM 请求前
  └─ on_llm_request (priority=-1000，在 group_chat_plus 的 -1 钩子之后，兜底)
       1) 本轮已有图片 → 只追加“图片状态”提示，纠正“我没有识图功能”的错误自述
       2) 本轮仍没有图片 → 取窗口里最近 N 张，解析成本地路径补进 req.image_urls
       3) 图片压缩、动图 3×3 拼图仍由核心 prepare_request_images 统一处理
```

要点：

- **注入放在消息阶段而不是 LLM 钩子**：`group_chat_plus` 的决策 AI 直接调
  `provider.text_chat`，不经过 `on_llm_request`；只在钩子里补图会导致
  “问图”被决策 AI 判成无图消息而不回复。
- **只记引用，不预下载、不调视觉模型**，没有图片消息时零开销；
- 真正解析发生在命中指代词时，单张解析超时 4 秒，失败/文件过期自动跳过；
- 默认只处理带 `group_chat_plus` 请求标记的 LLM 调用，不会干扰决策、选图等其他请求；
- 不修改 `group_chat_plus`，群聊插件升级不会覆盖它。

## 安装

1. 把整个目录放进 AstrBot 的 `data/plugins/`：

   ```
   data/plugins/astrbot_plugin_context_image_window/
   ├── main.py
   ├── metadata.yaml
   ├── _conf_schema.json
   └── requirements.txt
   ```

2. 重启 AstrBot（或在插件页点“重载插件”）。
3. 打开 WebUI → 插件 → 已安装 → **上下文图片窗口** → 配置。

无第三方依赖。

## 配置

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 总开关 |
| `ttl_seconds` | int | `900` | 图片引用有效期；超过后不再补（默认 15 分钟，可按需调大） |
| `max_keep` | int | `8` | 每个会话最多保留多少张引用（仅内存） |
| `max_attach` | int | `2` | 单次最多补几张；越多 token 越高 |
| `trigger_regex` | string | `图\|图片\|上图\|上面那张\|那张图\|这张图\|截图\|看看\|评价\|发的图` | 命中才补图 |
| `enable_group` | bool | `true` | 群聊启用 |
| `enable_private` | bool | `true` | 私聊启用 |
| `require_group_chat_plugin` | bool | `true` | 只处理 `group_chat_plus` 发起的请求 |

配置文件：`data/config/astrbot_plugin_context_image_window_config.json`

## 兼容性

- AstrBot `>= 4.11.0`
- 与 `astrbot_plugin_group_chat_plus` 配合使用效果最好（多模态直传模式）；
- 如果仍在使用“图生文”模式（`image_to_text_provider_id` 非空），历史图片已经有
  `[图片内容: …]` 文本，本插件通常不会触发，属于无害共存；
- 依赖核心的 `prepare_request_images` 做压缩/动图拼图，无需额外配置。

## 常见问题

**Q：会增加 token 吗？**
只在“本轮确实要补图/已有图”时增加，且受 `max_attach` 限制。普通文本请求不加图。

**Q：为什么机器人还是会说“看不到图”？**
请确认：
1. 本轮请求是否真的有图片（当前消息自带、引用图，或本插件补入）；
2. `require_group_chat_plugin` 是否为 `true` 但请求不是来自 `group_chat_plus`；
3. 文本是否命中 `trigger_regex`；
4. 图片引用是否已过期（`ttl_seconds`）或临时文件被清理。

插件在本轮有图片时会追加“图片状态”提示，明确告诉模型“你能看到图，不要否认”。

**Q：会下载所有群图吗？**
不会。收到消息时只保存 `Image` 组件引用；只有命中指代词、真的要补图时才解析（下载）最近 N 张。

**Q：图片文件过期了怎么办？**
插件会跳过解析失败/文件不存在的引用，不会报错；可以把 `ttl_seconds` 调小，让窗口更保守。

**Q：一次发了好几张图，为什么只看到其中几张？**
受 `max_attach` 限制（默认 2）。需要一次看三张就把 `max_attach` 调到 3；
注意每张图都会计入视觉 token。

**Q：能替代图生文吗？**
不能完全替代。它解决的是“当前请求里的图能不能被看到”，不负责把历史图转成文字描述；
两者可以共存。

**Q：为什么优先用独立插件而不是改 group_chat_plus？**
`group_chat_plus` 的更新会整目录替换，本地改动会被覆盖；独立插件不受影响，升级更省心。

## 目录结构

```
astrbot_plugin_context_image_window/
├── main.py
├── metadata.yaml
├── _conf_schema.json
├── requirements.txt
└── README.md
```

## 更新日志

### 1.1.1
- 默认 TTL 从 300s 提高到 900s（15 分钟），避免“发图后过几分钟再问”时引用已过期。

### 1.1.0
- 改为在**消息阶段**把最近图片注入当前消息链，决策 AI 也能看到“追问的图”；
  修复“问上面那张图但机器人判成无图消息、直接不回复”的问题。
- `on_llm_request` 保留为兜底路径，并继续提供“图片状态”提示。
- 调试日志降级为 debug，避免刷屏。

### 1.0.0
- 首个版本：按会话记录最近图片引用，指代追问时补进多模态请求；
- 本轮已有图片时追加“图片状态”提示，避免模型错误声称没有识图功能；
- 默认只处理 `group_chat_plus` 请求，支持群聊/私聊开关与 TTL/数量限制。

## 发布信息

- 仓库：<https://github.com/NooBlock/astrbot_plugin_context_image_window>
- 许可证：MIT
- 插件市场：在 <https://cloud.astrbot.app/> 提交本仓库即可（需要 AstrBot Cloud 账号）
