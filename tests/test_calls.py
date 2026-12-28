"""Exercise voice history, real tool loops, task routing and call lifecycle."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from phone_call_under_test import call as call_module
from phone_call_under_test.bridge import ENDED_KEY, TASK_KEY, ReplyToCallTool
from phone_call_under_test.config import CallSettings, TaskSettings
from phone_call_under_test.history import complete_write, summarize

from core.agent.tool import ToolSet
from core.chat.message_elements import Record, Text
from core.chat.message_utils import KiraIMMessage, MessageChain
from core.chat.session import User
from core.prompt_manager import Prompt
from core.provider import LLMRequest, LLMResponse, LLMStreamChunk

pytestmark = pytest.mark.anyio


class Socket:
    def __init__(self, owner="admin"):
        self.state = NS(user=owner)
        self.inbox = asyncio.Queue()
        self.frames = []
        self.accept = AsyncMock()
        self.close = AsyncMock()

    async def receive(self):
        return await self.inbox.get()

    async def send_json(self, data):
        self.frames.append(data)

    async def send_bytes(self, data):
        self.frames.append({"type": "chunk", "data": data})

    def control(self, kind, **values):
        self.inbox.put_nowait(
            {"type": "websocket.receive", "text": json.dumps({"type": kind, **values})}
        )


async def until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), 3)


def task_event(call, task_id):
    message = NS(is_notice=True, extra={TASK_KEY: task_id})
    return NS(sid=call.session.sid, session=call.session, messages=[message])


async def test_summary_uses_recent_archive_in_chronological_order_without_writing_memory(
    plugin,
):
    for index, text in enumerate(["older fact", "latest question"]):
        await plugin.ctx.message_history.record_incoming(
            KiraIMMessage(
                str(index),
                "bot",
                MessageChain([Text(text)]),
                index,
                sender=User("user", "Alice"),
            ),
            plugin.test_session.sid,
            "fixture",
        )
    result = await summarize(plugin.ctx, plugin.test_session)
    assert result == "A brief spoken reply"
    request = plugin.test_model.chat.await_args.args[0]
    log = request.messages[-1].content
    assert log.index("older fact") < log.index("latest question")
    assert request.tool_choice == "none"
    assert not (
        await plugin.ctx.session_mgr.get_session(plugin.test_session.sid)
    ).content


async def test_archives_and_memory_have_visible_voice_markers_and_matching_links(call):
    user_id = await call.history.write("user", "spoken words")
    reply_id = await call.history.write("assistant", "spoken reply", source="reply")
    user = await call.ctx.message_history.get_message(user_id)
    reply = await call.ctx.message_history.get_message(reply_id)
    assert user.platform == reply.platform == "phone_call"
    assert user.sender_id == "webui:admin"
    assert "用户在语音通话中说" in user.chain[0].text
    assert "不代表已听到" in reply.chain[0].text
    assert reply.status == "pending"
    for record in (user, reply):
        memory = await call.ctx.message_history.get_linked_memory(record)
        assert memory["_extra"]["call_id"] == call.id
        assert memory["_extra"]["llm_message_id"] == record.llm_message_id
        assert call.id in memory["content"]


async def test_writes_append_without_overwriting_simultaneous_text_chat(call):
    await call.ctx.session_mgr.update_memory(
        call.session.sid, [{"role": "user", "content": "text chat"}]
    )
    await call.history.write("user", "phone input")
    session = await call.ctx.session_mgr.get_session(call.session.sid)
    assert session.content[0][0]["content"] == "text chat"
    assert "phone input" in session.content[1][0]["content"]


async def test_deleted_session_is_not_recreated_by_a_call(call):
    await call.ctx.session_mgr.delete_session(call.session.sid)
    with pytest.raises(ValueError, match="deleted"):
        await call.history.write("user", "input")
    assert await call.ctx.session_mgr.get_session(call.session.sid) is None


async def test_accepted_write_finishes_when_hangup_cancels_its_caller():
    entered = asyncio.Event()
    finish = asyncio.Event()
    saved = []

    async def write():
        entered.set()
        await finish.wait()
        saved.append("saved")

    task = asyncio.create_task(complete_write(write()))
    await entered.wait()
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert saved == ["saved"]


async def test_handoff_is_immediate_deduplicated_and_injects_a_scoped_reply_tool(
    plugin, call
):
    first = json.loads(await plugin.bridge.request(call, "look up the schedule"))
    again = json.loads(await plugin.bridge.request(call, "look up the schedule"))
    assert first["request_id"] == again["request_id"]
    plugin.ctx.publish_notice.assert_awaited_once()
    assert "通话任务交接" in plugin.ctx.publish_notice.await_args.args[1][0].text
    event = task_event(call, first["request_id"])
    request = LLMRequest(
        tool_set=ToolSet(),
        system_prompt=[Prompt("Session environment", name="chat_env")],
    )
    await plugin.inject_call_reply(event, request)
    tool = request.tool_set.get("reply_to_call")
    assert isinstance(tool, ReplyToCallTool)
    await tool.execute(event, first["request_id"], "schedule found", "completed")
    assert "schedule found" in call.results[0]
    with pytest.raises(PermissionError):
        await tool.execute(
            NS(sid="other:dm:user"), first["request_id"], "bad", "completed"
        )
    with pytest.raises(PermissionError):
        await tool.execute(event, "another-task", "bad", "completed")


async def test_call_task_requires_the_selected_adapter_permission(plugin, call):
    capability = plugin.ctx.adapter_mgr.get_adapter("test").get_capability(None)
    capability.is_allowed.return_value = False
    with pytest.raises(PermissionError):
        await plugin.bridge.request(call, "task")
    plugin.ctx.publish_notice.assert_not_awaited()


@pytest.mark.parametrize("position", ["latest_user", "system"])
async def test_call_tasks_follow_chat_environment_position_without_changing_history(
    plugin, call, position
):
    environment = Prompt(
        "Environment: {{ chat_env.session_title }}",
        name="chat_env",
        source="system",
        render_template=True,
        chat_env={"session_title": "Original session"},
    )

    def make_request():
        return LLMRequest(
            messages=[{"role": "user", "content": "earlier message"}],
            tool_set=ToolSet(),
            system_prompt=[Prompt("Static instructions", name="role"), environment],
            user_prompt=[Prompt("current message")],
        )

    baseline = make_request()
    baseline.assemble_prompt(position)
    request_id = json.loads(
        await plugin.bridge.request(call, "Look up {{ literal_task_text }}")
    )["request_id"]
    event = task_event(call, request_id)
    for status in ("pending", "progress"):
        if status == "progress":
            await plugin.bridge.reply(call.session.sid, request_id, "Working", status)
        request = make_request()
        await plugin.inject_call_reply(event, request)
        request.assemble_prompt(position)
        target = (
            request.messages[-1] if position == "latest_user" else request.messages[0]
        )
        assert "Environment: Original session" in target.content
        assert target.content.index("Original session") < target.content.index(
            request_id
        )
        assert "Look up {{ literal_task_text }}" in target.content
        assert f'"status": "{status}"' in target.content
        assert request.messages[1].content == "earlier message"
        assert "".join(p.to_string() for p in request.user_prompt if p.persist) == (
            "current message\n"
        )
        if position == "latest_user":
            assert request.messages[0].content == baseline.messages[0].content
            assert target.content.index(request_id) < target.content.index(
                "</system_reminder>"
            )
        else:
            assert request_id not in request.messages[-1].content
    assert environment.content == "Environment: {{ chat_env.session_title }}"
    assert environment.render_template


@pytest.mark.parametrize("status", ["pending", "progress", "needs_input"])
async def test_hangup_hands_unfinished_tasks_back_to_original_session_once(
    plugin, call, status
):
    request = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    if status != "pending":
        await plugin.bridge.reply(call.session.sid, request, "update", status)
    previous_results = list(call.results)
    previous_records = await call.ctx.message_history.list_messages(call.session.sid)
    await call.close()
    await call.close()
    from phone_call_under_test.call import CallSession

    new_call = CallSession(plugin, call.session, "admin")
    plugin.calls[new_call.id] = new_call
    assert plugin.ctx.publish_notice.await_count == 2
    target, chain = plugin.ctx.publish_notice.await_args.args
    assert target.sid == call.session.sid
    assert "通话已结束 / Voice call ended" in chain[0].text
    assert "normal chat replies, not reply_to_call" in chain[0].text
    assert request in chain[0].text
    assert f'"status": "{status}"' in chain[0].text
    assert plugin.ctx.publish_notice.await_args.kwargs["extra"] == {ENDED_KEY: call.id}
    assert plugin.bridge.tasks[request].status == "handed_off"
    assert request not in plugin.bridge.timeouts
    assert not plugin.bridge.pending_requests(call.session.sid)
    late = await plugin.bridge.reply(
        call.session.sid, request, "late result", "completed"
    )
    assert "using normal chat replies" in late
    assert list(call.results) == previous_results and not new_call.results
    records = await call.ctx.message_history.list_messages(call.session.sid)
    assert len(records.messages) == len(previous_records.messages)
    original_event = task_event(call, request)
    next_request = LLMRequest(
        tool_set=ToolSet(), system_prompt=[Prompt("Environment", name="chat_env")]
    )
    await plugin.inject_call_reply(original_event, next_request)
    assert next_request.tool_set.get("reply_to_call") is None
    await plugin.finish_call_tasks(original_event, None)
    actions = [MessageChain([Text("report in this session")])]
    await plugin.route_call_output(original_event, actions)
    assert len(actions) == 1
    assert plugin.bridge.tasks[request].status == "handed_off"
    notice_event = NS(
        message=NS(is_notice=True, extra={ENDED_KEY: call.id}),
        session=call.session,
        trigger=Mock(),
    )
    await plugin.trigger_call_task(notice_event)
    notice_event.trigger.assert_called_once_with(force=True)
    notice_event.trigger.reset_mock()
    notice_event.session = NS(sid="other:dm:user")
    await plugin.trigger_call_task(notice_event)
    notice_event.trigger.assert_not_called()


@pytest.mark.parametrize("status", [None, "completed", "failed"])
async def test_hangup_without_unfinished_tasks_does_not_publish_notice(
    plugin, call, status
):
    if status:
        request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
        await plugin.bridge.reply(call.session.sid, request_id, "result", status)
    notice_count = plugin.ctx.publish_notice.await_count
    await call.close()
    await call.close()
    assert plugin.ctx.publish_notice.await_count == notice_count


async def test_disconnect_keeps_task_in_call_until_reconnect_window_expires(
    plugin, call
):
    from phone_call_under_test.config import TimeoutSettings

    request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    call.settings = plugin.settings.model_copy(
        update={"timeouts": TimeoutSettings(reconnect=0)}
    )
    call.detach()
    assert call.active
    assert plugin.ctx.publish_notice.await_count == 1
    await asyncio.wait_for(call.disconnect_timer, 3)
    assert not call.active
    assert plugin.bridge.tasks[request_id].status == "handed_off"
    assert plugin.ctx.publish_notice.await_count == 2


async def test_hangup_notice_failure_can_be_retried_without_restarting_tasks(
    plugin, call
):
    request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    plugin.ctx.publish_notice.side_effect = OSError("notice queue unavailable")
    with pytest.raises(OSError, match="notice queue unavailable"):
        await call.close()
    assert plugin.bridge.tasks[request_id].status == "pending"
    plugin.ctx.publish_notice.side_effect = None
    await call.close()
    assert plugin.bridge.tasks[request_id].status == "handed_off"
    assert plugin.ctx.publish_notice.await_count == 3
    assert plugin.ctx.publish_notice.call_args_list[0].kwargs["extra"] == {
        TASK_KEY: request_id
    }
    assert plugin.ctx.publish_notice.call_args_list[-1].kwargs["extra"] == {
        ENDED_KEY: call.id
    }
    records = await call.ctx.message_history.list_messages(call.session.sid)
    assert not records.messages


async def test_hangup_stops_call_result_timeout_after_handing_back_tasks(
    plugin, call, monkeypatch
):
    monkeypatch.setattr(plugin.bridge, "settings", TaskSettings(timeout=0.1))
    request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    timer = plugin.bridge.timeouts[request_id]
    await call.close()
    await asyncio.gather(timer, return_exceptions=True)
    assert timer.cancelled()
    assert plugin.bridge.tasks[request_id].status == "handed_off"
    assert not plugin.bridge.timeouts
    assert plugin.ctx.publish_notice.await_count == 2
    assert not call.results


async def test_main_chat_output_suppression_applies_only_to_call_task_turns(
    plugin, call
):
    request = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    event = task_event(call, request)
    explicit_action = object()
    actions = [MessageChain([Text("incidental reply")]), explicit_action]
    await plugin.route_call_output(event, actions)
    assert actions == [explicit_action]
    event.messages.append(NS(is_notice=False, extra=None))
    actions = [MessageChain([Text("normal chat")])]
    await plugin.route_call_output(event, actions)
    assert len(actions) == 1


async def test_unreported_main_turn_gets_an_explicit_failure(plugin, call):
    request = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    await plugin.finish_call_tasks(task_event(call, request), None)
    assert plugin.bridge.tasks[request].status == "failed"
    assert "unconfirmed" in call.results[0]


async def test_background_task_can_reply_in_a_later_main_agent_turn(plugin, call):
    request_id = json.loads(await plugin.bridge.request(call, "long-running task"))[
        "request_id"
    ]
    await plugin.bridge.reply(
        call.session.sid, request_id, "Work started in the background", "progress"
    )
    await plugin.finish_call_tasks(task_event(call, request_id), None)
    assert plugin.bridge.tasks[request_id].status == "progress"
    later_event = NS(
        sid=call.session.sid,
        session=call.session,
        messages=[NS(is_notice=True, extra=None)],
    )
    request = LLMRequest(
        tool_set=ToolSet(),
        system_prompt=[Prompt("Session environment", name="chat_env")],
    )
    await plugin.inject_call_reply(later_event, request)
    tool = request.tool_set.get("reply_to_call")
    await tool.execute(later_event, request_id, "Background work finished", "completed")
    assert plugin.bridge.tasks[request_id].status == "completed"
    assert len(call.results) == 2


@pytest.mark.parametrize("status", ["completed", "needs_input", "failed"])
async def test_terminal_reply_survives_exhausted_progress_budget(plugin, call, status):
    request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    for index in range(16):
        await plugin.bridge.reply(
            call.session.sid, request_id, f"progress {index}", "progress"
        )
    with pytest.raises(ValueError, match="budget"):
        await plugin.bridge.reply(
            call.session.sid, request_id, "extra progress", "progress"
        )
    await plugin.bridge.reply(call.session.sid, request_id, "final result", status)
    await plugin.bridge.reply(call.session.sid, request_id, "final result", status)
    assert plugin.bridge.tasks[request_id].status == status
    assert not plugin.bridge.pending_requests(call.session.sid)
    assert request_id not in plugin.bridge.timeouts
    assert len(call.results) == 17
    records = await call.ctx.message_history.list_messages(call.session.sid)
    assert len(records.messages) == 17
    assert "final result" in records.messages[0].chain[0].text


@pytest.mark.parametrize("finalizer", ["timeout", "shutdown"])
async def test_cleanup_can_finalize_after_exhausted_progress_budget(
    plugin, call, monkeypatch, finalizer
):
    request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    for index in range(16):
        await plugin.bridge.reply(
            call.session.sid, request_id, f"progress {index}", "progress"
        )
    if finalizer == "timeout":
        timer = plugin.bridge.timeouts.pop(request_id)
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)
        monkeypatch.setattr(plugin.bridge, "settings", TaskSettings(timeout=0.1))
        await plugin.bridge._timeout(plugin.bridge.tasks[request_id])
    else:
        await plugin.bridge.shutdown()
    assert plugin.bridge.tasks[request_id].status == "failed"
    assert not plugin.bridge.pending_requests(call.session.sid)
    assert not plugin.bridge.timeouts
    assert len(call.results) == 17
    records = await call.ctx.message_history.list_messages(call.session.sid)
    assert "unconfirmed" in records.messages[0].chain[0].text


async def test_interrupt_cancels_stream_and_accepts_next_utterance(plugin, call):
    socket = Socket()
    cancelled = asyncio.Event()

    async def chat(request):
        yield LLMStreamChunk(delta_text="第一句。")
        await asyncio.Event().wait()

    async def synthesize(text):
        try:
            yield b"first"
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    call.settings = CallSettings(history={"enabled": False})
    plugin.test_model.chat_stream = chat
    plugin.test_model.text_to_speech_stream = synthesize
    await call.attach(socket)
    await until(lambda: call.ready)
    call.results.append("result")
    call.set_availability(True, listening=True)
    await until(lambda: any(f["type"] == "chunk" for f in socket.frames))
    await asyncio.wait_for(call.interrupt(), 2)
    assert cancelled.is_set()
    assert call.active and not call.busy and not call.worker.done()
    assert socket.frames[-1] == {"type": "interrupted"}
    assert not any(f["type"] == "error" for f in socket.frames)
    call._turn = AsyncMock()
    call.submit_audio(b"next", "audio/webm", "next")
    await until(lambda: call._turn.await_count == 1)
    call._turn.assert_awaited_once_with("audio", (b"next", "audio/webm"))


async def test_streams_before_either_model_finishes_and_commits_one_reply(plugin, call):
    socket = call.ws = Socket()
    first_sent = asyncio.Event()
    release = asyncio.Event()
    spoken = []

    async def chat(request):
        yield LLMStreamChunk(delta_reasoning="private")
        yield LLMStreamChunk(delta_text="第一句。")
        await first_sent.wait()
        yield LLMStreamChunk(delta_text="Second sentence", is_final=True)
        release.set()

    async def synthesize(text):
        spoken.append(text)
        yield b"first"
        assert socket.frames[-1] == {"type": "chunk", "data": b"first"}
        first_sent.set()
        await release.wait()
        yield b"second"

    plugin.test_model.chat_stream = chat
    plugin.test_model.text_to_speech_stream = synthesize
    await asyncio.wait_for(call._turn("silence", None), 3)
    assert spoken == ["第一句。", "Second sentence"]
    assert [f["data"] for f in socket.frames if f["type"] == "chunk"] == [
        b"first",
        b"second",
    ] * 2
    assert [f["delta"] for f in socket.frames if f["type"] == "caption"] == spoken
    assert len(call.playbacks) == 1
    assert socket.frames[-1] == {"type": "reply_end", "id": next(iter(call.playbacks))}
    records = await call.ctx.message_history.list_messages(call.session.sid)
    assert len(records.messages) == 1
    assert "".join(spoken) in records.messages[0].chain[0].text
    assert call.turns[-1][0].role == "user"


async def test_reconnect_mid_sentence_continues_without_replaying_header(
    plugin, call, monkeypatch
):
    first, resumed = Socket(), Socket()
    ready = asyncio.Event()
    release = asyncio.Event()

    async def synthesize(text):
        yield b"header"
        ready.set()
        await release.wait()
        yield b"samples"

    plugin.test_model.text_to_speech_stream = synthesize
    monkeypatch.setattr(call_module, "summarize", AsyncMock(return_value="facts"))
    await call.attach(first)
    await until(lambda: call.ready)
    call.results.append("Done")
    call.set_availability(True)
    await asyncio.wait_for(ready.wait(), 3)
    call.detach()
    release.set()
    await until(lambda: not call.busy)
    await call.attach(resumed)
    assert [f["data"] for f in first.frames if f["type"] == "chunk"] == [b"header"]
    assert [f["data"] for f in resumed.frames if f["type"] == "chunk"] == [b"samples"]
    assert [f["type"] for f in resumed.frames].count("reply_end") == 1


async def test_interrupt_during_thinking_preserves_queued_result(call):
    call.settings = CallSettings(history={"enabled": False})
    call._turn = AsyncMock()
    socket = Socket()
    sending = asyncio.Event()
    release = asyncio.Event()

    async def send(frame):
        if frame.get("state") == "thinking":
            sending.set()
            await release.wait()
        socket.frames.append(frame)

    socket.send_json = send
    await call.attach(socket)
    await until(lambda: call.ready)
    call.results.extend(["first", "second"])
    call.set_availability(True)
    await asyncio.wait_for(sending.wait(), 2)
    interrupt = asyncio.create_task(call.interrupt())
    await until(lambda: call.interrupting)
    release.set()
    await asyncio.wait_for(interrupt, 2)
    call._turn.assert_not_awaited()
    assert list(call.results) == ["first", "second"]
    call.set_availability(True)
    await until(lambda: call._turn.await_count == 1)
    call._turn.assert_awaited_once_with("result", "first")
    assert list(call.results) == ["second"]


@pytest.mark.parametrize("action", ["interrupt", "ended", "muted", "error", "stopped"])
async def test_speech_gates_delegation(plugin, call, action):
    call.settings = CallSettings(history={"enabled": False})
    plugin.test_model.chat.side_effect = [
        LLMResponse(
            "Let me check.",
            tool_calls=[
                {
                    "id": "check",
                    "function": {
                        "name": "request_main_agent",
                        "arguments": json.dumps({"task": "check calendar"}),
                    },
                }
            ],
        ),
        LLMResponse("Request sent."),
    ]

    async def speak(text):
        yield b"data"

    plugin.test_model.text_to_speech_stream = speak
    socket = Socket()
    await call.attach(socket)
    await until(lambda: call.ready)
    call.results.append("result")
    call.set_availability(True)
    await until(lambda: bool(call.playback_waiters))
    record_id = next(iter(call.playback_waiters))
    assert not plugin.bridge.tasks
    assert plugin.test_model.chat.await_count == 1
    if action == "interrupt":
        await asyncio.wait_for(call.interrupt(), 2)
    else:
        await call.finish_playback(record_id, action)
    await until(lambda: not call.busy)
    assert call.active and not call.playback_waiters
    assert not any(f["type"] == "error" for f in socket.frames)
    dispatched = action in {"ended", "muted"}
    assert len(plugin.bridge.tasks) == int(dispatched)
    assert plugin.test_model.chat.await_count == (2 if dispatched else 1)
    assert [
        f["text"]
        for f in socket.frames
        if f["type"] == "transcript" and f["role"] == "assistant"
    ] == (["Let me check.", "Request sent."] if dispatched else ["Let me check."])


@pytest.mark.parametrize("during_stream", [True, False])
async def test_interrupt_goodbye_cancels_hangup(plugin, call, during_stream):
    call.settings = CallSettings(history={"enabled": False})
    plugin.test_model.chat.return_value = LLMResponse(
        "Bye.",
        tool_calls=[{"id": "end", "function": {"name": "end_call", "arguments": "{}"}}],
    )

    async def speak(text):
        yield b"bye"
        if during_stream:
            await asyncio.Event().wait()

    plugin.test_model.text_to_speech_stream = speak
    socket = Socket()
    await call.attach(socket)
    await until(lambda: call.ready)
    call.results.append("done")
    call.set_availability(True)
    boundary = "chunk" if during_stream else "reply_end"
    await until(lambda: any(f["type"] == boundary for f in socket.frames))
    assert not call.end_requested
    await asyncio.wait_for(call.interrupt(), 2)
    assert call.active and not call.end_requested and not call.busy
    assert not call.playbacks and not call.playback_waiters
    assert not any(f["type"] in {"ended", "error"} for f in socket.frames)
    call._turn = AsyncMock()
    call.submit_audio(b"wait", "audio/webm", "wait")
    await until(lambda: call._turn.await_count == 1)


async def test_late_end_call_preserves_provisional_audio_and_caption(plugin, call):
    socket = call.ws = Socket()
    streaming = asyncio.Event()
    closed = asyncio.Event()

    async def chat(request):
        yield LLMStreamChunk(delta_text="Goodbye! ")
        await streaming.wait()
        yield LLMStreamChunk(
            tool_calls_delta=[
                {"id": "end", "function": {"name": "end_call", "arguments": "{}"}}
            ],
            is_final=True,
        )

    async def synthesize(text):
        try:
            yield b"part"
            streaming.set()
            yield b"tail"
        finally:
            closed.set()

    plugin.test_model.chat_stream = chat
    plugin.test_model.text_to_speech_stream = synthesize
    turn = asyncio.create_task(call._turn("silence", None))
    await until(lambda: socket.frames and socket.frames[-1]["type"] == "reply_end")
    record_id = socket.frames[-1]["id"]
    assert closed.is_set() and not call.end_requested
    assert record_id in call.playbacks
    await call.finish_playback(record_id, "ended")
    await asyncio.wait_for(turn, 3)
    assert call.end_requested and not call.playbacks
    assert not any(f["type"] == "discard" for f in socket.frames)
    assert (
        "Goodbye!"
        in (await call.ctx.message_history.get_message(record_id)).chain[0].text
    )


async def test_stream_failure_marks_reply_failed(plugin, call):
    socket = call.ws = Socket()

    async def synthesize(text):
        yield b"partial"
        raise RuntimeError("speech interrupted")

    plugin.test_model.text_to_speech_stream = synthesize
    with pytest.raises(RuntimeError, match="speech interrupted"):
        await call._turn("silence", None)
    assert socket.frames[-1] == {"type": "discard"}
    assert not call.playbacks
    records = await call.ctx.message_history.list_messages(call.session.sid)
    assert records.messages[0].status == "failed"


async def test_real_voice_tool_loop_delegates_without_waiting_for_main_agent(
    plugin, call, monkeypatch
):
    monkeypatch.setattr(
        call_module, "speech_to_text", AsyncMock(return_value="check my schedule")
    )
    monkeypatch.setattr(
        plugin.test_model,
        "text_to_speech",
        AsyncMock(return_value=Record("data:audio/mpeg;base64,Zml4dHVyZQ==")),
    )
    plugin.test_model.chat.side_effect = [
        LLMResponse(
            "",
            tool_calls=[
                {
                    "id": "tool-1",
                    "function": {
                        "name": "request_main_agent",
                        "arguments": json.dumps({"task": "check the schedule"}),
                    },
                }
            ],
        ),
        LLMResponse("I'll check that for you."),
    ]
    socket = Socket()
    call.ws = socket
    call.ready = True
    await call._turn("audio", (b"fixture", "audio/mp4"))
    assert plugin.ctx.publish_notice.await_count == 1
    assert plugin.test_model.chat.await_count == 2
    assert len(plugin.bridge.tasks) == 1
    assert next(iter(plugin.bridge.tasks.values())).status == "pending"
    audio = next(frame for frame in socket.frames if frame["type"] == "reply_end")
    assert audio["id"] in call.playbacks
    records = await call.ctx.message_history.list_messages(call.session.sid)
    assert len(records.messages) == 2
    await call.finish_playback(audio["id"], "ended")
    assert (await call.ctx.message_history.get_message(audio["id"])).status == "sent"
    assert "audio/mp4" in call_module.speech_to_text.await_args.kwargs["record"].record


async def test_dialing_waits_for_summary_and_hangup_cancels_preparation(
    plugin, monkeypatch
):
    summarizing = asyncio.Event()
    blocked = asyncio.Event()

    async def summary(*_, **_kwargs):
        summarizing.set()
        await blocked.wait()

    monkeypatch.setattr(call_module, "summarize", summary)
    socket = Socket()
    socket.control("start", session_id=plugin.test_session.sid)
    transport = asyncio.create_task(plugin.ws_call(socket))
    await summarizing.wait()
    assert any(frame["type"] == "bound" for frame in socket.frames)
    assert not any(frame["type"] == "ready" for frame in socket.frames)
    socket.control("hangup")
    await asyncio.wait_for(transport, 3)
    call = next(iter(plugin.calls.values()))
    assert not call.active and call.worker.done()


@pytest.mark.parametrize(
    ("kind", "tasks_enabled"),
    [
        ("audio", True),
        ("audio", False),
        ("result", True),
        ("result", False),
        ("silence", True),
        ("silence", False),
    ],
)
async def test_ai_end_call_stops_the_real_tool_loop_and_hands_back_tasks(
    plugin, call, monkeypatch, kind, tasks_enabled
):
    call.settings = CallSettings(
        history={"enabled": False},
        tasks={"enabled": tasks_enabled},
        silence={"timeout": 0.1},
    )
    monkeypatch.setattr(
        call_module, "speech_to_text", AsyncMock(return_value="Goodbye, hang up now")
    )
    tts = AsyncMock()
    monkeypatch.setattr(plugin.test_model, "text_to_speech", tts)
    request_id = None
    if tasks_enabled:
        request_id = json.loads(await plugin.bridge.request(call, "finish my report"))[
            "request_id"
        ]
    plugin.test_model.chat.return_value = LLMResponse(
        "",
        tool_calls=[
            {"id": "end", "function": {"name": "end_call", "arguments": "{}"}},
            {
                "id": "must-not-run",
                "function": {
                    "name": "request_main_agent",
                    "arguments": json.dumps({"task": "must not execute after hangup"}),
                },
            },
        ],
    )
    socket = Socket()
    await call.attach(socket)
    await until(lambda: call.ready)
    if kind == "audio":
        call.submit_audio(b"goodbye", "audio/webm", "goodbye")
    elif kind == "result":
        call.results.append("All requested work is done; the caller said goodbye.")
        call.set_availability(True)
    else:
        call.set_availability(True, listening=True)
    await asyncio.wait_for(call.worker, 3)

    assert call.end_requested and not call.active and not call.listening
    assert call.closed_at > 0 and call.disconnect_timer is None
    assert socket.frames[-1] == {"type": "ended"}
    assert not any(frame["type"] in {"clip", "error"} for frame in socket.frames)
    socket.close.assert_awaited_once_with(code=1000)
    plugin.test_model.chat.assert_awaited_once()
    request = plugin.test_model.chat.await_args.args[0]
    assert request.tool_choice == "auto"
    assert any(tool["function"]["name"] == "end_call" for tool in request.tools)
    assert request.tool_set.get("end_call") is not None
    assert bool(request.tool_set.get("request_main_agent")) == (
        tasks_enabled and kind != "silence"
    )
    tts.assert_not_awaited()
    assert len(plugin.bridge.tasks) == int(tasks_enabled)
    if request_id:
        assert plugin.bridge.tasks[request_id].status == "handed_off"
        assert request_id not in plugin.bridge.timeouts
        assert plugin.ctx.publish_notice.await_count == 2
        await call.close()
        assert plugin.ctx.publish_notice.await_count == 2
    else:
        plugin.ctx.publish_notice.assert_not_awaited()
    records = await call.ctx.message_history.list_messages(call.session.sid)
    assert len(records.messages) == 2 + int(kind == "audio")


@pytest.mark.parametrize("failure", ["disconnect", "send", "close"])
async def test_ai_end_call_cleans_up_when_the_browser_disconnects_or_socket_fails(
    plugin, call, failure
):
    call.settings = CallSettings(history={"enabled": False})
    request_id = json.loads(await plugin.bridge.request(call, "finish my report"))[
        "request_id"
    ]
    socket = Socket()

    async def end_call(_request):
        if failure == "disconnect":
            call.detach()
        elif failure == "send":
            socket.send_json = AsyncMock(side_effect=OSError("connection lost"))
        else:
            socket.close.side_effect = OSError("connection lost")
        return LLMResponse(
            "",
            tool_calls=[
                {"id": "end", "function": {"name": "end_call", "arguments": "{}"}}
            ],
        )

    plugin.test_model.chat.side_effect = end_call
    await call.attach(socket)
    await until(lambda: call.ready)
    call.results.append("The caller asked to hang up after this update.")
    call.set_availability(True)
    await asyncio.wait_for(call.worker, 3)
    assert not call.active and call.disconnect_timer is None
    assert plugin.bridge.tasks[request_id].status == "handed_off"
    assert request_id not in plugin.bridge.timeouts
    assert plugin.ctx.publish_notice.await_count == 2
    resumed = Socket()
    resumed.control("start", call_id=call.id)
    await plugin.ws_call(resumed)
    assert resumed.frames[-1]["fatal"] is True
    assert "cannot be resumed" in resumed.frames[-1]["message"]


async def test_ai_end_call_over_websocket_finishes_unconfirmed_playback(
    plugin, monkeypatch
):
    plugin.settings = CallSettings(history={"enabled": False})
    monkeypatch.setattr(
        call_module, "speech_to_text", AsyncMock(return_value="Please hang up")
    )
    tts = AsyncMock()
    monkeypatch.setattr(plugin.test_model, "text_to_speech", tts)
    plugin.test_model.chat.return_value = LLMResponse(
        "",
        tool_calls=[{"id": "end", "function": {"name": "end_call", "arguments": "{}"}}],
    )
    socket = Socket()
    socket.close.side_effect = lambda **_: socket.inbox.put_nowait(
        {"type": "websocket.disconnect", "code": 1000}
    )
    socket.control("start", session_id=plugin.test_session.sid)
    transport = asyncio.create_task(plugin.ws_call(socket))
    try:
        await until(lambda: any(f["type"] == "ready" for f in socket.frames))
        call = next(iter(plugin.calls.values()))
        record_id = await call.history.write(
            "assistant", "An unconfirmed earlier reply"
        )
        call.playbacks.add(record_id)
        socket.inbox.put_nowait({"type": "websocket.receive", "bytes": b"goodbye"})
        socket.control("audio_end", mime="audio/webm", utterance_id="goodbye")
        await asyncio.wait_for(transport, 3)
        await asyncio.wait_for(call.worker, 3)
        assert not call.active and call.ws is None and not call.playbacks
        assert call.disconnect_timer is None
        assert socket.frames[-1] == {"type": "ended"}
        record = await call.ctx.message_history.get_message(record_id)
        assert record.status == "unknown"
        tts.assert_not_awaited()
    finally:
        transport.cancel()
        await asyncio.gather(transport, return_exceptions=True)


async def test_results_wait_for_speech_or_playback_to_finish(call, monkeypatch):
    monkeypatch.setattr(
        call_module, "summarize", AsyncMock(return_value="recent facts")
    )
    call._turn = AsyncMock()
    await call.attach(Socket())
    await until(lambda: call.ready)
    call.results.append("a task result")
    call.wake.set()
    await asyncio.sleep(0)
    assert call._turn.await_count == 0
    call.available = True
    call.wake.set()
    await until(lambda: call._turn.await_count == 1)
    assert call._turn.await_args.args == ("result", "a task result")


async def test_silence_over_websocket_generates_only_an_assistant_reply(
    plugin, monkeypatch
):
    plugin.settings = CallSettings(history={"enabled": False}, silence={"timeout": 0.1})
    stt = AsyncMock()
    monkeypatch.setattr(call_module, "speech_to_text", stt)
    monkeypatch.setattr(
        plugin.test_model,
        "text_to_speech",
        AsyncMock(return_value=Record("data:audio/mpeg;base64,Zml4dHVyZQ==")),
    )
    socket = Socket()
    socket.control("start", session_id=plugin.test_session.sid)
    transport = asyncio.create_task(plugin.ws_call(socket))
    try:
        await until(lambda: any(f["type"] == "ready" for f in socket.frames))
        socket.control("availability", available=True, listening=True)
        await until(lambda: any(f["type"] == "reply_end" for f in socket.frames))
        stt.assert_not_awaited()
        plugin.ctx.publish_notice.assert_not_awaited()
        plugin.test_model.chat.assert_awaited_once()
        request = plugin.test_model.chat.await_args.args[0]
        user_message = next(m for m in request.messages if m.role == "user")
        assert "Internal silence timer, not caller speech" in user_message.content
        assert request.tool_set.get("request_main_agent") is None
        assert "Fixture persona" in request.messages[0].content
        records = await plugin.ctx.message_history.list_messages(
            plugin.test_session.sid
        )
        assert len(records.messages) == 2
        session = await plugin.ctx.session_mgr.get_session(plugin.test_session.sid)
        assert len(session.content) == 2
        assert session.content[0][0]["_extra"]["kind"] == "call_start"
        assert session.content[1][0]["role"] == "assistant"
        assert "Internal silence timer" not in session.content[1][0]["content"]
        audio = next(f for f in socket.frames if f["type"] == "reply_end")
        record = await plugin.ctx.message_history.get_message(audio["id"])
        assert "A brief spoken reply" in record.chain[0].text
        assert record.status == "pending"
        socket.control("playback_done", id=audio["id"], status="ended")
        await until(lambda: not next(iter(plugin.calls.values())).playbacks)
        assert (
            await plugin.ctx.message_history.get_message(audio["id"])
        ).status == "sent"
    finally:
        socket.control("hangup")
        await asyncio.wait_for(transport, 3)


@pytest.mark.parametrize("state", ["disabled", "muted", "speaking", "disconnected"])
async def test_silence_does_not_trigger_when_not_listening(call, state):
    call.settings = CallSettings(
        history={"enabled": False},
        silence={"timeout": 0.1, "enabled": state != "disabled"},
    )
    call._turn = AsyncMock()
    await call.attach(Socket())
    await until(lambda: call.ready)
    call.set_availability(True, listening=True)
    if state == "muted":
        call.set_availability(True, listening=False)
    elif state == "speaking":
        call.set_availability(False)
    elif state == "disconnected":
        call.detach()
    await asyncio.sleep(0.15)
    call._turn.assert_not_awaited()
    assert call.silence_prompts == 0


async def test_silence_limit_survives_task_results_and_reconnect_until_caller_speaks(
    call,
):
    call.settings = CallSettings(
        history={"enabled": False}, silence={"timeout": 0.1, "max_prompts": 2}
    )
    call._turn = AsyncMock()
    await call.attach(Socket())
    await until(lambda: call.ready)
    for count in (1, 2):
        call.set_availability(True, listening=True)
        await until(
            lambda count=count: call._turn.await_count == count and not call.busy
        )
        assert call._turn.await_args.args == ("silence", None)
    call.results.append("A task result")
    call.set_availability(True, listening=True)
    await until(lambda: call._turn.await_count == 3 and not call.busy)
    assert call._turn.await_args.args == ("result", "A task result")
    call.detach()
    await call.attach(Socket())
    call.set_availability(True, listening=True)
    await asyncio.sleep(0.15)
    assert call._turn.await_count == 3
    call.submit_audio(b"caller speech", "audio/webm", "speech-after-silence")
    await until(lambda: call._turn.await_count == 4 and not call.busy)
    assert call._turn.await_args.args[0] == "audio"
    call.set_availability(True, listening=True)
    await until(lambda: call._turn.await_count == 5 and not call.busy)
    assert call._turn.await_args.args == ("silence", None)
    assert call.silence_prompts == 1


async def test_silence_timer_restarts_after_activity_and_duplicate_availability_keeps_time(
    call,
):
    call.settings = CallSettings(history={"enabled": False}, silence={"timeout": 0.1})
    call._turn = AsyncMock()
    await call.attach(Socket())
    await until(lambda: call.ready)
    call.set_availability(True, listening=True)
    started = call.silence_started
    call.set_availability(True, listening=True)
    assert call.silence_started == started
    call.set_availability(False)
    assert call.silence_started is None
    await asyncio.sleep(0.15)
    call._turn.assert_not_awaited()
    call.set_availability(True, listening=True)
    assert call.silence_started > started
    await until(lambda: call._turn.await_count == 1 and not call.busy)


async def test_queued_task_results_take_priority_over_an_expired_silence_timer(call):
    call.settings = CallSettings(history={"enabled": False}, silence={"timeout": 0.1})
    call._turn = AsyncMock()
    await call.attach(Socket())
    await until(lambda: call.ready)
    call.set_availability(True, listening=True)
    call.silence_started -= 1
    call.results.append("Prefer the actual result")
    await until(lambda: call._turn.await_count == 1 and not call.busy)
    assert call._turn.await_args.args == ("result", "Prefer the actual result")
    assert call.silence_prompts == 0


async def test_failed_silence_attempt_counts_toward_limit_and_clear_resets_it(call):
    call.settings = CallSettings(history={"enabled": False}, silence={"timeout": 0.1})
    call._turn = AsyncMock(side_effect=RuntimeError("voice model unavailable"))
    socket = Socket()
    await call.attach(socket)
    await until(lambda: call.ready)
    call.set_availability(True, listening=True)
    await until(lambda: call._turn.await_count == 1 and not call.busy)
    assert any(f.get("message") == "voice model unavailable" for f in socket.frames)
    call.set_availability(True, listening=True)
    await asyncio.sleep(0.15)
    call._turn.assert_awaited_once()
    await call.clear()
    assert call.silence_prompts == 0 and call.silence_started is None
    call._turn.side_effect = None
    call.set_availability(True, listening=True)
    await until(lambda: call._turn.await_count == 2 and not call.busy)


async def test_hangup_stops_a_pending_silence_timer(call):
    call.settings = CallSettings(history={"enabled": False}, silence={"timeout": 0.1})
    call._turn = AsyncMock()
    await call.attach(Socket())
    await until(lambda: call.ready)
    call.set_availability(True, listening=True)
    await call.close()
    await asyncio.sleep(0.15)
    call._turn.assert_not_awaited()
    assert call.worker.done()


async def test_reconnect_keeps_call_identity_summary_and_context(call, monkeypatch):
    summary = AsyncMock(return_value="recent facts")
    monkeypatch.setattr(call_module, "summarize", summary)
    await call.attach(Socket())
    await until(lambda: call.ready)
    call.turns.append([NS(content="previous call turn")])
    call.detach()
    socket = Socket()
    await call.attach(socket)
    assert socket.frames[0]["call_id"] == call.id
    assert socket.frames[1]["type"] == "ready"
    assert call.turns[0][0].content == "previous call turn"
    summary.assert_awaited_once()


@pytest.mark.parametrize("phase", ["llm", "tts"])
async def test_reconnect_delivers_task_reply_generated_while_disconnected(
    plugin, call, monkeypatch, phase
):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def model_reply(*_):
        if phase == "llm":
            entered.set()
            await release.wait()
        return LLMResponse("Your task is complete.")

    async def speech_reply(*_, **kwargs):
        if phase == "tts":
            entered.set()
            await release.wait()
        return Record("data:audio/mpeg;base64,Zml4dHVyZQ==")

    monkeypatch.setattr(call_module, "summarize", AsyncMock(return_value="facts"))
    tts = AsyncMock(side_effect=speech_reply)
    monkeypatch.setattr(plugin.test_model, "text_to_speech", tts)
    plugin.test_model.chat.side_effect = model_reply
    first = Socket()
    await call.attach(first)
    await until(lambda: call.ready)
    call.results.append("Delegated task completed")
    call.available = True
    call.wake.set()
    await asyncio.wait_for(entered.wait(), 3)
    call.detach()
    release.set()
    await until(lambda: not call.busy)
    assert call.outbox and not call.results
    assert not any(frame["type"] == "reply_end" for frame in first.frames)
    resumed = Socket()
    await call.attach(resumed)
    assert [frame["type"] for frame in resumed.frames[:2]] == ["bound", "ready"]
    transcripts = [
        frame
        for frame in first.frames + resumed.frames
        if frame["type"] == "transcript"
    ]
    assert [frame["text"] for frame in transcripts] == ["Your task is complete."]
    audio = next(frame for frame in resumed.frames if frame["type"] == "reply_end")
    assert {"type": "chunk", "data": b"fixture"} in resumed.frames
    assert resumed.frames[-1] == {"type": "status", "state": "idle"}
    assert not call.outbox
    plugin.test_model.chat.assert_awaited_once()
    tts.assert_awaited_once()
    await call.finish_playback(audio["id"], "ended")
    assert (await call.ctx.message_history.get_message(audio["id"])).status == "sent"
    call.detach()
    again = Socket()
    await call.attach(again)
    assert [frame["type"] for frame in again.frames] == ["bound", "ready"]


async def test_failed_socket_send_is_retried_in_order_on_reattachment(
    call, monkeypatch
):
    monkeypatch.setattr(call_module, "summarize", AsyncMock(return_value="facts"))
    socket = Socket()
    await call.attach(socket)
    await until(lambda: call.ready)
    socket.send_json = AsyncMock(side_effect=OSError("disconnected during send"))
    transcript = {"type": "transcript", "role": "assistant", "text": "result"}
    audio = {
        "type": "audio",
        "id": "clip",
        "data": "Zml4dHVyZQ==",
        "mime": "audio/mpeg",
    }
    await call.send(transcript)
    await call.send(audio)
    assert call.ws is None
    assert list(call.outbox) == [transcript, audio]
    resumed = Socket()
    await call.attach(resumed)
    assert resumed.frames[2:] == [transcript, audio]
    assert not call.outbox
    call.detach()
    await call.send(transcript)
    await call.close()
    assert not call.outbox


async def test_clear_resets_only_the_call_and_keeps_selected_session_records(call):
    await call.history.write("user", "keep this")
    call.ready = True
    call.turns.append([NS(content="call memory")])
    await call.clear()
    assert not call.turns
    assert (await call.ctx.message_history.list_messages(call.session.sid)).messages
    assert (await call.ctx.session_mgr.get_session(call.session.sid)).content


async def test_utterance_retries_are_deduplicated_and_format_is_required(call):
    call.ready = True
    call.submit_audio(b"one", "audio/webm;codecs=opus", "u1")
    call.submit_audio(b"one", "audio/webm;codecs=opus", "u1")
    assert len(call.audio) == 1
    call.audio.clear()
    with pytest.raises(ValueError, match="format"):
        call.submit_audio(b"two", "text/plain", "u2")


async def test_another_webui_user_cannot_resume_a_call(plugin, call):
    socket = Socket(owner="other-user")
    socket.control("start", call_id=call.id)
    await plugin.ws_call(socket)
    assert socket.frames[-1]["fatal"]
    assert call.ws is None


async def test_interrupt_stops_pending_playback_and_ignores_late_receipt(call):
    call.ready = True
    record_id = await call.history.write("assistant", "reply", source="reply")
    call.playbacks.add(record_id)
    await call.interrupt()
    await call.finish_playback(record_id, "ended")
    record = await call.ctx.message_history.get_message(record_id)
    assert record.status == "unknown"
    assert record.error_type == "Playback:stopped"
    assert not call.playbacks


async def test_muted_audio_is_not_marked_as_heard(call):
    record_id = await call.history.write("assistant", "reply", source="reply")
    call.playbacks.add(record_id)
    await call.finish_playback(record_id, "muted")
    record = await call.ctx.message_history.get_message(record_id)
    assert record.status == "unknown"
    assert record.error_type == "Playback:muted"


async def test_question_result_waits_for_a_new_caller_instruction(plugin, call):
    request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    await plugin.bridge.reply(
        call.session.sid, request_id, "Which date?", "needs_input"
    )
    await plugin.finish_call_tasks(task_event(call, request_id), None)
    assert plugin.bridge.tasks[request_id].status == "needs_input"
    assert request_id not in plugin.bridge.timeouts
    assert len(call.results) == 1
    followup = json.loads(
        await plugin.bridge.request(
            call, f"For task {request_id}, the caller said tomorrow"
        )
    )
    assert followup["request_id"] != request_id


async def test_late_task_result_does_not_restore_a_deleted_session(plugin, call):
    request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    await call.ctx.session_mgr.delete_session(call.session.sid)
    result = await plugin.bridge.reply(
        call.session.sid, request_id, "late result", "completed"
    )
    assert "could not be saved" in result
    assert plugin.bridge.tasks[request_id].status == "failed"
    assert not call.active
    assert not call.results
    assert await call.ctx.session_mgr.get_session(call.session.sid) is None
    assert not (await call.ctx.message_history.list_messages(call.session.sid)).messages


async def test_missing_task_result_expires_without_claiming_action_failure(
    plugin, call, monkeypatch
):
    monkeypatch.setattr(plugin.bridge, "settings", TaskSettings(timeout=0.1))
    request_id = json.loads(await plugin.bridge.request(call, "task"))["request_id"]
    await until(lambda: plugin.bridge.tasks[request_id].status == "failed")
    assert "Work may still be running" in call.results[0]
    assert request_id not in plugin.bridge.timeouts


@pytest.mark.parametrize("hangup", [False, "before", "during"])
async def test_real_main_workflow_executes_reply_tool_and_preserves_session_memory(
    plugin, call, monkeypatch, hangup
):
    from core.chat.message_utils import KiraMessageBatchEvent
    from core.plugin.handlers import (
        EventHandler,
        EventType,
        Priority,
        event_handler_reg,
    )
    from core.workflow.src.im.workflow import DefaultIMWorkflow
    from tests.im_workflow_helpers import make_workflow_context

    request_id = json.loads(await plugin.bridge.request(call, "check the schedule"))[
        "request_id"
    ]
    if hangup == "before":
        await call.close()
    handoff = plugin.ctx.publish_notice.await_args
    event = KiraMessageBatchEvent(
        supported_elements=["text"],
        timestamp=1,
        adapter=NS(name="test", platform="fixture"),
        session=call.session,
        messages=[
            KiraIMMessage(
                message_id="system_message",
                self_id="bot",
                timestamp=1,
                chain=handoff.args[1],
                sender=User("system"),
                is_notice=True,
                extra=handoff.kwargs["extra"],
            )
        ],
    )
    hooks = {
        EventType.ON_LLM_REQUEST: plugin.inject_call_reply,
        EventType.AFTER_XML_PARSE: plugin.route_call_output,
        EventType.ON_FINAL_RESULT: plugin.finish_call_tasks,
    }
    monkeypatch.setattr(
        event_handler_reg,
        "get_handlers",
        lambda event_type: (
            [EventHandler(event_type, Priority.MEDIUM, hooks[event_type])]
            if event_type in hooks
            else []
        ),
    )
    responses = iter(
        [
            LLMResponse(
                "",
                tool_calls=[
                    {
                        "id": "reply-tool",
                        "function": {
                            "name": "reply_to_call",
                            "arguments": json.dumps(
                                {
                                    "request_id": request_id,
                                    "message": "Your meeting is at 10.",
                                    "status": "completed",
                                }
                            ),
                        },
                    }
                ],
            ),
            LLMResponse("<msg><text>incidental platform reply</text></msg>"),
        ]
    )
    started = asyncio.Event()
    finish = asyncio.Event()

    if hangup == "before":
        responses = iter(
            [LLMResponse("<msg><text>Your meeting is at 10.</text></msg>")]
        )

    async def chat(_request):
        if hangup == "before":
            assert _request.tool_set.get("reply_to_call") is None
        started.set()
        await finish.wait()
        return next(responses)

    plugin.test_model.chat.side_effect = chat
    config = NS(
        get_config=lambda key, default=None: {
            "bot_config.agent.max_tool_loop": 2,
            "bot_config.bot.min_message_delay": 0,
            "bot_config.bot.max_message_delay": 0,
        }.get(key, default)
    )
    services = make_workflow_context(
        config=config,
        session_manager=plugin.ctx.session_mgr,
        message_history=plugin.ctx.message_history,
        provider_mgr=NS(get_default_llm=lambda session=None: plugin.test_model),
        prompt_manager=NS(
            get_agent_prompt=AsyncMock(
                return_value=[Prompt("Session environment", name="chat_env")]
            )
        ),
        tool_manager=NS(build_tool_set=ToolSet),
        skills_manager=NS(skills_info=[]),
        mcp_manager=NS(get_tool_server_map=dict),
        db=NS(add_telemetry_llm_usage=AsyncMock()),
    )
    services.message_delivery.parse_xml = AsyncMock(
        return_value=[MessageChain([Text("Your meeting is at 10.")])]
    )
    services.message_router.send_message_chain = AsyncMock()
    workflow = DefaultIMWorkflow(services)
    running = asyncio.create_task(workflow.handle_batch_event(event))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if hangup == "during":
            await call.close()
            assert not running.done()
        finish.set()
        await asyncio.wait_for(running, 3)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert plugin.bridge.tasks[request_id].status == (
        "handed_off" if hangup else "completed"
    )
    if hangup:
        assert not call.results
        assert plugin.ctx.publish_notice.await_count == 2
        services.message_router.send_message_chain.assert_awaited_once()
        target, chain = services.message_router.send_message_chain.await_args.args
        assert target.sid == call.session.sid
        assert chain[0].text == "Your meeting is at 10."
    else:
        assert "Your meeting is at 10." in call.results[0]
        services.message_router.send_message_chain.assert_not_awaited()
    assert plugin.test_model.chat.await_count == (1 if hangup == "before" else 2)
    session = await plugin.ctx.session_mgr.get_session(call.session.sid)
    content = str(session.content)
    assert ("通话已结束" if hangup == "before" else "通话任务交接") in content
    if not hangup:
        assert "通话任务回传" in content
    assert "reply_to_call" in content


async def test_short_lead_in_and_ordered_lookahead(plugin, call):
    socket = call.ws = Socket()
    second_started = asyncio.Event()
    spoken = []

    async def synthesize(text):
        spoken.append(text)
        if len(spoken) == 1:
            yield b"first"
            await second_started.wait()
            yield b"tail"
        else:
            second_started.set()
            yield b"next"

    plugin.test_model.text_to_speech_stream = synthesize
    speech = call_module.Speech(call)
    await speech.feed("嗯？")
    await asyncio.sleep(0.02)
    assert not spoken
    await speech.feed("怎么啦？我在听呢。")
    await asyncio.wait_for(speech.finish(), 2)
    assert spoken == ["嗯？怎么啦？", "我在听呢。"]
    assert [f["data"] for f in socket.frames if f["type"] == "chunk"] == [
        b"first",
        b"tail",
        b"next",
    ]


@pytest.mark.parametrize("manual", [False, True])
async def test_farewell_waits_for_receipt_and_records_one_lifecycle(
    plugin, call, manual
):
    call.settings = CallSettings(history={"enabled": False})
    plugin.test_model.chat.return_value = LLMResponse(
        "好的，那我挂了哦。",
        tool_calls=[{"id": "end", "function": {"name": "end_call", "arguments": "{}"}}],
    )

    async def synthesize(text):
        assert text == "好的，那我挂了哦。"
        yield b"bye"

    plugin.test_model.text_to_speech_stream = synthesize
    socket = Socket()
    await call.attach(socket)
    await until(lambda: call.ready)
    call.results.append("done")
    call.set_availability(True)
    await until(lambda: any(f["type"] == "reply_end" for f in socket.frames))
    assert call.active and not socket.close.called
    assert not any(f["type"] == "ended" for f in socket.frames)
    call.detach()
    resumed = Socket()
    await call.attach(resumed)
    if manual:
        await asyncio.wait_for(call.close("user"), 2)
    else:
        await call.finish_playback(socket.frames[-1]["id"], "ended")
        await asyncio.wait_for(call.worker, 2)
        assert resumed.frames[-1]["type"] == "ended"
    await call.close()
    session = await call.ctx.session_mgr.get_session(call.session.sid)
    assert [turn[0]["_extra"]["kind"] for turn in session.content] == [
        "call_start",
        "reply",
        "call_end",
    ]
    end = session.content[-1][0]["content"]
    assert ("Caller hung up" if manual else "AI hung up") in end
    assert "Duration:" in end
    await summarize(plugin.ctx, call.session)
    log = plugin.test_model.chat.await_args.args[0].messages[-1].content
    assert "Voice call connected" in log and "Voice call ended" in log
    plugin.ctx.publish_notice.assert_not_awaited()


async def test_short_only_reply_flushes_on_finish(plugin, call):
    socket = call.ws = Socket()

    async def synthesize(text):
        assert text == "嗯？"
        yield b"short"

    plugin.test_model.text_to_speech_stream = synthesize
    speech = call_module.Speech(call)
    await speech.feed("嗯？")
    await speech.finish()
    assert socket.frames[-1]["type"] == "clip_end"


async def test_expired_disconnect_records_once_without_delegation(plugin, call):
    call.settings = CallSettings(history={"enabled": False}, timeouts={"reconnect": 0})
    await call.attach(Socket())
    await until(lambda: call.started_at is not None)
    call.detach()
    await asyncio.wait_for(call.disconnect_timer, 2)
    await call.close()
    records = await plugin.ctx.message_history.list_messages(call.session.sid)
    assert len(records.messages) == 2
    assert all(record.is_notice for record in records.messages)
    assert "Reconnection timed out" in records.messages[0].chain[0].text
    plugin.ctx.publish_notice.assert_not_awaited()


async def test_lookahead_wait_does_not_spend_synthesis_budget(plugin, call):
    call.settings = CallSettings(timeouts={"tts": 0.5})
    socket = call.ws = Socket()
    second_started = asyncio.Event()

    async def synthesize(text):
        if text == "First!":
            await second_started.wait()
            await asyncio.sleep(0.32)
            yield b"first"
        else:
            second_started.set()
            yield b"second"
            await asyncio.sleep(0.32)
            yield b"tail"

    plugin.test_model.text_to_speech_stream = synthesize
    speech = call_module.Speech(call)
    await speech.feed("First! Second!")
    await asyncio.wait_for(speech.finish(), 2)
    assert [f["data"] for f in socket.frames if f["type"] == "chunk"] == [
        b"first",
        b"second",
        b"tail",
    ]


async def test_synthesis_timeout_is_shared_across_chunks(plugin, call):
    call.settings = CallSettings(timeouts={"tts": 0.3})
    socket = call.ws = Socket()

    async def synthesize(text):
        await asyncio.sleep(0.18)
        yield b"first"
        await asyncio.sleep(0.18)
        yield b"late"

    plugin.test_model.text_to_speech_stream = synthesize
    speech = call_module.Speech(call)
    await speech.feed("Hello!")
    with pytest.raises(asyncio.TimeoutError):
        await speech.finish()
    assert [f["data"] for f in socket.frames if f["type"] == "chunk"] == [b"first"]
