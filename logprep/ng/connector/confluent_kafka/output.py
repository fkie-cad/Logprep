"""
ConfluentKafkaOutput
====================

This section contains the connection settings for ConfluentKafka, the default
topic and the flush timeout.

This connector uses the synchronous producer as a batch needs no asynchronous callbacks.
Each batch is produced with :code:`produce_batch` and flushed
once on a single dedicated thread, which owns the producer exclusively.
Delivery reports are served by that flush, so events are marked stored or failed before
:code:`store` returns.
Message headers are not supported by :code:`produce_batch`.

Example
^^^^^^^
..  code-block:: yaml
    :linenos:

    output:
      my_confluent_kafka_output:
        type: confluentkafka_output
        topic: my_default_topic
        flush_timeout: 30
        kafka_config:
            bootstrap.servers: "127.0.0.1:9092,127.0.0.1:9093"
            compression.type: "gzip"
            request.required.acks: "-1"
            queue.buffering.max.ms: "0.5"
"""

import asyncio
import logging
import typing
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property, partial
from socket import getfqdn
from types import MappingProxyType

from attrs import define, field, validators
from confluent_kafka import KafkaError, KafkaException, Message, Producer

from logprep.metrics.metrics import GaugeMetric, Metric
from logprep.ng.abc.event import OutputEvent
from logprep.ng.abc.output import FatalOutputError, Output
from logprep.util.environ import ENV_VARS
from logprep.util.validators import keys_in_validator

DEFAULT_CONFIG = {
    "request.required.acks": "-1",
    "linger.ms": "0.5",
    "compression.codec": "none",
    "queue.buffering.max.messages": "100000",
    "statistics.interval.ms": "1000",
}

_MISSING_STATISTIC = 0
"""Reported for a statistic librdkafka does not include"""

logger = logging.getLogger("KafkaOutput")

_T = typing.TypeVar("_T")


class ConfluentKafkaOutput(Output):
    """A kafka connector that serves as output connector."""

    @define(kw_only=True, slots=False)
    class Metrics(Output.Metrics):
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

    @define(kw_only=True, slots=False)
    class Config(Output.Config):
        """Kafka output connector specific configurations"""

        topic: str = field(validator=validators.instance_of(str))
        """The topic into which the processed events should be written to."""

        flush_timeout: float = field(
            validator=(validators.instance_of(float), validators.gt(0)),
            converter=float,
            default=30.0,
        )
        """
        Maximum number of seconds to wait for all events of a batch to be delivered.
        Events not delivered by then are purged from the producer and marked as failed.
        Messages already sent to the broker may still have been written, so a retry
        can produce duplicates. Defaults to 30.
        """

        kafka_config: MappingProxyType[str, str] = field(
            validator=(
                validators.deep_mapping(
                    mapping_validator=validators.instance_of(MappingProxyType),
                    key_validator=validators.instance_of(str),
                    value_validator=validators.instance_of(str),
                ),
                partial(keys_in_validator, expected_keys=["bootstrap.servers"]),
            ),
            converter=MappingProxyType,
        )
        """ Kafka configuration for the kafka client.
        At minimum the following keys must be set:

        - bootstrap.servers (STRING): a comma separated list of kafka brokers

        "client.id" defaults to the POD_NAME environment variable, else the host's FQDN.

        For additional configuration options see the official:
        `librdkafka configuration <https://github.com/edenhill/librdkafka/blob/master/CONFIGURATION.md>`_.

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

    __slots__ = ["_producer", "_executor", "_fatal_error"]

    _producer: Producer
    _executor: ThreadPoolExecutor

    def __init__(self, name: str, configuration: "ConfluentKafkaOutput.Config"):
        super().__init__(name, configuration)
        self._producer = None  # type: ignore[assignment]
        self._executor = None  # type: ignore[assignment]
        self._fatal_error: KafkaError | None = None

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
        return DEFAULT_CONFIG | client_id | self.config.kafka_config | callbacks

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
        return await asyncio.get_running_loop().run_in_executor(self._executor, func)

    @Metric.measure_time()
    async def _store(self, events: Sequence[OutputEvent]) -> None:
        await self._run(partial(self._produce_and_flush, events))
        if self._fatal_error is not None:
            raise FatalOutputError.from_message(
                self, f"kafka client failed fatally: {self._fatal_error}"
            )

    def _produce_and_flush(self, events: Sequence[OutputEvent]) -> None:
        """Produce all events and wait until each one is delivered, failed or purged"""
        for topic, topic_events in self._group_by_topic(events).items():
            self._produce_batch(topic, topic_events)
        remaining = self._producer.flush(self.config.flush_timeout)
        if remaining:
            logger.error(
                "%d messages not delivered within %.1fs, purging them",
                remaining,
                self.config.flush_timeout,
            )
            self._purge()

    def _group_by_topic(self, events: Sequence[OutputEvent]) -> dict[str, list[OutputEvent]]:
        by_topic: dict[str, list[OutputEvent]] = {}
        for event in events:
            topic = event.output_target if event.output_target is not None else self.config.topic
            by_topic.setdefault(topic, []).append(event)
        return by_topic

    def _produce_batch(self, topic: str, events: list[OutputEvent]) -> None:
        """Queue events in one call. Messages librdkafka rejects right away
        (e.g. queue full) get an `_error` and no delivery report."""
        messages, produced = [], []
        for event in events:
            try:
                value = self._encoder.encode(event.data)
            except Exception as error:  # pylint: disable=broad-exception-caught
                event.mark_failed(error)
                continue
            messages.append({"value": value, "callback": partial(self._on_delivery, event)})
            produced.append(event)
        if not messages:
            return
        try:
            self._producer.produce_batch(topic, messages)
        except Exception as error:  # pylint: disable=broad-exception-caught
            for event in produced:
                event.mark_failed(error)
            return
        for event, message in zip(produced, messages):
            if "_error" in message:
                event.mark_failed(KafkaException(message["_error"]))

    def _purge(self) -> None:
        """Drop all pending messages; their delivery reports fail the events.
        Purging in-flight messages too guarantees no report arrives after this call."""
        self._producer.purge(in_queue=True, in_flight=True, blocking=True)
        self._producer.poll(0)

    @staticmethod
    def _on_delivery(event: OutputEvent, error: KafkaError | None, _: Message) -> None:
        if error is not None:
            event.mark_failed(KafkaException(error))
        else:
            event.stored = True

    async def health(self) -> bool:  # type: ignore[override]
        """Ask the broker whether the default topic exists.
        Runs on the producer thread, so it waits for a running flush."""
        if not await super().health():
            return False

        try:
            metadata = await self._run(
                partial(self._producer.list_topics, timeout=self.config.health_timeout)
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
        # all further producer calls run on this thread, see module docstring
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.name)
        await super().setup()

    async def shut_down(self) -> None:
        """Deliver pending messages within `flush_timeout`, then close the producer"""
        if self._producer is not None:
            await self._run(self._close_producer)
            self._producer = None  # type: ignore[assignment]
        if self._executor is not None:
            self._executor.shutdown()
            self._executor = None  # type: ignore[assignment]
        await super().shut_down()

    def _close_producer(self) -> None:
        remaining = self._producer.flush(self.config.flush_timeout)
        if remaining:
            self._metrics.number_of_errors.inc(remaining)
            logger.error("%d messages lost on shutdown", remaining)
            self._purge()
        self._producer.close()
