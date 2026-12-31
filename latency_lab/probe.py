"""Optional shadow lookup. No answer is read, admitted or served here."""

import asyncio
import hashlib
import math
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from redis.exceptions import RedisError

from cache_lab.dataset import space_for
from cache_lab.record import WEIGHTS
from cache_lab.store import Space


class Saturated(Exception):
    pass


class EncoderPool:
    """Only release a slot when the underlying CPU work really ends."""

    def __init__(self, encode, workers=2):
        if type(workers) is not int or workers < 1:
            raise ValueError("A positive worker count is required")
        self.encode = encode
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gw-encoder")
        self.slots = threading.BoundedSemaphore(workers)

    async def run(self, text):
        if not self.slots.acquire(blocking=False):
            raise Saturated
        try:
            future = self.executor.submit(self.encode, text)
        except BaseException:
            self.slots.release()
            raise
        future.add_done_callback(lambda _: self.slots.release())
        return await asyncio.wrap_future(future)

    async def close(self):
        await asyncio.to_thread(self.executor.shutdown, wait=True, cancel_futures=True)


class Synthetic:
    """Very cheap plumbing check. This cannot establish semantic quality or model latency."""

    space = Space("phase5-synthetic", 32)

    def __call__(self, text):
        raw = [b - 127.5 for b in hashlib.sha256(text.encode()).digest()]
        norm = math.hypot(*raw)
        return [x / norm for x in raw]


class MiniLM:
    """Same local CPU encoder and verified checkpoint as the Phase 2 replay."""

    space = space_for("l6")

    def __init__(self, path):
        folder = Path(path).resolve(strict=True)
        with (folder / "model.safetensors").open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != WEIGHTS["l6"]:
                raise ValueError("Wrong MiniLM checkpoint")
        # Local inference only. Set these before importing the optional ML stack.
        os.environ.update(
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            HF_HUB_DISABLE_TELEMETRY="1",
            TOKENIZERS_PARALLELISM="false",
        )
        import torch
        from sentence_transformers import SentenceTransformer

        torch.set_num_threads(1)
        self.model = SentenceTransformer(
            str(folder),
            device="cpu",
            local_files_only=True,
            trust_remote_code=False,
            model_kwargs={"use_safetensors": True},
        )
        self.model.eval()
        self.torch = torch

    def __call__(self, text):
        # The CPU model is already on its final device. Do not move it per request.
        with self.torch.inference_mode():
            features = self.model.tokenize([text])
            vector = self.model(features)["sentence_embedding"][0]
            return self.torch.nn.functional.normalize(vector, dim=0).tolist()


class Shadow:
    """A single deadline covers optional I/O, embedding and KNN. Always continue to the stub."""

    def __init__(self, index, pool, *, budget_ms=15, delay_ms=0):
        if not 0 < budget_ms <= 1000 or not 0 <= delay_ms <= 2000:
            raise ValueError("Invalid probe timing")
        self.index, self.pool = index, pool
        self.budget_ms, self.delay_ms = budget_ms, delay_ms
        self.counts = Counter()
        self.elapsed_ms = []

    def marker(self, key):
        # Presence only. A fixture marker contains no reusable answer.
        return self.index.name + ":exact:" + key

    async def check(self, key, scope, question):
        started = time.perf_counter()
        self.counts["checks"] += 1
        try:
            async with asyncio.timeout(self.budget_ms / 1000):
                if self.delay_ms:
                    await asyncio.sleep(self.delay_ms / 1000)
                if await self.index.db.get(self.marker(key)) == b"fixture":
                    outcome = "marker"
                else:
                    self.counts["embedding_attempts"] += 1
                    vector = await self.pool.run(question)
                    candidates = await self.index.nearest(scope, vector, k=3)
                    self.counts["candidates"] += len(candidates)
                    outcome = "searched"
        except Saturated:
            outcome = "saturated"
        except TimeoutError:
            outcome = "timeout"
        except (RedisError, OSError):
            outcome = "redis_error"
        except (RuntimeError, ValueError):
            outcome = "encoder_or_data_error"
        finally:
            self.elapsed_ms.append((time.perf_counter() - started) * 1000)
        self.counts[outcome] += 1
        return outcome


class DeferredShadow(Shadow):
    """Observe candidates without delaying dispatch. This cannot answer the active request."""

    def __init__(self, index, pool, *, max_tasks, budget_ms):
        super().__init__(index, pool, budget_ms=budget_ms)
        if max_tasks < 1:
            raise ValueError("Choose a positive background cap")
        self.max_tasks = max_tasks
        self.active = set()
        self.failed = False

    def _completed(self, task):
        self.active.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.failed = True

    async def check(self, key, scope, question):
        if len(self.active) >= self.max_tasks:
            self.counts.update(checks=1, saturated=1)
            return "saturated"
        task = asyncio.create_task(super().check(key, scope, question))
        self.active.add(task)
        task.add_done_callback(self._completed)
        return "scheduled"

    async def drain(self):
        if self.active:
            await asyncio.gather(*self.active, return_exceptions=True)
        if self.failed:
            raise RuntimeError("A background probe failed unexpectedly")
