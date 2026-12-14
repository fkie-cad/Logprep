# pylint: disable=missing-docstring
# pylint: disable=protected-access
import logging
from copy import deepcopy
from typing import cast
from unittest import mock
from unittest.mock import MagicMock

import pytest
from dns.exception import DNSException
from dns.resolver import NXDOMAIN, LifetimeTimeout, NoAnswer, NoNameservers

from logprep.processor.base.exceptions import FieldExistsWarning, ProcessingWarning
from logprep.processor.domain_resolver.processor import (
    DomainResolver,
    FailedResult,
    FailureType,
    SuccessResult,
)
from logprep.util.cache import NOT_CACHED
from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import ProcessorFailureTestCase, ProcessorTestCase

EXAMPLE_URL = "http://localhost"

example_rule = {
    "filter": "to_resolve",
    "domain_resolver": {
        "source_fields": ["to_resolve"],
    },
}

example_test_cases: list[ProcessorTestCase] = [
    ProcessorTestCase(
        id="resolve valid domain",
        rule=example_rule,
        event={"to_resolve": EXAMPLE_URL},
        expected={"to_resolve": EXAMPLE_URL, "resolved_ip": "127.0.0.1"},
    ),
    ProcessorTestCase(
        id="do not resolve invalid domain",
        rule=example_rule,
        event={"to_resolve": "http://test.invalid"},
        expected={"to_resolve": "http://test.invalid"},
    ),
    ProcessorTestCase(
        id="do not resolve if source is not in event",
        rule=example_rule,
        event={"no_resolve": EXAMPLE_URL},
        expected={"no_resolve": EXAMPLE_URL},
    ),
    ProcessorTestCase(
        id="url to ip resolved and added",
        rule={
            "filter": "url",
            "domain_resolver": {"source_fields": ["url"]},
            "description": "",
        },
        event={"url": "https://www.google.de/something"},
        expected={"url": "https://www.google.de/something", "resolved_ip": "1.2.3.4"},
    ),
    ProcessorTestCase(
        id="overwrite target field",
        rule={
            "filter": "client",
            "domain_resolver": {
                "source_fields": ["client"],
                "target_field": "resolved",
                "overwrite_target": True,
            },
            "description": "",
        },
        event={"client": "google.de", "resolved": "this will be overwritten"},
        expected={"client": "google.de", "resolved": "1.2.3.4"},
    ),
    ProcessorTestCase(
        id="delete source field",
        rule={
            "filter": "client",
            "domain_resolver": {
                "source_fields": ["client"],
                "target_field": "resolved",
                "overwrite_target": True,
                "delete_source_fields": True,
            },
            "description": "",
        },
        event={"client": "google.de", "resolved": "this will be overwritten"},
        expected={"resolved": "1.2.3.4"},
    ),
]


test_cases: list[ProcessorTestCase] = [
    *example_test_cases,
    ProcessorTestCase(
        id="domain without scheme and with port is parsed correctly",
        rule={
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        },
        event={"fqdn": "google.de:123"},
        expected={"fqdn": "google.de:123", "resolved_ip": "1.2.3.4"},
    ),
    ProcessorTestCase(
        id="domain without scheme and with port and path is parsed correctly",
        rule={
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        },
        event={"fqdn": "google.de:123/foo"},
        expected={"fqdn": "google.de:123/foo", "resolved_ip": "1.2.3.4"},
    ),
    ProcessorTestCase(
        id="do nothing if source not in event",
        rule={
            "filter": "url",
            "domain_resolver": {"source_fields": ["not_available"]},
            "description": "",
        },
        event={"url": "https://www.google.de/something"},
        expected={"url": "https://www.google.de/something"},
    ),
]


failure_test_cases: list[ProcessorFailureTestCase] = [
    ProcessorFailureTestCase(
        id="domain is not string",
        rule={
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        },
        event={"fqdn": 123},
        expected={"fqdn": 123, "tags": ["_domain_resolver_failure"]},
        error_message='Invalid domain "123" in "fqdn": Domain must be a string',
        expected_error=ProcessingWarning,
    ),
    ProcessorFailureTestCase(
        id="domain without hostname",
        rule={
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        },
        event={"fqdn": "https://"},
        expected={"fqdn": "https://", "tags": ["_domain_resolver_failure"]},
        error_message='Invalid domain "https://" in "fqdn": Could not be parsed',
        expected_error=ProcessingWarning,
    ),
]


class TestDomainResolver(BaseProcessorTestCase):
    def setup_method(self):
        # Preserve setup for the inherited BaseProcessorTestCase tests.
        super().setup_method()
        self.object.setup()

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
    def test_testcases(self, case: ProcessorTestCase):
        case = deepcopy(case)
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(case.rule)]
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()

        # Keep the original localhost/invalid-domain examples using the DNS resolver.
        if case.id in {
            "resolve valid domain",
            "do not resolve invalid domain",
            "do not resolve if source is not in event",
            "do nothing if source not in event",
        }:
            processor.process(case.event)
        else:
            with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
                self._mock_resolve_answer("1.2.3.4", mock_resolve)
                processor.process(case.event)

        assert case.event == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    def test_failure_testcases(self, case: ProcessorFailureTestCase):
        case = deepcopy(case)
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(case.rule)]
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            result = processor.process(case.event)

        assert len(result.warnings) == 1
        assert case.expected_error is not None
        assert isinstance(result.warnings[0], case.expected_error)
        assert case.error_message in str(result.warnings[0])
        assert case.event == case.expected

    def test_domain_to_ip_resolved_and_added(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }
        fqdn = "google.de"
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(rule)]
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        document = {"fqdn": fqdn}
        expected = {"fqdn": fqdn, "resolved_ip": "1.2.3.4"}
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            processor.process(document)
            mock_resolve.assert_called_once()
            mock_resolve.assert_called_with(fqdn, "A")
        assert document == expected

    def test_domain_to_ip_timeout_cached(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(rule)]
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        document = {"fqdn": "google.de"}
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            mock_resolve.side_effect = LifetimeTimeout
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            assert processor._timeout_cache.size() == 0
            processor.process(document)
            mock_resolve.assert_called_once()
            mock_resolve.side_effect = None
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            assert processor._timeout_cache.size() == 1
            processor.process(document)
            assert processor._timeout_cache.size() == 1
            mock_resolve.assert_called_once()
        assert document.get("resolved_ip") is None

    def test_domain_is_no_string(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(rule)]
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        document = {"fqdn": 123}
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            processor.process(document)
            mock_resolve.assert_not_called()
        assert document.get("resolved_ip") is None

    def test_unknown_domain_exception(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(rule)]
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        domain = "google.de"
        document = {"fqdn": domain}
        hash_str = processor._hasher.hash_str(domain, salt=processor.config.hash_salt)
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            mock_resolve.side_effect = NXDOMAIN
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            assert processor._domain_cache.get(hash_str) is NOT_CACHED
            processor.process(document)
            mock_resolve.assert_called_once()
            assert processor._domain_cache.get(hash_str) is not NOT_CACHED
            assert processor._domain_cache.get("some_hash") is NOT_CACHED
        assert document.get("resolved_ip") is None

    def test_domain_invalid(self):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(rule)]
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        document = {"fqdn": "https://www.google.de"}

        assert processor.config.cache_enabled is True

        with mock.patch.object(processor, "_resolve_with_cache") as mock_resolve:
            processor.process(document)
            mock_resolve.assert_called_with("www.google.de")

        document = {"fqdn": "http://"}
        with mock.patch.object(processor, "_resolve_with_cache") as mock_resolve:
            processor.process(document)
            mock_resolve.assert_not_called()

    def test_domain_timeout_gets_not_resolved(self):
        config = deepcopy(self.CONFIG)
        config.update({"max_cached_domains": 10})

        domain_resolver = cast(
            DomainResolver, self._create_test_instance(config={"resolver": deepcopy(config)})
        )
        domain_resolver.setup()
        with mock.patch.object(domain_resolver._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            result = domain_resolver._resolve_with_cache("domain")
            assert isinstance(result, SuccessResult)
            assert result.resolved_ip == "1.2.3.4"
            assert domain_resolver._timeout_cache.size() == 0

        domain_resolver = cast(
            DomainResolver, self._create_test_instance(config={"resolver": deepcopy(config)})
        )
        domain_resolver.setup()
        with mock.patch.object(domain_resolver._dns_resolver, "resolve") as mock_resolve:
            mock_resolve.side_effect = LifetimeTimeout
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            result = domain_resolver._resolve_with_cache("domain")
            assert isinstance(result, FailedResult)
            assert result.failure_type == FailureType.TIMEOUT
            assert domain_resolver._timeout_cache.size() == 1

        with mock.patch.object(domain_resolver._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            result = domain_resolver._resolve_with_cache("domain")
            assert isinstance(result, FailedResult)
            assert result.failure_type == FailureType.TIMEOUT
            assert domain_resolver._timeout_cache.size() == 1

            domain_resolver._timeout_cache.clear()

            result = domain_resolver._resolve_with_cache("domain")
            assert isinstance(result, SuccessResult)
            assert result.resolved_ip == "1.2.3.4"
            assert domain_resolver._timeout_cache.size() == 0

    def test_url_to_ip_resolved_and_added_with_cache_disabled(self):
        config = deepcopy(self.CONFIG)
        config.update({"cache_enabled": False})
        domain_resolver = cast(
            DomainResolver, self._create_test_instance(config={"resolver": config})
        )
        domain_resolver.setup()
        document = {"url": "https://www.google.de/something"}
        expected = {"url": "https://www.google.de/something", "resolved_ip": "1.2.3.4"}
        with mock.patch.object(domain_resolver._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            domain_resolver.process(document)
        assert document == expected

    def test_domain_to_ip_not_resolved(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        domain = "google.thisisnotavalidtld"
        document = {"url": domain}
        processor.process(document)
        assert document.get("resolved_ip") is None

    def test_domain_to_ip_timed_out(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        document = {"url": "google.de"}
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            mock_resolve.side_effect = LifetimeTimeout
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            processor.process(document)
        assert document.get("resolved_ip") is None

    def test_configured_dotted_subfield(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        document = {"source": "google.de"}
        expected = {"source": "google.de", "resolved": {"ip": "1.2.3.4"}}
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            processor.process(document)
        assert document == expected

    @staticmethod
    def _mock_resolve_answer(expected_ip, mock_resolve):
        mock_answer = MagicMock()
        mock_answer.address = expected_ip
        mock_resolve.return_value = [mock_answer]

    def test_duplication_error(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        document = {"client": "google.de"}

        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            result = processor.process(document)
            assert len(result.warnings) == 1
            assert isinstance(result.warnings[0], FieldExistsWarning)

    def test_no_duplication_error(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        document = {"client_2": "google.de"}
        expected = {"client_2": "google.de", "resolved_ip": "1.2.3.4"}

        # Rules have same effect, but are equal and thus one is ignored
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            processor.process(document)
        assert document == expected

    def test_resolve_domain_syntax_error(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        domain = ".."
        result = processor._resolve_ip(domain)
        assert result.failure_type == FailureType.INVALID

    def test_resolve_domain_too_big(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        domain = "0" * 64
        result = processor._resolve_ip(domain)
        assert result.failure_type == FailureType.INVALID

    def test_resolve_domain_no_answer(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        domain = "https://google.de"
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            mock_resolve.side_effect = NoAnswer
            result = processor._resolve_ip(domain)
        assert result.failure_type == FailureType.NO_ANSWER

    def test_resolve_domain_no_nameservers(self):
        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        domain = "https://google.de"
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            mock_resolve.side_effect = NoNameservers
            result = processor._resolve_ip(domain)
        assert result.failure_type == FailureType.NO_NAMESERVERS

    async def test_resolve_domain_raises_unknown_dns_exception(self):
        class CustomDNSException(DNSException):
            pass

        config = deepcopy(self.CONFIG)
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        domain = "https://google.de"
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            mock_resolve.side_effect = CustomDNSException
            result = processor._resolve_ip(domain)
        assert result.failure_type == FailureType.DNS_EXCEPTION

    def test_resolve_domain_no_nameservers_emits_warning(self, caplog):
        rule = {
            "filter": "fqdn",
            "domain_resolver": {"source_fields": ["fqdn"]},
            "description": "",
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(rule)]
        processor = cast(
            DomainResolver, self._create_test_instance(config={"domain_resolver": config})
        )
        processor.setup()
        domain = "www.google.de"
        document = {"fqdn": f"https://{domain}"}
        with mock.patch.object(processor._dns_resolver, "resolve") as mock_resolve:
            mock_resolve.side_effect = NoNameservers
            self._mock_resolve_answer("1.2.3.4", mock_resolve)
            with caplog.at_level(logging.INFO):
                processor.process(document)
                assert (
                    f"Failed to resolve {domain}: All nameservers failed to answer the query."
                    in caplog.text
                )
