# pylint: disable=missing-docstring
# pylint: disable=no-member
# pylint: disable=protected-access
# pylint: disable=too-many-statements
import hashlib
import os
import re
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest import mock

import pytest
import responses
from geoip2.errors import AddressNotFoundError

from logprep.abc.processor import Processor
from tests.conftest import ProcessorFailureTestCase, ProcessorTestCase, to_pytest_params
from tests.unit.processor.base import BaseProcessorTestCase


class ReaderMock(mock.MagicMock):
    def city(self, ip_list):
        class City:
            location = mock.MagicMock()
            continent = mock.MagicMock()
            country = mock.MagicMock()
            city = mock.MagicMock()
            postal = mock.MagicMock()
            subdivisions = mock.MagicMock()

        if "127.0.0.1" in ip_list:
            raise AddressNotFoundError("127.0.0.1 not found in IP list")
        if "8.8.8.8" in ip_list:
            city = City()
            city.location.accuracy_radius = 1337
            city.location.longitude = 1.1
            city.location.latitude = 2.2
            city.location.time_zone = "Europe/Berlin"
            city.continent.name = "MyContinent"
            city.continent.code = "MCT"
            city.country.name = "MyCountry"
            city.country.iso_code = "MCR"
            city.city.name = "MyCity"
            city.postal.code = "2342"
            city.subdivisions.most_specific = mock.MagicMock()
            city.subdivisions.most_specific.name = "MySubdivision"
            return city
        if "13.21.21.37" in ip_list:
            city = City()
            city.location.accuracy_radius = 1337
            city.location.longitude = 1.1
            city.location.latitude = 2.2
            city.location.time_zone = None
            city.continent.name = None
            city.continent.code = None
            city.country.name = None
            city.country.iso_code = None
            city.city.name = None
            city.postal.code = None
            city.subdivisions.most_specific = mock.MagicMock()
            city.subdivisions.most_specific.name = None
            return city
        if any(ip in ip_list for ip in ["55.55.55.51", "55.55.55.52", "55.55.55.53"]):
            city = City()
            city.location.accuracy_radius = 1337
            city.location.time_zone = None
            city.continent.name = None
            city.continent.code = None
            city.country.name = None
            city.country.iso_code = None
            city.city.name = None
            city.postal.code = None
            city.subdivisions.most_specific = mock.MagicMock()
            city.subdivisions.most_specific.name = None
            city.location.longitude = None
            city.location.latitude = None
            if "55.55.55.52" in ip_list:
                city.location.latitude = 1.1
            if "55.55.55.53" in ip_list:
                city.location.longitude = 2.2
            return city
        return mock.MagicMock()


example_test_cases: list[ProcessorTestCase] = [
    ProcessorTestCase(
        id="enrich_an_event_geoip",
        rule={
            "filter": "client",
            "geoip_enricher": {"source_fields": ["client.ip"]},
            "description": "Enrich an IP address with GeoIP data.",
        },
        event={"client": {"ip": "8.8.8.8"}},
        expected={
            "client": {"ip": "8.8.8.8"},
            "geoip": {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [1.1, 2.2]},
                "properties": {
                    "accuracy_radius": 1337,
                    "continent": "MyContinent",
                    "continent_code": "MCT",
                    "country": "MyCountry",
                    "country_iso_code": "MCR",
                    "city": "MyCity",
                    "postal_code": "2342",
                    "subdivision": "MySubdivision",
                    "time_zone": "Europe/Berlin",
                },
            },
        },
    ),
    ProcessorTestCase(
        id="configured_dotted_output_field",
        rule={
            "filter": "source",
            "geoip_enricher": {"source_fields": ["source.ip"], "target_field": "source.geo.ip"},
            "description": "Write GeoIP data to a nested target field.",
        },
        event={"source": {"ip": "8.8.8.8"}},
        expected={
            "source": {
                "ip": "8.8.8.8",
                "geo": {
                    "ip": {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [1.1, 2.2]},
                        "properties": {
                            "accuracy_radius": 1337,
                            "continent": "MyContinent",
                            "continent_code": "MCT",
                            "country": "MyCountry",
                            "country_iso_code": "MCR",
                            "city": "MyCity",
                            "postal_code": "2342",
                            "subdivision": "MySubdivision",
                            "time_zone": "Europe/Berlin",
                        },
                    },
                },
            },
        },
    ),
    ProcessorTestCase(
        id="delete_source_field",
        rule={
            "filter": "client",
            "geoip_enricher": {
                "source_fields": ["client.ip"],
                "target_field": "source.geo.ip",
                "delete_source_fields": True,
            },
            "description": "Delete the source field after enrichment.",
        },
        event={
            "client": {"ip": "8.8.8.8", "other_key": "I am here to keep client field alive"},
        },
        expected={
            "client": {"other_key": "I am here to keep client field alive"},
            "source": {
                "geo": {
                    "ip": {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [1.1, 2.2]},
                        "properties": {
                            "accuracy_radius": 1337,
                            "continent": "MyContinent",
                            "continent_code": "MCT",
                            "country": "MyCountry",
                            "country_iso_code": "MCR",
                            "city": "MyCity",
                            "postal_code": "2342",
                            "subdivision": "MySubdivision",
                            "time_zone": "Europe/Berlin",
                        },
                    },
                },
            },
        },
    ),
    ProcessorTestCase(
        id="overwrite_target_field",
        rule={
            "filter": "client",
            "geoip_enricher": {
                "source_fields": ["client.ip"],
                "target_field": "client.ip",
                "overwrite_target": True,
            },
            "description": "Overwrite the source field with GeoIP data.",
        },
        event={"client": {"ip": "8.8.8.8"}},
        expected={
            "client": {
                "ip": {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [1.1, 2.2]},
                    "properties": {
                        "accuracy_radius": 1337,
                        "continent": "MyContinent",
                        "continent_code": "MCT",
                        "country": "MyCountry",
                        "country_iso_code": "MCR",
                        "city": "MyCity",
                        "postal_code": "2342",
                        "subdivision": "MySubdivision",
                        "time_zone": "Europe/Berlin",
                    },
                },
            },
        },
    ),
    ProcessorTestCase(
        id="specify_all_target_sub_fields",
        rule={
            "filter": "client",
            "geoip_enricher": {
                "source_fields": ["client.ip"],
                "target_field": "client.default_output",
                "customize_target_subfields": {
                    "type": "client.custom_output.type",
                    "geometry.type": "client.custom_output.geometry_type",
                    "geometry.coordinates": "client.custom_output.location",
                    "properties.accuracy_radius": "client.custom_output.accuracy",
                    "properties.continent": "client.custom_output.continent_name",
                    "properties.continent_code": "client.custom_output.continent_code",
                    "properties.country": "client.custom_output.country_name",
                    "properties.city": "client.custom_output.city_name",
                    "properties.postal_code": "client.custom_output.postal_code",
                    "properties.subdivision": "client.custom_output.subdivision",
                    "properties.time_zone": "client.custom_output.timezone",
                    "properties.country_iso_code": "client.custom_output.country_iso_code",
                },
            },
            "description": "Map all GeoIP subfields to custom target fields.",
        },
        event={"client": {"ip": "8.8.8.8"}},
        expected={
            "client": {
                "custom_output": {
                    "type": "Feature",
                    "geometry_type": "Point",
                    "location": [1.1, 2.2],
                    "accuracy": 1337,
                    "continent_name": "MyContinent",
                    "country_name": "MyCountry",
                    "city_name": "MyCity",
                    "postal_code": "2342",
                    "subdivision": "MySubdivision",
                    "continent_code": "MCT",
                    "country_iso_code": "MCR",
                    "timezone": "Europe/Berlin",
                },
                "ip": "8.8.8.8",
            },
        },
    ),
    ProcessorTestCase(
        id="specify_some_target_sub_fields",
        rule={
            "filter": "client",
            "geoip_enricher": {
                "source_fields": ["client.ip"],
                "target_field": "client.default_output",
                "customize_target_subfields": {
                    "geometry.coordinates": "client.custom_output.location",
                    "properties.accuracy_radius": "client.custom_output.accuracy",
                    "properties.continent": "client.custom_output.continent_name",
                    "properties.continent_code": "client.custom_output.continent_code",
                },
            },
            "description": "Map selected GeoIP subfields to custom target fields.",
        },
        event={"client": {"ip": "8.8.8.8"}},
        expected={
            "client": {
                "custom_output": {
                    "accuracy": 1337,
                    "continent_code": "MCT",
                    "continent_name": "MyContinent",
                    "location": [1.1, 2.2],
                },
                "default_output": {
                    "geometry": {"type": "Point"},
                    "properties": {
                        "city": "MyCity",
                        "country": "MyCountry",
                        "country_iso_code": "MCR",
                        "postal_code": "2342",
                        "subdivision": "MySubdivision",
                        "time_zone": "Europe/Berlin",
                    },
                    "type": "Feature",
                },
                "ip": "8.8.8.8",
            },
        },
    ),
]


test_cases: list[ProcessorTestCase] = [
    *example_test_cases,
    ProcessorTestCase(
        id="geoip_data_added_not_exists",
        rule={
            "filter": "client",
            "geoip_enricher": {"source_fields": ["client.ip"]},
            "description": "",
        },
        event={"client": {"ip": "127.0.0.1"}},
        expected={"client": {"ip": "127.0.0.1"}},
    ),
    ProcessorTestCase(
        id="no_geoip_data_added_if_source_field_is_none",
        rule={
            "filter": "client",
            "geoip_enricher": {"source_fields": ["client.ip"]},
            "description": "",
        },
        event={"client": {"ip": None}},
        expected={"client": {"ip": None}, "tags": ["_geoip_enricher_missing_field_warning"]},
    ),
    ProcessorTestCase(
        id="nothing_to_enrich",
        rule={
            "filter": "client",
            "geoip_enricher": {"source_fields": ["client.ip"]},
            "description": "",
        },
        event={"something": {"something": "1.2.3.4"}},
        expected={"something": {"something": "1.2.3.4"}},
    ),
    ProcessorTestCase(
        id="geoip_data_added_not_valid",
        rule={
            "filter": "client",
            "geoip_enricher": {"source_fields": ["client.ip"]},
            "description": "",
        },
        event={"client": {"ip": "333.333.333.333"}},
        expected={"client": {"ip": "333.333.333.333"}},
    ),
    ProcessorTestCase(
        id="geoip_db_returns_only_limited_data_without_missing_coordinates",
        rule={
            "filter": "client",
            "geoip_enricher": {"source_fields": ["client.ip"]},
            "description": "",
        },
        event={"client": {"ip": "13.21.21.37"}},
        expected={
            "client": {"ip": "13.21.21.37"},
            "geoip": {
                "geometry": {"coordinates": [1.1, 2.2], "type": "Point"},
                "properties": {"accuracy_radius": 1337},
                "type": "Feature",
            },
        },
    ),
] + [
    ProcessorTestCase(
        id=f"geoip_db_returns_only_limited_data_with_missing_coordinates-{source_ip}",
        rule={
            "filter": "client",
            "geoip_enricher": {"source_fields": ["client.ip"]},
            "description": "",
        },
        event={"client": {"ip": source_ip}},
        expected={
            "client": {"ip": source_ip},
            "geoip": {
                "properties": {"accuracy_radius": 1337},
                "type": "Feature",
            },
        },
    )
    for source_ip in ["55.55.55.51", "55.55.55.52", "55.55.55.53"]
]


failure_test_cases: list[ProcessorFailureTestCase] = [
    ProcessorFailureTestCase(
        id="specify_unknown_target_sub_fields",
        rule={
            "filter": "client",
            "geoip_enricher": {
                "source_fields": ["client.ip"],
                "target_field": "client.default_output",
                "customize_target_subfields": {
                    "unknown.default.field": "some.location",
                },
            },
            "description": "",
        },
        event={},
        expected={},
        error_message=r"'customize_target_subfields' must be in",
    ),
]


class TestGeoipEnricher(BaseProcessorTestCase):
    mocks = {"geoip2.database.Reader": {"new": ReaderMock()}}

    CONFIG = {
        "type": "geoip_enricher",
        "rules": ["tests/testdata/unit/geoip_enricher/rules"],
        "db_path": "tests/testdata/mock_external/MockGeoLite2-City.mmdb",
        "tree_config": "tests/testdata/unit/shared_data/tree_config.json",
    }

    @pytest.mark.parametrize("case", to_pytest_params(test_cases))
    def test_testcases(self, case: ProcessorTestCase, provision_context):
        provision_context(case.context)
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        processor = self._create_test_instance(config={"geoip_enricher": config})
        processor.setup()

        assert isinstance(processor, Processor)
        processor.process(case.event)

        assert case.event == case.expected

    @pytest.mark.parametrize("case", to_pytest_params(failure_test_cases))
    def test_failure_testcases(self, case: ProcessorFailureTestCase, provision_context):
        provision_context(case.context)
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]

        with pytest.raises(ValueError, match=case.error_message):
            processor = self._create_test_instance(config={"geoip_enricher": config})
            processor.setup()

    def test_geoip_data_added(self):
        processor = self._create_test_instance()
        processor.setup()
        document = {"client": {"ip": "1.2.3.4"}}

        processor.process(document)

        assert document.get("geoip")

    def test_source_field_is_none_emits_missing_fields_warning(self):
        processor = self._create_test_instance()
        processor.setup()
        document = {"client": {"ip": None}}
        expected = {"client": {"ip": None}, "tags": ["_geoip_enricher_missing_field_warning"]}
        processor.process(document)
        assert document == expected
        assert len(processor.result.warnings) == 1
        assert re.match(
            r".*missing source_fields: \['client\.ip'].*", str(processor.result.warnings[0])
        )

    def test_enrich_an_event_geoip_with_existing_differing_geoip(self):
        processor = self._create_test_instance()
        processor.setup()
        document = {"client": {"ip": "8.8.8.8"}, "geoip": {"type": "Feature"}}
        result = processor.process(document)
        assert len(result.warnings) == 1
        assert re.match(".*FieldExistsWarning.*geoip.type", str(result.warnings[0]))

    @responses.activate
    def test_setup_downloads_geoip_database_if_not_exits(self):
        geoip_database_path = "http://db-path-target/db_file.mmdb"
        db_path = Path("/usr/bin/ls") if Path("/usr/bin/ls").exists() else Path("/bin/ls")
        db_path_content = db_path.read_bytes()
        expected_checksum = hashlib.md5(db_path_content).hexdigest()  # nosemgrep
        responses.add(responses.GET, geoip_database_path, db_path_content)
        config = deepcopy(self.CONFIG)
        config["db_path"] = geoip_database_path
        processor = self._create_test_instance(config={"geoip_enricher": config})
        processor.setup()
        logprep_tmp_dir = Path(tempfile.gettempdir()) / "logprep"
        downloaded_file = logprep_tmp_dir / f"{processor.name}.mmdb"
        assert downloaded_file.exists()
        downloaded_checksum = hashlib.md5(downloaded_file.read_bytes()).hexdigest()  # nosemgrep
        assert expected_checksum == downloaded_checksum
        shutil.rmtree(logprep_tmp_dir)

    @responses.activate
    def test_setup_doesnt_overwrite_already_existing_geomap_file(self):
        mmdb_file_path = "http://db-path-target/db_file.mmdb"
        new_content = "some content"
        responses.add(responses.GET, mmdb_file_path, new_content.encode("utf8"))

        config = deepcopy(self.CONFIG)
        config["db_path"] = mmdb_file_path
        processor = self._create_test_instance(config={"geoip_enricher": config})

        logprep_tmp_dir = Path(tempfile.gettempdir()) / "logprep"
        os.makedirs(logprep_tmp_dir, exist_ok=True)
        temporary_file = logprep_tmp_dir / f"{processor.name}.mmdb"

        pre_existing_content = "file exists already"
        temporary_file.touch()
        temporary_file.write_bytes(pre_existing_content.encode("utf8"))
        processor.setup()
        assert temporary_file.exists()
        assert temporary_file.read_bytes().decode("utf8") == pre_existing_content
        assert temporary_file.read_bytes().decode("utf8") != new_content
        shutil.rmtree(logprep_tmp_dir)  # delete testfile
