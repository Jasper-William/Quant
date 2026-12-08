"""Bounded, ordered admission and compact latency statistics for capture."""
import asyncio
from collections import Counter, deque
from math import ceil


class CaptureQueue:
    def __init__(self, capacity, byte_limit):
        self.capacity = capacity
        self.byte_limit = byte_limit
        self.bytes = 0
        self.items = deque()
        self.readable = asyncio.Event()
        self.writable = asyncio.Event()
        self.gate = asyncio.Lock()
        self.loop = asyncio.get_running_loop()
        self.high_since = None
        self.high_seconds = 0.0
        self.peak = 0
        self.peak_bytes = 0

    def empty(self):
        return not self.items

    def full(self, size):
        return len(self.items) >= self.capacity or self.bytes + size > self.byte_limit

    def pressured(self):
        return len(self.items) >= self.capacity * 3 // 4 or self.bytes >= self.byte_limit * 3 // 4

    def observe(self):
        now = self.loop.time()
        self.peak = max(self.peak, len(self.items))
        self.peak_bytes = max(self.peak_bytes, self.bytes)
        if self.pressured() and self.high_since is None:
            self.high_since = now
        elif not self.pressured() and self.high_since is not None:
            self.high_seconds += now - self.high_since
            self.high_since = None

    async def put(self, frame):
        async with self.gate:
            while self.full(len(frame.raw)):
                self.writable.clear()
                await self.writable.wait()
            self.items.append(frame)
            self.bytes += len(frame.raw)
            self.observe()
            self.readable.set()

    def get_nowait(self):
        if not self.items:
            raise asyncio.QueueEmpty
        frame = self.items.popleft()
        self.bytes -= len(frame.raw)
        self.observe()
        self.writable.set()
        return frame

    async def get(self):
        while not self.items:
            self.readable.clear()
            await self.readable.wait()
        return self.get_nowait()


class Latency:
    def __init__(self):
        self.buckets = Counter()
        self.maximum = 0

    def add(self, seconds):
        value = seconds * 1000
        self.maximum = max(value, self.maximum)
        self.buckets[min(60_000, ceil(value))] += 1

    def summary(self):
        count = self.buckets.total()
        targets = deque([ceil(count * .50), ceil(count * .95)] if count else [])
        values = []
        cumulative = 0
        for bucket, amount in sorted(self.buckets.items()):
            cumulative += amount
            while targets and cumulative >= targets[0]:
                targets.popleft()
                values.append(bucket)
        return dict(zip(('p50_ms', 'p95_ms', 'max_ms'), (*values, round(self.maximum, 3)))) if count else {}
