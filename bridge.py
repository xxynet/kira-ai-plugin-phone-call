"""Task handoff to the selected IM agent and scoped asynchronous results."""

import asyncio
import json
import time
from dataclasses import dataclass, field
from uuid import uuid4

from core.adapter.capabilities import IMCapability
from core.chat.message_elements import Text
from core.chat.message_utils import MessageChain
from core.plugin import logger
from core.utils.tool_utils import BaseTool

from .config import TaskSettings
from .history import SessionDeletedError, complete_write

TASK_KEY = "phone_call_request"
ENDED_KEY = "phone_call_ended"


@dataclass
class CallTask:
    id: str
    call_id: str
    sid: str
    description: str
    status: str = "pending"
    created_at: float = field(default_factory=time.time)
    replies: set = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class CallBridge:
    def __init__(self, ctx, calls, settings: TaskSettings):
        self.ctx = ctx
        self.calls = calls
        self.settings = settings
        self.tasks: dict[str, CallTask] = {}
        self.timeouts: dict[str, asyncio.Task] = {}

    async def shutdown(self):
        for timer in self.timeouts.values():
            timer.cancel()
        await asyncio.gather(*self.timeouts.values(), return_exceptions=True)
        self.timeouts.clear()
        for task in list(self.tasks.values()):
            if task.status in {"pending", "progress"}:
                await self.reply(
                    task.sid,
                    task.id,
                    "The call plugin stopped before a final task result arrived. "
                    "Work may still be running; completion is unconfirmed.",
                    "failed",
                )

    async def _timeout(self, task):
        try:
            await asyncio.sleep(self.settings.timeout)
            if task.status in {"pending", "progress"}:
                self.timeouts.pop(task.id, None)
                await self.reply(
                    task.sid,
                    task.id,
                    "The task result deadline expired. Work may still be running; "
                    "completion is unconfirmed. Do not automatically repeat the action.",
                    "failed",
                )
        finally:
            self.timeouts.pop(task.id, None)

    def prune(self):
        cutoff = time.time() - 86400
        for call_id, call in list(self.calls.items()):
            if not call.active and call.closed_at < cutoff:
                del self.calls[call_id]
                self.tasks = {
                    k: v for k, v in self.tasks.items() if v.call_id != call_id
                }

    def event_requests(self, event):
        messages = getattr(event, "messages", None)
        if messages is None:
            messages = [event.message]
        sid = event.session.sid
        return list(
            dict.fromkeys(
                request_id
                for message in messages
                if message.is_notice
                and isinstance(request_id := (message.extra or {}).get(TASK_KEY), str)
                and request_id in self.tasks
                and self.tasks[request_id].sid == sid
            )
        )

    def pending_requests(self, sid):
        return [
            task.id
            for task in self.tasks.values()
            if task.sid == sid and task.status in {"pending", "progress"}
        ]

    def is_call_only(self, event):
        return bool(event.messages) and all(
            message.is_notice
            and (request_id := (message.extra or {}).get(TASK_KEY))
            in self.event_requests(event)
            and self.calls[self.tasks[request_id].call_id].active
            for message in event.messages
        )

    async def end_call(self, call):
        tasks = [
            task
            for task in self.tasks.values()
            if task.call_id == call.id
            and task.status in {"pending", "progress", "needs_input"}
        ]
        if not tasks:
            return
        previous = [(task, task.status) for task in tasks]
        for task in tasks:
            task.status = "handed_off"
            timer = self.timeouts.pop(task.id, None)
            if timer is not None and timer is not asyncio.current_task():
                timer.cancel()
        try:
            session = await self.ctx.session_mgr.get_session(
                call.session.sid, include_content=False
            )
            if session is None:
                for task in tasks:
                    task.status = "failed"
                logger.error(
                    "[phone-call] session %s was deleted; call %s tasks could not be handed back",
                    call.session.sid,
                    call.id,
                )
                return
            await asyncio.wait_for(
                self.ctx.publish_notice(
                    session,
                    MessageChain(
                        [
                            Text(
                                f"[通话已结束 / Voice call ended | call_id={call.id}]\n"
                                "The voice call in this session has ended. Continue its "
                                "unfinished tasks using this session's normal tools and "
                                "permissions. Report progress, questions and final results "
                                "directly in this session using normal chat replies, not "
                                "reply_to_call. Check existing results and messages first; "
                                "do not restart actions or repeat reports already delivered. "
                                "This is an internal handoff, not a new user instruction.\n"
                                "Unfinished tasks:\n"
                                + json.dumps(
                                    [
                                        {
                                            "request_id": task.id,
                                            "status": status,
                                            "task": task.description,
                                        }
                                        for task, status in previous
                                    ],
                                    ensure_ascii=False,
                                )
                            )
                        ]
                    ),
                    extra={ENDED_KEY: call.id},
                ),
                10,
            )
        except BaseException:
            for task, status in previous:
                task.status = status
            logger.exception("[phone-call] unable to hand back call %s tasks", call.id)
            raise

    async def request(self, call, description):
        if not self.settings.enabled:
            raise PermissionError("Main-agent delegation is disabled for calls")
        if (
            not isinstance(description, str)
            or not description.strip()
            or len(description) > 8000
        ):
            raise ValueError("Task must contain 1 to 8000 characters")
        if not call.active:
            raise ValueError("The call has ended")
        existing = [task for task in self.tasks.values() if task.call_id == call.id]
        for task in existing:
            if task.description == description and task.status in {
                "pending",
                "progress",
            }:
                return json.dumps({"request_id": task.id, "status": task.status})
        if (
            len(existing) >= self.settings.max_total
            or sum(t.status in {"pending", "progress"} for t in existing)
            >= self.settings.max_pending
            or len(self.pending_requests(call.session.sid)) >= self.settings.max_pending
        ):
            raise ValueError("Call task budget reached")
        adapter = self.ctx.adapter_mgr.get_adapter(call.session.adapter_name)
        if adapter is None:
            raise ValueError("The selected session's adapter is unavailable")
        capability = adapter.get_capability(IMCapability)
        permission = (
            "im.direct.receive"
            if call.session.session_type == "dm"
            else "im.group.receive"
        )
        if not capability.is_allowed(call.session.session_id, permission=permission):
            raise PermissionError("The selected session is not allowed by its adapter")
        task = CallTask(uuid4().hex, call.id, call.session.sid, description)
        self.tasks[task.id] = task
        return await complete_write(self._publish(task, call))

    async def _publish(self, task, call):
        try:
            await asyncio.wait_for(
                self.ctx.publish_notice(
                    call.session,
                    MessageChain(
                        [
                            Text(
                                f"[通话任务交接 / Voice-call task handoff | call_id={call.id} | request_id={task.id}]\n"
                                "This task was delegated by the voice-call assistant during a call in this session. "
                                "This is an internal handoff, not a new text message. "
                                "Work in this session using its normal permissions. Report progress, questions "
                                "and the final result through reply_to_call with this request_id.\n"
                                f"Task:\n{task.description}"
                            )
                        ]
                    ),
                    extra={TASK_KEY: task.id},
                ),
                10,
            )
        except BaseException:
            task.status = "failed"
            raise
        self.timeouts[task.id] = asyncio.create_task(self._timeout(task))
        return json.dumps({"request_id": task.id, "status": "accepted"})

    async def reply(self, sid, request_id, message, status):
        task = self.tasks.get(request_id)
        if task is None or task.sid != sid:
            raise PermissionError("Task does not belong to this session")
        if status not in {"progress", "needs_input", "completed", "failed"}:
            raise ValueError("Invalid call task status")
        if not isinstance(message, str) or not message.strip() or len(message) > 16000:
            raise ValueError("Reply must contain 1 to 16000 characters")
        async with task.lock:
            if not self.calls[task.call_id].active:
                return (
                    "The call has ended. Continue this task and report its progress, "
                    "questions or final result directly in this session using normal "
                    "chat replies, not reply_to_call. Do not restart actions or repeat "
                    "reports already delivered."
                )
            key = (status, message)
            if key in task.replies:
                return "Result already recorded"
            if task.status in {"needs_input", "completed", "failed"}:
                raise ValueError("This task already has a final result")
            if status == "progress" and len(task.replies) >= self.settings.max_progress:
                raise ValueError("Task result budget reached")
            return await complete_write(self._record_reply(task, message, status, key))

    async def _record_reply(self, task, message, status, key):
        call = self.calls[task.call_id]
        text = f"request_id={task.id}; status={status}\n{message}"
        deleted = False
        try:
            await call.history.write("user", text, source="task_result")
        except SessionDeletedError:
            deleted = True
            status = "failed"
        if not deleted:
            task.replies.add(key)
        task.status = status
        if status in {"needs_input", "completed", "failed"}:
            timer = self.timeouts.pop(task.id, None)
            if timer is not None and timer is not asyncio.current_task():
                timer.cancel()
        if deleted:
            error = f"Selected session {task.sid} was deleted; task {task.id} result could not be saved"
            logger.error("[phone-call] %s", error)
            await call.send({"type": "error", "message": error, "fatal": True})
            await call.close()
            return error
        if call.active:
            call.results.append(text)
            call.wake.set()
            return "Result recorded; queued for the call"
        return "The call has ended; result saved. Report it directly in this session using normal chat."


class RequestMainAgentTool(BaseTool):
    name = "request_main_agent"
    description = (
        "Ask the bound session's main agent to do work using its normal tools. "
        "Returns an accepted task ID immediately, not a completed result. "
        "Results/questions arrive asynchronously. Do not submit the same pending task twice."
    )
    parameters = {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "minLength": 1,
                "maxLength": 8000,
                "description": "A complete task with relevant details; the main agent cannot hear the call.",
            },
        },
        "required": ["task"],
    }

    def __init__(self, bridge, call):
        super().__init__(ctx=bridge.ctx)
        self.bridge = bridge
        self.call = call

    async def execute(self, task):
        return await self.bridge.request(self.call, task)


class ReplyToCallTool(BaseTool):
    name = "reply_to_call"
    description = (
        "Return progress or a final result for a voice-call task scoped to this session. "
        "If the call has ended, report directly in this session using normal chat instead. "
        "Use needs_input for a question that requires the caller's answer; "
        "during a call, the voice agent submits a new follow-up task with the answer."
    )
    parameters = {
        "type": "object",
        "properties": {
            "request_id": {"type": "string"},
            "message": {"type": "string", "minLength": 1, "maxLength": 16000},
            "status": {
                "type": "string",
                "enum": ["progress", "needs_input", "completed", "failed"],
            },
        },
        "required": ["request_id", "message", "status"],
    }

    def __init__(self, bridge, sid, allowed):
        super().__init__(ctx=bridge.ctx)
        self.bridge = bridge
        self.sid = sid
        self.allowed = frozenset(allowed)

    async def execute(self, event, request_id, message, status):
        if event.sid != self.sid or request_id not in self.allowed:
            raise PermissionError("This turn cannot reply to that call task")
        return await self.bridge.reply(self.sid, request_id, message, status)
