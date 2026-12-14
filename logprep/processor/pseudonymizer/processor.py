"""
|PROCESSOR_NAME|
================

The :code:`pseudonymizer` is a processor that pseudonymizes certain fields of log messages to ensure
privacy regulations can be adhered to.

Processor Configuration
^^^^^^^^^^^^^^^^^^^^^^^
..  code-block:: yaml
    :linenos:

    - pseudonymizername:
        type: pseudonymizer
        rules:
            - tests/testdata/rules/rules
        outputs:
            - kafka: pseudonyms_topic
        pubkey_analyst: /path/to/analyst_pubkey.pem
        pubkey_depseudo: /path/to/depseudo_pubkey.pem
        hash_salt: secret_salt
        regex_mapping: /path/to/regex_mapping.json
        max_cached_pseudonyms: 1000000
        mode: GCM

.. autoclass:: logprep.processor.pseudonymizer.processor.Pseudonymizer.Config
   :members:
   :undoc-members:
   :inherited-members:
   :noindex:

.. automodule:: logprep.processor.pseudonymizer.rule
"""

import re
import typing
from collections.abc import Sequence
from functools import cached_property, lru_cache
from itertools import chain
from typing import Pattern
from urllib.parse import parse_qs, urlencode, urlparse

from attrs import define, field, validators

from logprep.abc.processor import Processor
from logprep.factory_error import InvalidConfigurationError
from logprep.metrics.metrics import CounterMetric, GaugeMetric
from logprep.processor.base.rule import Rule
from logprep.processor.field_manager.processor import FieldManager
from logprep.processor.pseudonymizer.rule import PseudonymizerRule
from logprep.util.getter import GetterFactory
from logprep.util.hasher import SHA256Hasher
from logprep.util.helper import FieldValue, add_fields_to, get_dotted_field_values
from logprep.util.preprocessor import LOGPREP_ID_FIELD
from logprep.util.pseudo.encrypter import (
    DualPKCS1HybridCTREncrypter,
    DualPKCS1HybridGCMEncrypter,
    Encrypter,
)
from logprep.util.typing import is_lru_cached
from logprep.util.url.url import extract_urls


class Pseudonymizer(FieldManager):
    """Pseudonymize log events to conform to EU privacy laws."""

    @define(kw_only=True)
    class Config(FieldManager.Config):
        """Config for |PROCESSOR|"""

        outputs: tuple[dict[str, str]] = field(
            validator=validators.deep_iterable(
                member_validator=[
                    validators.deep_mapping(
                        key_validator=validators.instance_of(str),
                        value_validator=validators.instance_of(str),
                        mapping_validator=(validators.instance_of(dict), validators.max_len(1)),
                    ),
                ],
                iterable_validator=(validators.instance_of(tuple), validators.min_len(1)),
            ),
            converter=tuple,
        )
        """list of output mappings in form of :code:`output_name:topic`.
        Only one mapping is allowed per list element"""

        pubkey_analyst: str = field(validator=validators.instance_of(str))
        """
        Path to the public key of an analyst. For string format see :ref:`getters`.

        .. security-best-practice::
           :title: |PROCESSOR| - pubkey analyst Authenticity and Integrity

           Consider to use TLS protocol with authentication via mTLS or Oauth to ensure
           authenticity and integrity of the loaded values.
        """
        pubkey_depseudo: str = field(validator=validators.instance_of(str))
        """
        Path to the public key for depseudonymization. For string format see :ref:`getters`.

        .. security-best-practice::
           :title: |PROCESSOR| - pubkey depseudo Authenticity and Integrity

           Consider to use TLS protocol with authentication via mTLS or Oauth to ensure
           authenticity and integrity of the loaded values.
        """
        hash_salt: str = field(validator=validators.instance_of(str))
        """A salt that is used for hashing."""
        regex_mapping: str = field(validator=validators.instance_of(str))
        """
        Path to a file (for string format see :ref:`getters`) with a regex mapping for
        pseudonymization, i.e.:

        .. security-best-practice::
           :title: |PROCESSOR| - regex mapping Memory Consumption

           Be aware that all values of the remote file were loaded into memory. Consider to avoid
           dynamic increasing lists without setting limits for Memory consumption. Additionally
           avoid loading large files all at once to avoid exceeding http body limits.

        .. security-best-practice::
           :title: |PROCESSOR| - regex mapping Authenticity and Integrity

           Consider to use TLS protocol with authentication via mTLS or Oauth to ensure
           authenticity and integrity of the loaded values.
        """
        max_cached_pseudonyms: int = field(
            validator=(validators.instance_of(int), validators.gt(0))
        )
        """
        The maximum number of cached pseudonyms. One cache entry requires ~250 Byte, thus 10
        million elements would require about 2.3 GB RAM. The cache is not persisted. Restarting
        Logprep does therefore clear the cache.
        This caching reduces the CPU load of Logprep (no demanding encryption must be performed
        repeatedly) and the load on subsequent components (i.e. Logstash or Opensearch).
        In case the cache size has been exceeded, the least recently used
        entry is deleted. Has to be greater than 0.

        .. security-best-practice::
           :title: |PROCESSOR| - max_cached_pseudonyms

           Ensure to set this to a reasonable value to avoid excessive memory usage
           and OOM situations by the domain resolver cache.

        """
        max_cached_pseudonymized_urls: int = field(
            validator=(validators.instance_of(int), validators.gt(0)), default=10000
        )
        """The maximum number of cached pseudonymized urls. Default is 10000.
        Behaves similarly to the max_cached_pseudonyms. Has to be greater than 0.

        .. security-best-practice::
           :title: |PROCESSOR| - max_cached_pseudonymized_urls

           Ensure to set this to a reasonable value to avoid excessive memory usage
           and OOM situations by the domain resolver cache.

        """
        mode: str = field(
            validator=(validators.instance_of(str), validators.in_(("GCM", "CTR"))), default="GCM"
        )
        """Optional mode of operation for the encryption. Can be either 'GCM' or 'CTR'.
        Default is 'GCM'.

        .. security-best-practice::
           :title: |PROCESSOR|

           The :code:`pseudonymizer` works with two public keys for different roles.
           It is suggested to ensure that two different keys are being used such that
           the separation of the roles can be maintained.
           It is suggested to use the :code:`GCM` mode for encryption as it decouples
           the key length of the depseudo and analyst keys.
           This leads to additional 152 bytes of overhead for the encryption
           compared to the :code:`CTR` mode encrypter.
        """

    @define(kw_only=True)
    class Metrics(Processor.Metrics):  # type: ignore
        """Tracks statistics about the Pseudonymizer"""

        pseudonymized_urls: CounterMetric = field(
            factory=lambda: CounterMetric(
                description="Number of urls that were pseudonymized",
                name="pseudonymizer_pseudonymized_urls",
            )
        )
        """Number urls that were pseudonymized"""

        new_results: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Number of new pseudodonyms",
                name="pseudonymizer_new_results",
            )
        )
        """Number of new pseudodonyms"""
        cached_results: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Number of resolved from cache pseudonyms",
                name="pseudonymizer_cached_results",
            )
        )
        """Number of resolved from cache pseudonyms"""
        num_cache_entries: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Number of pseudonyms in cache",
                name="pseudonymizer_num_cache_entries",
            )
        )
        """Number of pseudonyms in cache"""
        cache_load: GaugeMetric = field(
            factory=lambda: GaugeMetric(
                description="Relative cache load.",
                name="pseudonymizer_cache_load",
            )
        )
        """Relative cache load."""

    HASH_PREFIX = "<pseudonym:"
    HASH_SUFFIX = ">"

    pseudonymized_pattern: Pattern = re.compile(rf"^{HASH_PREFIX}(.+?){HASH_SUFFIX}$")

    rule_class = PseudonymizerRule

    @cached_property
    def _hasher(self):
        return SHA256Hasher()

    @cached_property
    def _encrypter(self) -> Encrypter:
        encrypter = (
            DualPKCS1HybridCTREncrypter()
            if self.config.mode == "CTR"
            else DualPKCS1HybridGCMEncrypter()
        )
        encrypter.load_public_keys(self.config.pubkey_analyst, self.config.pubkey_depseudo)
        return encrypter

    @cached_property
    def _regex_mapping(self) -> dict:
        return GetterFactory.from_string(self.config.regex_mapping).get_dict()

    @cached_property
    def _get_pseudonym_dict_cached(self):
        return lru_cache(maxsize=self.config.max_cached_pseudonyms)(self._pseudonymize)

    @cached_property
    def _pseudonymize_url_cached(self):
        return lru_cache(maxsize=self.config.max_cached_pseudonymized_urls)(self._pseudonymize_url)

    @property
    def config(self) -> Config:
        """Provides the properly typed configuration object"""
        return typing.cast(Pseudonymizer.Config, self._config)

    @property
    def rules(self) -> Sequence[PseudonymizerRule]:
        """Returns all rules"""
        return typing.cast(Sequence[PseudonymizerRule], super().rules)

    def setup(self):
        super().setup()
        self._replace_regex_keywords_by_regex_expression()

    def _replace_regex_keywords_by_regex_expression(self):
        for rule in self.rules:
            for dotted_field, regex_keyword in rule.pseudonyms.items():
                if regex_keyword in self._regex_mapping:
                    rule.pseudonyms[dotted_field] = re.compile(self._regex_mapping[regex_keyword])
                elif isinstance(regex_keyword, str):  # after the first run, the regex is compiled
                    raise InvalidConfigurationError(
                        f"Regex keyword '{regex_keyword}' not found in regex_mapping '{self.config.regex_mapping}'"
                    )

    def _apply_rules(self, event: dict, rule: Rule):
        rule = typing.cast(PseudonymizerRule, rule)
        source_dict = get_dotted_field_values(event, rule.pseudonyms)
        self._handle_missing_fields(event, rule, source_dict.keys(), source_dict.values())

        for dotted_field, field_value in source_dict.items():
            regex = rule.pseudonyms[dotted_field]
            if field_value is None:
                continue
            if isinstance(field_value, list):
                field_value = [
                    self._pseudonymize_field(rule, dotted_field, regex, str(value))
                    for value in field_value
                ]
            else:
                field_value = self._pseudonymize_field(rule, dotted_field, regex, str(field_value))
            add_fields_to(
                event, fields={dotted_field: field_value}, rule=rule, overwrite_target=True
            )
        if "@timestamp" in event:
            for pseudonym, _ in self.result.data:
                pseudonym["@timestamp"] = event["@timestamp"]
        self._update_cache_metrics()

    def _pseudonymize_field(
        self, rule: PseudonymizerRule, dotted_field: str, regex: Pattern, field_value: str
    ) -> str:
        if regex.groups <= 1:
            plaintext_values = set(value for value in regex.findall(field_value) if value)
        else:
            plaintext_values = set(chain(*[value for value in regex.findall(field_value) if value]))
        if plaintext_values and dotted_field in rule.url_fields:
            for url_string in extract_urls(field_value):
                field_value = field_value.replace(
                    url_string, self._pseudonymize_url_cached(url_string)
                )
                if url_string in plaintext_values:
                    plaintext_values.remove(url_string)
        if plaintext_values:
            pseudonyms = sorted(
                (
                    (clear_value, pseudonym_dict)
                    for clear_value in plaintext_values
                    if (pseudonym_dict := self._get_pseudonym_dict(clear_value)) is not None
                ),
                key=lambda item: item[1]["pseudonym"],
            )
            for clear_value, pseudonym_dict in pseudonyms:
                self._add_pseudonym_extra(pseudonym_dict)
                if clear_value:
                    field_value = re.sub(
                        re.escape(clear_value),
                        self._wrap_hash(pseudonym_dict["pseudonym"]),
                        field_value,
                    )
        return field_value

    def _get_pseudonym_dict(self, value: str) -> dict[str, str] | None:
        if self.pseudonymized_pattern.match(value):
            return None
        return self._get_pseudonym_dict_cached(value)

    def _add_pseudonym_extra(self, pseudonym_dict: dict[str, str]) -> None:
        # the id and timestamp are added to the stored copies later, so they are not compared
        if not any(
            {
                key: value
                for key, value in document.items()
                if key not in (LOGPREP_ID_FIELD, "@timestamp")
            }
            == pseudonym_dict
            for document, _ in self.result.data
        ):
            # copy, as the cached dict is shared between events
            self.result.data.append((dict(pseudonym_dict), self.config.outputs))

    def _pseudonymize_string(self, value: str) -> str:
        pseudonym_dict = self._get_pseudonym_dict(value)
        if pseudonym_dict is None:
            return value
        self._add_pseudonym_extra(pseudonym_dict)
        return self._wrap_hash(pseudonym_dict["pseudonym"])

    def _pseudonymize(self, value):
        hash_string = self._hasher.hash_str(value, salt=self.config.hash_salt)
        encrypted_origin = self._encrypter.encrypt(value)
        return {"pseudonym": hash_string, "origin": encrypted_origin}

    def _pseudonymize_url(self, url_string: str) -> str:
        if url_string.startswith(("http://", "https://")):
            parsed_url = urlparse(url_string)
        else:
            parsed_url = urlparse(f"http://{url_string}")
        if parsed_url.hostname:
            splitted_hostname = parsed_url.hostname.split(".")
            if len(splitted_hostname) > 2:
                subdomain = ".".join(splitted_hostname[0:-2])
                url_string = url_string.replace(subdomain, self._pseudonymize_string(subdomain))
        if parsed_url.fragment:
            url_string = url_string.replace(
                f"#{parsed_url.fragment}", f"#{self._pseudonymize_string(parsed_url.fragment)}"
            )
        if parsed_url.username:
            auth_string = f"{parsed_url.username}:{parsed_url.password}"
            url_string = url_string.replace(auth_string, self._pseudonymize_string(auth_string))
        if parsed_url.path and len(parsed_url.path) > 1:
            url_string = url_string.replace(
                parsed_url.path[1:], self._pseudonymize_string(parsed_url.path[1:])
            )
        if parsed_url.query:
            query_parts = parse_qs(parsed_url.query)
            pseudonymized_query_parts = {
                key: [self._pseudonymize_string(value) for value in values if value]
                for key, values in query_parts.items()
            }
            pseudonymized_query = urlencode(
                pseudonymized_query_parts, safe="<pseudonym:>", doseq=True
            )
            url_string = url_string.replace(parsed_url.query, pseudonymized_query)
        self.metrics.pseudonymized_urls.inc(1)
        return url_string

    def _wrap_hash(self, hash_string: str) -> str:
        return self.HASH_PREFIX + hash_string + self.HASH_SUFFIX

    def _update_cache_metrics(self) -> None:
        caches = [
            f.cache_info()
            for f in [self._get_pseudonym_dict_cached, self._pseudonymize_url_cached]
            if is_lru_cached(f)
        ]

        self.metrics.new_results.set(sum(c.misses for c in caches))
        self.metrics.cached_results.set(sum(c.hits for c in caches))
        self.metrics.num_cache_entries.set(sum(c.currsize for c in caches))
        self.metrics.cache_load.set(
            (sum(c.currsize for c in caches)) / (sum(typing.cast(int, c.maxsize) for c in caches))
        )
