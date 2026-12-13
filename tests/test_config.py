"""Exercise configuration through summaries, agent turns and task routing."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from phone_call_under_test import call as call_module
from phone_call_under_test import main as main_module
from phone_call_under_test.call import CallSession
from phone_call_under_test.config import CallSettings
from phone_call_under_test.history import summarize
from pydantic import ValidationError

from core.agent.message import OpenAIMessage
from core.chat.message_elements import Record
from core.config.config_field import build_fields
from core.provider import LLMResponse

pytestmark = pytest.mark.anyio


def configure(plugin, values):
    plugin.settings = CallSettings.model_validate(values)
    plugin.bridge.settings = plugin.settings.tasks
    call = CallSession(plugin, plugin.test_session, "admin")
    plugin.calls[call.id] = call
    return call


def test_schema_builds_with_matching_runtime_defaults_and_bilingual_fields():
    schema = json.loads((Path(__file__).parents[1] / "schema.json").read_text("utf-8"))
    fields = build_fields(schema)
    assert {field.key for field in fields} == set(schema)
    defaults = {}
    for key, section in schema.items():
        defaults[key] = (
            {key: value["default"] for key, value in section["fields"].items()}
            if section["type"] == "section"
            else section["default"]
        )
        for field in [section, *section.get("fields", {}).values()]:
            assert field["name"] and field["hint"]
            assert set(field["locales"]["zh"]) == {"name", "hint"}
            assert all(field["locales"]["zh"].values())
    assert CallSettings.model_validate(defaults) == CallSettings()
    assert (
        CallSettings.model_validate({"system_prompt": "Keep it brief"}).system_prompt
        == "Keep it brief"
    )


@pytest.mark.parametrize(
    "values",
    [
        {"history": {"message_limit": 201}},
        {"history": {"message_limit": True}},
        {"history": {"enabled": "false"}},
        {"history": {"summary_target_chars": 2000, "summary_max_chars": 1000}},
        {"conversation": {"max_turns": 0}},
        {"conversation": {"max_steps": -1}},
        {"tasks": {"max_pending": 5, "max_total": 4}},
        {"tasks": {"max_progress": 0}},
        {"timeouts": {"stt": -1}},
        {"timeouts": {"turn": float("nan")}},
        {"timeouts": {"summary": float("inf")}},
        {"timeouts": {"tts": True}},
        {"models": {"llm": "missing-provider"}},
        {"ringback": {"enabled": "false"}},
        {"ringback": {"audio_path": 123}},
        {"ringback": {"audio_path": "invalid\x00.mp3"}},
        {"silence": {"enabled": "false"}},
        {"silence": {"timeout": 0}},
        {"silence": {"timeout": float("nan")}},
        {"silence": {"timeout": float("inf")}},
        {"silence": {"timeout": True}},
        {"silence": {"max_prompts": 0}},
        {"silence": {"max_prompts": 11}},
        {"silence": {"max_prompts": True}},
    ],
)
def test_invalid_settings_are_rejected(values):
    with pytest.raises(ValidationError):
        CallSettings.model_validate(values)


async def test_ringback_defaults_serve_the_bundled_audio(plugin):
    assert plugin.settings.ringback.enabled
    assert plugin.settings.ringback.audio_path is None
    app = FastAPI()
    app.get("/ringback")(plugin.ringback_audio)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get("/ringback")
    bundled = Path(__file__).parents[1] / "web/audio/aigei-ringback-only.mp3"
    assert response.status_code == 200
    assert response.content == bundled.read_bytes()
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("relative", [False, True])
async def test_custom_ringback_paths_serve_the_configured_server_file(
    plugin, tmp_path, monkeypatch, relative
):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    custom = tmp_path / "custom 拨号音.mp3"
    custom.write_bytes(b"configured audio")
    monkeypatch.setattr(main_module, "__file__", str(plugin_root / "main.py"))
    configure(
        plugin,
        {
            "ringback": {
                "audio_path": "../custom 拨号音.mp3" if relative else str(custom)
            }
        },
    )
    app = FastAPI()
    app.get("/ringback")(plugin.ringback_audio)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get("/ringback", params={"path": "other-file.mp3"})
    assert response.status_code == 200
    assert response.content == b"configured audio"


async def test_disabled_ringback_skips_invalid_paths_and_missing_audio_reports_errors(
    plugin, tmp_path
):
    missing = tmp_path / "missing.mp3"
    app = FastAPI()
    app.get("/ringback")(plugin.ringback_audio)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://test"
    ) as client:
        configure(plugin, {"ringback": {"enabled": False, "audio_path": str(missing)}})
        response = await client.get("/ringback")
        assert response.status_code == 204
        assert not response.content
        configure(plugin, {"ringback": {"audio_path": str(missing)}})
        response = await client.get("/ringback")
        assert response.status_code == 404
        assert str(missing) in response.json()["detail"]
        configure(plugin, {"ringback": {"audio_path": str(tmp_path)}})
        response = await client.get("/ringback")
        assert response.status_code == 404
        assert "not a regular file" in response.json()["detail"]
    assert CallSettings(ringback={"audio_path": "  "}).ringback.audio_path is None


async def test_model_selection_keeps_defaults_and_preserves_explicit_model_errors(
    plugin,
):
    defaults = CallSettings()
    for kind in ("llm", "summary", "stt", "tts"):
        assert (
            defaults.get_model(plugin.ctx, kind, session=plugin.test_session)
            is plugin.test_model
        )
    plugin.ctx.get_default_llm_client.assert_called_with(session=plugin.test_session)
    explicit = CallSettings(models={"llm": "provider:model:variant"})
    resolver = Mock(return_value=None)
    plugin.ctx.provider_mgr.get_model_client = resolver
    with pytest.raises(ValueError, match="provider:model:variant"):
        explicit.get_model(plugin.ctx, "llm")
    resolver.assert_called_once_with("provider", "model:variant", "llm")
    resolver.side_effect = RuntimeError("Provider request disabled")
    with pytest.raises(RuntimeError, match="Provider request disabled"):
        explicit.get_model(plugin.ctx, "llm")


async def test_disabling_summary_skips_history_reads_and_model_requests(plugin):
    plugin.ctx.message_history.list_messages = AsyncMock()
    settings = CallSettings(history={"enabled": False})
    assert "disabled" in await summarize(
        plugin.ctx, plugin.test_session, settings=settings
    )
    plugin.ctx.message_history.list_messages.assert_not_awaited()
    plugin.test_model.chat.assert_not_awaited()


async def test_summary_applies_model_history_and_output_budgets(plugin):
    settings = CallSettings(
        models={"summary": "summary-provider:small"},
        history={
            "message_limit": 2,
            "input_chars": 1000,
            "summary_target_chars": 100,
            "summary_max_chars": 150,
        },
    )
    plugin.ctx.message_history.list_messages = AsyncMock(
        return_value=NS(
            messages=[
                NS(
                    is_notice=False,
                    chain=[NS(repr="newest " * 500)],
                    timestamp=1,
                    sender_name="Alice",
                    status="sent",
                ),
            ]
        )
    )
    summary_model = NS(chat=AsyncMock(return_value=LLMResponse("x" * 200)))
    plugin.ctx.provider_mgr.get_model_client = Mock(return_value=summary_model)
    text = await summarize(plugin.ctx, plugin.test_session, settings=settings)
    assert len(text) == 150
    plugin.ctx.message_history.list_messages.assert_awaited_once_with(
        plugin.test_session.sid, limit=2
    )
    plugin.ctx.provider_mgr.get_model_client.assert_called_once_with(
        "summary-provider", "small", "llm"
    )
    request = summary_model.chat.await_args.args[0]
    assert len(request.messages[-1].content) == 1000
    assert "100 characters" in request.messages[0].content
    plugin.test_model.chat.assert_not_awaited()


async def test_custom_media_and_voice_models_context_budgets_and_disabled_tools(
    plugin, monkeypatch
):
    call = configure(
        plugin,
        {
            "models": {
                "llm": "voice:chat",
                "stt": "voice:recognizer",
                "tts": "voice:speaker",
            },
            "conversation": {
                "max_turns": 2,
                "context_chars": 1000,
                "max_steps": 3,
                "tools_per_step": 1,
            },
            "tasks": {"enabled": False},
        },
    )
    stt_client, tts_client = object(), plugin.test_model
    plugin.ctx.provider_mgr.get_model_client = Mock(
        side_effect=lambda provider, model, kind: {
            "chat": plugin.test_model,
            "recognizer": stt_client,
            "speaker": tts_client,
        }[model]
    )
    stt = AsyncMock(return_value="spoken question")
    tts = AsyncMock(return_value=Record("data:audio/mpeg;base64,Zml4dHVyZQ=="))
    monkeypatch.setattr(call_module, "speech_to_text", stt)
    monkeypatch.setattr(tts_client, "text_to_speech", tts)
    call.turns.append([OpenAIMessage(role="user", content="old " * 300)])
    factory = Mock(wraps=plugin.ctx.create_agent_executor)
    plugin.ctx.create_agent_executor = factory
    await call._turn("audio", (b"fixture", "audio/webm"))
    assert stt.await_args.kwargs["client"] is stt_client
    tts.assert_awaited_once_with("A brief spoken reply")
    assert factory.call_args.kwargs["config"].max_steps == 3
    assert factory.call_args.kwargs["config"].tool_config.max_tool_calls_per_step == 1
    request = plugin.test_model.chat.await_args.args[0]
    assert request.tool_set.get("request_main_agent") is None
    assert not any("old " in str(message.content) for message in request.messages)
    for _ in range(2):
        await call._turn("audio", (b"fixture", "audio/webm"))
    assert len(call.turns) == 2
    records = await plugin.ctx.message_history.list_messages(call.session.sid)
    assert len(records.messages) == 6
    with pytest.raises(PermissionError, match="disabled"):
        await plugin.bridge.request(call, "perform an action")
    plugin.ctx.publish_notice.assert_not_awaited()


async def test_configured_task_limits_release_pending_slots_and_allow_final_results(
    plugin,
):
    call = configure(
        plugin, {"tasks": {"max_pending": 1, "max_total": 2, "max_progress": 1}}
    )
    request_id = json.loads(await plugin.bridge.request(call, "first task"))[
        "request_id"
    ]
    with pytest.raises(ValueError, match="budget"):
        await plugin.bridge.request(call, "second task")
    await plugin.bridge.reply(call.session.sid, request_id, "working", "progress")
    with pytest.raises(ValueError, match="budget"):
        await plugin.bridge.reply(
            call.session.sid, request_id, "still working", "progress"
        )
    await plugin.bridge.reply(call.session.sid, request_id, "done", "completed")
    next_id = json.loads(await plugin.bridge.request(call, "second task"))["request_id"]
    await plugin.bridge.reply(call.session.sid, next_id, "done", "completed")
    with pytest.raises(ValueError, match="budget"):
        await plugin.bridge.request(call, "third task")


@pytest.mark.parametrize("stage", ["summary", "stt", "tts"])
async def test_configured_stage_timeouts_cancel_stalled_requests(
    plugin, monkeypatch, stage
):
    call = configure(plugin, {"timeouts": {stage: 0.1}})
    cancelled = asyncio.Event()

    async def stalled(*_args, **_kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    if stage == "summary":
        plugin.ctx.message_history.list_messages = AsyncMock(
            return_value=NS(
                messages=[
                    NS(
                        is_notice=False,
                        chain=[NS(repr="history")],
                        timestamp=1,
                        sender_name="Alice",
                        status="sent",
                    ),
                ]
            )
        )
        plugin.test_model.chat.side_effect = stalled
        operation = summarize(plugin.ctx, plugin.test_session, settings=call.settings)
    else:
        monkeypatch.setattr(
            call_module,
            "speech_to_text",
            stalled if stage == "stt" else AsyncMock(return_value="hello"),
        )
        monkeypatch.setattr(plugin.test_model, "text_to_speech", stalled)
        operation = call._turn("audio", (b"fixture", "audio/webm"))
    task = asyncio.create_task(operation)
    try:
        done, _pending = await asyncio.wait({task}, timeout=1)
        assert task in done, "The configured stage deadline did not fire"
        with pytest.raises(asyncio.TimeoutError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert cancelled.is_set()


@pytest.mark.parametrize("stage", ["preparation", "turn"])
async def test_outer_deadlines_end_preparation_or_recover_a_voice_turn(
    plugin, monkeypatch, stage
):
    call = configure(plugin, {"timeouts": {stage: 0.1}})
    cancelled = asyncio.Event()

    async def stalled(*_args, **_kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(
        call_module,
        "summarize",
        stalled if stage == "preparation" else AsyncMock(return_value="facts"),
    )
    monkeypatch.setattr(call_module, "speech_to_text", stalled)
    socket = NS(send_json=AsyncMock())
    await call.attach(socket)
    if stage == "turn":

        async def wait_ready():
            while not call.ready:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_ready(), 1)
        call.submit_audio(b"fixture", "audio/webm", "one")
    await asyncio.wait_for(cancelled.wait(), 1)
    if stage == "preparation":
        await asyncio.wait_for(call.worker, 1)
        assert not call.active
    else:

        async def wait_idle():
            while call.busy:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_idle(), 1)
        assert call.active
    frames = [args.args[0] for args in socket.send_json.await_args_list]
    error = next(frame for frame in frames if frame["type"] == "error")
    assert error["fatal"] is (stage == "preparation")


async def test_zero_reconnect_grace_expires_a_detached_call(plugin):
    call = configure(plugin, {"timeouts": {"reconnect": 0}})
    call.detach()
    await asyncio.wait_for(call.disconnect_timer, 1)
    assert not call.active
