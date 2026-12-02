<div align="center">

# AI 通话插件

关联 KiraAI 已有会话的免手持语音通话。

[English](README.md) | 简体中文

</div>

## 使用条件

- KiraAI **3.4.0 及以上**，通过默认配置或插件的模型选择配置可用的 LLM、STT 和 TTS 模型。
- 浏览器支持麦克风访问，使用 HTTPS 或 localhost。
- KiraAI 中已有 IM 会话；不能选择子代理会话或仅有历史存档、没有会话记录的条目。

## 使用方式

1. 在 KiraAI WebUI 启用「AI 通话」，打开侧边栏通话页面。
2. 选择要继续交流的会话，通话期间固定关联该会话。
3. 点击拨号、允许使用麦克风，等待接通。
4. 自然说话，约 0.8 秒静音后自动提交本句话。
5. 按需使用麦克风静音、回复声音开关、字幕或结束通话。扬声器按钮控制回复声音，不切换输出设备。

界面显示「**正在拨号中…**」期间，KiraAI 通过 `MessageHistoryService` 读取最近最多 100 条保留消息，生成有长度限制的背景摘要。准备完成后才开始聆听和计时。摘要只提供给通话 LLM，不重复写回会话。准备失败时结束拨号并显示错误。

通话页面使用当前人设的名称、参考图和角色设定，跟随 WebUI 的语言与主题。图片缺失时显示名称首字。人设和会话 HTTP 请求优先使用当前 Cookie；返回 401 时才使用桥接 SDK 的 Bearer token 重试。

## 消息和上下文回写

用户语音转写与 AI 生成的回复会逐条保存到关联会话：

- `MessageHistoryService` 保存明确的语音通话来源标记、通话 ID、时间和 `phone_call` 来源平台。
- `SessionManager.update_memory()` 追加带标记的 user/assistant 消息，不覆盖同时进行的文字聊天上下文。
- 使用稳定的 `llm_message_id` 关联消息存档和仍保留的上下文。
- 通话者按已登录的 WebUI 用户标识，不冒充原平台用户或群成员。
- AI 回复正文标记为「已生成，不代表已听到」。收到浏览器播放回执前保持 pending；静音或停止播放记为 unknown，播放失败记为 failed。播放完成也不等于能证明真人听到了内容。

上下文仍遵守原会话的保留和淘汰规则。不会把每句通话自动发送到原 IM 平台。「清除对话」只重置本次通话的本地轮次，不删除原会话的消息、上下文或已委托任务。会话被删除后，通话写入不会重新创建它。

## 通话中办事

默认情况下，通话 LLM 获得一个绑定所选会话的工具：

```text
request_main_agent(task) -> {request_id, status: "accepted"}
```

工具将带明确来源标记的内部通知交给所选会话的主代理，立即返回任务 ID，通话可以继续。主代理沿用 KiraAI 正常工作流，使用该会话的上下文、工具和权限；目标适配器必须可用，并允许在该会话接收消息。

处理该通知的主代理轮次获得回传工具；同一会话的后续主代理轮次在任务仍待处理时也会获得该工具：

```text
reply_to_call(request_id, message, status)
status: progress | needs_input | completed | failed
```

回传先归档并追加到原会话上下文，再排队交给通话 LLM 自然播报。正文明确标记为内部任务结果，不当作用户说的话。用户正在说话或 AI 回复正在播放时，结果等待空闲。`needs_input` 用于向通话者提问；收到回答后，通话 LLM 提交包含原任务 ID 与回答的新后续任务。`progress` 保持后台任务待处理，后续主代理轮次可以继续回传结果。任务轮次结束却没有任何结果、提问或进度时，会明确报告完成情况未确认。

任务 ID 受所选会话和工具允许的任务快照限制。重复的待办请求与相同回传会去重。仅包含通话任务的主代理轮次中，普通 XML 聊天消息不发送到原平台；显式工具和根标签动作仍按原流程执行。混有正常平台消息的轮次保留正常平台回复。

挂断会取消通话的 STT/LLM/TTS 工作任务，已委托的主代理任务继续执行。迟到结果保存到原会话，不进入下一次通话。十分钟内没有最终回传时报告结果超时、完成情况未确认，不代表动作一定失败或停止，也不会自动重复执行。

## 连接和执行限制

当前采用**自动轮流说话**：思考与播放期间暂停收音，不支持全双工打断。LLM 文本和 TTS 音频按整段生成，不是流式输出。

意外断线后有 **30 秒**重新连接到同一通话 ID、登录用户、上下文和待播报结果，不重新生成摘要。主动挂断则结束通话。通话 ID 和任务路由保存在内存中：重启 KiraAI 或重载插件后不能恢复连接；已归档的消息和上下文仍然保留。新拨号时清理结束超过 24 小时的通话路由条目。

默认限制：历史输入 24,000 字符；摘要调用 40 秒、拨号准备总计 55 秒；每轮通话 100 秒；最多 4 个模型步骤、每步 2 次工具调用；每句音频 8 MiB；本地最多保留 12 轮，已有正文超过 48,000 字符时按完整旧轮次淘汰；每次通话最多 8 个待办、32 个任务。模型输出上限仍由配置的模型控制。

## 配置

配置在重载插件后生效。仅含 `system_prompt` 的旧配置继续使用原有默认行为。模型留空沿用关联会话/全局默认；显式选择的模型不可用时报告错误。插件加载时拒绝错误类型、非有限超时和越界值。

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `system_prompt` | `null` | 追加到内置通话指令后。留空使用默认指令；自动加入人设和已启用的近期消息摘要。 |
| `models.llm` | `null` | 留空使用关联会话的 LLM，未设置时使用全局默认。不改变主代理模型。 |
| `models.summary` | `null` | 留空使用关联会话的 LLM，与通话 LLM 的选择相互独立；仅在启用近期消息摘要时使用。 |
| `models.stt` | `null` | 留空使用全局默认 STT 模型。 |
| `models.tts` | `null` | 留空使用全局默认 TTS 模型。音色等服务商参数沿用所选模型配置。 |
| `history.enabled` | `true` | 关闭后拨号时不读取和总结历史；通话消息仍然保存。 |
| `history.message_limit` | `100` | 读取最近 1–200 条存档记录，其中内部通知会跳过，不加入摘要。 |
| `history.input_chars` | `24000` | 1,000–100,000 字符，优先保留预算内的最近消息。 |
| `history.summary_target_chars` | `1200` | 要求模型使用 100–8,000 字符以内的摘要，不得大于摘要硬上限。 |
| `history.summary_max_chars` | `4000` | 100–16,000 字符；模型输出超过此值时，在加入通话上下文前截断。 |
| `conversation.max_turns` | `12` | 本地保留 1–100 个完整轮次，淘汰旧轮次不删除会话存档。 |
| `conversation.context_chars` | `48000` | 1,000–200,000 字符；每次回复前按完整旧轮次淘汰已有正文，不包含系统提示和本轮输入。 |
| `conversation.max_steps` | `4` | 每轮语音最多 1–12 个模型步骤，包含最终回复；设为 1 时最终回复前没有工具步骤。 |
| `conversation.tools_per_step` | `2` | 每个模型步骤最多 1–8 次工具调用；开启任务交接时仅提供绑定会话的委托工具。 |
| `tasks.enabled` | `true` | 向通话 LLM 提供 request_main_agent；关闭后移除该工具，并拒绝直接委托。 |
| `tasks.timeout` | `600` | 交接后等待 0.1–3,600 秒；超时表示完成情况未确认，不取消或重复主代理动作。 |
| `tasks.max_pending` | `8` | 每通电话及每个关联会话最多 1–32 个待处理/进行中任务，不得超过任务总数上限。 |
| `tasks.max_total` | `32` | 每通电话累计接受 1–128 个任务，已完成任务也计入。 |
| `tasks.max_progress` | `16` | 每个任务允许 1–100 条不同的进度回传；达到上限仍允许一次最终结果或提问。 |
| `timeouts.summary` | `40` | 摘要模型请求等待 0.1–300 秒。 |
| `timeouts.preparation` | `55` | 读取人设、历史和生成摘要合计等待 0.1–600 秒。 |
| `timeouts.turn` | `100` | 一轮完整语音代理执行最多等待 0.1–600 秒。 |
| `timeouts.stt` | `30` | 每次 STT 请求等待 0.1–300 秒，同时受单轮总超时约束。 |
| `timeouts.tts` | `40` | 每次 TTS 请求等待 0.1–300 秒，同时受单轮总超时约束。 |
| `timeouts.reconnect` | `30` | 意外断线后允许 0–300 秒重连原通话；0 表示立即结束。主动挂断始终立即结束。 |

## 开发和验证

后端按能力拆分为 `main.py`（连接与钩子）、`call.py`（通话任务）、`history.py`（摘要、存档与上下文）、`bridge.py`（任务交接与工具）、`config.py`（配置校验与模型选择）。浏览器 JavaScript 按模块放在 `web/js/`。

在已安装测试依赖的 KiraAI 仓库根目录运行：

```bash
python -m pytest data/plugins/kira-ai-plugin-phone-call/tests/test_calls.py data/plugins/kira-ai-plugin-phone-call/tests/test_config.py -q
```

在插件目录运行：

```bash
node --test tests/test_web.mjs tests/test_app.mjs
ruff check main.py call.py history.py bridge.py config.py tests/conftest.py tests/test_calls.py tests/test_config.py
ruff format --check main.py call.py history.py bridge.py config.py tests/conftest.py tests/test_calls.py tests/test_config.py
```

测试使用隔离 SQLite 数据库、真实 KiraAI 代理执行器与工作流，以及模拟模型和媒体服务，覆盖消息与上下文关联、拨号就绪、麦克风与播放控制、同一通话重连、工具作用域、结果排队、迟到回传、取消与去重。测试不验证真实供应商质量、硬件或实际通话延迟。

## 相关链接

- [KiraAI 文档](https://docs.kira-ai.top)
- [KiraAI 仓库](https://github.com/KiraAI-Dev/KiraAI)
