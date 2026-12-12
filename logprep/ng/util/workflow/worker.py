"""
Worker execution and batching mechanics.

This module provides the standalone Worker abstraction responsible for
input consumption, batching, processing,
and cooperative shutdown behavior.

The worker is intentionally decoupled from pipeline orchestration logic
and focuses solely on predictable buffering, flushing, and backpressure
interaction with the output queue.
"""

import asyncio
import enum
import graphlib
import logging
from abc import ABC, abstractmethod
from asyncio import AbstractEventLoop, Task
from collections import deque
from collections.abc import (
    AsyncIterator,
    Callable,
    Coroutine,
    Generator,
    Iterable,
    Sequence,
)
from typing import Any, Generic, TypeAlias, TypeVar

from logprep.ng.util.async_helpers import STOP_SENTINEL
from logprep.ng.util.workflow.config import WorkerConfig, WorkerName

logger = logging.getLogger("Worker")

T = TypeVar("T")


class SizeLimitedQueue(asyncio.Queue[T]):
    """Queue wrapper which ensures a maxsize (>=0) is configured."""

    def __init__(self, maxsize: int) -> None:
        if maxsize <= 0:
            raise ValueError("Queue must be bounded")
        super().__init__(maxsize=maxsize)


WorkerSource: TypeAlias = SizeLimitedQueue[T] | AsyncIterator[T]
AsyncHandler: TypeAlias = Callable[[T], Coroutine[object, object, None]]


class Worker(Generic[T], ABC):
    """
    Generic worker.
    """

    def __init__(
        self,
        name: WorkerName,
        in_queue: WorkerSource[T],
        out_queues: Sequence[SizeLimitedQueue],
    ) -> None:
        self.name = name

        self.in_queue = in_queue
        self.out_queues = out_queues

        self._stop_event = asyncio.Event()

    @abstractmethod
    async def _handle_next(self, item: T) -> None:
        """
        Handle next item from input
        """

    async def _process_items(self) -> None:
        match self.in_queue:
            case AsyncIterator():
                while not self._stop_event.is_set():
                    item = await anext(self.in_queue)
                    await self._handle_next(item)
                    await asyncio.sleep(0.0)
            case SizeLimitedQueue():
                while True:
                    item = await self.in_queue.get()
                    if item is STOP_SENTINEL:
                        break
                    await self._handle_next(item)
                    await asyncio.sleep(0.0)
            case _:
                raise TypeError(f"Unexpected in_queue type {type(self.in_queue)}")

    async def run(self) -> None:
        """
        Execute the worker processing loop.

        Continuously consumes items until stop_event is set or the task is
        cancelled. Ensures a final buffer flush during shutdown.
        """

        try:
            logger.debug("Start continuous processing")
            await self._process_items()

        except StopAsyncIteration as error:
            logger.info("Worker stopped due to exhausted input: %s", str(error))

    async def stop(self) -> None:
        """Issues the worker to stop. The stopping worker has to be awaited separately."""
        match self.in_queue:
            case SizeLimitedQueue():
                await self.in_queue.put(STOP_SENTINEL)  # type: ignore
            case AsyncIterator():
                self._stop_event.set()
            case _:
                raise TypeError(f"Unexpected in_queue type {type(self.in_queue)}")


class SequentialWorker(Worker[T], Generic[T]):
    """
    Worker processing items one by one.
    """

    def __init__(
        self,
        name: WorkerName,
        handler: AsyncHandler[T],
        in_queue: WorkerSource[T],
        out_queues: Sequence[SizeLimitedQueue],
    ) -> None:
        super().__init__(name, in_queue, out_queues)

        self._handler = handler

    async def _handle_next(self, item) -> None:
        await self._handler(item)

    def __repr__(self):
        elements = [self.name]
        if isinstance(self.in_queue, SizeLimitedQueue):
            elements.append(f"#queue={self.in_queue.qsize()}")
        return f"Worker({', '.join(elements)})"


class _BatchTimerState(enum.Enum):
    WAITING_FOR_DATA = enum.auto()
    """No batch is open"""
    FAILED = enum.auto()
    """A flush failed: nothing reaches the handler any more"""


class BatchingWorker(Worker[T], Generic[T]):
    """Worker handling items in batches, flushed when full or once the batch is due."""

    def __init__(
        self,
        name: WorkerName,
        handler: AsyncHandler[Sequence[T]],
        in_queue: WorkerSource[T],
        out_queues: Sequence[SizeLimitedQueue],
        config: WorkerConfig,
    ) -> None:
        super().__init__(name, in_queue, out_queues)

        self._handler = handler

        self._batch_interval_s = config.batch_interval_s
        self._batch_size = config.batch_size

        self._batch_buffer: deque[T] = deque()
        self._flush_lock = asyncio.Lock()
        self._timer_state: float | _BatchTimerState = _BatchTimerState.WAITING_FOR_DATA
        """Either an absolute flush deadline for the current batch or an initial/terminal state"""

    async def _handle_next(self, item: T) -> None:
        if self._timer_state is _BatchTimerState.WAITING_FOR_DATA:
            # set deadline if waiting for data; otherwise maintain failure state
            self._timer_state = asyncio.get_running_loop().time() + self._batch_interval_s
        self._batch_buffer.append(item)

        if len(self._batch_buffer) >= self._batch_size:
            logger.debug("Flushing messages based on backlog size")
            await self._flush()

    async def _flush_when_due(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            match self._timer_state:
                case _BatchTimerState.FAILED:
                    # worker failed during size-based flush -> stop
                    return
                case _BatchTimerState.WAITING_FOR_DATA:
                    # no data present; waiting for one whole batch interval is safe
                    await asyncio.sleep(self._batch_interval_s)
                case deadline if (delay := deadline - loop.time()) > 0:
                    # deadline present but not due yet; wait and recheck before flushing
                    await asyncio.sleep(delay)
                case _:
                    logger.debug("Flushing messages based on timer")
                    await self._flush()

    async def _flush(self) -> None:
        async with self._flush_lock:
            if self._timer_state is _BatchTimerState.FAILED or not self._batch_buffer:
                return
            batch = list(self._batch_buffer)
            self._batch_buffer.clear()
            self._timer_state = _BatchTimerState.WAITING_FOR_DATA
            try:
                await self._handler(batch)
            except Exception:
                self._timer_state = _BatchTimerState.FAILED
                raise  # stops the task group
        await asyncio.sleep(0)

    async def run(self) -> None:
        try:
            # stops the timer if run() fails or is cancelled
            async with asyncio.TaskGroup() as tasks:
                timer = tasks.create_task(self._flush_when_due(), name=f"{self.name}-flush_timer")
                await super().run()
                await self._flush()
                async with self._flush_lock:
                    # never cancel the timer in the middle of a flush
                    timer.cancel()
        except ExceptionGroup as group:
            if len(group.exceptions) == 1:
                raise group.exceptions[0] from None
            raise

    def __repr__(self):
        elements = [self.name, f"#buffer={len(self._batch_buffer)}"]
        if isinstance(self.in_queue, SizeLimitedQueue):
            elements.append(f"#queue={self.in_queue.qsize()}")
        return f"Worker({', '.join(elements)})"


def create_worker_graph(workers: Iterable[Worker]) -> dict[Worker, Sequence[Worker]]:
    """
    Translates workers with their `in_queue` and `out_queues` into a data-flow graph
    representation where each worker is mapped to its successor workers.

    Parameters
    ----------
    workers : Iterable[Worker]
        Workers to create the graph from

    Returns
    -------
    dict[Worker, Sequence[Worker]]
        A mapping between each `Worker` and its sucessors in the data flow
    """
    queue2worker: dict[WorkerSource, Worker] = {worker.in_queue: worker for worker in workers}
    return {worker: [queue2worker[queue] for queue in worker.out_queues] for worker in workers}


def iterate_workers_topologically(
    workers: Iterable[Worker],
) -> Generator[Iterable[Worker]]:
    """
    Iterate workers in topological order from source to sink.
    Workers are processed in groups, whereas each yielded group contains exactly those workers
    whose predecessors have all been processed already.

    Parameters
    ----------
    workers : Iterable[Worker]
        Workers to iterate topologically

    Yields
    ------
    Generator[Iterable[Worker]]
        Yields groups of workers for which all of their parents have been processed before
    """
    successors = create_worker_graph(workers)
    predecessors = {
        w: [source for source, targets in successors.items() if w in targets] for w in workers
    }
    sorter = graphlib.TopologicalSorter(graph=predecessors)

    sorter.prepare()
    while sorter.is_active():
        nodes = sorter.get_ready()
        yield nodes
        sorter.done(*nodes)


class WorkerOrchestrator:
    """
    Orchestrates a chain of workers.
    """

    def __init__(
        self,
        workers: list[Worker],
        loop: AbstractEventLoop | None = None,
    ) -> None:
        """
        Initialize the manager with a worker chain and optional event loop.
        """
        self._loop: AbstractEventLoop = loop if loop is not None else asyncio.get_event_loop()
        self._workers: list[Worker] = workers

        self._internal_stop = asyncio.Event()
        self._worker_tasks: dict[Worker, Task] = {}

        self._exceptions: list[BaseException] = []

    @property
    def _all_worker_tasks(self) -> Sequence[Task]:
        return tuple(self._worker_tasks.values())

    @property
    def _all_queues(self) -> Sequence[SizeLimitedQueue]:
        return [
            worker.in_queue
            for worker in self._workers
            if isinstance(worker.in_queue, SizeLimitedQueue)
        ]

    def _create_worker_task(self, worker: Worker) -> Task:
        task = self._loop.create_task(worker.run(), name=worker.name)
        self._worker_tasks[worker] = task

        def _done(t: asyncio.Task[Any]) -> None:
            try:
                assert self._worker_tasks[worker] == task
                del self._worker_tasks[worker]

                logger.debug("Worker task %s is finished", worker.name)

                if t.cancelled():
                    return

                exc = t.exception()
                if exc is not None:
                    logger.error(
                        "Worker task %s failed due to an exception", worker.name, exc_info=exc
                    )
                    self._exceptions.append(exc)
            finally:
                self._internal_stop.set()

        task.add_done_callback(_done)
        return task

    def _create_worker_tasks(self) -> Sequence[Task]:
        return [self._create_worker_task(worker) for worker in self._workers]

    async def run(
        self,
        stop_event: asyncio.Event,
        total_shutdown_timeout_s: float,
        worker_group_shutdown_timeout_s: float,
    ) -> None:
        """
        Start worker tasks and wait for them to finish.
        Canceling this method cancels and awaits all child tasks.
        """

        assert not self._worker_tasks

        logger.debug("Starting workers: %s", self._get_current_state())

        stop_waiters = [
            asyncio.create_task(stop_event.wait()),
            asyncio.create_task(self._internal_stop.wait()),
        ]
        spawned_tasks = [*self._create_worker_tasks(), *stop_waiters]
        try:
            await asyncio.wait(stop_waiters, return_when=asyncio.FIRST_COMPLETED)

            logger.debug("Stopping workers gracefully: %s", self._get_current_state())

            await self._shut_down(total_shutdown_timeout_s, worker_group_shutdown_timeout_s)

            logger.debug("Workers stopped: %s", self._get_current_state())
        finally:
            for task in spawned_tasks:
                task.cancel()
            await asyncio.gather(*spawned_tasks, return_exceptions=True)

        if self._exceptions:
            raise BaseExceptionGroup("Workers failed", self._exceptions)

    async def _shut_down(self, total_timeout_s: float, worker_group_timeout_s: float) -> None:
        """
        Fully shut down the manager.

        Stops workers and background tasks, clears registrations, and signals stop_event
        so run() can exit.
        """

        logger.debug(
            "Waiting %f seconds for termination of %d tasks",
            total_timeout_s,
            len(self._worker_tasks),
        )

        try:
            async with asyncio.timeout(total_timeout_s):
                await self._stop_workers_in_topological_order(worker_group_timeout_s)
        except TimeoutError:
            logger.debug("Encountered TimeoutError")
            unfinished_workers = [t for t in self._all_worker_tasks if not t.done()]
            if unfinished_workers:
                for t in unfinished_workers:
                    t.cancel()
                logger.debug(
                    "[%d/%d] did not stop gracefully. Awaiting cancellation: [%s]",
                    len(unfinished_workers),
                    len(self._all_worker_tasks),
                    ", ".join(map(asyncio.Task.get_name, unfinished_workers)),
                )
                await asyncio.gather(*unfinished_workers)

    async def _stop_workers_in_topological_order(self, worker_group_timeout_s: float) -> None:

        logger.debug("Stopping workers in topological order")
        for group in iterate_workers_topologically(self._workers):

            logger.debug("Stopping next worker group: %s", ", ".join(w.name for w in group))
            await asyncio.gather(*(worker.stop() for worker in group))

            logger.debug("Waiting for worker group to stop gracefully")
            group_tasks = [
                self._worker_tasks[worker] for worker in group if worker in self._worker_tasks
            ]
            # failures are collected by the tasks' done callbacks
            try:
                async with asyncio.timeout(worker_group_timeout_s):
                    await asyncio.gather(*group_tasks)
            except TimeoutError:
                logger.error(
                    "Worker group did not stop gracefully after %f seconds and had to be cancelled",
                    worker_group_timeout_s,
                )
                await asyncio.gather(*group_tasks)

    def _get_current_state(self) -> str:
        return ", ".join(map(str, self._workers))
