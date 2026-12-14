"""
ConfluentKafkaOutput
====================

This section contains the connection settings for ConfluentKafka, the default
topic and the flush timeout.

This connector uses the synchronous producer as a batch needs no asynchronous callbacks.
Each batch is produced with :code:`produce_batch` and flushed on a single dedicated
thread, which also closes the producer.
The metadata request of the health check runs on a thread of its own,
so a flush waiting for delivery does not block it.
librdkafka allows concurrent calls and only binds callbacks to the thread that polls or flushes.
Delivery reports are served by that flush, so events are marked stored or failed before
:code:`store` returns.

By default a batch waits until every message is delivered, while librdkafka retries
with backoff and reconnects on its own.
A broker outage stalls the batch and applies backpressure towards the input.
Errors that cannot succeed on retry (e.g. message too large) fail the affected events right away.
Set :code:`message.timeout.ms` in :code:`kafka_config` to fail undelivered events
after a fixed time instead.

Example
^^^^^^^
..  code-block:: yaml
    :linenos:

    output:
      my_confluent_kafka_output:
        type: confluentkafka_output
        topic: my_default_topic
        kafka_config:
            bootstrap.servers: "127.0.0.1:9092,127.0.0.1:9093"
            compression.type: "gzip"
            request.required.acks: "-1"
            queue.buffering.max.ms: "0.5"
"""

import asyncio
import logging
import threading
import time
import typing
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property, partial
from socket import getfqdn
from types import MappingProxyType

from attrs import define, field, validators
from confluent_kafka import KafkaError, KafkaException, Message, Producer

from logprep.metrics.metrics import CounterMetric, GaugeMetric, HistogramMetric, Metric
from logprep.ng.abc.event import LogEvent, OutputEvent
from logprep.ng.abc.output import FatalOutputError, Output
from logprep.util.environ import ENV_VARS
from logprep.util.validators import keys_in_validator

DEFAULT_CONFIG = {
    "request.required.acks": "-1",
    "linger.ms": "0.5",
    "compression.codec": "none",
    "queue.buffering.max.messages": "100000",
    "statistics.interval.ms": "1000",
    "message.timeout.ms": "0",
}

_CALLBACK_KEYS = (
    "logger",
    "error_cb",
    "stats_cb",
    "throttle_cb",
    "oauth_cb",
    "on_delivery",
    "dr_cb",
    "dr_msg_cb",
)
"""Callback properties, which a yaml configuration can and should not provide"""

REJECTED_CONFIG = {
    "enable.idempotence": "use enable_idempotence instead",
    "transactional.id": "transactions are not supported",
} | {key: "callbacks cannot be configured" for key in _CALLBACK_KEYS}
"""Keys not allowed to be set & corresponding hint"""


def _validate_supported_options(_, attribute, kafka_config: Mapping[str, str]) -> None:
    rejected = kafka_config.keys() & REJECTED_CONFIG.keys()
    if rejected:
        reasons = "; ".join(f"{key}: {REJECTED_CONFIG[key]}" for key in sorted(rejected))
        raise ValueError(f"{attribute.name} contains unsupported entries: {reasons}")


_MISSING_STATISTIC = 0
"""Reported for a statistic librdkafka does not include"""

_FLUSH_SLICE_S = 1.0
"""How often a flush checks whether to give up early"""

logger = logging.getLogger("KafkaOutput")

_T = typing.TypeVar("_T")


class ConfluentKafkaOutput(Output):
    """A kafka connector that serves as output connector."""

    @define(kw_only=True, slots=False)
    class Metrics(Output.Metrics):  # pylint: disable=too-many-instance-attributes
        """Metrics for ConfluentKafkaOutput"""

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

        number_of_serialization_errors: CounterMetric = field(
            factory=lambda: CounterMetric(
                description="Number of events that could not be serialized",
                name="confluent_kafka_output_number_of_serialization_errors",
            )
        )
        """Number of events that could not be serialized"""

        send_time_per_batch: HistogramMetric = field(
            factory=lambda: HistogramMetric(
                description="Time in seconds to store one batch of events",
                name="confluent_kafka_output_send_time_per_batch",
            )
        )
        """Time in seconds to store one batch of events"""

    @define(kw_only=True, slots=False)
    class Config(Output.Config):
        """Kafka output connector specific configurations"""

        topic: str = field(validator=validators.instance_of(str))
        """The topic into which the processed events should be written to."""

        enable_idempotence: bool = field(default=True, validator=validators.instance_of(bool))
        """
        Eliminates duplicates caused by librdkafka's own retries and keeps the message order.
        Requires :code:`acks` to be :code:`all` and at most 5 in-flight requests per connection;
        conflicting :code:`kafka_config` entries fail the setup.
        Disable it for brokers < 2.8 with ACLs enabled but no :code:`IdempotentWrite` permission,
        or for topics with a message format before v2.
        Messages timed out by :code:`message.timeout.ms` or purged on cancellation or shutdown,
        and events reprocessed after a restart can still be duplicated.
        Defaults to :code:`true`.
        """

        use_event_id_as_key: bool = field(default=False, validator=validators.instance_of(bool))
        """
        Uses the event id as message key, so consumers can identify duplicates by key.
        Keyed messages are spread over all partitions of a topic instead of sticking to
        one, which reduces batching.
        Defaults to :code:`false`.
        """

        kafka_config: MappingProxyType[str, str] = field(
            validator=(
                validators.deep_mapping(
                    mapping_validator=validators.instance_of(MappingProxyType),
                    key_validator=validators.instance_of(str),
                    value_validator=validators.instance_of(str),
                ),
                partial(keys_in_validator, expected_keys=["bootstrap.servers"]),
                _validate_supported_options,
            ),
            converter=MappingProxyType,
        )
        """ Kafka configuration for the kafka client.
        At minimum the following keys must be set:

        - bootstrap.servers (STRING): a comma separated list of kafka brokers

        "client.id" defaults to the POD_NAME environment variable, else the host's FQDN.
        Some keys are rejected, see :code:`REJECTED_CONFIG`.

        For additional configuration options see the official:
        `librdkafka docs <https://github.com/edenhill/librdkafka/blob/master/CONFIGURATION.md>`_.

        .. datatemplate:import-module:: logprep.ng.connector.confluent_kafka.output
            :template: defaults-renderer.tmpl

        .. security-best-practice::
           :title: Kafka Output Producer Authentication and Encryption

           Kafka authentication is a critical aspect of securing your data pipeline.
           Ensure that you have the following configurations in place:

           - Use SSL/mTLS encryption for data in transit.
           - Configure SASL or mTLS authentication for your Kafka clients.
           - Regularly rotate your Kafka credentials and secrets.
        """

    __slots__ = ["_producer", "_executor", "_fatal_error", "_stopping"]

    _producer: Producer | None
    _executor: ThreadPoolExecutor | None
    """Single thread for producing, flushing and closing via the producer"""

    _fatal_error: KafkaError | None
    """Propagates error from threaded error callback to the caller of `store`"""

    def __init__(self, name: str, configuration: "ConfluentKafkaOutput.Config"):
        super().__init__(name, configuration)
        self._producer = None
        self._executor = None
        self._fatal_error: KafkaError | None = None
        self._stopping = threading.Event()

    @cached_property
    def config(self) -> Config:
        """Provides the properly typed configuration object"""
        return typing.cast(ConfluentKafkaOutput.Config, self._config)

    @cached_property
    def _metrics(self) -> Metrics:
        """Provides the properly typed metrics object"""
        return typing.cast(ConfluentKafkaOutput.Metrics, self.metrics)

    @property
    def _kafka_config(self) -> dict:
        """Get the kafka configuration"""
        callbacks = {
            "logger": logger,
            "stats_cb": self._stats_callback,
            "error_cb": self._error_callback,
        }
        client_id = {"client.id": ENV_VARS.get("POD_NAME") or getfqdn()}
        idempotence = {"enable.idempotence": "true" if self.config.enable_idempotence else "false"}
        return DEFAULT_CONFIG | client_id | self.config.kafka_config | idempotence | callbacks

    def _error_callback(self, error: KafkaError) -> None:
        """librdkafka recovers from non-fatal errors itself. A fatal one fails the next
        `store`, as the producer cannot deliver anymore. Must not raise."""
        if error.fatal():
            self._fatal_error = error
            logger.error("kafka client failed fatally: %s", error)
            return
        self._metrics.number_of_warnings.inc(1)
        logger.warning("kafka client error, retrying: %s", error)

    def _stats_callback(self, stats_raw: str) -> None:
        """Set the librdkafka metrics. Must not raise.

        Parameters
        ----------
        stats_raw : str
            statistics from the underlying librdkafka library; see also
            https://github.com/confluentinc/librdkafka/blob/master/STATISTICS.md
        """

        stats = self._decoder.decode(stats_raw)
        self._metrics.librdkafka_age.set(stats.get("age", _MISSING_STATISTIC))
        self._metrics.librdkafka_msg_cnt.set(stats.get("msg_cnt", _MISSING_STATISTIC))
        self._metrics.librdkafka_msg_size.set(stats.get("msg_size", _MISSING_STATISTIC))
        self._metrics.librdkafka_msg_max.set(stats.get("msg_max", _MISSING_STATISTIC))
        self._metrics.librdkafka_msg_size_max.set(stats.get("msg_size_max", _MISSING_STATISTIC))
        self._metrics.librdkafka_tx.set(stats.get("tx", _MISSING_STATISTIC))
        self._metrics.librdkafka_tx_bytes.set(stats.get("tx_bytes", _MISSING_STATISTIC))
        self._metrics.librdkafka_rx.set(stats.get("rx", _MISSING_STATISTIC))
        self._metrics.librdkafka_rx_bytes.set(stats.get("rx_bytes", _MISSING_STATISTIC))
        self._metrics.librdkafka_txmsgs.set(stats.get("txmsgs", _MISSING_STATISTIC))
        self._metrics.librdkafka_txmsg_bytes.set(stats.get("txmsg_bytes", _MISSING_STATISTIC))

    def _describe(self) -> str:
        """Get name of Kafka endpoint and bootstrap servers"""
        return (
            f"{super()._describe()} - Kafka Output: {self.config.kafka_config['bootstrap.servers']}"
        )

    async def _run(self, func: Callable[[], _T]) -> _T:
        """Run a blocking producer call on the producer thread"""
        assert self._executor is not None, "output not initialized"
        return await asyncio.get_running_loop().run_in_executor(self._executor, func)

    @Metric.measure_time(metric_name="processing_time_per_event")
    @Metric.measure_time(metric_name="send_time_per_batch")
    async def _store(self, events: Sequence[OutputEvent]) -> None:
        abort = threading.Event()
        try:
            await self._run(partial(self._produce_and_flush, events, abort))
        except asyncio.CancelledError:
            abort.set()
            raise
        if self._fatal_error is not None:
            raise FatalOutputError.from_message(
                self, f"kafka client failed fatally: {self._fatal_error}"
            )

    def _produce_and_flush(self, events: Sequence[OutputEvent], abort: threading.Event) -> None:
        """Produce all events and wait until each one is delivered, failed or purged"""
        for topic, topic_events in self._group_by_topic(events).items():
            self._produce_batch(topic, topic_events)
        remaining = self._flush(abort)
        if remaining:
            logger.error("%d messages not delivered, purging them", remaining)
            self._purge()

    def _flush(self, abort: threading.Event) -> int:
        """Wait until delivered or failed, in slices to react to an abort or stop.
        Returns the number of undelivered messages."""
        assert self._producer is not None, "output not initialized"

        start = time.monotonic()
        stalled = False

        while True:
            remaining = self._producer.flush(_FLUSH_SLICE_S)

            if remaining == 0:
                if stalled:
                    logger.info("messages delivered after %.1fs", time.monotonic() - start)
                return 0

            if abort.is_set() or self._stopping.is_set():
                return remaining

            if not stalled:
                logger.warning("%d messages not delivered yet, waiting for delivery", remaining)
                stalled = True

    def _group_by_topic(self, events: Sequence[OutputEvent]) -> dict[str, list[OutputEvent]]:
        by_topic: dict[str, list[OutputEvent]] = {}
        for event in events:
            topic = event.output_target if event.output_target is not None else self.config.topic
            by_topic.setdefault(topic, []).append(event)
        return by_topic

    def _produce_batch(self, topic: str, events: list[OutputEvent]) -> None:
        """Queue events in one call. Messages librdkafka rejects right away
        (e.g. queue full) get an `_error` and no delivery report."""
        assert self._producer is not None, "output not initialized"

        messages, produced = [], []
        for event in events:
            try:
                value = self._encoder.encode(event.data)
            except Exception as error:  # pylint: disable=broad-exception-caught
                logger.info("failed to serialize event", exc_info=True)
                self._metrics.number_of_serialization_errors.inc(1)
                event.mark_failed(error)
                continue
            message = {"value": value, "callback": partial(self._on_delivery, event)}
            # TODO changes with #1093 as all relevant forms of OutputEvent will carry an event_id
            if self.config.use_event_id_as_key and isinstance(event, LogEvent) and event.event_id:
                message["key"] = event.event_id
            messages.append(message)
            produced.append(event)
        if not messages:
            return
        try:
            self._producer.produce_batch(topic, messages)
        except Exception as error:  # pylint: disable=broad-exception-caught
            # failing here leaves no message queued, so no late delivery report follows
            logger.error("failed to produce %d messages to %s", len(messages), topic, exc_info=True)
            for event in produced:
                event.mark_failed(error)
            return
        for event, message in zip(produced, messages):
            if "_error" in message:
                event.mark_failed(KafkaException(message["_error"]))

    def _purge(self) -> None:
        """Drop all pending messages; their delivery reports fail the events.
        Purging in-flight messages too guarantees no report arrives after this call."""
        assert self._producer is not None, "output not initialized"
        self._producer.purge(in_queue=True, in_flight=True, blocking=True)
        self._producer.poll(0)

    @staticmethod
    def _on_delivery(event: OutputEvent, error: KafkaError | None, _: Message) -> None:
        if error is not None:
            event.mark_failed(KafkaException(error))
        else:
            event.stored = True

    async def health(self) -> bool:  # type: ignore[override]
        """Ask the broker whether the default topic exists. Unhealthy after a fatal error.
        Not run on the producer thread, so a flush waiting for delivery does not block it."""

        if self._producer is None or self._fatal_error is not None or not await super().health():
            return False

        try:
            metadata = await asyncio.to_thread(
                self._producer.list_topics, timeout=self.config.health_timeout
            )
        except KafkaException as error:
            self._metrics.number_of_errors.inc(1)
            logger.error("health check failed: %s", error)
            return False
        if self.config.topic not in metadata.topics:
            self._metrics.number_of_errors.inc(1)
            logger.error("topic %s does not exist", self.config.topic)
            return False
        return True

    async def setup(self) -> None:
        """Set the confluent kafka output connector"""
        try:
            self._producer = Producer(self._kafka_config)
        except KafkaException as error:
            raise FatalOutputError.from_error(
                self, error, "could not setup kafka producer"
            ) from error
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.name)
        await super().setup()

    async def shut_down(self) -> None:
        """Stop a flush waiting for delivery, drop undelivered messages, close the producer.
        Also called after a failed setup; the component is not set up again afterwards."""
        self._stopping.set()  # a store still waiting would block the producer thread otherwise
        if self._producer is not None:
            await self._run(self._close_producer)
            self._producer = None
        if self._executor:
            self._executor.shutdown()
            self._executor = None
        await super().shut_down()

    def _close_producer(self) -> None:
        assert self._producer is not None, "output not initialized"

        self._producer.poll(0)  # serve pending events which would mess with `len`
        if remaining := len(self._producer):
            # every store waits for its messages, so only an aborted store leaves some behind
            self._metrics.number_of_errors.inc(remaining)
            logger.error("%d messages not delivered on shutdown, purging them", remaining)
            self._purge()
        self._producer.close()
