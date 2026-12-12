# pylint: disable=missing-docstring
# pylint: disable=protected-access

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence

import pytest

from logprep.ng.util.workflow.config import WorkerConfig
from logprep.ng.util.workflow.worker import (
    BatchingWorker,
    SequentialWorker,
    SizeLimitedQueue,
    Worker,
    WorkerOrchestrator,
    create_worker_graph,
    iterate_workers_topologically,
)

pytestmark = pytest.mark.timeout(10)

INTERVAL_S = 0.01
TIMEOUT_S = 1.0


class BlockingHandler:
    """Holds every batch until released and records how many run at once."""

    def __init__(self) -> None:
        self.batches: list[list[int]] = []
        self.running = 0
        self.max_running = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, batch: Sequence[int]) -> None:
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        self.started.set()
        try:
            await self.release.wait()
            self.batches.append(list(batch))
        finally:
            self.running -= 1


class Recorder:
    """Records every item it is called with."""

    def __init__(self) -> None:
        self.items: list[int] = []

    async def __call__(self, item: int) -> None:
        self.items.append(item)


@pytest.fixture(name="handler")
def fixture_handler() -> BlockingHandler:
    return BlockingHandler()


@pytest.fixture(name="queue")
def fixture_queue() -> SizeLimitedQueue[int]:
    return SizeLimitedQueue(maxsize=10)


@pytest.fixture(name="worker")
def fixture_worker(handler: BlockingHandler, queue: SizeLimitedQueue[int]) -> BatchingWorker[int]:
    return BatchingWorker(
        name="processing_worker",
        handler=handler,
        in_queue=queue,
        out_queues=[],
        config=WorkerConfig(queue_size=10, batch_size=2, batch_interval_s=INTERVAL_S),
    )


async def async_iter(*items: int) -> AsyncIterator[int]:
    for item in items:
        yield item


async def wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(TIMEOUT_S):
        while not condition():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("maxsize", [0, -1])
def test_size_limited_queue_must_be_bounded(maxsize: int) -> None:
    with pytest.raises(ValueError, match="bounded"):
        SizeLimitedQueue(maxsize=maxsize)


async def test_sequential_worker_handles_items_from_a_queue_until_stopped() -> None:
    handler = Recorder()
    queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)
    worker = SequentialWorker("processing_worker", handler, queue, [])

    run = asyncio.create_task(worker.run())
    for item in (1, 2):
        await queue.put(item)
    await wait_until(lambda: handler.items == [1, 2])
    assert not run.done()

    await worker.stop()
    await asyncio.wait_for(run, timeout=TIMEOUT_S)
    assert handler.items == [1, 2]


async def test_sequential_worker_stops_when_its_iterator_is_exhausted() -> None:
    handler = Recorder()
    worker = SequentialWorker("input_worker", handler, async_iter(1, 2), [])

    await asyncio.wait_for(worker.run(), timeout=TIMEOUT_S)

    assert handler.items == [1, 2]


def create_chain() -> list[SequentialWorker[int]]:
    """input -> processing -> output"""
    handler = Recorder()
    processing_queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)
    output_queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)
    return [
        SequentialWorker("input_worker", handler, async_iter(), [processing_queue]),
        SequentialWorker("processing_worker", handler, processing_queue, [output_queue]),
        SequentialWorker("output_worker", handler, output_queue, []),
    ]


def test_create_worker_graph_maps_workers_to_their_successors() -> None:
    source, processing, sink = create_chain()

    graph = create_worker_graph([sink, source, processing])

    assert graph == {source: [processing], processing: [sink], sink: []}


def test_iterate_workers_topologically_goes_from_source_to_sink() -> None:
    source, processing, sink = create_chain()

    groups = [list(group) for group in iterate_workers_topologically([sink, processing, source])]

    assert groups == [[source], [processing], [sink]]


async def test_orchestrator_passes_items_through_the_chain_and_stops_on_the_stop_event() -> None:
    collector = Recorder()
    output_queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)

    async def forward(item: int | None) -> None:
        if item is not None:
            await output_queue.put(item)

    async def endless_input() -> AsyncIterator[int | None]:
        for item in (1, 2):
            yield item
        while True:  # like an input polling an empty source
            await asyncio.sleep(0.001)
            yield None

    workers: list[Worker] = [
        SequentialWorker("input_worker", forward, endless_input(), [output_queue]),
        SequentialWorker("output_worker", collector, output_queue, []),
    ]
    stop_event = asyncio.Event()
    run = asyncio.create_task(WorkerOrchestrator(workers).run(stop_event, TIMEOUT_S, TIMEOUT_S))
    await wait_until(lambda: collector.items == [1, 2])

    stop_event.set()
    await asyncio.wait_for(run, timeout=2 * TIMEOUT_S)
    assert collector.items == [1, 2]


async def test_cancelling_the_orchestrator_cancels_and_awaits_its_tasks(
    handler: BlockingHandler, queue: SizeLimitedQueue[int], worker: BatchingWorker[int]
) -> None:
    tasks_before = asyncio.all_tasks()
    workers: list[Worker] = [
        SequentialWorker("input_worker", queue.put, async_iter(1, 2), [queue]),
        worker,
    ]
    run = asyncio.create_task(
        WorkerOrchestrator(workers).run(asyncio.Event(), TIMEOUT_S, TIMEOUT_S)
    )
    await asyncio.wait_for(handler.started.wait(), timeout=TIMEOUT_S)

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    assert asyncio.all_tasks() == tasks_before


async def one_item_then_block() -> AsyncIterator[int]:
    yield 1
    await asyncio.Event().wait()


@pytest.mark.parametrize("timer_fired", [False, True])
async def test_cancelling_the_orchestrator_cancels_the_flush_timer(
    handler: BlockingHandler, queue: SizeLimitedQueue[int], timer_fired: bool
) -> None:
    tasks_before = asyncio.all_tasks()
    # a single item never fills the batch: only the timer can flush it
    worker = BatchingWorker(
        "processing_worker",
        handler,
        queue,
        [],
        WorkerConfig(
            queue_size=10,
            batch_size=5,
            batch_interval_s=INTERVAL_S if timer_fired else 10 * TIMEOUT_S,
        ),
    )
    workers: list[Worker] = [
        SequentialWorker("input_worker", queue.put, one_item_then_block(), [queue]),
        worker,
    ]
    run = asyncio.create_task(
        WorkerOrchestrator(workers).run(asyncio.Event(), TIMEOUT_S, TIMEOUT_S)
    )
    if timer_fired:
        # the handler blocks until released, so the timer's flush is still running
        await asyncio.wait_for(handler.started.wait(), timeout=TIMEOUT_S)
    else:
        await wait_until(lambda: bool(worker._batch_buffer))
        assert not handler.started.is_set()

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    assert asyncio.all_tasks() == tasks_before


async def test_flushes_when_the_batch_is_full(
    worker: BatchingWorker[int], handler: BlockingHandler, queue: SizeLimitedQueue[int]
) -> None:
    worker._batch_interval_s = 10 * TIMEOUT_S  # only the size can trigger the flush
    handler.release.set()
    run = asyncio.create_task(worker.run())

    await queue.put(1)
    await queue.put(2)

    await wait_until(lambda: handler.batches == [[1, 2]])
    await worker.stop()
    await asyncio.wait_for(run, timeout=TIMEOUT_S)


async def test_flushes_after_the_batch_interval(
    worker: BatchingWorker[int], handler: BlockingHandler, queue: SizeLimitedQueue[int]
) -> None:
    handler.release.set()
    run = asyncio.create_task(worker.run())

    await queue.put(1)

    await wait_until(lambda: handler.batches == [[1]])
    await worker.stop()
    await asyncio.wait_for(run, timeout=TIMEOUT_S)


async def test_run_flushes_the_buffer_on_stop(
    worker: BatchingWorker[int], handler: BlockingHandler, queue: SizeLimitedQueue[int]
) -> None:
    handler.release.set()
    run = asyncio.create_task(worker.run())

    await queue.put(1)
    await worker.stop()
    await asyncio.wait_for(run, timeout=TIMEOUT_S)

    assert handler.batches == [[1]]


async def test_size_flush_waits_for_a_running_timer_flush(
    worker: BatchingWorker[int], handler: BlockingHandler, queue: SizeLimitedQueue[int]
) -> None:
    run = asyncio.create_task(worker.run())
    await queue.put(1)
    await asyncio.wait_for(handler.started.wait(), timeout=TIMEOUT_S)  # timer flush of [1] runs

    await queue.put(2)
    await queue.put(3)  # size flush of [2, 3] has to wait
    await asyncio.sleep(INTERVAL_S * 5)
    handler.release.set()
    await wait_until(lambda: handler.batches == [[1], [2, 3]])

    assert handler.max_running == 1
    await worker.stop()
    await asyncio.wait_for(run, timeout=TIMEOUT_S)


async def test_run_returns_only_after_a_running_timer_flush(
    worker: BatchingWorker[int], handler: BlockingHandler, queue: SizeLimitedQueue[int]
) -> None:
    run = asyncio.create_task(worker.run())
    await queue.put(1)
    await asyncio.wait_for(handler.started.wait(), timeout=TIMEOUT_S)  # timer flush of [1] runs

    await worker.stop()
    await asyncio.sleep(INTERVAL_S * 5)
    assert not run.done()

    handler.release.set()
    await asyncio.wait_for(run, timeout=TIMEOUT_S)
    assert handler.batches == [[1]]


class FailingHandler:
    """Fails every batch once released."""

    def __init__(self, blocks: bool = False) -> None:
        self.error = RuntimeError("handler failed")
        self.batches: list[list[int]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        if not blocks:
            self.release.set()

    async def __call__(self, batch: Sequence[int]) -> None:
        self.batches.append(list(batch))
        self.started.set()
        await self.release.wait()
        raise self.error


def _batching_worker(handler, queue: SizeLimitedQueue[int]) -> BatchingWorker[int]:
    return BatchingWorker(
        name="output_worker",
        handler=handler,
        in_queue=queue,
        out_queues=[],
        config=WorkerConfig(queue_size=10, batch_size=5, batch_interval_s=INTERVAL_S),
    )


async def test_failing_timer_flush_fails_the_running_worker(queue: SizeLimitedQueue[int]) -> None:
    handler = FailingHandler()
    worker = _batching_worker(handler, queue)
    run = asyncio.create_task(worker.run())

    await queue.put(1)  # flushed by timer

    with pytest.raises(RuntimeError) as error:
        await asyncio.wait_for(run, timeout=TIMEOUT_S)
    assert error.value is handler.error
    assert not run.cancelled()


async def test_failing_timer_flush_during_shutdown_fails_the_worker(
    queue: SizeLimitedQueue[int],
) -> None:
    handler = FailingHandler(blocks=True)
    worker = _batching_worker(handler, queue)
    run = asyncio.create_task(worker.run())

    # trigger timer flush and block until `release`
    await queue.put(1)
    await asyncio.wait_for(handler.started.wait(), timeout=TIMEOUT_S)

    # run now waits for the running timer flush
    await worker.stop()
    await asyncio.sleep(INTERVAL_S * 5)
    handler.release.set()

    with pytest.raises(RuntimeError, match="handler failed"):
        await asyncio.wait_for(run, timeout=TIMEOUT_S)


async def test_stalled_output_puts_backpressure_on_the_queue(
    handler: BlockingHandler, queue: SizeLimitedQueue[int]
) -> None:
    worker = _batching_worker(handler, queue)  # batches of 5
    run = asyncio.create_task(worker.run())
    await queue.put(1)
    await asyncio.wait_for(handler.started.wait(), timeout=TIMEOUT_S)  # timer flush of [1] stalls

    for item in range(2, 9):
        await queue.put(item)
        await asyncio.sleep(2 * INTERVAL_S)  # every item would be due before the next arrives

    # at most one more batch is taken from the queue while the output stalls
    assert queue.qsize() >= 7 - 5
    handler.release.set()
    await worker.stop()
    await asyncio.wait_for(run, timeout=TIMEOUT_S)
    assert handler.batches == [[1], [2, 3, 4, 5, 6], [7, 8]]


async def test_no_flush_starts_after_a_timer_flush_failed(queue: SizeLimitedQueue[int]) -> None:
    handler = FailingHandler(blocks=True)
    worker = _batching_worker(handler, queue)
    run = asyncio.create_task(worker.run())
    await queue.put(1)
    await asyncio.wait_for(handler.started.wait(), timeout=TIMEOUT_S)  # timer flush of [1] runs

    for item in range(2, 7):
        await queue.put(item)  # a full batch, which must not be flushed after the failure
    await asyncio.sleep(5 * INTERVAL_S)
    handler.release.set()

    with pytest.raises(RuntimeError, match="handler failed"):
        await asyncio.wait_for(run, timeout=TIMEOUT_S)
    assert handler.batches == [[1]]


async def test_cancelling_a_worker_without_timer_error_still_cancels(
    worker: BatchingWorker[int],
) -> None:
    run = asyncio.create_task(worker.run())
    await asyncio.sleep(INTERVAL_S)

    run.cancel()

    with pytest.raises(asyncio.CancelledError):
        await run
    assert run.cancelled()


async def test_orchestrator_stops_on_failing_timer_flush(
    queue: SizeLimitedQueue[int], caplog: pytest.LogCaptureFixture
) -> None:
    handler = FailingHandler()

    async def forward(item: int) -> None:
        await queue.put(item)

    workers: list[Worker] = [
        SequentialWorker("input_worker", forward, one_item_then_block(), [queue]),
        _batching_worker(handler, queue),
    ]
    orchestrator = WorkerOrchestrator(workers)
    stop_event = asyncio.Event()

    with pytest.raises(ExceptionGroup) as group:
        await asyncio.wait_for(orchestrator.run(stop_event, TIMEOUT_S, TIMEOUT_S), 3 * TIMEOUT_S)

    assert group.value.exceptions == (handler.error,)
    assert not stop_event.is_set()
    assert "RuntimeError: handler failed" in caplog.text  # logged with its traceback


async def test_orchestrator_stops_healthy_workers_without_error_logs(
    queue: SizeLimitedQueue[int], caplog: pytest.LogCaptureFixture
) -> None:
    async def ignore(_: int) -> None:
        pass

    orchestrator = WorkerOrchestrator([SequentialWorker("output_worker", ignore, queue, [])])
    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(INTERVAL_S, stop_event.set)

    await asyncio.wait_for(orchestrator.run(stop_event, TIMEOUT_S, TIMEOUT_S), 2 * TIMEOUT_S)

    assert "ERROR" not in caplog.text


async def test_orchestrator_cancels_a_stuck_worker_without_failing() -> None:
    async def stuck(_: int) -> None:
        await asyncio.Event().wait()

    queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)
    await queue.put(1)
    orchestrator = WorkerOrchestrator([SequentialWorker("output_worker", stuck, queue, [])])
    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(INTERVAL_S, stop_event.set)

    await asyncio.wait_for(orchestrator.run(stop_event, 2 * INTERVAL_S, INTERVAL_S), TIMEOUT_S)


async def test_group_timeout_does_not_cancel_later_groups() -> None:
    async def stuck(_: int) -> None:
        await asyncio.Event().wait()

    flushed: list[int] = []

    async def store(batch: Sequence[int]) -> None:
        flushed.extend(batch)

    processing_queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)
    output_queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)
    await processing_queue.put(1)  # the processing worker gets stuck on it
    await output_queue.put(2)  # buffered by the output worker until it is stopped
    workers: list[Worker] = [
        SequentialWorker("processing_worker", stuck, processing_queue, [output_queue]),
        BatchingWorker(
            "output_worker",
            store,
            output_queue,
            [],
            WorkerConfig(queue_size=10, batch_size=5, batch_interval_s=10 * TIMEOUT_S),
        ),
    ]
    stop_event = asyncio.Event()
    asyncio.get_running_loop().call_later(INTERVAL_S, stop_event.set)

    await asyncio.wait_for(
        WorkerOrchestrator(workers).run(stop_event, TIMEOUT_S, INTERVAL_S), 2 * TIMEOUT_S
    )

    assert flushed == [2]  # stopped gracefully, not cancelled


async def test_group_timeout_covers_stopping_a_worker_with_a_full_queue() -> None:
    async def stuck(_: int) -> None:
        await asyncio.Event().wait()

    queue: SizeLimitedQueue[int] = SizeLimitedQueue(1)
    orchestrator = WorkerOrchestrator([SequentialWorker("output_worker", stuck, queue, [])])
    stop_event = asyncio.Event()
    run = asyncio.create_task(orchestrator.run(stop_event, 100 * TIMEOUT_S, INTERVAL_S))
    await queue.put(1)  # the worker gets stuck on this one
    await wait_until(queue.empty)
    await queue.put(2)  # now the queue is full: stop() cannot put its sentinel
    stop_event.set()

    # the group timeout ends the shutdown long before the total timeout would
    await asyncio.wait_for(run, TIMEOUT_S)


async def test_orchestrator_raises_worker_failure_during_shutdown() -> None:
    error = RuntimeError("final flush failed")

    input_queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)
    processing_queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)
    output_queue: SizeLimitedQueue[int] = SizeLimitedQueue(10)

    output_event = asyncio.Event()

    async def fail_on_flush(_: Sequence[int]) -> None:
        raise error

    async def signal_on_flush(_: Sequence[int]) -> None:
        output_event.set()

    flush_on_shutdown = WorkerConfig(queue_size=10, batch_size=5, batch_interval_s=10 * TIMEOUT_S)

    workers: list[Worker] = [
        SequentialWorker("input_worker", processing_queue.put, input_queue, [processing_queue]),
        BatchingWorker(
            "processing_worker", fail_on_flush, processing_queue, [output_queue], flush_on_shutdown
        ),
        BatchingWorker("output_worker", signal_on_flush, output_queue, [], flush_on_shutdown),
    ]
    orchestrator = WorkerOrchestrator(workers)
    stop_event = asyncio.Event()

    # these items will be flushed only during shutdown
    await processing_queue.put(1)
    await output_queue.put(2)

    asyncio.get_running_loop().call_later(INTERVAL_S, stop_event.set)

    with pytest.raises(ExceptionGroup) as group:
        await asyncio.wait_for(orchestrator.run(stop_event, TIMEOUT_S, TIMEOUT_S), 3 * TIMEOUT_S)

    assert group.value.exceptions == (error,)
    assert output_event.is_set(), "output_worker not shut down gracefully"
