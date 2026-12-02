<div align="center">

# AI Phone Call Plugin

Hands-free voice calls connected to an existing KiraAI conversation.

English | [简体中文](README.zh.md)

</div>

## Requirements

- KiraAI **3.4.0 or later**, with default LLM, STT and TTS models configured.
- A browser with microphone access (HTTPS or localhost).
- An existing IM session in KiraAI. Subagent sessions and archive-only entries cannot be selected.

## Use

1. Enable **AI Phone Call** in KiraAI WebUI and open its sidebar page.
2. Select the conversation to continue. The selection stays fixed during the call.
3. Press **Call**, allow the microphone, and wait for the call to connect.
4. Speak naturally. About 0.8 seconds of silence submits the utterance.
5. Use Mute, Speaker, Captions or End call as needed. Speaker toggles reply sound; it does not select an output device.

While the screen shows **Dialing…**, KiraAI reads up to the latest 100 retained messages through `MessageHistoryService` and generates a bounded background summary. Listening and the call timer start only after preparation finishes. The summary is supplied to the call LLM and is not written back as another message. Preparation failure ends dialing and displays the error.

The page uses the active persona's name, image and character setting, and follows the WebUI language and theme. Missing images fall back to a contact initial. Persona and session HTTP requests use the current cookie first, retrying with the bridge's Bearer token after a 401.

## Session history and context

Recognized caller speech and generated AI replies are saved progressively to the selected session:

- `MessageHistoryService` stores visible voice-call labels, the call ID, timestamps and a `phone_call` source platform.
- `SessionManager.update_memory()` appends marked user/assistant messages without replacing concurrent text-chat context.
- Stable `llm_message_id` values link archive records to their retained context.
- The caller is identified as the authenticated WebUI user, not impersonated as a platform or group member.
- Generated AI replies say that hearing is unconfirmed. Outgoing status stays pending until the browser reports playback; muted/stopped audio is unknown, and playback failure is failed. Even completed playback does not prove that a human heard the reply.

The selected session's normal context retention rules still apply. Calls do not forward every utterance to the original IM platform. **Clear conversation** resets only the current call's local turns; it does not delete the selected session's history, context, or delegated tasks. A deleted session is not recreated by call memory writes.

## Doing work during a call

The call LLM has one scoped tool:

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

Task IDs are scoped to the selected session and the tool's allowed task snapshot. Duplicate pending requests and identical results are deduplicated. Normal XML chat messages produced in a call-only task turn are suppressed; explicit tool and root-tag actions retain their normal handling. A mixed turn with ordinary platform messages keeps normal platform replies.

Hanging up cancels the call's STT/LLM/TTS worker, while already delegated main-agent work continues. Late results go to the original session and never to a new call. A ten-minute result deadline reports unconfirmed completion, not proof that the action failed or stopped; it does not automatically repeat actions.

## Connection and execution limits

This is **automatic turn-taking**, with capture paused during thinking and playback. Full-duplex interruption is not implemented. LLM text and TTS audio are generated per reply, not streamed.

Unexpected disconnects allow **30 seconds** to reconnect to the same call ID, owner, context and pending results without another summary. Explicit hangup ends the call. Call IDs and task routing are in memory: restarting KiraAI or reloading the plugin ends resumability; already archived history/context remain stored. New dials prune closed call/task routing entries older than 24 hours.

Default bounds include 24,000 history input characters, a 40-second summary request / 55-second preparation deadline, a 100-second voice turn, four model steps with two tools per step, 8 MiB per utterance, 12 retained local turns (older complete turns are pruned above 48,000 content characters), eight pending tasks and 32 total tasks per call. Provider output limits remain controlled by the configured model.

## Configuration

| Field | Description |
|-------|-------------|
| `system_prompt` | Additional voice-call instructions; leave empty for the default conversational guidance. Persona and recent-message context are added automatically. |

## Development and verification

Backend modules are split into `main.py` (transport/hooks), `call.py` (call worker), `history.py` (summary/archive/context), and `bridge.py` (task handoff/tools). Browser JavaScript is split under `web/js/`.

Run in a KiraAI checkout with its test dependencies installed, from the KiraAI repository root:

```bash
python -m pytest data/plugins/kira-ai-plugin-phone-call/tests/test_calls.py -q
```

From the plugin directory:

```bash
node --test tests/test_web.mjs tests/test_app.mjs
ruff check main.py call.py history.py bridge.py tests/conftest.py tests/test_calls.py
ruff format --check main.py call.py history.py bridge.py tests/conftest.py tests/test_calls.py
```

The checks use an isolated SQLite database, real KiraAI agent executors/workflow and mocked model/media services. They cover linked archives/context, dialing readiness, microphone and playback controls, same-call reconnects, scoped tools, result queuing, late results, cancellation and deduplication. They do not validate real provider quality, hardware, or end-to-end call latency.

## Links

- [KiraAI documentation](https://docs.kira-ai.top)
- [KiraAI repository](https://github.com/KiraAI-Dev/KiraAI)
