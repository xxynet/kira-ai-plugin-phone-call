"""Stream one provisional agent step into ordered speech with one lookahead request."""

import asyncio
import re
from contextlib import aclosing

from core.plugin import logger

_BOUNDARY = re.compile(r"[。！？!?；;\n]+[”’」』\"']*|\.(?=\s)|[，,、：:]\s*")


class Speech:
    def __init__(self, call):
        self.call = call
        self.queue = asyncio.Queue[str | None]()
        self.worker = None
        self.started = False
        self.text = ""

    async def feed(self, delta):
        if not delta:
            return
        self.text += delta
        await self.call.send({"type": "caption", "delta": delta})
        if self.worker is None:
            self.worker = asyncio.create_task(self._run())
        if not self.worker.done():
            self.queue.put_nowait(delta)

    async def discard(self):
        if self.worker:
            self.worker.cancel()
            results = await asyncio.gather(self.worker, return_exceptions=True)
            if isinstance(results[0], Exception):
                logger.warning("[phone-call] discarded speech failed: %r", results[0])
        if self.text and self.call.active:
            await self.call.send({"type": "discard"})

    async def finish(self):
        self.queue.put_nowait(None)
        await self.worker
        if not self.started:
            raise ValueError("Speech synthesis returned no audio")

    async def _run(self):
        requests = []
        try:
            async for sentence in self._sentences():
                if len(requests) == 2:
                    await requests.pop(0)
                previous = requests[-1] if requests else None
                requests.append(asyncio.create_task(self._speak(sentence, previous)))
            for request in requests:
                await request
        finally:
            for request in requests:
                request.cancel()
            await asyncio.gather(*requests, return_exceptions=True)

    async def _sentences(self):
        pending = ""
        loop = asyncio.get_running_loop()
        deadline = None
        while True:
            if deadline is None:
                part = await self.queue.get()
            else:
                try:
                    part = await asyncio.wait_for(
                        self.queue.get(), deadline - loop.time()
                    )
                except asyncio.TimeoutError:
                    part = ""
            if part:
                pending += part
                if deadline is None and (
                    len(pending.strip()) >= 6 or _BOUNDARY.search(pending)
                ):
                    deadline = loop.time() + 0.65
            while pending:
                cut = next(
                    (
                        m.end()
                        for m in _BOUNDARY.finditer(pending)
                        if m.start() >= 12
                        or len(re.findall(r"\w", pending[: m.start()])) >= 4
                        and m[0][0] in "。！？!?；;\n."
                    ),
                    0,
                )
                if not cut and len(pending) >= 160:
                    cut = pending.rfind(" ", 80, 160)
                    if cut < 0:
                        cut = 160
                if not cut and part:
                    break
                cut = cut or len(pending)
                sentence, pending = pending[:cut].strip(), pending[cut:]
                deadline = None
                if sentence and sentence.strip("。！？!?；;.,，、：:…’”」』"):
                    yield sentence
                if len(pending.strip()) >= 6 or _BOUNDARY.search(pending):
                    deadline = loop.time() + 0.65
            if part is None:
                return

    async def _speak(self, sentence, previous):
        client = self.call.settings.get_model(self.call.ctx, "tts")
        config = getattr(client.model, "model_config", None) or {}
        advanced = config.get("section_advanced")
        extra = advanced.get("extra_body") if isinstance(advanced, dict) else None
        audio_format = config.get("response_format")
        if isinstance(extra, dict):
            audio_format = extra.get("response_format", audio_format)
        first = True
        # Charge only provider reads against one cumulative per-sentence budget.
        remaining = self.call.settings.timeouts.tts
        loop = asyncio.get_running_loop()
        async with aclosing(client.text_to_speech_stream(sentence)) as chunks:
            while True:
                started = loop.time()
                try:
                    chunk = await asyncio.wait_for(anext(chunks), remaining)
                except StopAsyncIteration:
                    break
                remaining -= loop.time() - started
                if not chunk:
                    continue
                if first:
                    # Hold only the first chunk until the previous clip ends.
                    if previous is not None:
                        await asyncio.shield(previous)
                    if not self.started:
                        await self.call.send({"type": "status", "state": "speaking"})
                        self.started = True
                    await self.call.send({"type": "clip", "format": audio_format})
                    first = False
                await self.call.send(bytes(chunk))
        if first:
            raise ValueError("Speech synthesis returned no audio")
        await self.call.send({"type": "clip_end"})
