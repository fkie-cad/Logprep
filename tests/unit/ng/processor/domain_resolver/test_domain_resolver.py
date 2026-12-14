# pylint: disable=missing-docstring
# pylint: disable=protected-access
# pylint: disable=duplicate-code
import logging
from copy import deepcopy
from unittest import mock
from unittest.mock import MagicMock

import pytest
from dns.exception import DNSException
from dns.resolver import NXDOMAIN, LifetimeTimeout, NoAnswer, NoNameservers

from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.processor.domain_resolver.processor import (
    DomainResolver,
    FailedResult,
    FailureType,
    SuccessResult,
)
from logprep.processor.base.exceptions import FieldExistsWarning
from logprep.util.cache import NOT_CACHED
from tests.unit.ng.processor.base import BaseProcessorTestCase
from tests.unit.processor.domain_resolver.test_domain_resolver import (
    failure_test_cases as non_ng_failure_test_cases,
)
from tests.unit.processor.domain_resolver.test_domain_resolver import (
    test_cases as non_ng_test_cases,
)
from tests.utils import ProcessorFailureTestCase, ProcessorTestCase

test_cases: list[ProcessorTestCase] = deepcopy(non_ng_test_cases)
failure_test_cases: list[ProcessorFailureTestCase] = deepcopy(non_ng_failure_test_cases)


class TestDomainResolver(BaseProcessorTestCase[DomainResolver]):
    CONFIG = {
        "type": "domain_resolver",
        "rules": ["tests/testdata/unit/domain_resolver/rules"],
        "timeout": 0.25,
        "max_cached_domains": 1000000,
        "max_caching_days": 1,
        "hash_salt": "a_secret_tasty_ingredient",
        "tree_config": "tests/testdata/unit/shared_data/tree_config.json",
    }

    expected_metrics = [
        "logprep_domain_resolver_total_urls",
        "logprep_domain_resolver_resolved_new",
        "logprep_domain_resolver_resolved_cached",
        "logprep_domain_resolver_resolved_domains",
        "logprep_domain_resolver_timeouts",
        "logprep_domain_resolver_invalid_domains",
        "logprep_domain_resolver_unknown_domains",
        "logprep_domain_resolver_no_answer_domains",
        "logprep_domain_resolver_timeouts_cached",
        "logprep_domain_resolver_no_nameserver",
    ]

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    async def test_testcases(self, case: ProcessorTestCase):
        case = deepcopy(case)
        event = LogEvent(case.event, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(
            config_patch={"rules": [case.rule]}
        ) as processor:
            # Keep the original localhost/invalid-domain examples using the DNS resolver.
            if case.id in {
                "resolve valid domain",
                "do not resolve invalid domain",
                "do not resolve if source is not in event",
                "do nothing if source not in event",
            }:
                await processor.process(event)
            else:
                with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                    self._mock_resolve_answer("1.2.3.4", mock_resolve)
                    await processor.process(event)

        assert event.data == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    async def test_failure_testcases(self, case: ProcessorFailureTestCase):
        case = deepcopy(case)
        event = LogEvent(case.event, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(
            config_patch={"rules": [case.rule]}
        ) as processor:
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                result = await processor.process(event)

        assert len(result.warnings) == 1
        assert case.expected_error is not None
        assert isinstance(result.warnings[0], case.expected_error)
        assert case.error_message in str(result.warnings[0])
        assert event.data == case.expected

    async def test_domain_to_ip_resolved_and_added(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }
        fqdn = "google.de"

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            document = {"fqdn": fqdn}
            expected = {"fqdn": fqdn, "resolved_ip": "1.2.3.4"}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                await processor.process(event)
                mock_resolve.assert_called_once()
                mock_resolve.assert_called_with(fqdn, "A")
            assert event.data == expected

    async def test_domain_to_ip_timeout_cached(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            document = {"fqdn": "google.de"}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                mock_resolve.side_effect = LifetimeTimeout
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                assert processor._timeout_cache.size() == 0
                await processor.process(event)
                mock_resolve.assert_called_once()
                mock_resolve.side_effect = None
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                assert processor._timeout_cache.size() == 1
                await processor.process(event)
                assert processor._timeout_cache.size() == 1
                mock_resolve.assert_called_once()
            assert event.data.get("resolved_ip") is None

    async def test_domain_is_no_string(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            document = {"fqdn": 123}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                await processor.process(event)
                mock_resolve.assert_not_called()
            assert event.data.get("resolved_ip") is None

    async def test_unknown_domain_exception(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            domain = "google.de"
            document = {"fqdn": domain}
            hash_str = processor._hasher.hash_str(domain, salt=processor.config.hash_salt)
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                mock_resolve.side_effect = NXDOMAIN
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                assert processor._domain_cache.get(hash_str) is NOT_CACHED
                await processor.process(event)
                mock_resolve.assert_called_once()
                assert processor._domain_cache.get(hash_str) is not NOT_CACHED
                assert processor._domain_cache.get("some_hash") is NOT_CACHED
            assert event.data.get("resolved_ip") is None

    async def test_domain_invalid(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            document = {"fqdn": "https://www.google.de"}
            event = LogEvent(document, original=b"", input_meta=InputMeta())

            assert processor.config.cache_enabled is True

            with mock.patch.object(processor, "_resolve_with_cache") as mock_resolve:
                await processor.process(event)
                mock_resolve.assert_called_with("www.google.de")

            document = {"fqdn": "http://"}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor, "_resolve_with_cache") as mock_resolve:
                await processor.process(event)
                mock_resolve.assert_not_called()

    async def test_domain_timeout_gets_not_resolved(self):
        rule = {
            "filter": "url",
            "domain_resolver": {"source_fields": ["url"]},
            "description": "",
        }

        async with self.create_and_setup_processor(
            config_patch={"max_cached_domains": 10, "rules": [rule]},
        ) as processor:
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                result = await processor._resolve_with_cache("domain")
                assert isinstance(result, SuccessResult)
                assert result.resolved_ip == "1.2.3.4"
                assert processor._timeout_cache.size() == 0

        async with self.create_and_setup_processor(
            config_patch={"max_cached_domains": 10, "rules": [rule]},
        ) as processor:
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                mock_resolve.side_effect = LifetimeTimeout
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                result = await processor._resolve_with_cache("domain")
                assert isinstance(result, FailedResult)
                assert result.failure_type == FailureType.TIMEOUT
                assert processor._timeout_cache.size() == 1

            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                result = await processor._resolve_with_cache("domain")
                assert isinstance(result, FailedResult)
                assert result.failure_type == FailureType.TIMEOUT
                assert processor._timeout_cache.size() == 1

                processor._timeout_cache.clear()

                result = await processor._resolve_with_cache("domain")
                assert isinstance(result, SuccessResult)
                assert result.resolved_ip == "1.2.3.4"
                assert processor._timeout_cache.size() == 0

    async def test_url_to_ip_resolved_and_added_with_cache_disabled(self):
        rule = {
            "filter": "url",
            "domain_resolver": {"source_fields": ["url"]},
            "description": "",
        }

        async with self.create_and_setup_processor(
            config_patch={"cache_enabled": False, "rules": [rule]},
        ) as processor:
            document = {"url": "https://www.google.de/something"}
            expected = {"url": "https://www.google.de/something", "resolved_ip": "1.2.3.4"}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                await processor.process(event)
            assert event.data == expected

    async def test_domain_to_ip_not_resolved(self):
        async with self.create_and_setup_processor() as processor:
            domain = "google.thisisnotavalidtld"
            document = {"url": domain}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            await processor.process(event)
            assert event.data.get("resolved_ip") is None

    async def test_domain_to_ip_timed_out(self):
        async with self.create_and_setup_processor() as processor:
            document = {"url": "google.de"}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                mock_resolve.side_effect = LifetimeTimeout
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                await processor.process(event)
            assert event.data.get("resolved_ip") is None

    async def test_configured_dotted_subfield(self):
        async with self.create_and_setup_processor() as processor:
            document = {"source": "google.de"}
            expected = {"source": "google.de", "resolved": {"ip": "1.2.3.4"}}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                await processor.process(event)
            assert event.data == expected

    @staticmethod
    def _mock_resolve_answer(expected_ip, mock_resolve):
        mock_answer = MagicMock()
        mock_answer.address = expected_ip
        mock_resolve.return_value = [mock_answer]

    async def test_duplication_error(self):
        async with self.create_and_setup_processor() as processor:
            document = {"client": "google.de"}

            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                result = await processor.process(event)
                assert len(result.warnings) == 1
                assert isinstance(result.warnings[0], FieldExistsWarning)

    async def test_no_duplication_error(self):
        async with self.create_and_setup_processor() as processor:
            document = {"client_2": "google.de"}
            expected = {"client_2": "google.de", "resolved_ip": "1.2.3.4"}

            event = LogEvent(document, original=b"", input_meta=InputMeta())
            # Rules have same effect, but are equal and thus one is ignored
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                await processor.process(event)
            assert event.data == expected

    async def test_resolve_domain_syntax_error(self):
        async with self.create_and_setup_processor() as processor:
            domain = ".."
            result = await processor._resolve_ip(domain)
            assert result.failure_type == FailureType.INVALID

    async def test_resolve_domain_too_big(self):
        async with self.create_and_setup_processor() as processor:
            domain = "0" * 64
            result = await processor._resolve_ip(domain)
            assert result.failure_type == FailureType.INVALID

    async def test_resolve_domain_no_answer(self):
        async with self.create_and_setup_processor() as processor:
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                mock_resolve.side_effect = NoAnswer
                result = await processor._resolve_ip("https://google.de")
            assert result.failure_type == FailureType.NO_ANSWER

    async def test_resolve_domain_no_nameservers(self):
        async with self.create_and_setup_processor() as processor:
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                mock_resolve.side_effect = NoNameservers
                result = await processor._resolve_ip("https://google.de")
            assert result.failure_type == FailureType.NO_NAMESERVERS

    async def test_resolve_domain_raises_unknown_dns_exception(self):
        class CustomDNSException(DNSException):
            pass

        async with self.create_and_setup_processor() as processor:
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                mock_resolve.side_effect = CustomDNSException
                result = await processor._resolve_ip("https://google.de")
            assert result.failure_type == FailureType.DNS_EXCEPTION

    async def test_resolve_domain_no_nameservers_emits_warning(self, caplog):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            domain = "www.google.de"
            document = {"fqdn": f"https://{domain}"}
            event = LogEvent(document, original=b"", input_meta=InputMeta())
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                mock_resolve.side_effect = NoNameservers
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                with caplog.at_level(logging.INFO):
                    await processor.process(event)
                    assert (
                        f"Failed to resolve {domain}: All nameservers failed to answer the query."
                        in caplog.text
                    )

    async def test_has_async_io(self):
        processor = self._create_test_instance(deepcopy(self.CONFIG))
        assert processor.has_asyncio() is True
