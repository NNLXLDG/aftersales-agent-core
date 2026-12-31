from __future__ import annotations

import asyncio
from dataclasses import dataclass

from app.errors import AppError


@dataclass(frozen=True, slots=True)
class ModelGateStats:
    in_flight: int
    queued: int
    max_concurrent: int
    max_queue: int


class ModelSlotTicket:
    """A reserved model slot or a position in the bounded waiting queue."""

    def __init__(
        self,
        gate: ModelConcurrencyGate,
        *,
        queued: bool,
        position: int,
    ) -> None:
        self.gate = gate
        self._queued = queued
        self._acquired = not queued
        self._finished = not queued
        self._released = False
        self.position = position

    @property
    def queued(self) -> bool:
        return self._queued

    @property
    def acquired(self) -> bool:
        return self._acquired

    @property
    def released(self) -> bool:
        return self._released

    async def acquire(self) -> ModelSlotTicket:
        if self._released:
            raise AppError(
                503,
                "model_slot_released",
                "模型排队席位已释放，请重试",
                retryable=True,
            )
        if self._acquired:
            return self
        try:
            await asyncio.wait_for(
                self.gate._semaphore.acquire(),
                timeout=self.gate.queue_timeout_seconds,
            )
        except TimeoutError as exc:
            self._queued = False
            self._finished = True
            self.gate._waiting -= 1
            raise AppError(
                503,
                "model_queue_timeout",
                "模型排队超时，请稍后重试",
                retryable=True,
            ) from exc
        except BaseException:
            self._queued = False
            self._finished = True
            self.gate._waiting -= 1
            raise
        self._queued = False
        self._finished = True
        self._acquired = True
        self.gate._waiting -= 1
        self.gate._in_flight += 1
        return self

    async def release(self) -> bool:
        if self._released:
            return False
        self._released = True
        if self._acquired:
            self.gate._in_flight -= 1
            self.gate._semaphore.release()
            return True
        if self._queued and not self._finished:
            self._queued = False
            self._finished = True
            self.gate._waiting -= 1
            return True
        return False


class ModelConcurrencyGate:
    """Per-worker global model concurrency guard with a bounded wait queue.

    The semaphore limits how many model turns may run in this process at the
    same time. Waiting turns are capped by ``max_queue`` and cannot jump ahead
    of an already queued turn. Workers are independent; a future multi-worker
    deployment can replace this gate with a Redis-backed distributed gate.
    """

    def __init__(
        self,
        *,
        max_concurrent: int = 4,
        max_queue: int = 32,
        queue_timeout_seconds: float = 120.0,
    ) -> None:
        if max_concurrent <= 0:
            raise ValueError("max_concurrent must be positive")
        if max_queue < 0:
            raise ValueError("max_queue must not be negative")
        if queue_timeout_seconds <= 0:
            raise ValueError("queue_timeout_seconds must be positive")
        self.max_concurrent = max_concurrent
        self.max_queue = max_queue
        self.queue_timeout_seconds = queue_timeout_seconds
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._in_flight = 0
        self._waiting = 0

    async def reserve(self) -> ModelSlotTicket:
        if self._waiting == 0 and not self._semaphore.locked():
            await self._semaphore.acquire()
            self._in_flight += 1
            return ModelSlotTicket(self, queued=False, position=0)
        if self._waiting >= self.max_queue:
            raise AppError(
                503,
                "model_queue_full",
                "模型并发队列已满，请稍后重试",
                retryable=True,
            )
        self._waiting += 1
        return ModelSlotTicket(self, queued=True, position=self._waiting)

    def stats(self) -> ModelGateStats:
        return ModelGateStats(
            in_flight=self._in_flight,
            queued=self._waiting,
            max_concurrent=self.max_concurrent,
            max_queue=self.max_queue,
        )
