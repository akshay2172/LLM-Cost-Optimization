"""Only trusted local fixtures are accepted. No remote inference or model API keys."""

import asyncio
import hashlib
import math
from collections import Counter

from cache_lab.dataset import space_for
from cache_lab.lifecycle import Embedding
from cache_lab.store import Space


def synthetic(space, text):
    """Deterministic unit vector for testing transport and dimensionality only."""
    raw = hashlib.shake_256((space.version + "\n" + text).encode()).digest(space.dim)
    values = [v - 127.5 for v in raw]
    length = math.hypot(*values)
    return Embedding(space, tuple(v / length for v in values))


class Encoders:
    def __init__(self, models=False):
        self.models = models
        if models:
            self.old, self.new = space_for("l6"), space_for("l3")
        else:
            self.old, self.new = Space("fixture-1:unit:v1", 3), Space("fixture-2:unit:v1", 5)
        self.inputs = Counter()

    async def __call__(self, space, texts):
        if space not in (self.old, self.new):
            raise ValueError("Unregistered encoder")
        name = "l6" if space == self.old else "l3"
        self.inputs[space.tag] += len(texts)
        if not self.models:
            return tuple(synthetic(space, text) for text in texts)
        # Phase 2 uses pinned revisions, normalized CPU output and verified local weights.
        from cache_lab.record import encode

        vectors = await asyncio.to_thread(encode, name, list(texts))
        return tuple(Embedding(space, tuple(vectors[t])) for t in texts)
