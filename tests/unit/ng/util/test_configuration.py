# pylint: disable=missing-docstring
import pytest

from logprep.factory_error import InvalidConfigurationError
from logprep.ng.util.configuration import Configuration


async def test_from_source_reports_invalid_value_without_attrs_details(tmp_path):
    config_path = tmp_path / "config.yml"
    config_path.write_text("version: 1\nlogger:\n  level: NOT_A_LEVEL\n")
    with pytest.raises(InvalidConfigurationError) as error:
        await Configuration.from_source(str(config_path))
    assert str(error.value).startswith(
        f"Invalid configuration file: {config_path}: 'level' must be in ["
    )
    assert "Attribute(" not in str(error.value)
