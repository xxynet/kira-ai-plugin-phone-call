"""Stream one provisional agent step into sequential speech requests."""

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
                if deadline is None and len(pending.strip()) >= 6:
                    deadline = loop.time() + 0.65
            while pending:
                cut = next(
                    (
                        m.end()
                        for m in _BOUNDARY.finditer(pending)
                        if m.start() >= 12 or m[0][0] in "。！？!?；;\n."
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
                    await asyncio.wait_for(
                        self._speak(sentence), self.call.settings.timeouts.tts
                    )
                if len(pending.strip()) >= 6:
                    deadline = loop.time() + 0.65
            if part is None:
                return

    async def _speak(self, sentence):
        client = self.call.settings.get_model(self.call.ctx, "tts")
        config = getattr(client.model, "model_config", None) or {}
        advanced = config.get("section_advanced")
        extra = advanced.get("extra_body") if isinstance(advanced, dict) else None
        audio_format = config.get("response_format")
        if isinstance(extra, dict):
            audio_format = extra.get("response_format", audio_format)
        first = True
        async with aclosing(client.text_to_speech_stream(sentence)) as chunks:
            async for chunk in chunks:
                if not chunk:
                    continue
                if first:
                    if not self.started:
                        await self.call.send({"type": "status", "state": "speaking"})
                        self.started = True
                    await self.call.send({"type": "clip", "format": audio_format})
                    first = False
                await self.call.send(bytes(chunk))
        if first:
            raise ValueError("Speech synthesis returned no audio")
        await self.call.send({"type": "clip_end"})
