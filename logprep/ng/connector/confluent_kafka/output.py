"""
ConfluentKafkaOutput
====================

This section contains the connection settings for ConfluentKafka, the default
topic and retry/backoff behavior.

This connector uses the plain, synchronous :code:`confluent_kafka.Producer`
directly - the standard librdkafka usage pattern of producing from the
application and polling for delivery reports from a dedicated background
task/thread, adapted for asyncio:

- Enqueue: :code:`produce()` is synchronous and non-blocking (it only enqueues
  into librdkafka's local buffer), so it's called directly rather than via a
  thread pool. Its :code:`on_delivery` callback is wired to resolve an
  :code:`asyncio.Future` via :code:`loop.call_soon_threadsafe`, since the
  callback fires from whichever thread happens to call :code:`poll()`/
  :code:`flush()` - not the event loop's own thread.
- Poll: a single background task continuously calls :code:`poll()` on a
  dedicated thread for the lifetime of the connector, independent of any
  particular :code:`_store()` call. This is what actually services delivery
  reports (and :code:`error_cb`/:code:`stats_cb`); nothing in the hot path
  calls :code:`flush()` - that would force a full, blocking drain of
  everything currently in flight for every single message, including other
  batches' and other retries' messages, not just one's own.
- Circuit breaker: delivery failures that librdkafka itself reports as
  retryable (:code:`KafkaError.retriable()`) are retried through a circuit
  breaker (:code:`max_delivery_retries`); non-retryable/fatal ones fail the
  event immediately. Most transient broker-level conditions are already
  retried internally by librdkafka before a delivery report reaches us, so a
  retry here is for extraordinary, prolonged outages, and - since it
  re-produces the message - may create a duplicate.
- Queue-full retry: a full local buffer raises :code:`BufferError`
  synchronously from :code:`produce()` itself (the same way whether it's the
  first attempt or a circuit-breaker redelivery), and is retried with its own
  short backoff (:code:`max_queue_full_retries`) - it's a local,
  duplicate-free condition unrelated to cluster health, so it is kept
  independent of the circuit breaker.

librdkafka already performs its own internal batching, retry and backoff for
ordinary transient conditions (see :code:`retries`, :code:`retry.backoff.ms`,
:code:`retry.backoff.max.ms`, :code:`reconnect.backoff.ms` in
:code:`kafka_config`) - the mechanisms here only cover what librdkafka does not
already handle for us: a full local buffer, and delivery failures that survive
librdkafka's own retry budget.

Example
^^^^^^^
..  code-block:: yaml
    :linenos:

    output:
      my_confluent_kafka_output:
        type: confluentkafka_output
        topic: my_default_topic
        max_workers: 2
        max_delivery_retries:            # retry retryable delivery failures forever
        redelivery_concurrency: 1        # concurrent redeliveries once recovered
        max_queue_full_retries:          # retry a full local buffer forever
        delivery_retry_initial_backoff: 2
        delivery_retry_max_backoff: 600
        queue_full_retry_initial_backoff: 0.1
        queue_full_retry_max_backoff: 5
        kafka_config:
            bootstrap.servers: "127.0.0.1:9200,127.0.0.1:9200"
            compression.type: gzip
            request.required.acks: -1
            message.timeout.ms: 300000
"""

import asyncio
import logging
import queue
import typing
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property, partial
from socket import getfqdn
from types import MappingProxyType
from typing import Any

from attrs import define, field, validators
from confluent_kafka import KafkaException, Producer  # type: ignore

from logprep.metrics.metrics import CounterMetric, GaugeMetric, HistogramMetric, Metric
from logprep.ng.abc.event import OutputEvent
from logprep.ng.abc.output import FatalOutputError, Output
from logprep.ng.util.retry import Backoff, BlockingCircuitBreaker, RetriesExhaustedError
from logprep.util.validators import keys_in_validator

DEFAULTS = {
    "request.required.acks": "-1",
    "linger.ms": "0.5",
    "compression.codec": "none",
    "client.id": "<<hostname>>",
    "queue.buffering.max.messages": "100000",
    "statistics.interval.ms": "1000",
}

DEFAULT_RETURN = 0

# Deliberately short: a poll() call that starts with nothing pending does not
# wake up early for work that arrives during its own window - it must be
# called again. With a long timeout, every burst of traffic that arrives
# while the current call is "idle-waiting" pays that whole timeout as
# latency before being noticed at all. Measured impact of this specific
# value: ~12k msg/s at 1s vs. ~360k msg/s at 10ms (a real librdkafka ceiling
# in this test setup is ~500-600k msg/s). 10ms captures nearly all of that
# gain; going shorter yields no further measurable improvement. Idle CPU
# cost at this interval is negligible (measured ~0.3% utilization).
POLL_TIMEOUT_S = 0.01

logger = logging.getLogger("KafkaOutput")


@define
class _Delivery:
    """One event's in-flight produce-and-deliver attempt."""

    event: OutputEvent
    target: str
    payload: bytes
    future: "asyncio.Future[Any]"


class ConfluentKafkaOutput(Output):
    """A kafka connector that serves as output connector."""

    @define(kw_only=True, slots=False)
    class Metrics(Output.Metrics):
        """Metrics for ConfluentKafkaOutput"""

        number_of_queue_full_retries: CounterMetric = field(
            factory=lambda: CounterMetric(
                description="Number of retries due to a locally full producer buffer",
                name="confluent_kafka_output_number_of_queue_full_retries",
            )
        )
        """Number of retries due to a locally full producer buffer"""
        number_of_delivery_retries: CounterMetric = field(
            factory=lambda: CounterMetric(
                description="Number of retries of retryable delivery failures",
                name="confluent_kafka_output_number_of_delivery_retries",
            )
        )
        """Number of retries of retryable delivery failures"""
        send_time_per_batch: HistogramMetric = field(
            factory=lambda: HistogramMetric(
                description="Time in seconds to store one batch of events",
                name="confluent_kafka_output_send_time_per_batch",
            )
        )
        """Time in seconds to store one batch of events"""
        librdkafka_age: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Time since this client instance was created (microseconds)",
                name="confluent_kafka_output_librdkafka_age",
            )
        )
        """Time since this client instance was created (microseconds)"""
        librdkafka_msg_cnt: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Current number of messages in producer queues",
                name="confluent_kafka_output_librdkafka_msg_cnt",
            )
        )
        """Current number of messages in producer queues"""
        librdkafka_msg_size: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Current total size of messages in producer queues",
                name="confluent_kafka_output_librdkafka_msg_size",
            )
        )
        """Current total size of messages in producer queues"""
        librdkafka_msg_max: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Threshold: maximum number of messages allowed allowed on the "
                "producer queues",
                name="confluent_kafka_output_librdkafka_msg_max",
            )
        )
        """Threshold - maximum number of messages allowed allowed on the producer queues"""
        librdkafka_msg_size_max: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Threshold: maximum total size of messages allowed on the "
                "producer queues",
                name="confluent_kafka_output_librdkafka_msg_size_max",
            )
        )
        """Threshold - maximum total size of messages allowed on the producer queues"""
        librdkafka_tx: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Total number of requests sent to Kafka brokers",
                name="confluent_kafka_output_librdkafka_tx",
            )
        )
        """Total number of requests sent to Kafka brokers"""
        librdkafka_tx_bytes: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Total number of bytes transmitted to Kafka brokers",
                name="confluent_kafka_output_librdkafka_tx_bytes",
            )
        )
        """Total number of bytes transmitted to Kafka brokers"""
        librdkafka_rx: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Total number of responses received from Kafka brokers",
                name="confluent_kafka_output_librdkafka_rx",
            )
        )
        """Total number of responses received from Kafka brokers"""
        librdkafka_rx_bytes: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Total number of bytes received from Kafka brokers",
                name="confluent_kafka_output_librdkafka_rx_bytes",
            )
        )
        """Total number of bytes received from Kafka brokers"""
        librdkafka_txmsgs: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Total number of messages transmitted (produced) to Kafka brokers",
                name="confluent_kafka_output_librdkafka_txmsgs",
            )
        )
        """Total number of messages transmitted (produced) to Kafka brokers"""
        librdkafka_txmsg_bytes: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Total number of message bytes (including framing, such as per-Message "
                "framing and MessageSet/batch framing) transmitted to Kafka brokers",
                name="confluent_kafka_output_librdkafka_txmsg_bytes",
            )
        )
        """Total number of message bytes (including framing, such as per-Message framing and
        MessageSet/batch framing) transmitted to Kafka brokers"""

    @define(kw_only=True, slots=False)
    class Config(Output.Config):
        """Confluent Kafka Output Config"""

        topic: str = field(validator=validators.instance_of(str))
        """The topic into which the processed events should be written to."""

        max_workers: int = field(
            default=2, validator=[validators.instance_of(int), validators.ge(1)]
        )
        """Number of threads for blocking librdkafka calls: one is held for
        the lifetime of the connector by the background poll loop that
        services delivery reports, the rest are available for occasional
        calls (health checks, the final flush on shutdown). Default is 2."""

        max_delivery_retries: int | None = field(
            default=None,
            validator=validators.optional([validators.instance_of(int), validators.ge(0)]),
        )
        """Max retries for delivery failures that librdkafka itself reports as
        retryable (:code:`KafkaError.retriable()`). Since librdkafka already
        retries most transient broker-level conditions internally before a
        delivery report reaches us, a retry here is for extraordinary,
        prolonged outages and may produce duplicates. :code:`None` (the
        default) retries indefinitely, stalling the batch and thereby applying
        backpressure towards the input. On exhaustion the affected event is
        marked as failed."""

        delivery_retry_initial_backoff: float = field(
            default=2.0, validator=[validators.instance_of((int, float)), validators.gt(0)]
        )
        """Backoff in seconds before the first delivery retry; doubles per
        retry up to :code:`delivery_retry_max_backoff`, with equal jitter
        applied. Default is 2."""

        delivery_retry_max_backoff: float = field(
            default=600.0, validator=[validators.instance_of((int, float)), validators.gt(0)]
        )
        """Upper bound in seconds for the delivery retry backoff. Default is 600."""

        redelivery_concurrency: int = field(
            default=1, validator=[validators.instance_of(int), validators.ge(1)]
        )
        """Max concurrent redeliveries once the circuit breaker is healthy
        again. Does *not* weaken the breaker's "one probe at a time" recovery
        behavior against an actually-down cluster - that always happens
        serially, regardless of this setting. It only matters for how many of
        a large batch's failures can wait for their delivery confirmation
        concurrently once recovery is confirmed, rather than one at a time.
        Default is 1 (fully serialized)."""

        max_queue_full_retries: int | None = field(
            default=None,
            validator=validators.optional([validators.instance_of(int), validators.ge(0)]),
        )
        """Max retries for a locally full producer buffer
        (:code:`queue.buffering.max.messages`/:code:`.max.kbytes` exceeded).
        This is a local, transient condition unrelated to cluster health and
        is duplicate-free (the message was never handed to librdkafka).
        Applies per delivery attempt - a circuit-breaker redelivery
        (:code:`max_delivery_retries`) gets its own fresh budget, since each
        attempt is an independent produce. :code:`None` (the default) retries
        indefinitely, stalling the batch and thereby applying backpressure
        towards the input."""

        queue_full_retry_initial_backoff: float = field(
            default=0.1, validator=[validators.instance_of((int, float)), validators.gt(0)]
        )
        """Backoff in seconds before the first queue-full retry; doubles per
        retry up to :code:`queue_full_retry_max_backoff`, with equal jitter
        applied. Default is 0.1 - a full local buffer is expected to drain
        quickly as in-flight messages get delivered."""

        queue_full_retry_max_backoff: float = field(
            default=5.0, validator=[validators.instance_of((int, float)), validators.gt(0)]
        )
        """Upper bound in seconds for the queue-full retry backoff. Default is 5."""

        kafka_config: MappingProxyType = field(
            validator=(
                validators.deep_mapping(
                    mapping_validator=validators.instance_of(MappingProxyType),
                    key_validator=validators.instance_of(str),
                    value_validator=validators.instance_of((str, dict)),
                ),
                partial(keys_in_validator, expected_keys=["bootstrap.servers"]),
            ),
            factory=MappingProxyType,  # type: ignore
            converter=MappingProxyType,
        )
        """ Kafka configuration for the kafka client.
        At minimum the following keys must be set:

        - bootstrap.servers (STRING): a comma separated list of kafka brokers

        Per-message delivery timeouts (:code:`message.timeout.ms` /
        :code:`delivery.timeout.ms`) and librdkafka's own transient-error
        retry behavior (:code:`retries`, :code:`retry.backoff.ms`,
        :code:`retry.backoff.max.ms`) are configured here as well.

        For additional configuration options and their description see:
        <https://github.com/edenhill/librdkafka/blob/master/CONFIGURATION.md>

        .. datatemplate:import-module:: logprep.connector.confluent_kafka.output
            :template: defaults-renderer.tmpl

        .. security-best-practice::
           :title: Kafka Output Producer Authentication and Encryption

           Kafka authentication is a critical aspect of securing your data pipeline.
           Ensure that you have the following configurations in place:

           - Use SSL/mTLS encryption for data in transit.
           - Configure SASL or mTLS authentication for your Kafka clients.
           - Regularly rotate your Kafka credentials and secrets.
        """

    __slots__ = ("_producer", "_executor", "_poll_task", "_stopping", "_delivery_queue")

    def __init__(self, name: str, configuration: "ConfluentKafkaOutput.Config"):
        super().__init__(name, configuration)

    @property
    def config(self) -> Config:
        """Provides the properly typed rule configuration object"""
        return typing.cast(ConfluentKafkaOutput.Config, self._config)

    @property
    def _metrics(self) -> "ConfluentKafkaOutput.Metrics":
        """Provides the properly typed metrics object"""
        return typing.cast(ConfluentKafkaOutput.Metrics, self.metrics)

    @property
    def _kafka_config(self) -> dict:
        """Get the kafka configuration.

        Returns
        -------
        dict
            The kafka configuration.
        """
        injected_config = {
            "logger": logger,
            "stats_cb": self._stats_callback,
            "error_cb": self._error_callback,
        }
        DEFAULTS.update({"client.id": getfqdn()})
        return DEFAULTS | self.config.kafka_config | injected_config

    def _create_producer(self) -> Producer:
        return Producer(self._kafka_config)

    def _error_callback(self, error: KafkaException) -> None:
        """Callback for generic/global error events, these errors are typically
        to be considered informational since the client will automatically try to recover.
        Invoked from whichever thread calls poll()/flush() - not the event loop thread.

        Parameters
        ----------
        error : KafkaException
            the error that occurred
        """
        self.metrics.number_of_errors += 1
        logger.error("%s: %s", self.description, error)

    def _stats_callback(self, stats_raw: str) -> None:
        """Callback for statistics data. Invoked from whichever thread calls
        poll()/flush(), every `statistics.interval.ms` (configured separately).

        Parameters
        ----------
        stats_raw : str
            statistics from the underlying librdkafka library
            details about the data can be found here:
            https://github.com/confluentinc/librdkafka/blob/master/STATISTICS.md
        """
        stats = self._decoder.decode(stats_raw)
        self.metrics.librdkafka_age += stats.get("age", DEFAULT_RETURN)
        self.metrics.librdkafka_msg_cnt += stats.get("msg_cnt", DEFAULT_RETURN)
        self.metrics.librdkafka_msg_size += stats.get("msg_size", DEFAULT_RETURN)
        self.metrics.librdkafka_msg_max += stats.get("msg_max", DEFAULT_RETURN)
        self.metrics.librdkafka_msg_size_max += stats.get("msg_size_max", DEFAULT_RETURN)
        self.metrics.librdkafka_tx += stats.get("tx", DEFAULT_RETURN)
        self.metrics.librdkafka_tx_bytes += stats.get("tx_bytes", DEFAULT_RETURN)
        self.metrics.librdkafka_rx += stats.get("rx", DEFAULT_RETURN)
        self.metrics.librdkafka_rx_bytes += stats.get("rx_bytes", DEFAULT_RETURN)
        self.metrics.librdkafka_txmsgs += stats.get("txmsgs", DEFAULT_RETURN)
        self.metrics.librdkafka_txmsg_bytes += stats.get("txmsg_bytes", DEFAULT_RETURN)

    def _describe(self) -> str:
        """Get name of Kafka endpoint with the bootstrap server."""
        return (
            f"{super()._describe()} - Kafka Output: "
            f"{self.config.kafka_config.get('bootstrap.servers')}"
        )

    @cached_property
    def _delivery_backoff(self) -> Backoff:
        return Backoff(
            initial=self.config.delivery_retry_initial_backoff,
            maximum=self.config.delivery_retry_max_backoff,
        )

    @cached_property
    def _queue_full_backoff(self) -> Backoff:
        return Backoff(
            initial=self.config.queue_full_retry_initial_backoff,
            maximum=self.config.queue_full_retry_max_backoff,
        )

    @cached_property
    def _circuit_breaker(self) -> BlockingCircuitBreaker:
        return BlockingCircuitBreaker(
            backoff=self._delivery_backoff,
            max_retries=self.config.max_delivery_retries,
            is_transient=self._is_transient_delivery_error,
            on_transient_failure=self._count_delivery_retry,
            concurrency=self.config.redelivery_concurrency,
        )

    def _is_transient_delivery_error(self, error: Exception) -> bool:
        """Whether the circuit breaker should retry this delivery failure."""
        if not isinstance(error, KafkaException):
            return False
        kafka_error = error.args[0]
        return bool(kafka_error.retriable()) and not kafka_error.fatal()

    def _count_delivery_retry(self, error: Exception) -> None:
        self._metrics.number_of_delivery_retries += 1
        logger.info("retrying delivery after retryable error: %s", error)

    def _produce(self, target: str, payload: bytes) -> "asyncio.Future[Any]":
        """Produces one message. Synchronous and non-blocking: `produce()`
        only enqueues locally; raises `BufferError` immediately if that local
        buffer is full (see `_enqueue`), the same way regardless of whether
        this is the first attempt or a circuit-breaker redelivery.

        The delivery callback fires from whichever thread calls poll()/flush()
        (see `_poll_loop`), never the event loop's own thread - but it does
        *not* resolve the future itself. Resolving a future from another
        thread needs a thread-safe wakeup for every single one (measured:
        this was the actual throughput bottleneck, dwarfing every Kafka-level
        tuning knob - one wakeup per message where one per *poll cycle* would
        do). Instead, the callback only hands the outcome to a thread-safe
        queue; `_poll_loop` resolves everything it collected in one go, right
        after `poll()` returns - which is already back on the event loop's
        own thread, so no cross-thread signaling is needed for that part at
        all (see `_drain_delivery_queue`)."""
        future: "asyncio.Future[Any]" = asyncio.get_running_loop().create_future()

        def on_delivery(err, msg) -> None:
            self._delivery_queue.put_nowait((future, err, msg))

        self._producer.produce(target, value=payload, on_delivery=on_delivery)
        return future

    def _drain_delivery_queue(self) -> None:
        """Resolves every delivery report collected by `on_delivery` callbacks
        since the last drain. Only ever called from `_poll_loop`, i.e. always
        on the event loop's own thread - safe to resolve futures directly."""
        while True:
            try:
                future, err, msg = self._delivery_queue.get_nowait()
            except queue.Empty:
                return
            if future.done():
                continue
            if err is not None:
                future.set_exception(KafkaException(err))
            else:
                future.set_result(msg)

    async def _enqueue(self, target: str, payload: bytes) -> "asyncio.Future[Any]":
        """Produces one message, retrying a full local buffer with its own
        backoff (see module docstring).

        Deliberately a plain loop, not `async for ... in Backoff.attempts()`:
        this runs once per message and returns early on the common (success)
        path, which - measured - left an async generator suspended-then-
        abandoned on every single call, triggering asyncio's generator
        finalization machinery (including an extra `create_task`) at a cost
        that mattered at volume."""
        attempt = 0
        max_retries = self.config.max_queue_full_retries
        while max_retries is None or attempt <= max_retries:
            if attempt:
                await self._queue_full_backoff.sleep(attempt)
            attempt += 1
            try:
                return self._produce(target, payload)
            except BufferError:
                self._metrics.number_of_queue_full_retries += 1
                logger.debug("producer queue full, retrying enqueue (attempt %d)", attempt)
        raise RetriesExhaustedError(f"queue-full retries exhausted after {attempt} attempts")

    async def _redeliver(self, delivery: _Delivery) -> Any:
        """Re-enqueues one event, for the circuit breaker to retry."""
        delivery.future = await self._enqueue(delivery.target, delivery.payload)
        return await delivery.future

    async def _deliver(self, delivery: _Delivery) -> Any:
        """Resolves one event's delivery, handing transient failures to the
        circuit breaker."""
        try:
            return await delivery.future
        except Exception as error:  # pylint: disable=broad-except
            if not self._is_transient_delivery_error(error):
                raise
            return await self._circuit_breaker.call(partial(self._redeliver, delivery))

    async def _resolve_event(self, delivery: _Delivery) -> None:
        """Resolves one event: stored on success, marked failed otherwise."""
        try:
            await self._deliver(delivery)
            delivery.event.stored = True
        except Exception as error:  # pylint: disable=broad-except
            logger.debug("failed to deliver event %s", delivery.event, exc_info=True)
            delivery.event.mark_failed(error)

    @Metric.measure_time_async(metric_name="processing_time_per_event")
    @Metric.measure_time_async(metric_name="send_time_per_batch")
    async def _store(self, events: Sequence[OutputEvent]) -> None:
        """Enqueues every event, then resolves each one's delivery outcome.
        Delivery reports are serviced by the background poll loop (see
        `_poll_loop`), independent of this call - nothing here calls
        `flush()`, which would force a blocking drain of everything
        currently in flight, not just this batch's messages."""
        pending: list[_Delivery] = []
        for event in events:
            target = event.output_target if event.output_target is not None else self.config.topic
            try:
                payload = self._encoder.encode(event.data)
            except (ValueError, TypeError) as error:
                logger.info("failed to serialize event %s", event, exc_info=True)
                event.mark_failed(error)
                continue
            try:
                future = await self._enqueue(target, payload)
            except Exception as error:  # pylint: disable=broad-except
                logger.error("failed to enqueue event %s", event, exc_info=True)
                event.mark_failed(error)
                continue
            pending.append(_Delivery(event, target, payload, future))

        if not pending:
            return

        # Gathering the futures directly - not wrapped in a per-event
        # coroutine - matters at volume: measured ~3.6x less overhead than
        # asyncio.gather() spawning a Task per event, since these futures
        # are already awaitable as-is. Only the (typically small) subset
        # that didn't resolve cleanly needs the full retry-handling path.
        results = await asyncio.gather(*(d.future for d in pending), return_exceptions=True)
        retryable = []
        for delivery, result in zip(pending, results):
            if isinstance(result, BaseException):
                retryable.append(delivery)
            else:
                delivery.event.stored = True
        if retryable:
            await asyncio.gather(*(self._resolve_event(delivery) for delivery in retryable))

    async def _poll_loop(self) -> None:
        """Continuously services delivery reports and other librdkafka
        callbacks on a dedicated thread, independent of any `_store()` call -
        the standard librdkafka usage pattern of producing from the
        application and polling from a dedicated thread/task. Drains
        whatever landed in the delivery queue right after each poll cycle,
        back on the event loop's own thread (see `_produce`)."""
        loop = asyncio.get_running_loop()
        while not self._stopping:
            await loop.run_in_executor(self._executor, self._producer.poll, POLL_TIMEOUT_S)
            self._drain_delivery_queue()

    async def health(self) -> bool:  # type: ignore[override]
        """Check the health of kafka producer."""
        loop = asyncio.get_running_loop()
        try:
            metadata = await loop.run_in_executor(
                self._executor, self._producer.list_topics, None, self.config.health_timeout
            )
        except KafkaException as error:
            logger.error("Health check failed: %s", error)
            self.metrics.number_of_errors += 1
            return False

        if self.config.topic not in metadata.topics:
            logger.error("Topic  '%s' does not exit", self.config.topic)
            return False

        return await super().health()

    async def setup(self) -> None:
        """Set up the confluent kafka output connector and start its
        background poll loop."""
        self._executor = ThreadPoolExecutor(max_workers=self.config.max_workers)
        self._producer = self._create_producer()
        self._delivery_queue = queue.SimpleQueue()
        self._stopping = False
        self._poll_task = asyncio.create_task(self._poll_loop())

        try:
            await super().setup()
        except KafkaException as error:
            raise FatalOutputError.from_error(
                self, error, "could not setup kafka producer"
            ) from error

    async def shut_down(self) -> None:
        """Stop the background poll loop, flush any remaining messages, and
        shut down the executor."""
        self._stopping = True
        await self._poll_task

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._producer.flush)
        self._drain_delivery_queue()
        await loop.run_in_executor(None, self._executor.shutdown)

        await super().shut_down()
