# pylint: disable=duplicate-code
# pylint: disable=missing-docstring
# pylint: disable=protected-access
# pylint: disable=attribute-defined-outside-init
# pylint: disable=unused-argument
# pylint: disable=too-many-public-methods

import asyncio
import json
import socket
import threading
import time
from collections.abc import Callable, Sequence
from copy import deepcopy
from pathlib import Path
from unittest import mock

import pytest
from confluent_kafka import KafkaError, KafkaException, Producer

from logprep.factory import Factory
from logprep.factory_error import InvalidConfigurationError
from logprep.ng.abc.output import FatalOutputError
from logprep.ng.connector.confluent_kafka.output import _FLUSH_SLICE_S as FLUSH_SLICE_S
from logprep.ng.connector.confluent_kafka.output import (
    DEFAULT_CONFIG,
    REJECTED_CONFIG,
    ConfluentKafkaOutput,
)
from logprep.ng.connector.confluent_kafka.output import logger as kafka_output_logger
from tests.unit.ng.connector.base import BaseOutputTestCase

MODULE = "logprep.ng.connector.confluent_kafka.output"
KAFKA_STATS_JSON_PATH = "tests/testdata/kafka_stats_return_value.json"


class ProducerStub:
    """Collects delivery callbacks on produce_batch and serves them on flush, like librdkafka.

    `outcomes` holds one entry per flush: a list of per-message results
    (`True` delivered, `False` failed) or an exception raised by flush.
    Without a queued entry, flush delivers everything.
    """

    def __init__(self) -> None:
        self.mock = mock.MagicMock(spec=Producer)
        self.callbacks: list[Callable] = []
        self.outcomes: list[list[bool] | Exception] = []
        self.threads: set[threading.Thread] = set()
        self.mock.produce_batch.side_effect = self._produce_batch
        self.mock.flush.side_effect = self._flush

    def _produce_batch(self, topic, messages):
        self.threads.add(threading.current_thread())
        self.callbacks.extend(message["callback"] for message in messages)
        return len(messages)

    def produced(self) -> list[tuple[str, dict]]:
        """All (topic, message) pairs passed to produce_batch."""
        return [
            (call.args[0], message)
            for call in self.mock.produce_batch.call_args_list
            for message in call.args[1]
        ]

    def _flush(self, timeout=-1):
        self.threads.add(threading.current_thread())
        outcome = self.outcomes.pop(0) if self.outcomes else [True] * len(self.callbacks)
        if isinstance(outcome, Exception):
            raise outcome
        self.deliver(outcome)
        return 0

    def deliver(self, outcome: Sequence[bool], error_code=KafkaError._MSG_TIMED_OUT):
        callbacks, self.callbacks = self.callbacks, []
        for callback, delivered in zip(callbacks, outcome, strict=True):
            callback(None if delivered else KafkaError(error_code), mock.MagicMock())


def stalled_flush(producer: ProducerStub) -> Callable:
    """A flush that never delivers, like an unreachable broker"""

    def flush(timeout=-1):
        time.sleep(0.01)
        return len(producer.callbacks)

    return flush


async def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture(name="real_producer")
def fixture_real_producer():
    yield


@pytest.fixture(name="producer")
def fixture_producer(request):
    if fixture_real_producer.name in request.fixturenames:
        yield None
        return
    stub = ProducerStub()
    with mock.patch(f"{MODULE}.Producer", return_value=stub.mock) as producer_cls:
        stub.cls = producer_cls
        yield stub


@pytest.fixture(autouse=True)
def autouse_central_fixtures(producer):
    yield producer


class TestConfluentKafkaOutput(BaseOutputTestCase[ConfluentKafkaOutput]):

    CONFIG = {
        "type": "confluentkafka_output",
        "topic": "test_input_raw",
        "kafka_config": {
            "bootstrap.servers": "localhost:9092",
        },
    }

    expected_metrics = [
        "logprep_confluent_kafka_output_librdkafka_age",
        "logprep_confluent_kafka_output_librdkafka_msg_cnt",
        "logprep_confluent_kafka_output_librdkafka_msg_size",
        "logprep_confluent_kafka_output_librdkafka_msg_max",
        "logprep_confluent_kafka_output_librdkafka_msg_size_max",
        "logprep_confluent_kafka_output_librdkafka_tx",
        "logprep_confluent_kafka_output_librdkafka_tx_bytes",
        "logprep_confluent_kafka_output_librdkafka_rx",
        "logprep_confluent_kafka_output_librdkafka_rx_bytes",
        "logprep_confluent_kafka_output_librdkafka_txmsgs",
        "logprep_confluent_kafka_output_librdkafka_txmsg_bytes",
        "logprep_confluent_kafka_output_number_of_serialization_errors",
        "logprep_confluent_kafka_output_send_time_per_batch",
        "logprep_processing_time_per_event",
        "logprep_number_of_processed_events",
        "logprep_number_of_warnings",
        "logprep_number_of_errors",
    ]

    async def async_teardown(self):
        if not self.object._is_shut_down:  # shut_down is called at most once
            await self.object.shut_down()

    @pytest.fixture
    def mock_output_delivery_for_events(  # pylint: disable=arguments-differ
        self, producer
    ) -> Callable[[Sequence[list[bool] | Exception]], None]:
        def _set_outcomes(outcomes: Sequence[list[bool] | Exception]) -> None:
            producer.outcomes = list(outcomes)

        return _set_outcomes

    # configuration

    async def test_create_fails_for_unknown_option(self):
        config = deepcopy(self.CONFIG)
        config.update({"unknown_option": "bad value"})
        with pytest.raises(TypeError, match=r"unexpected keyword argument"):
            Factory.create({"test connector": config})

    async def test_raises_if_mandatory_kafka_config_not_set(self):
        config = deepcopy(self.CONFIG)
        config["kafka_config"].pop("bootstrap.servers")
        with pytest.raises(
            InvalidConfigurationError, match=r"keys are missing: {'bootstrap.servers'}"
        ):
            Factory.create({"test": config})

    async def test_message_timeout_defaults_to_waiting_until_delivered(self):
        assert self.object._kafka_config["message.timeout.ms"] == "0"

    async def test_message_timeout_can_be_configured(self):
        config = deepcopy(self.CONFIG)
        config["kafka_config"] = config["kafka_config"] | {"message.timeout.ms": "1500"}
        assert Factory.create({"test": config})._kafka_config["message.timeout.ms"] == "1500"

    @pytest.mark.parametrize("key", sorted(REJECTED_CONFIG))
    async def test_kafka_config_rejects_keys_set_by_logprep_or_unsupported(self, key):
        config = deepcopy(self.CONFIG)
        config["kafka_config"][key] = "value"
        with pytest.raises(ValueError, match=f"{key}: {REJECTED_CONFIG[key]}"):
            Factory.create({"test": config})

    async def test_keys_set_by_logprep_are_rejected(self):
        set_by_logprep = (
            self.object._kafka_config.keys()
            - DEFAULT_CONFIG.keys()
            - self.object.config.kafka_config.keys()
            - {"client.id"}
        )
        assert set_by_logprep
        assert set_by_logprep <= REJECTED_CONFIG.keys()

    @pytest.mark.parametrize("enabled, expected", [(False, "false"), (True, "true")])
    async def test_enable_idempotence_sets_client_config(self, enabled, expected):
        config = deepcopy(self.CONFIG) | {"enable_idempotence": enabled}
        connector = Factory.create({"test": config})
        assert connector._kafka_config["enable.idempotence"] == expected

    async def test_idempotence_is_enabled_by_default(self):
        assert self.object.config.enable_idempotence
        assert self.object._kafka_config["enable.idempotence"] == "true"

    async def test_event_id_key_is_disabled_by_default(self):
        assert not self.object.config.use_event_id_as_key

    async def test_kafka_config_is_immutable(self):
        with pytest.raises(TypeError):
            self.object.config.kafka_config["client.id"] = "test"

    async def test_kafka_config_rejects_non_string_values(self):
        config = deepcopy(self.CONFIG)
        config["kafka_config"]["request.required.acks"] = -1
        with pytest.raises(TypeError, match="kafka_config"):
            Factory.create({"test": config})

    async def test_client_id_is_set_to_hostname(self):
        assert self.object._kafka_config["client.id"] == socket.getfqdn()

    async def test_client_id_defaults_to_the_pod_name_if_set(self):
        with mock.patch(f"{MODULE}.ENV_VARS", {"POD_NAME": "logprep-0"}):
            assert self.object._kafka_config["client.id"] == "logprep-0"

    async def test_user_kafka_config_overrides_defaults(self):
        config = deepcopy(self.CONFIG)
        config["kafka_config"]["client.id"] = "custom"
        connector = Factory.create({"test": config})
        assert connector._kafka_config["client.id"] == "custom"

    # setup

    async def test_setup_creates_producer_with_kafka_config(self, producer):
        await self.object.setup()
        producer.cls.assert_called_once()
        kafka_config = producer.cls.call_args.args[0]
        assert kafka_config["bootstrap.servers"] == "localhost:9092"
        assert kafka_config["stats_cb"] == self.object._stats_callback
        assert kafka_config["error_cb"] == self.object._error_callback

    @pytest.mark.usefixtures("real_producer")
    async def test_setup_raises_fatal_output_error_on_invalid_kafka_config(self):
        config = deepcopy(self.CONFIG)
        config["kafka_config"]["no.such.option"] = "value"
        connector = Factory.create({"test connector": config})
        with pytest.raises(FatalOutputError, match="No such configuration property"):
            await connector.setup()
        await connector.shut_down()

    # callbacks

    async def test_error_callback_logs_and_counts_warning_for_recoverable_error(self):
        error = KafkaError(KafkaError._ALL_BROKERS_DOWN)
        with mock.patch.object(kafka_output_logger, "warning") as mock_warning:
            self.object._error_callback(error)
        mock_warning.assert_called_once()
        assert self.object.metrics.number_of_warnings.value == 1
        assert self.object.metrics.number_of_errors.value == 0
        assert self.object._fatal_error is None

    async def test_error_callback_records_fatal_error(self):
        error = KafkaError(KafkaError._FATAL, fatal=True)
        with mock.patch.object(kafka_output_logger, "error") as mock_error:
            self.object._error_callback(error)
        mock_error.assert_called_once()
        assert self.object._fatal_error is error

    async def test_store_raises_fatal_output_error_after_fatal_client_error(self, producer):
        await self.object.setup()
        event = self._create_log_event({"message": "test"})
        fatal = KafkaError(KafkaError._FATAL, fatal=True)

        def flush_failing_fatally(timeout=-1):
            self.object._error_callback(fatal)
            producer.deliver([False] * len(producer.callbacks), KafkaError._FATAL)
            return 0

        producer.mock.flush.side_effect = flush_failing_fatally
        with pytest.raises(FatalOutputError, match="failed fatally"):
            await self.object.store([event])
        assert self.object.metrics.number_of_errors.value == 1

    async def test_stats_callback_sets_metrics(self):
        stats_raw = Path(KAFKA_STATS_JSON_PATH).read_text("utf8")
        stats = json.loads(stats_raw)
        self.object._stats_callback(stats_raw)
        for metric in (name for name in dir(self.object.metrics) if name.startswith("librdkafka")):
            expected = stats.get(metric.removeprefix("librdkafka_"), 0)
            assert getattr(self.object.metrics, metric).value == expected, metric

    async def test_stats_callback_sets_age_metric(self):
        self.object._stats_callback(Path(KAFKA_STATS_JSON_PATH).read_text("utf8"))
        assert self.object.metrics.librdkafka_age.value == 1337

    # store

    async def test_store_sends_events_to_default_topic(self, producer):
        await self.object.setup()
        await self.object.store([self._create_log_event({"message": "test"})])
        assert [topic for topic, _ in producer.produced()] == ["test_input_raw"]

    async def test_store_sends_events_to_output_target(self, producer):
        await self.object.setup()
        event = self._create_log_event({"message": "test"}, output_target="other_topic")
        await self.object.store([event])
        assert [topic for topic, _ in producer.produced()] == ["other_topic"]

    async def test_store_produces_one_batch_per_topic(self, producer):
        await self.object.setup()
        events = [
            self._create_log_event({"message": "a1"}, output_target="a"),
            self._create_log_event({"message": "default"}),
            self._create_log_event({"message": "a2"}, output_target="a"),
            self._create_log_event({"message": "b"}, output_target="b"),
        ]
        await self.object.store(events)
        batches = {
            call.args[0]: [json.loads(m["value"])["message"] for m in call.args[1]]
            for call in producer.mock.produce_batch.call_args_list
        }
        assert batches == {"a": ["a1", "a2"], "test_input_raw": ["default"], "b": ["b"]}
        assert all(event.stored for event in events)

    async def test_store_sends_encoded_event_data(self, producer):
        await self.object.setup()
        event = self._create_log_event({"message": "test"})
        await self.object.store([event])
        [(_, message)] = producer.produced()
        assert json.loads(message["value"]) == event.data

    @pytest.mark.parametrize(
        "use_event_id_as_key, event_id, expected_key",
        [(True, "id-1", "id-1"), (True, None, None), (False, "id-1", None)],
    )
    async def test_store_sets_event_id_as_key_only_if_enabled_and_present(
        self, producer, use_event_id_as_key, event_id, expected_key
    ):
        config = deepcopy(self.CONFIG) | {"use_event_id_as_key": use_event_id_as_key}
        self.object = Factory.create({"test": config})
        self.object._wait_for_health = mock.AsyncMock()
        await self.object.setup()
        event = self._create_log_event({"message": "test"})
        event.event_id = event_id

        await self.object.store([event])

        [(_, message)] = producer.produced()
        assert message.get("key") == expected_key
        assert event.stored

    async def test_store_flushes_once_per_batch(self, producer):
        await self.object.setup()
        events = [self._create_log_event({"message": f"test {i}"}) for i in range(5)]
        await self.object.store(events)
        producer.mock.produce_batch.assert_called_once()
        assert len(producer.produced()) == 5
        producer.mock.flush.assert_called_once_with(FLUSH_SLICE_S)

    async def test_store_marks_delivered_events_stored(self):
        await self.object.setup()
        events = [self._create_log_event({"message": f"test {i}"}) for i in range(3)]
        await self.object.store(events)
        assert all(event.stored and not event.errors for event in events)

    async def test_store_marks_undelivered_events_failed(self, producer):
        await self.object.setup()
        delivered, undelivered = (self._create_log_event({"message": "test"}) for _ in range(2))
        producer.outcomes = [[True, False]]
        await self.object.store([delivered, undelivered])
        assert delivered.stored
        assert not undelivered.stored
        assert len(undelivered.errors) == 1
        assert isinstance(undelivered.errors[0], KafkaException)

    async def test_store_fails_only_messages_rejected_by_produce_batch(self, producer):
        await self.object.setup()
        events = [self._create_log_event({"message": f"test {i}"}) for i in range(3)]
        rejection = KafkaError(KafkaError._QUEUE_FULL)

        def reject_second_message(topic, messages):
            # librdkafka marks a rejected message with `_error` and never reports it
            messages[1]["_error"] = rejection
            producer.callbacks.extend(m["callback"] for m in messages if "_error" not in m)

        producer.mock.produce_batch.side_effect = reject_second_message
        await self.object.store(events)

        assert events[0].stored and events[2].stored
        assert not events[1].stored
        assert events[1].errors[0].args[0] == rejection

    async def test_store_fails_all_events_of_topic_if_produce_batch_raises(self, producer):
        await self.object.setup()
        failing = [self._create_log_event({"message": "a"}, output_target="a") for _ in range(2)]
        other = self._create_log_event({"message": "b"}, output_target="b")
        error = KafkaException("test error")
        produce_batch = producer.mock.produce_batch.side_effect

        def fail_for_topic_a(topic, messages):
            if topic == "a":
                raise error
            return produce_batch(topic, messages)

        producer.mock.produce_batch.side_effect = fail_for_topic_a
        with mock.patch.object(kafka_output_logger, "error") as mock_error:
            await self.object.store([*failing, other])
        assert all(event.errors == [error] for event in failing)
        assert other.stored
        mock_error.assert_called_once()

    async def test_store_fails_event_that_cannot_be_encoded(self, producer):
        await self.object.setup()
        unencodable = self._create_log_event({"message": object()})
        valid = self._create_log_event({"message": "test"})
        with mock.patch.object(kafka_output_logger, "info") as mock_info:
            await self.object.store([unencodable, valid])
        assert len(unencodable.errors) == 1
        assert valid.stored
        assert len(producer.produced()) == 1
        mock_info.assert_called_once()
        assert self.object.metrics.number_of_serialization_errors.value == 1

    async def test_store_fails_only_the_event_whose_encoding_raises_unexpectedly(self, producer):
        await self.object.setup()
        cyclic = {}
        cyclic["self"] = cyclic  # raises RecursionError, not an encoding error
        events = [
            self._create_log_event({"message": "a"}, output_target="a"),
            self._create_log_event({"message": "b", "cyclic": cyclic}, output_target="b"),
            self._create_log_event({"message": "c"}, output_target="b"),
        ]

        await self.object.store(events)

        assert events[0].stored and events[2].stored
        assert isinstance(events[1].errors[0], RecursionError)
        assert self.object.metrics.number_of_serialization_errors.value == 1

    async def test_store_skips_produce_batch_if_no_event_can_be_encoded(self, producer):
        await self.object.setup()
        event = self._create_log_event({"message": object()})
        await self.object.store([event])
        producer.mock.produce_batch.assert_not_called()
        assert len(event.errors) == 1

    async def test_store_waits_until_messages_are_delivered(self, producer):
        await self.object.setup()
        events = [self._create_log_event({"message": f"test {i}"}) for i in range(2)]
        flush = producer.mock.flush.side_effect
        stalled_flushes = iter([2, 2])  # broker unavailable for two slices

        def flush_after_outage(timeout):
            return next(stalled_flushes, None) or flush(timeout)

        producer.mock.flush.side_effect = flush_after_outage
        with mock.patch.object(kafka_output_logger, "warning") as mock_warning:
            await self.object.store(events)

        assert all(event.stored for event in events)
        assert producer.mock.flush.call_args_list == [mock.call(FLUSH_SLICE_S)] * 3
        mock_warning.assert_called_once()
        producer.mock.purge.assert_not_called()

    async def test_store_logs_delivery_after_a_stall(self, producer):
        await self.object.setup()
        flush = producer.mock.flush.side_effect
        stalled_flushes = iter([1])

        def flush_after_outage(timeout):
            return next(stalled_flushes, None) or flush(timeout)

        producer.mock.flush.side_effect = flush_after_outage
        with mock.patch.object(kafka_output_logger, "info") as mock_info:
            await self.object.store([self._create_log_event({"message": "test"})])

        mock_info.assert_called_once()
        assert mock_info.call_args.args[0] == "messages delivered after %.1fs"

    async def test_store_logs_no_delivery_message_without_a_stall(self, producer):
        await self.object.setup()
        with mock.patch.object(kafka_output_logger, "info") as mock_info:
            await self.object.store([self._create_log_event({"message": "test"})])
        mock_info.assert_not_called()

    async def test_cancelled_store_stops_waiting_and_purges(self, producer):
        await self.object.setup()
        producer.mock.flush.side_effect = stalled_flush(producer)
        store = asyncio.create_task(self.object.store([self._create_log_event({"m": 1})]))
        await wait_until(lambda: producer.mock.flush.call_count > 1)

        store.cancel()
        with pytest.raises(asyncio.CancelledError):
            await store

        await wait_until(lambda: producer.mock.purge.called)

    async def test_shut_down_stops_a_store_waiting_for_delivery(self, producer):
        await self.object.setup()
        producer.mock.flush.side_effect = stalled_flush(producer)
        event = self._create_log_event({"m": 1})
        store = asyncio.create_task(self.object.store([event]))
        await wait_until(lambda: producer.mock.flush.call_count > 1)

        await asyncio.wait_for(self.object.shut_down(), timeout=5)

        await asyncio.wait_for(store, timeout=5)
        assert event.is_failed()
        producer.mock.purge.assert_called()
        producer.mock.close.assert_called_once()

    async def test_store_does_not_purge_if_all_messages_delivered(self, producer):
        await self.object.setup()
        await self.object.store([self._create_log_event({"message": "test"})])
        producer.mock.purge.assert_not_called()

    async def test_executor_is_created_on_setup(self):
        assert self.object._executor is None
        await self.object.setup()
        assert self.object._executor is not None

    async def test_store_calls_producer_only_from_one_worker_thread(self, producer):
        await self.object.setup()
        for _ in range(3):
            await self.object.store([self._create_log_event({"message": "test"})])
        assert len(producer.threads) == 1
        assert threading.current_thread() not in producer.threads

    # health

    async def test_health_returns_true_if_topic_exists(self, producer):
        await self.object.setup()
        producer.mock.list_topics.return_value.topics = {"test_input_raw": mock.MagicMock()}
        assert await self.object.health()
        producer.mock.list_topics.assert_called_with(timeout=self.object.config.health_timeout)

    async def test_health_returns_false_logs_and_counts_if_topic_not_present(self, producer):
        await self.object.setup()
        producer.mock.list_topics.return_value.topics = {"not_the_topic": mock.MagicMock()}
        with mock.patch.object(kafka_output_logger, "error") as mock_error:
            assert not await self.object.health()
        mock_error.assert_called_once_with("topic %s does not exist", "test_input_raw")
        assert self.object.metrics.number_of_errors.value == 1

    async def test_health_returns_false_after_fatal_client_error(self, producer):
        await self.object.setup()
        self.object._fatal_error = KafkaError(KafkaError._FATAL, fatal=True)
        assert not await self.object.health()
        producer.mock.list_topics.assert_not_called()

    async def test_health_answers_while_a_store_waits_for_delivery(self, producer):
        await self.object.setup()
        producer.mock.list_topics.return_value.topics = {"test_input_raw": mock.MagicMock()}
        producer.mock.flush.side_effect = stalled_flush(producer)
        store = asyncio.create_task(self.object.store([self._create_log_event({"m": 1})]))
        await wait_until(lambda: producer.mock.flush.call_count > 1)

        assert await asyncio.wait_for(self.object.health(), timeout=FLUSH_SLICE_S / 2)

        store.cancel()
        with pytest.raises(asyncio.CancelledError):
            await store

    async def test_health_returns_false_logs_and_counts_on_kafka_exception(self, producer):
        await self.object.setup()
        producer.mock.list_topics.side_effect = KafkaException("test error")
        with mock.patch.object(kafka_output_logger, "error") as mock_error:
            assert not await self.object.health()
        mock_error.assert_called()
        assert self.object.metrics.number_of_errors.value == 1

    # shut down

    async def test_shut_down_closes_producer_without_waiting(self, producer):
        await self.object.setup()
        await self.object.shut_down()
        producer.mock.flush.assert_not_called()
        producer.mock.close.assert_called_once()
        producer.mock.purge.assert_not_called()

    async def test_shut_down_purges_logs_and_counts_undelivered_messages(self, producer):
        await self.object.setup()
        producer.mock.__len__.return_value = 3
        with mock.patch.object(kafka_output_logger, "error") as mock_error:
            await self.object.shut_down()
        mock_error.assert_called_once()
        assert self.object.metrics.number_of_errors.value == 3
        producer.mock.purge.assert_called_once()
        producer.mock.close.assert_called_once()

    async def test_shut_down_does_not_count_pending_events_as_undelivered(self, producer):
        await self.object.setup()
        pending = {"events": 5}  # e.g. statistics, which len() counts until served
        producer.mock.__len__.side_effect = lambda: pending["events"]
        producer.mock.poll.side_effect = lambda timeout: pending.update(events=0)
        with mock.patch.object(kafka_output_logger, "error") as mock_error:
            await self.object.shut_down()
        mock_error.assert_not_called()
        assert self.object.metrics.number_of_errors.value == 0
        producer.mock.purge.assert_not_called()
        producer.mock.close.assert_called_once()

    async def test_shut_down_shuts_down_executor(self):
        await self.object.setup()
        executor = self.object._executor
        await self.object.shut_down()
        assert executor._shutdown

    async def test_shut_down_without_setup_does_not_raise(self, producer):
        await self.object.shut_down()
        producer.mock.close.assert_not_called()
