"""Authenticated call transport and request-scoped main-agent integration."""

import asyncio
import contextlib
import json
import stat
from pathlib import Path

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response

from core.chat.message_utils import MessageChain
from core.plugin import BasePlugin, PageMenu, PluginPage, Priority, logger, on, register
from core.prompt_manager import Prompt

from .bridge import ENDED_KEY, CallBridge, ReplyToCallTool
from .call import CallSession
from .config import CallSettings


class PhoneCallPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self.settings = CallSettings.model_validate(cfg)
        self.calls: dict[str, CallSession] = {}
        self.bridge = CallBridge(ctx, self.calls, self.settings.tasks)

    async def initialize(self):
        logger.info("[phone-call] plugin initialized")

    @register.api("GET", "/ringback/audio", auth=True)
    async def ringback_audio(self):
        if not self.settings.ringback.enabled:
            return Response(status_code=204)
        path = Path(
            self.settings.ringback.audio_path or "web/audio/aigei-ringback-only.mp3"
        ).expanduser()
        if not path.is_absolute():
            path = Path(__file__).parent / path
        try:
            file_stat = await asyncio.to_thread(path.stat)
        except OSError as exc:
            logger.exception("[phone-call] unable to read ringback audio: %s", path)
            raise HTTPException(
                status_code=404 if isinstance(exc, FileNotFoundError) else 500,
                detail=f"Unable to read ringback audio: {path}\n{exc}",
            ) from exc
        if not stat.S_ISREG(file_stat.st_mode):
            message = f"Ringback audio path is not a regular file: {path}"
            logger.error("[phone-call] %s", message)
            raise HTTPException(status_code=404, detail=message)
        return FileResponse(
            path, stat_result=file_stat, headers={"Cache-Control": "no-store"}
        )

    async def terminate(self):
        await asyncio.gather(*(call.close() for call in list(self.calls.values())))
        await self.bridge.shutdown()
        self.calls.clear()
        logger.info("[phone-call] plugin terminated")

    @on.im_message(priority=Priority.HIGH)
    async def trigger_call_task(self, event):
        ended_id = (event.message.extra or {}).get(ENDED_KEY)
        ended_call = self.calls.get(ended_id) if isinstance(ended_id, str) else None
        if self.bridge.event_requests(event) or (
            ended_call is not None
            and not ended_call.active
            and ended_call.session.sid == event.session.sid
        ):
            event.trigger(force=True)

    @on.llm_request(priority=Priority.LOW)
    async def inject_call_reply(self, event, request, *_):
        requests = list(
            dict.fromkeys(
                [
                    *self.bridge.event_requests(event),
                    *self.bridge.pending_requests(event.sid),
                ]
            )
        )
        requests = [
            identity
            for identity in requests
            if self.calls[self.bridge.tasks[identity].call_id].active
        ]
        if not requests:
            return
        request.tool_set.add(ReplyToCallTool(self.bridge, event.sid, requests))
        task_prompt = Prompt(
            "These tasks came from a voice call in this session, not a new text message. "
            "Complete them using this session's normal tools and permissions. "
            "Use reply_to_call(request_id, message, status) for progress, questions "
            "and the final result; accepted delegation is not task completion. "
            "During the call, replies are queued for the voice-call assistant. "
            "If the call ends, continue unfinished work and report directly in this "
            "session using normal chat replies instead of reply_to_call. While the "
            "call is active, call-only turns do not deliver normal chat output to the "
            "platform. Explicitly requested platform "
            "actions remain available. "
            "A progress reply may keep background work pending across turns. "
            "Do not restart a task merely because it is listed here; return actual "
            "updates or results when available. Tasks scoped to this session:\n"
            + json.dumps(
                [
                    {
                        "request_id": identity,
                        "status": self.bridge.tasks[identity].status,
                        "call_active": self.calls[
                            self.bridge.tasks[identity].call_id
                        ].active,
                        "task_preview": self.bridge.tasks[identity].description[:1200],
                        "preview_truncated": len(
                            self.bridge.tasks[identity].description
                        )
                        > 1200,
                    }
                    for identity in requests
                ],
                ensure_ascii=False,
            ),
            name="chat_env",
            source="kira-ai-plugin-phone-call",
            persist=False,
        )
        for index, prompt in enumerate(request.system_prompt):
            if isinstance(prompt, Prompt) and prompt.name == "chat_env":
                request.system_prompt[index] = Prompt(
                    prompt.to_string() + task_prompt.to_string(),
                    name="chat_env",
                    source=prompt.source,
                    end=None,
                    persist=False,
                )
                break

    @on.after_xml_parse(priority=Priority.LOW)
    async def route_call_output(self, event, actions):
        # Keep explicit actions without posting incidental call replies to IM.
        if self.bridge.is_call_only(event):
            actions[:] = [
                action for action in actions if not isinstance(action, MessageChain)
            ]

    @on.final_result(priority=Priority.LOW)
    async def finish_call_tasks(self, event, _result):
        for request_id in self.bridge.event_requests(event):
            task = self.bridge.tasks[request_id]
            if task.status == "pending" and self.calls[task.call_id].active:
                await self.bridge.reply(
                    event.sid,
                    request_id,
                    "The main-agent turn ended without a final reply_to_call result. "
                    "Task completion is unconfirmed.",
                    "failed",
                )

    @register.ws("/call", auth=True)
    async def ws_call(self, ws: WebSocket):
        await ws.accept()
        call = None
        audio = bytearray()
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(message.get("code", 1000))
                if message.get("bytes"):
                    if call is None or not call.ready:
                        continue
                    audio.extend(message["bytes"])
                    if len(audio) > 8 * 1024 * 1024:
                        raise ValueError("Call audio exceeds the 8 MiB utterance limit")
                    continue
                try:
                    data = json.loads(message.get("text") or "{}")
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    raise ValueError("Call control must be a JSON object")
                kind = data.get("type")
                if kind == "start":
                    if call is not None:
                        raise ValueError("This connection is already bound to a call")
                    self.bridge.prune()
                    owner = ws.state.user
                    if data.get("call_id"):
                        call = self.calls.get(data["call_id"])
                        if call is None or not call.active or call.owner != owner:
                            raise ValueError("This call cannot be resumed; dial again")
                    else:
                        if sum(c.active for c in self.calls.values()) >= 8:
                            raise ValueError("Too many active calls")
                        session = await asyncio.wait_for(
                            self.ctx.session_mgr.get_session(
                                data.get("session_id", "")
                            ),
                            10,
                        )
                        if (
                            session is None
                            or session.kind != "im"
                            or session.session_type not in {"dm", "gm"}
                        ):
                            raise ValueError(
                                "Select an existing IM session before dialing"
                            )
                        call = CallSession(self, session, owner)
                        self.calls[call.id] = call
                    await call.attach(ws)
                elif call is None or call.ws is not ws:
                    raise ValueError("Start a call before sending audio or controls")
                elif kind == "hangup":
                    await call.close("user")
                    break
                elif kind == "audio_end":
                    call.submit_audio(
                        bytes(audio), data.get("mime"), data.get("utterance_id")
                    )
                    audio.clear()
                elif kind == "availability":
                    call.set_availability(
                        data.get("available") is True,
                        listening=data.get("listening") is True,
                    )
                elif kind == "playback_done":
                    await call.finish_playback(data.get("id"), data.get("status"))
                elif kind == "interrupt":
                    await call.interrupt()
                elif kind == "clear":
                    await call.clear()
        except WebSocketDisconnect:
            logger.info("[phone-call] client disconnected")
        except Exception as exc:
            logger.exception("[phone-call] websocket error")
            with contextlib.suppress(Exception):
                await ws.send_json(
                    {"type": "error", "message": str(exc), "fatal": True}
                )
                await ws.close(code=1008)
            if call is not None and call.ws is ws:
                await call.close()
        finally:
            if call is not None and call.ws is ws:
                call.detach()

    @register.page(
        "/call",
        auth=True,
        menu=PageMenu(
            label={"zh": "AI 通话", "en": "AI Phone Call"},
            icon="assets/phone.svg",
            order=100,
        ),
    )
    def page_call(self):
        return PluginPage.from_folder("./web")
