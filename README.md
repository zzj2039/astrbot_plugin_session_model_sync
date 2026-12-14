# 会话模型一致性守护

AstrBot 插件：在 WebChat 里发现「本次请求的模型」与「该会话上一轮用过的模型」不一致时，
先把消息拦下来，等用户发 `/confirm` 才放行。目的是避免上下文中途换模型导致 prompt 缓存
整体重建、token 白烧。

## 问题背景

AstrBot WebChat 前端把「每个会话用哪个服务商 / 模型」存在浏览器
`localStorage`（`astrbot.chat.preferences` → `users.<用户名>.sessions.<会话>.provider`），
后端 `platform_sessions` 表并没有 provider 字段。

于是换设备、换域名、清缓存之后这条选择就丢了，会话悄悄回落到默认服务商 ——
而换模型会让整段上下文重新算一遍，之前攒的缓存白烧。

本插件**不覆盖**前端选择，只做事后核对。

## 工作原理

1. 在 `OnLLMRequestEvent` 算出本次请求真正会用的 `provider / model`
   （`selected_provider` extra 优先，否则取会话默认服务商；模型取 `req.model`，否则服务商默认模型）。
2. 与「该会话上一轮用过的模型」比对，基准存在服务端，按 UMO（含用户名 + 会话 ID）保存，跨设备一致。
3. 不一致 → 发说明气泡并阻断本次请求；不确认就一直拦，基准不动。
4. 发 `/confirm` → 基准改成当前选择（之后以它为准），并把被拦的那轮用缓存原文重跑一遍。

### 为什么挂这个钩子

`providers.select_chat_provider()` 决定服务商时只读 event extra `selected_provider`，
且它跑在 `OnLLMRequestEvent` 派发之前，所以钩子里拿到的 provider 已是最终值，
`req.model` 也已是最终模型。

### 两个不能想当然的实现细节

- `call_event_hook` 不看 hook 返回值，只认 `event.is_stopped()`，因此阻断必须 `event.stop_event()`。
- 阻断后框架会拿 `turn.request_stop` 撞上 `None` 抛一次 `AttributeError` 并给前端发一条错误气泡；
  插件把那条文案接管成了「已拦截：本次模型与该会话基准不一致。」

## 安装

```bash
cd AstrBot/data/plugins
git clone https://wdsj.pro:1024/JFServer_Project/astrbot_plugin_session_model_sync.git astrbot_plugin_session_model_sync
```

装好后需要**重载插件**（新目录建议完整重启一次 AstrBot）。

## 命令

| 命令 | 作用 |
| --- | --- |
| `/confirm`、`/确认` | 确认换模型：基准改为当前选择，并重跑被拦下的那轮 |
| `/模型` | 查看本会话的基准模型 |
| `/模型 列表` | 列出可用服务商（★ 为当前基准） |
| `/模型 换` | 用界面当前选择作为基准（不重跑） |
| `/模型 默认` | 清除基准，下一条消息重新记基准 |

## 配置

| 项 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 总开关 |
| `platforms` | `["webchat"]` | 生效平台 |
| `block` | `true` | 不一致时拦截；关闭则只提示 |
| `compare_model` | `true` | 同一服务商但换具体模型也拦 |
| `pending_ttl_minutes` | `30` | `/confirm` 可重跑被拦那轮的有效期 |
| `retention_days` | `7` | 基准保留天数，超期自动清理并按无基准重记；0 表示永不过期 |
| `cleanup_interval_minutes` | `60` | 后台清理间隔；0 关闭后台清理 |
| `send_end_frame` | `false` | 拦截后手动补 WebChat 结束帧（前端转圈时再开） |

## 失效清理

清理发生在**插件后台**，不依赖有没有人打开页面（默认每 60 分钟一次）：

1. **超过保留期**（默认 7 天）—— 厂商侧的 prompt cache 早已过期，继续拿老基准拦人毫无意义，
   记录会被删掉，该会话下一条消息按「无基准」重新记录。
2. **会话已被删除** —— 后台核对 `platform_sessions`，会话不在了就把记录一并删掉。

页面上点右上角「刷新」会立刻做一次同样的核对（带 `prune=1`），方便马上看到结果；
平时打开页面只是读列表。数据库读失败时不会清理，避免误删。

## 插件页面

WebUI 的插件页里打开「会话模型基准」，可以看到每个会话当前绑定的服务商 / 模型，
支持搜索；右上角「刷新」会重新读列表并顺手清掉已删除会话的记录。
页面不做定时刷新 —— 失效记录由插件后台处理。服务商被删除或存在待确认时会标注。

页面目录遵循新版规范：`views/baselines/`，API 为 `/{PLUGIN_NAME}/baselines`（只读 GET）。

## 已知限制

1. 每个会话的**第一条**请求只会被记为基准，从第二条开始才可能触发拦截。
2. 一次拦截会出现两条消息：说明气泡 + 一条红色回执（框架阻断路径的必然产物，文案已被接管）。
3. `/confirm` 的重放缓存只在内存里，默认 30 分钟，重启后失效。
4. 带图片 / 文件的那轮重放可能失败（附件是临时文件），必要时手动重发。
5. 页面只读，改基准请用 `/模型` 或 `/confirm`。

## 数据

基准文件：`AstrBot/data/plugin_data/astrbot_plugin_session_model_sync/baselines.json`

```json
{
  "version": 1,
  "sessions": {
    "webchat:FriendMessage:webchat!<用户名>!<会话ID>": {
      "provider_id": "...",
      "model": "...",
      "updated_at": 1797274253.45
    }
  }
}
```

## 版本

- 2.3.0 — 清理改到插件后台（默认每 60 分钟），页面不再定时刷新
- 2.2.0 — 基准 7 天过期自动清理；页面加入刷新
- 2.1.0 — 拦截 + `/confirm` 放行；插件页面查看基准