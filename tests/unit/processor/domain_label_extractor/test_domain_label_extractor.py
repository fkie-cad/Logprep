# pylint: disable=protected-access
# pylint: disable=missing-docstring
# pylint: disable=R0801


from copy import deepcopy

import pytest

from logprep.abc.processor import Processor
from logprep.processor.base.exceptions import (
    FieldExistsWarning,
    ProcessingCriticalError,
    ProcessingWarning,
)
from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import ProcessorFailureTestCase, ProcessorTestCase

TEST_RULE = {
    "filter": "url",
    "domain_label_extractor": {"source_fields": ["url.domain"], "target_field": "url"},
    "description": "",
}


example_test_cases: list[ProcessorTestCase] = [
    ProcessorTestCase(
        id="extraction from full url",
        rule=TEST_RULE,
        event={"url": {"domain": "https://url.full.domain.de/path/file?param=1"}},
        expected={
            "url": {
                "domain": "https://url.full.domain.de/path/file?param=1",
                "registered_domain": "domain.de",
                "top_level_domain": "de",
                "subdomain": "url.full",
            }
        },
    ),
    ProcessorTestCase(
        id="extraction without recognized tld",
        rule=TEST_RULE,
        event={"url": {"domain": "domain.fubarbo"}},
        expected={
            "url": {
                "domain": "domain.fubarbo",
                "registered_domain": "",
                "top_level_domain": "",
                "subdomain": "",
            },
        },
    ),
    ProcessorTestCase(
        id="extraction only path",
        rule=TEST_RULE,
        event={"url": {"domain": "/path/file?param=1"}},
        expected={
            "url": {
                "domain": "/path/file?param=1",
                "registered_domain": "",
                "subdomain": "",
                "top_level_domain": "",
            },
        },
    ),
    ProcessorTestCase(
        id="extraction only scheme",
        rule=TEST_RULE,
        event={"url": {"domain": "http:"}},
        expected={
            "url": {
                "domain": "http:",
                "registered_domain": "",
                "subdomain": "",
                "top_level_domain": "",
            }
        },
    ),
    ProcessorTestCase(
        id="with_ipv4_target",
        rule=TEST_RULE,
        event={"url": {"domain": "123.123.123.123"}},
        expected={"url": {"domain": "123.123.123.123"}, "tags": ["ip_in_url_domain"]},
    ),
    ProcessorTestCase(
        id="invalid domain",
        rule=TEST_RULE,
        event={"url": {"domain": "http://["}},
        expected={
            "url": {"domain": "http://["},
            "tags": ["invalid_domain_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="invalid content (str not url)",
        rule=TEST_RULE,
        event={"url": {"domain": "NOT AN URL"}},
        expected={
            "url": {
                "domain": "NOT AN URL",
                "registered_domain": "",
                "subdomain": "",
                "top_level_domain": "",
            },
        },
    ),
    ProcessorTestCase(
        id="invalid content (list)",
        rule=TEST_RULE,
        event={"url": {"domain": ["NOT", "AN", "URL"]}},
        expected={
            "url": {"domain": ["NOT", "AN", "URL"]},
            "tags": ["invalid_type_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="with separated tld",
        rule=TEST_RULE,
        event={"url": {"domain": "domain.co.uk"}},
        expected={
            "url": {
                "domain": "domain.co.uk",
                "registered_domain": "domain.co.uk",
                "top_level_domain": "co.uk",
                "subdomain": "",
            }
        },
    ),
    ProcessorTestCase(
        id="overwrites target field",
        rule={
            "filter": "url",
            "domain_label_extractor": {
                "source_fields": ["url.domain"],
                "target_field": "url",
                "overwrite_target": True,
            },
            "description": "",
        },
        event={"url": {"domain": "test.domain.de", "subdomain": "exists already"}},
        expected={
            "url": {
                "domain": "test.domain.de",
                "registered_domain": "domain.de",
                "subdomain": "test",
                "top_level_domain": "de",
            }
        },
    ),
    ProcessorTestCase(
        id="delete source fields",
        rule={
            "filter": "url",
            "domain_label_extractor": {
                "source_fields": ["url.domain"],
                "target_field": "url",
                "overwrite_target": True,
                "delete_source_fields": True,
            },
            "description": "",
        },
        event={"url": {"domain": "test.domain.de", "subdomain": "exists already"}},
        expected={
            "url": {
                "registered_domain": "domain.de",
                "subdomain": "test",
                "top_level_domain": "de",
            }
        },
    ),
]

test_cases: list[ProcessorTestCase] = [
    *example_test_cases,
    ProcessorTestCase(
        id="invalid content (object)",
        rule=TEST_RULE,
        event={"url": {"domain": {"NOT": "AN URL"}}},
        expected={
            "url": {"domain": {"NOT": "AN URL"}},
            "tags": ["invalid_type_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="invalid content (number)",
        rule=TEST_RULE,
        event={"url": {"domain": 42}},
        expected={
            "url": {"domain": 42},
            "tags": ["invalid_type_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="invalid content (boolean)",
        rule=TEST_RULE,
        event={"url": {"domain": False}},
        expected={
            "url": {
                "domain": False,
            },
            "tags": ["invalid_type_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="invalid content (null)",
        rule=TEST_RULE,
        event={"url": {"domain": None}},
        expected={
            "url": {
                "domain": None,
            },
            "tags": ["invalid_type_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="extraction to existing field",
        rule=TEST_RULE,
        event={"url": {"domain": "www.test.domain.de"}},
        expected={
            "url": {
                "domain": "www.test.domain.de",
                "registered_domain": "domain.de",
                "top_level_domain": "de",
                "subdomain": "www.test",
            }
        },
    ),
    ProcessorTestCase(
        id="extraction without subdomain",
        rule=TEST_RULE,
        event={"url": {"domain": "domain.de"}},
        expected={
            "url": {
                "domain": "domain.de",
                "registered_domain": "domain.de",
                "top_level_domain": "de",
                "subdomain": "",
            }
        },
    ),
    ProcessorTestCase(
        id="invalid with existing none as tag field",
        rule=TEST_RULE,
        event={"url": {"domain": "http://["}, "tags": None},
        expected={
            "url": {
                "domain": "http://[",
            },
            "tags": ["invalid_domain_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="invalid with existing list in tag field",
        rule=TEST_RULE,
        event={"url": {"domain": "http://["}, "tags": ["source"]},
        expected={
            "url": {
                "domain": "http://[",
            },
            "tags": ["source", "invalid_domain_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="invalid with existing str in tag field",
        rule=TEST_RULE,
        event={"url": {"domain": "http://["}, "tags": "source"},
        expected={
            "url": {
                "domain": "http://[",
            },
            "tags": ["source", "invalid_domain_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="with ipv6 target",
        rule=TEST_RULE,
        event={"url": {"domain": "2001:0db8:85a3:0000:0000:8a2e:0370:7334"}},
        expected={
            "url": {"domain": "2001:0db8:85a3:0000:0000:8a2e:0370:7334"},
            "tags": ["ip_in_url_domain"],
        },
    ),
    ProcessorTestCase(
        id="tags failure if source field does not exist",
        rule={
            "filter": "url",
            "domain_label_extractor": {
                "source_fields": ["url.not_existing"],
                "target_field": "url",
                "overwrite_target": True,
                "delete_source_fields": True,
            },
            "description": "",
        },
        event={"url": {"domain": "test.domain.de", "subdomain": "exists already"}},
        expected={
            "url": {"domain": "test.domain.de", "subdomain": "exists already"},
            "tags": ["_domain_label_extractor_failure"],
        },
    ),
    ProcessorTestCase(
        id="invalid domain with escaped dot notation",
        rule={
            "filter": "url",
            "domain_label_extractor": {
                "source_fields": ["url.comp\\\\lex\\.domain"],
                "target_field": "url",
            },
            "description": "",
        },
        event={
            "url": {"comp\\lex.domain": "http://["},
            "tags": ["url"],
        },
        expected={
            "url": {"comp\\lex.domain": "http://["},
            "tags": [
                "url",
                "invalid_domain_in_url_comp\\lex.domain",
            ],
        },
    ),
    ProcessorTestCase(
        id="ip in with escaped dot notation",
        rule={
            "filter": "source",
            "domain_label_extractor": {
                "source_fields": ["source.comp\\\\lex\\.ip"],
                "target_field": "source",
            },
            "description": "",
        },
        event={
            "source": {"comp\\lex.ip": "123.123.123.123"},
            "tags": ["source"],
        },
        expected={
            "source": {"comp\\lex.ip": "123.123.123.123"},
            "tags": [
                "source",
                "ip_in_source_comp\\lex.ip",
            ],
        },
    ),
]

failure_test_cases: list[ProcessorFailureTestCase] = [
    ProcessorFailureTestCase(
        id="error on missing fields",
        rule=TEST_RULE,
        event={"url": {"other": 23}},
        expected=None,
        error_message="",
        expected_error=ProcessingWarning,
    ),
]


multi_rule_test_cases = [
    (
        {
            "url": {"domain": "http://["},
            "source": {"domain": "http://["},
            "tags": ["source"],
        },
        {
            "url": {"domain": "http://["},
            "source": {"domain": "http://["},
            "tags": [
                "source",
                "invalid_domain_in_url_domain",
                "invalid_domain_in_source_domain",
            ],
        },
    ),
    (
        {
            "url": {"domain": "domain.de"},
            "source": {"domain": "http://["},
            "tags": ["source"],
        },
        {
            "url": {
                "domain": "domain.de",
                "registered_domain": "domain.de",
                "subdomain": "",
                "top_level_domain": "de",
            },
            "source": {"domain": "http://["},
            "tags": ["source", "invalid_domain_in_source_domain"],
        },
    ),
    (
        {
            "url": {"domain": "http://["},
            "source": {"domain": "123.123.123.123"},
            "tags": ["source"],
        },
        {
            "url": {"domain": "http://["},
            "source": {"domain": "123.123.123.123"},
            "tags": ["source", "invalid_domain_in_url_domain", "ip_in_source_domain"],
        },
    ),
]


class TestDomainLabelExtractor(BaseProcessorTestCase):
    CONFIG = {
        "type": "domain_label_extractor",
        "rules": ["tests/testdata/unit/domain_label_extractor/rules"],
        "tree_config": "tests/testdata/unit/shared_data/tree_config.json",
    }

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    def test_testcases(self, case: ProcessorTestCase):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        processor = self._create_test_instance(config={"domain_label_extractor": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        processor.process(event)
        assert event == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    def test_failure_testcases(self, case: ProcessorFailureTestCase):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        processor = self._create_test_instance(config={"domain_label_extractor": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        result = processor.process(event)
        assert len(result.warnings) == 1
        assert case.expected_error is not None
        assert isinstance(result.warnings[0], case.expected_error)

    @pytest.mark.parametrize(
        ("document", "expected_output"),
        multi_rule_test_cases,
        ids=[
            "two invalid domains",
            "two domains one is invalid",
            "two domains one is invalid one has ip",
        ],
    )
    def test_domain_extractor_multi_rule(self, document, expected_output):
        processor = self._create_test_instance(
            config={"domain_label_extractor": deepcopy(self.CONFIG)}
        )
        used_document = deepcopy(document)
        processor.process(used_document)
        assert used_document == expected_output

    def test_new_non_default_tagging_field(self):
        config = deepcopy(self.CONFIG)
        config["tagging_field_name"] = "special_tags"
        processor = self._create_test_instance(config={"Test DomainLabelExtractor Name": config})
        document = {"url": {"domain": "http://["}}
        expected_output = {
            "url": {"domain": "http://["},
            "special_tags": ["invalid_domain_in_url_domain"],
        }

        processor.process(document)
        assert document == expected_output

    def test_append_to_non_default_tagging_field(self):
        config = deepcopy(self.CONFIG)
        config["tagging_field_name"] = "special_tags"
        processor = self._create_test_instance(config={"Test DomainLabelExtractor Name": config})
        document = {"url": {"domain": "http://["}, "special_tags": ["source"]}
        expected_output = {
            "url": {"domain": "http://["},
            "special_tags": ["source", "invalid_domain_in_url_domain"],
        }

        processor.process(document)
        assert document == expected_output

    def test_domain_extraction_with_existing_output_field(self):
        processor = self._create_test_instance(
            config={"domain_label_extractor": deepcopy(self.CONFIG)}
        )
        document = {"url": {"domain": "test.domain.de", "subdomain": "exists already"}}
        result = processor.process(document)
        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], FieldExistsWarning)

    def test_raises_on_invalid_tagging_field(self):
        config = deepcopy(self.CONFIG)
        config["tagging_field_name"] = "special_tags"
        processor = self._create_test_instance(config={"Test DomainLabelExtractor Name": config})
        processor.setup()
        document = {"url": {"domain": "http://["}, "special_tags": False}
        result = processor.process(document)
        assert len(result.errors) == 1
        assert isinstance(result.errors[0], ProcessingCriticalError)

    def test_raises_field_exists_warning_if_target_field_exists(self):
        processor = self._create_test_instance(
            config={"domain_label_extractor": deepcopy(self.CONFIG)}
        )
        document = {"url": {"domain": "test.domain.de", "subdomain": "exists already"}}
        expected = {
            "tags": ["_domain_label_extractor_failure"],
            "url": {
                "domain": "test.domain.de",
                "subdomain": "exists already",
                "registered_domain": "domain.de",
                "top_level_domain": "de",
            },
        }

        result = processor.process(document)
        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], FieldExistsWarning)
        assert document == expected
