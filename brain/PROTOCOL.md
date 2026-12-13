# Hane 前端协议

服务端：Flask + Flask-SocketIO，只监听 `127.0.0.1`，端口是 settings.json 的 `brain_port`（默认 5202，启动器用 `HANE_PORT` 传入）。

对话走 **WebSocket**（Socket.IO，只开 WebSocket 传输），其他（设置、工具、记忆重置等）走 **HTTP**。

**只接本机上 OpenAmika 自己的程序**（`f_local.py`）：请求必须来自本机（对端地址 `REMOTE_ADDR` 是回环地址），Host 必须是
`localhost`、`127.0.0.1` 或 `[::1]`（端口不限），不能带 `Origin` 头，也不能带浏览器才加的头：`Sec-Fetch-*`（`Sec-Fetch-Site`、
`Sec-Fetch-Mode`、`Sec-Fetch-Dest`、`Sec-Fetch-User` 等）、`Sec-Purpose`、`Purpose`（预取、预渲染），否则 HTTP 和 Socket.IO 一律回 400。
唯一的例外是在浏览器里直接输入大脑的地址：`GET /`，`Sec-Fetch-Site: none`，且没有 `Sec-Purpose`/`Purpose`，跳转到她的网页。
浏览器拿到的回应里没有 CORS 头（Socket.IO 设了 `cors_credentials=False`）。网页从不直接连大脑，都经发声端（`speech/api.py`）转发。
python-socketio 的 `AsyncClient`（aiohttp）不发 Origin；同步的 `Client` 走 WebSocket 时 websocket-client 默认会带上 Origin，
要在建 `Client` 时传（`connect()` 不收这个参数）：
`socketio.Client(websocket_extra_options={"suppress_origin": True}).connect(url, transports=["websocket"])`。

GET 接口只能读（最多探测一下，或者像 Smart home 面板的 `GET /api/build_f/iot` 那样连上一个已经开启的工具服务器、只问它读的东西），
会改东西的一律用 POST。

---

## 1. WebSocket（对话）

连接地址：`http://127.0.0.1:<brain_port>`（默认 5202；发声端用 `HANE_URL`），走 Socket.IO，**只有 WebSocket 传输**
（`SocketIO(..., transports=["websocket"])`）：HTTP 长轮询（`transport=polling`）和它的 JSONP 形式（`j=`）一律回 400。
客户端要指定 `transports=["websocket"]`（python-socketio 默认先走 polling，连不上）：发声端和 messengers 服务都是
`AsyncClient.connect(url, transports=["websocket"])`。连的是本机上她自己的程序，不带 Origin（见上）；网页连不上，只能经发声端的 `/ws/dialog`。

### 1.1 客户端 → 服务端

#### `message` — 发一条用户消息

```json
{
  "turn_id": "c1a7f6e2-...",
  "text": "今天天气怎么样",
  "my_partial": ""
}
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `text` | ✅ | STT 当前转写出的用户文本 |
| `turn_id` |  | 前端给这轮对话分配的 ID（建议 UUID）；服务端收到后会在本轮所有返回事件里**原样带回来**，前端可据此把 chunk / done / end 绑到正确的消息上。不提供则后端生成 |
| `my_partial` |  | 打断场景专用：AI 被打断**那一刻嘴上正在说的最后几个字**（定位打断点即可，不是整段已播放文本）。没打断就传空或省略 |
| `channel` |  | messengers 传 `"discord"` / `"telegram"`（她在手机上看文字，用 `text_scene`）；舞台不传 |
| `origin` |  | 谁说的、能给谁看（`brain/f_origin.py`）：`{platform, audience, speaker: {id, name, owner}}`。`audience` 为 `"owner"`（他本人和他的自己人）、`"public:<平台>:<频道>"`（公开频道）或 `"dm:<平台>:<账号>"`（和别人的私信）。不传 = 他本人。不是 `"owner"` 的一轮只看得到同一个 audience 里说过的话 |
| `voice` |  | 舞台关掉了她的声音时，发声端传 `false`：这轮回复是给人读的，深层不加「四句左右」的语音长度提示（`webui.VOICE_REPLY_NOTE`）。不传 = 会说出口 |

模型搭配由后端固定（表层 `groq-qwen3-32b`，深层 `claude-4.6-sonnet`），前端不传、不选。

服务端收到后的行为：

1. 若 `my_partial` 非空：找到历史里最近一条 `protected=True` 的 turn（上一轮被打断的那轮），把它标成 `interrupted=True`，如果它的生成还在跑就取消（partial 被保留）。
2. 从历史末尾开始删掉所有未保护（未 `protected`）的 turn，它们在跑的生成也一并取消。
3. 建一条新 turn，开始流式生成。

这意味着：**短停顿连发 `message`，前面的推测生成自动作废，只有最新那条有效。**

#### `protect` — 把最新的 turn 标为保护

```json
{}
```

时机：**TTS 开始播这一轮的回复时**立刻调用。一旦保护，后续 `message` 就不会把它从历史里清掉。

服务端会返回一个 Socket.IO ACK（`{"ok": true}` / `{"ok": false}`）。正常情况下不必等这个 ACK，`emit` 即发即走就行。

> 边缘情况说明：服务端 `protect` 和 `message` 两个 handler 在不同线程并发跑。若某轮 `protect` 和下一条 `message` 由于网络抖动等原因几乎"贴着到"服务端，`message` 可能先抢到 `_hist_lock` 并把尚未 protected 的那条（已完成生成的）turn 当作未保护的推测轮次 prune 掉。
> 真实场景里用户停嘴 → 发 `protect` → 用户再开口 → STT 出转写 → 发 `message`，这条链路天然有秒级间隔，基本不会触发。如果需要绝对规避，前端可以用 `socket.emitWithAck('protect', {})` / `sio.call('protect', {})` 等 ACK 再继续。

> 没有 TTS 的客户端（比如一个调试用的 python-socketio 脚本）可以在每次 `end` 之后自动发 `protect`，模拟"TTS 全程没被打断"的情况；messengers 服务则在她的第一条消息送达时发。

### 1.2 服务端 → 客户端

按时序。**所有事件的载荷都会带上 `turn_id`**（就是前端在 `message` 里提供的那个，或后端生成并沿用的那个），便于前端把流事件绑到正确的消息上：

| 事件 | 载荷 | 说明 |
|------|------|------|
| `begin` | `{turn_id}` | 一次新生成开始 |
| `surface_chunk` | `{turn_id, text}` | 表层流式片段（一字一字） |
| `surface_done` | `{turn_id, mode, reply, tone, recall, raw}` | 表层完成。`mode` ∈ `"say"` / `"think"` / `"say+think"` |
| `deep_chunk` | `{turn_id, text}` | 深层流式片段（仅当 `mode` 需要深层时才会有） |
| `deep_done` | `{turn_id, speech, raw}` | 深层完成 |
| `error` | `{turn_id, message}` | 出错；这轮 turn 已从历史丢弃，后端紧跟一个 `end` |
| `end` | `{turn_id}` | 生成终点（正常完成 或 出错后） |

关于 mode：

- `say`：表层直接给回复，不跑深层。**`end` 会在 `surface_done` 之后直接到来。**
- `think`：表层不说出口，只做 recall，让深层接着想。前端不要把 surface 的内容当作要 TTS 的回复。
- `say+think`：表层先"脱口而出"一句 (`reply`)，然后深层继续生成真正的回复。TTS 可以先播 `reply`，等深层的 `deep_done` 再接着播。

### 1.3 取消语义

没有显式的 cancel 事件。**前端只要再发一次 `message`，就自动作废所有未保护的生成。**

被作废的生成会停止消耗上游 LLM（`threading.Event` 中断流式读取），不会再 `emit` 剩余 chunk，也不会发 `end` —— 因为作废这件事是前端发起的，前端自己知道。

### 1.4 `disconnect`

WebSocket 断开时，所有归属这个 `sid` 的在跑生成按 `discard` 取消，历史里的对应 turn 被清掉。其他客户端不受影响。

---

## 2. 打断场景的约定（前端负责）

假设 AI 正在 TTS 播放 turn N 的回复（前端已发过 `protect`），用户插话打断：

1. TTS 停掉。
2. 记下打断**那一刻 AI 嘴上正在说的最后几个字**（而不是整段已播放的文本），作为 `my_partial`。比如 AI 正说到"……我昨天去了图书馆，看到一本"被打断，就取 `"看到一本"` 之类即可。
3. STT 开始听用户，每次短停顿发一次 `message`：
   ```json
   {"text": "<用户到目前为止说的>", "my_partial": "<AI 被打断时的最后那几个字>"}
   ```
4. 长停顿（认定用户说完了）→ 用最终的 text 发一次 `message`，然后开始 TTS 播新的回复，TTS 一响就 `protect`。

后端把打断信息写进下一轮的 `user` 字段：`当我说到"<my_partial>"的时候，对方说："<text>"`。`my_partial` 的语义就是**定位打断点**——完整已播出的内容后端已经单独存在上一轮 turn 的 `surface_partial / deep_partial` 里了，这里再塞一遍反而把 prompt 撑得又长又别扭。

`my_partial` 长度建议 4–10 个字足够，LLM 只需要知道"我话说到哪儿被打断的"。

---

## 3. HTTP 接口

和 Socket.IO 一样只接本机程序（见开头）。

### `GET /` — 跳转

把浏览器重定向到她的网页（`AMIKA_CHAT_URL`，启动器传 `http://localhost:<chat_port>`）。

### `GET /api/evo/health`

健康检查（启动器用）：`{"app": "OpenAmika", "component": "brain", "status": "ok"}`。

### `GET /api/models`

`AVAILABLE_MODELS` 的列表。各角色的模型在 Setup 页选（`/api/build_f/models`）。

### `/api/build_f/*`

Setup 页、工具页等的控制接口（f_controls、f_tools、f_persona、f_reset、f_ollama、f_compat）。网页经发声端转发；
POST 要带 `X-Build-F-Action` 头。

### `POST /api/clear_memory` / `POST /api/consolidate`

已停用，固定回 409。清空记忆用 `POST /api/build_f/wipe`（要带确认；Setup 页经发声端转发，发声端没开时
`launch.py --wipe-memory` 直连大脑）；记忆由 F 证据库逐轮写入。

### 已删除

旧控制台的调试接口 `/api/think`、`/api/relationship_stage`、`/api/surface_model`、`/api/deep_model`、
`/api/thinking_model`、`/api/reload`、`/api/template` 已删除（404）：模型在 Setup 页选，关系阶段固定为
`_RELATIONSHIP_STAGE`，模板开机时加载、在 persona 页保存后重新加载。

---

## 4. 模型调用错误处理建议

- 收到 `error` → 把提示显示给用户，标记当前 turn 失败；不要自动重试（后端会紧跟 `end`，用户自己说下一句即可）。
- WS `disconnect` → 清掉本地"正在播"状态，重连后重新发未完成的消息。
- 长时间（>30s）没收到任何事件 → 主动关连接重连。

---

## 5. 字段/类型小抄

```ts
// message
type MessageIn = {
  text: string;          // 必填
  turn_id?: string;      // 建议传（UUID），服务端会在所有返回事件里原样带回
  my_partial?: string;   // 打断场景才传
  channel?: string;      // messengers: "discord" | "telegram"
  voice?: boolean;       // false: the page has her voice off (no ~4-sentence voice note)
};

// 服务端推给前端（所有 out 事件都带 turn_id）
type TurnMeta         = { turn_id: string };
type BeginOut         = TurnMeta;
type SurfaceChunkOut  = TurnMeta & { text: string };
type SurfaceDoneOut   = TurnMeta & {
  mode: 'say' | 'think' | 'say+think';
  reply: string;
  tone: string;
  recall: string;
  raw: string;
};
type DeepChunkOut     = TurnMeta & { text: string };
type DeepDoneOut      = TurnMeta & { speech: string; raw: string };
type ErrorOut         = Partial<TurnMeta> & { message: string };
type EndOut           = TurnMeta;
```
