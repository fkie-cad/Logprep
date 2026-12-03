# pylint: disable=duplicate-code
# pylint: disable=missing-docstring
# pylint: disable=protected-access
# pylint: disable=too-few-public-methods

import hashlib
import re
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest import mock

import pytest
from geoip2.errors import AddressNotFoundError

from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.processor.geoip_enricher.processor import GeoipEnricher
from tests.conftest import (
    Endpoint,
    ProcessorFailureTestCase,
    ProcessorTestCase,
    to_pytest_params,
)
from tests.unit.ng.processor.base import BaseProcessorTestCase
from tests.unit.processor.geoip_enricher.test_geoip_enricher import (
    failure_test_cases as non_ng_failure_test_cases,
)
from tests.unit.processor.geoip_enricher.test_geoip_enricher import (
    test_cases as non_ng_test_cases,
)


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


test_cases: list[ProcessorTestCase] = deepcopy(non_ng_test_cases)
failure_test_cases: list[ProcessorFailureTestCase] = deepcopy(non_ng_failure_test_cases)


class TestGeoipEnricher(BaseProcessorTestCase[GeoipEnricher]):
    mocks = {"geoip2.database.Reader": {"new": ReaderMock()}}

    CONFIG = {
        "type": "geoip_enricher",
        "rules": ["tests/testdata/unit/geoip_enricher/rules"],
        "db_path": "tests/testdata/mock_external/MockGeoLite2-City.mmdb",
        "tree_config": "tests/testdata/unit/shared_data/tree_config.json",
    }

    @pytest.mark.parametrize("case", to_pytest_params(test_cases))
    async def test_testcases(self, case: ProcessorTestCase, provision_context):
        provision_context(*(case.context or []))
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        event = LogEvent(case.event, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch=config) as processor:
            await processor.process(event)

        assert event.data == case.expected

    @pytest.mark.parametrize("case", to_pytest_params(failure_test_cases))
    async def test_failure_testcases(self, case: ProcessorFailureTestCase, provision_context):
        provision_context(*(case.context or []))
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]

        with pytest.raises(ValueError, match=case.error_message):
            async with self.create_and_setup_processor(config_patch=config):
                pass

    async def test_geoip_data_added(self):
        event = LogEvent({"client": {"ip": "1.2.3.4"}}, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor() as processor:
            await processor.process(event)

        assert event.data.get("geoip")

    async def test_source_field_is_none_emits_missing_fields_warning(self):
        event = LogEvent({"client": {"ip": None}}, original=b"", input_meta=InputMeta())
        expected = {"client": {"ip": None}, "tags": ["_geoip_enricher_missing_field_warning"]}

        async with self.create_and_setup_processor() as processor:
            result = await processor.process(event)

        assert event.data == expected
        assert len(result.warnings) == 1
        assert re.match(r".*missing source_fields: \['client\.ip'].*", str(result.warnings[0]))

    async def test_enrich_an_event_geoip_with_existing_differing_geoip(self):
        event = LogEvent(
            {"client": {"ip": "8.8.8.8"}, "geoip": {"type": "Feature"}},
            original=b"",
            input_meta=InputMeta(),
        )

        async with self.create_and_setup_processor() as processor:
            result = await processor.process(event)

        assert len(result.warnings) == 1
        assert re.match(".*FieldExistsWarning.*geoip.type", str(result.warnings[0]))

    async def test_setup_downloads_geoip_database_if_not_exits(self, provision_context):
        geoip_database_path = "http://db-path-target/db_file.mmdb"
        db_path = Path("/usr/bin/ls") if Path("/usr/bin/ls").exists() else Path("/bin/ls")
        db_path_content = db_path.read_bytes()
        expected_checksum = hashlib.md5(db_path_content).hexdigest()
        provision_context(
            Endpoint(
                method="GET",
                url=geoip_database_path,
                body=db_path_content,
                content_type="application/octet-stream",
            )
        )
        config = deepcopy(self.CONFIG)
        config["db_path"] = geoip_database_path

        async with self.create_and_setup_processor(
            config_patch=config,
            override_shared=True,
        ) as processor:
            logprep_tmp_dir = Path(tempfile.gettempdir()) / "logprep"
            downloaded_file = logprep_tmp_dir / f"{processor.name}.mmdb"

        assert downloaded_file.exists()
        downloaded_checksum = hashlib.md5(downloaded_file.read_bytes()).hexdigest()
        assert expected_checksum == downloaded_checksum

    async def test_setup_doesnt_overwrite_already_existing_geomap_file(self, provision_context):
        mmdb_file_path = "http://db-path-target/db_file.mmdb"
        new_content = "some content"
        provision_context(
            Endpoint(
                method="GET",
                url=mmdb_file_path,
                body=new_content.encode("utf8"),
            )
        )
        config = deepcopy(self.CONFIG)
        config["db_path"] = mmdb_file_path
        # Determine the processor name before setup so the database can be pre-created.
        instance = self._create_test_instance(deepcopy(config))
        logprep_tmp_dir = Path(tempfile.gettempdir()) / "logprep"
        logprep_tmp_dir.mkdir(parents=True, exist_ok=True)
        temporary_file = logprep_tmp_dir / f"{instance.name}.mmdb"
        pre_existing_content = "file exists already"
        temporary_file.write_bytes(pre_existing_content.encode("utf8"))

        try:
            async with self.create_and_setup_processor(
                config_patch=config,
                override_shared=True,
            ) as processor:
                assert processor.name == instance.name

            assert temporary_file.exists()
            assert temporary_file.read_bytes().decode("utf8") == pre_existing_content
            assert temporary_file.read_bytes().decode("utf8") != new_content
        finally:
            shutil.rmtree(logprep_tmp_dir)

    async def test_geoip_lookup_is_offloaded(self):
        async with self.create_and_setup_processor() as processor:
            with mock.patch(
                "logprep.ng.processor.geoip_enricher.processor.asyncio.to_thread",
                new=mock.AsyncMock(return_value=mock.Mock()),
            ):
                await processor._try_getting_geoip_data("8.8.8.8")

    async def test_shutdown_closes_city_database(self):
        processor = self._create_test_instance(deepcopy(self.CONFIG))
        await processor.setup()

        city_db = mock.Mock()
        with mock.patch.object(processor, "_city_db", new=city_db):
            await processor.shut_down()
        city_db.close.assert_called_once()
