<div align="center">

# AI Phone Call Plugin

Hands-free voice calls connected to an existing KiraAI conversation.

English | [简体中文](README.zh.md)

</div>

## Requirements

- KiraAI **3.5.0 or later** with streaming agent execution (#519) and streaming TTS (#533). Configure LLM, STT and TTS models through defaults or the plugin's model selections. Reload the plugin and refresh the call page together when updating.
- A browser with microphone access (HTTPS or localhost).
- An existing IM session in KiraAI. Subagent sessions and archive-only entries cannot be selected.

## Use

1. Enable **AI Phone Call** in KiraAI WebUI and open its sidebar page.
2. Select the conversation to continue. The selection stays fixed during the call.
3. Press **Call**, allow the microphone, and wait for the call to connect.
4. Speak naturally. About 0.8 seconds of silence submits the utterance.
5. Use Mute, Speaker, Captions or End call as needed. Speaker toggles ringback and reply sound; it does not select an output device.

While the screen shows **Dialing…**, KiraAI reads up to the latest 100 retained messages through `MessageHistoryService` and generates a bounded background summary. Listening and the call timer start only after preparation finishes. The summary is supplied to the call LLM and is not written back as another message. Preparation failure ends dialing and displays the error.

The dialing page loops the ringback tone while connecting or reconnecting. Playback stops when the call is ready, dialing fails, the caller hangs up or the page is left. The Speaker switch controls both ringback and reply sound. The **Dialing sound** settings can disable it or select a local audio file on the KiraAI server using an absolute or plugin-relative path. An empty path uses the bundled `web/audio/aigei-ringback-only.mp3`. An authenticated endpoint supplies the audio once for local browser looping; the browser must support its format. Reload the plugin and refresh the call page after changes. Unreadable custom files display an error while calls remain available.

The page uses the active persona's name, image and character setting, and follows the WebUI language and theme. Missing images fall back to a contact initial. Persona and session HTTP requests use the current cookie first, retrying with the bridge's Bearer token after a 401.

## Session history and context

Recognized caller speech and generated AI replies are saved progressively to the selected session:

- `MessageHistoryService` stores visible voice-call labels, the call ID, timestamps and a `phone_call` source platform.
- `SessionManager.update_memory()` appends marked user/assistant messages without replacing concurrent text-chat context.
- Stable `llm_message_id` values link archive records to their retained context.
- The caller is identified as the authenticated WebUI user, not impersonated as a platform or group member.
- Generated AI replies say that hearing is unconfirmed. Outgoing status stays pending until the browser reports playback; muted/stopped audio is unknown, and playback failure is failed. Even completed playback does not prove that a human heard the reply.

The selected session's normal context retention rules still apply. Calls do not forward every utterance to the original IM platform. **Clear conversation** resets only the current call's local turns; it does not delete the selected session's history, context, or delegated tasks. A deleted session is not recreated by call memory writes.

Connected calls add start and end events to the session archive and memory, including the duration and reason for ending. Reconnecting keeps the same call. The speaker switch controls the local hangup sound ([getting hung up on three beeps.wav](https://freesound.org/people/lyd4tuna/sounds/453267/) · lyd4tuna · CC0).

## Doing work during a call

The call LLM always has a tool scoped to the current call:

```text
end_call() -> "Call ended. Do not call more tools or generate a spoken reply."
```

The AI can hang up when the caller asks or the conversation has naturally ended. The tool stops further model steps and tools. When a model step includes speech and tools, playback must finish before any tool runs, including delegation and hangup. Muted playback counts as complete. Interrupting playback cancels the remaining step and keeps the call open. Playback errors or a turn timeout also prevent pending tools from running. Tools without preceding speech can run immediately. Manual hangup is immediate. The browser shows **Call ended**, stops playback, releases the microphone and stops reconnecting. Brief silence alone is not a reason to hang up. This tool remains available when main-agent delegation is disabled and during silence-triggered turns. Refresh the call page after updating to load the call-ended event handler.

By default, the call LLM also has a tool scoped to the selected session:

```text
request_main_agent(task) -> {request_id, status: "accepted"}
```

This submits a marked internal notice to the selected session's main agent. It returns immediately so the call can continue. The main agent runs through the usual KiraAI workflow with that session's context, tools and permissions; the selected adapter must be available and permit receiving in the session.

The main-agent turn processing that notice receives a scoped return tool. Later main-agent turns in the same session also receive it while tasks remain pending:

```text
reply_to_call(request_id, message, status)
status: progress | needs_input | completed | failed
```

Results are archived and appended to the original session before they are queued for the call LLM to explain aloud. They are visibly marked as internal task results, not caller speech. Results wait while the caller is speaking or reply audio is playing. A `needs_input` result asks the caller a question; the call LLM submits a new follow-up task containing the original task ID and the caller's answer. A `progress` reply keeps background work pending so a later main-agent turn can return its result. A task turn that ends without any result, question or progress is reported as unconfirmed.

Task IDs are scoped to the selected session and the tool's allowed task snapshot. Duplicate pending requests and identical results are deduplicated. While the call is active, normal XML chat messages produced in a call-only task turn are suppressed; explicit tool and root-tag actions retain their normal handling. A mixed turn with ordinary platform messages keeps normal platform replies. Task instructions are appended to the existing `chat_env` block and follow its position setting; with `latest_user`, task changes do not modify the system text.

Hanging up stops the call's STT/LLM/TTS worker, while already delegated main-agent work continues. If tasks or caller questions remain unfinished, the plugin uses `publish_notice` once to tell the original session that the call has ended, list the outstanding tasks and ask its main agent to continue and report progress, questions and results using normal chat replies. The plugin does not send results on the agent's behalf. Those tasks no longer receive `reply_to_call`, and their normal chat replies are no longer suppressed. An agent already running with the old tool receives instructions to report through normal chat if it calls that tool after hangup. Tasks never enter a new call; the main agent should check existing results to avoid repeating actions or reports. Handing tasks back cancels their call-result timers. The default ten-minute deadline applies only while tasks remain tracked by the call; it reports unconfirmed completion, not proof that an action failed or stopped, and does not automatically repeat actions.

## Connection and execution limits

Speak while the AI is thinking or playing a reply to interrupt it. About 200 ms of sustained voice activity stops playback and requests cancellation of the current reply. Your utterance becomes the next input when you finish speaking. Muting the microphone disables interruption. If speaker echo causes false triggers, lower the volume or use headphones.

Captions update as the agent generates text. The plugin groups short phrases, starts up to two synthesis requests concurrently and sends audio in order. The browser plays 16-bit PCM WAV and supported MP3 streams as bytes arrive. Other formats buffer one phrase before playback and require browser codec support. Raw OpenAI PCM assumes 24 kHz mono signed 16-bit little-endian samples. KiraAI clients without native streaming deliver a complete model response or audio clip at once.

When an intermediate tool step finishes without ending the call, the page drops that step's provisional caption and stops its audio. Speech already played may have been heard. Only the final reply is archived as one message, with one playback acknowledgement after all phrases.

By default, after **30 seconds of uninterrupted microphone listening without caller speech**, the call AI generates one brief, contextual spoken reply. Configure or disable this in **Speak after silence**. Dialing, thinking, playback, microphone mute and disconnects do not count; listening starts a fresh timer when resumed. The default limit is one proactive attempt until the caller submits another utterance or clears the call context. Task results, mute changes and reconnects do not reset the limit; failed attempts count too. With a higher limit, each attempt waits for another full silence interval after playback. Queued speech and task results take priority. These turns use the call persona/context without STT or the main-agent delegation tool. Only the generated assistant reply is archived; the internal timer prompt is not recorded as caller speech.

Unexpected disconnects allow **30 seconds** to reconnect to the same call ID, owner, context and pending results without another summary. Explicit hangup ends the call. Call IDs and task routing are in memory: restarting KiraAI or reloading the plugin ends resumability; already archived history/context remain stored. New dials prune closed call/task routing entries older than 24 hours.

Default bounds include 24,000 history input characters, a 40-second summary request / 55-second preparation deadline, a 100-second voice turn, four model steps with two tools per step, 8 MiB per utterance, 12 retained local turns (older complete turns are pruned above 48,000 content characters), eight pending tasks and 32 total tasks per call. Provider output limits remain controlled by the configured model.

## Configuration

Settings take effect when the plugin is reloaded. Existing configurations without `silence` enable the new 30-second, one-attempt behavior by default; set `silence.enabled` to `false` to disable it. Other defaults are unchanged. Refresh the call page to load microphone-listening state reporting. Empty model selections keep the linked-session/global defaults; an unavailable explicit selection reports an error. Invalid types, non-finite timeouts and out-of-range values are rejected when loading the plugin.

| Field | Default | Description |
|-------|---------|-------------|
| `system_prompt` | `null` | Appended to the built-in call guidance. Leave empty for the default; persona and enabled history summary are added automatically. |
| `models.llm` | `null` | Leave empty to use the linked session LLM, or the global default when unset. Does not change the main agent model. |
| `models.summary` | `null` | Leave empty to use the linked session LLM independently of the call LLM selection. Used only when history summaries are enabled. |
| `models.stt` | `null` | Leave empty to use the global default STT model. |
| `models.tts` | `null` | Leave empty to use the global default TTS model. Voice and provider parameters follow that model configuration. |
| `ringback.enabled` | `true` | Load and play dialing audio; disabling does not affect spoken replies. Older configurations without this section keep dialing sound enabled to preserve the existing behavior. |
| `ringback.audio_path` | `null` | Empty uses bundled audio; accepts an absolute server-local path or a path relative to the plugin directory. Reload the plugin and refresh the call page after changes. |
| `silence.enabled` | `true` | Enable proactive call replies after silence. Only active microphone listening counts. |
| `silence.timeout` | `30` | 0.1–3,600 seconds of uninterrupted listening before each proactive attempt. |
| `silence.max_prompts` | `1` | 1–10 proactive attempts until another caller utterance or a call-context clear. Failed attempts also count. |
| `history.enabled` | `true` | Disable to skip reading and summarizing history while dialing. Voice-call messages are still saved. |
| `history.message_limit` | `100` | 1–200 most recent archive records, including notices that are skipped from the summary. |
| `history.input_chars` | `24000` | 1,000–100,000 characters. Keeps the most recent history within this input budget. |
| `history.summary_target_chars` | `1200` | 100–8,000 characters requested from the model; must not exceed the hard summary limit. |
| `history.summary_max_chars` | `4000` | 100–16,000 characters. Model output beyond this limit is truncated before insertion into the call context. |
| `conversation.max_turns` | `12` | 1–100 complete local turns; older turns are evicted. Session archives remain stored. |
| `conversation.context_chars` | `48000` | 1,000–200,000 characters. Before each reply, evict complete old turns until previous-turn content fits; excludes the system prompt and current input. |
| `conversation.max_steps` | `4` | 1–12 model steps per voice turn, including the final spoken reply. One step leaves no tool step before the final reply. |
| `conversation.tools_per_step` | `2` | 1–8 calls per model step. The call exposes end_call and, when enabled, the scoped delegation tool. |
| `tasks.enabled` | `true` | Expose request_main_agent to the call LLM. Disabling removes that tool and rejects direct delegation. |
| `tasks.timeout` | `600` | 0.1–3,600 seconds after handoff. Timeout reports unconfirmed completion; it does not cancel or repeat main-agent actions. |
| `tasks.max_pending` | `8` | 1–32 pending/progress tasks per call and per linked session; must not exceed the total-task limit. |
| `tasks.max_total` | `32` | 1–128 accepted tasks per call, including completed tasks. |
| `tasks.max_progress` | `16` | 1–100 distinct progress replies per task; one final result or question is still permitted. |
| `timeouts.summary` | `40` | 0.1–300 seconds for the summary model request. |
| `timeouts.preparation` | `55` | 0.1–600 seconds for persona loading, history retrieval and summary generation together. |
| `timeouts.turn` | `100` | 0.1–600 seconds for one complete voice-agent turn. |
| `timeouts.stt` | `30` | 0.1–300 seconds for each STT request, within the whole-turn deadline. |
| `timeouts.tts` | `40` | 0.1–300 seconds for each TTS request, within the whole-turn deadline. |
| `timeouts.reconnect` | `30` | 0–300 seconds to reconnect to the same call. Zero closes the call immediately after disconnect. Explicit hangup always ends it. |

## Development and verification

Backend modules are split into `main.py` (transport/hooks), `call.py` (call worker), `history.py` (summary/archive/context), `bridge.py` (task handoff/tools), and `config.py` (validated settings/model selection). Browser JavaScript is split under `web/js/`.

Run in a KiraAI checkout with its test dependencies installed, from the KiraAI repository root:

```bash
python -m pytest data/plugins/kira-ai-plugin-phone-call/tests/test_calls.py data/plugins/kira-ai-plugin-phone-call/tests/test_config.py -q
```

From the plugin directory:

```bash
node --test tests/test_web.mjs tests/test_app.mjs
ruff check main.py call.py speech.py history.py bridge.py config.py tests/conftest.py tests/test_calls.py tests/test_config.py
ruff format --check main.py call.py speech.py history.py bridge.py config.py tests/conftest.py tests/test_calls.py tests/test_config.py
```

The checks use an isolated SQLite database, real KiraAI agent executors/workflow and mocked model/media services. They cover linked archives/context, dialing readiness, microphone and playback controls, same-call reconnects, scoped tools, result queuing, late results, cancellation and deduplication. They do not validate real provider quality, hardware, or end-to-end call latency.

## Links

- [KiraAI documentation](https://docs.kira-ai.top)
- [KiraAI repository](https://github.com/KiraAI-Dev/KiraAI)
