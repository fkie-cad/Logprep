# pylint: disable=missing-docstring
import pytest

from logprep.util.environ import get_env_bool
from tests.utils import mock_env

NAME = "LOGPREP_TEST_BOOL"


class TestGetEnvBool:
    def test_unset_is_false(self):
        assert get_env_bool(NAME) is False

    def test_unset_returns_default(self):
        assert get_env_bool(NAME, default=True) is True

    @pytest.mark.parametrize("value", ["0", "false"])
    def test_set_value_overrides_default(self, value):
        with mock_env({NAME: value}):
            assert get_env_bool(NAME, default=True) is False

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
    def test_true_values(self, value):
        with mock_env({NAME: value}):
            assert get_env_bool(NAME) is True

    @pytest.mark.parametrize("value", ["0", "false", "No", "off"])
    def test_false_values(self, value):
        with mock_env({NAME: value}):
            assert get_env_bool(NAME) is False

    @pytest.mark.parametrize("value", ["maybe", ""])
    def test_invalid_value_raises(self, value):
        with mock_env({NAME: value}):
            with pytest.raises(ValueError, match=NAME):
                get_env_bool(NAME)
