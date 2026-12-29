# pylint: disable=missing-docstring
# pylint: disable=no-self-use
# pylint: disable=line-too-long
# pylint: disable=unspecified-encoding
# pylint: disable=protected-access
import json
import re
import uuid
from datetime import datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from typing import cast
from unittest import mock
from unittest.mock import MagicMock

import pytest
import requests
import responses
from requests.exceptions import HTTPError
from responses import matchers
from responses.registries import OrderedRegistry
from ruamel.yaml import YAML, YAMLError

from logprep.util.credentials import Credentials, CredentialsEnvNotFoundError
from logprep.util.defaults import (
    ENV_NAME_LOGPREP_CREDENTIALS_FILE,
    ENV_NAME_LOGPREP_GETTER_CONFIG,
)
from logprep.util.getter import (
    FileGetter,
    GetterFactory,
    GetterNotFoundError,
    HttpGetter,
    RefreshableGetter,
    RefreshableGetterError,
    refresh_getters,
)
from tests.utils import mock_env

yaml = YAML(pure=True, typ="safe")


def _get_cache_as_json(refreshable_getter: RefreshableGetter) -> dict:
    if refreshable_getter.cache:
        return json.loads(refreshable_getter.cache.decode())
    raise ValueError("Cache is empty")


class TestGetterFactory:
    @pytest.mark.parametrize("protocol", ["s3", "not_exist", "HTTPS", "path/to"])
    def test_raises_if_getter_not_implemented(self, protocol):
        with pytest.raises(GetterNotFoundError, match=f"No getter for protocol '{protocol}'"):
            GetterFactory.from_string(f"{protocol}://my/file")

    @pytest.mark.parametrize("getter_string", ["", "https://"])
    def test_raises_if_getter_could_not_be_parsed(self, getter_string):
        with pytest.raises(GetterNotFoundError, match="Could not parse"):
            GetterFactory.from_string(getter_string)

    @pytest.mark.parametrize(
        "getter_string, getter_class, protocol, target",
        [
            ("https://example.com/a", HttpGetter, "https", "https://example.com/a"),
            ("file:///etc/hosts", FileGetter, "file", "/etc/hosts"),
            ("/etc/hosts", FileGetter, "file", "/etc/hosts"),
            ("relative/file.yml", FileGetter, "file", "relative/file.yml"),
            ("C:\\rules\\file.yml", FileGetter, "file", "C:\\rules\\file.yml"),
            (
                "https://example.com/fetch?url=http://other.example/a",
                HttpGetter,
                "https",
                "https://example.com/fetch?url=http://other.example/a",
            ),
        ],
    )
    def test_from_string_splits_protocol_and_target(
        self, getter_string, getter_class, protocol, target
    ):
        getter = GetterFactory.from_string(getter_string)
        assert isinstance(getter, getter_class)
        assert getter.protocol == protocol
        assert getter.target == target

    @pytest.mark.parametrize(
        "target_string, expected_protocol, expected_target",
        [
            ("file://my/file", "file", "my/file"),
            ("file:///my/file", "file", "/my/file"),
            ("/my/file", "file", "/my/file"),
            ("my/file", "file", "my/file"),
            ("http://my/file", "http", "http://my/file"),
            ("https://my/file", "https", "https://my/file"),
        ],
    )
    def test_from_string_sets_protocol_and_target(
        self, target_string, expected_protocol, expected_target
    ):
        my_getter = GetterFactory.from_string(target_string)
        assert my_getter.protocol == expected_protocol
        assert my_getter.target == expected_target

    @mock_env({"PYTEST_TEST_TARGET": "the-web-target"})
    def test_getter_expands_from_environment(self):
        url = "https://${PYTEST_TEST_TARGET}"
        my_getter = GetterFactory.from_string(url)
        assert my_getter.target == "https://the-web-target"

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_getter_expands_environment_variables_in_content(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text("this is my $PYTEST_TEST_TOKEN")
        my_getter = GetterFactory.from_string(str(testfile))
        assert my_getter.get() == "this is my mytoken"

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_getter_expands_setted_environment_variables_and_missing_to_blank(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text("this is my $PYTEST_TEST_TOKEN, and this is my $LOGPREP_MISSING_TOKEN")
        my_getter = GetterFactory.from_string(str(testfile))
        assert my_getter.get() == "this is my mytoken, and this is my "
        assert "LOGPREP_MISSING_TOKEN" in my_getter.missing_env_vars
        assert len(my_getter.missing_env_vars) == 1

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_getter_expands_only_uppercase_variable_names(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text("this is my $PYTEST_TEST_TOKEN, and this is my $pytest_test_token")
        my_getter = GetterFactory.from_string(str(testfile))
        assert my_getter.get() == "this is my mytoken, and this is my $pytest_test_token"

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_getter_expands_setted_environment_variables_and_missing_to_blank_with_braced_variables(
        self, tmp_path
    ):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text(
            "this is my ${PYTEST_TEST_TOKEN}, and this is my ${LOGPREP_MISSING_TOKEN}"
        )
        my_getter = GetterFactory.from_string(str(testfile))
        assert my_getter.get() == "this is my mytoken, and this is my "

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_getter_expands_only_uppercase_variable_names_with_braced_variables(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text("this is my ${PYTEST_TEST_TOKEN}, and this is my ${not_a_token}")
        my_getter = GetterFactory.from_string(str(testfile))
        assert my_getter.get() == "this is my mytoken, and this is my ${not_a_token}"

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_getter_ignores_list_comparison_logprep_list_variable(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text("this is my ${PYTEST_TEST_TOKEN}, and this is my ${LOGPREP_LIST}")
        my_getter = GetterFactory.from_string(str(testfile))
        assert my_getter.get() == "this is my mytoken, and this is my ${LOGPREP_LIST}"
        assert len(my_getter.missing_env_vars) == 0

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken", "LOGPREP_LIST": "foo"})
    def test_getter_ignores_list_comparison_logprep_list_variable_if_set(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text("this is my ${PYTEST_TEST_TOKEN}, and this is my ${LOGPREP_LIST}")
        my_getter = GetterFactory.from_string(str(testfile))
        assert my_getter.get() == "this is my mytoken, and this is my ${LOGPREP_LIST}"
        assert len(my_getter.missing_env_vars) == 0

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_getter_expands_environment_variables_in_yaml_content(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text("""---
key: $PYTEST_TEST_TOKEN
list:
    - first element
    - $PYTEST_TEST_TOKEN
    - ${PYTEST_TEST_TOKEN}-with-additional-string
dict: {key: value, second_key: $PYTEST_TEST_TOKEN}
""")
        my_getter = GetterFactory.from_string(str(testfile))
        expected = {
            "key": "mytoken",
            "list": ["first element", "mytoken", "mytoken-with-additional-string"],
            "dict": {"key": "value", "second_key": "mytoken"},
        }
        assert my_getter.get_yaml() == expected

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_getter_expands_only_whitelisted_in_yaml_content(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text("""---
key: $PYTEST_TEST_TOKEN
list:
    - first element
    - $HOME
    - $PYTEST_TEST_TOKEN
    - ${PYTEST_TEST_TOKEN}-with-additional-string
dict: {key: value, second_key: $PYTEST_TEST_TOKEN}
""")
        my_getter = GetterFactory.from_string(str(testfile))
        expected = {
            "key": "mytoken",
            "list": ["first element", "$HOME", "mytoken", "mytoken-with-additional-string"],
            "dict": {"key": "value", "second_key": "mytoken"},
        }
        assert my_getter.get_yaml() == expected

    @mock_env({"PYTEST_TEST_TOKEN": "mytoken", "LOGPREP_LIST": "foo"})
    def test_getter_does_not_reduces_double_dollar_for_unvalid_prefixes(self, tmp_path):
        testfile = tmp_path / "test_getter.json"
        testfile.write_text(
            "this is my $PYTEST_TEST_TOKEN, and this is my $$UNVALID_PREFIXED_TOKEN"
        )
        my_getter = GetterFactory.from_string(str(testfile))
        assert my_getter.get() == "this is my mytoken, and this is my $$UNVALID_PREFIXED_TOKEN"
        assert len(my_getter.missing_env_vars) == 0


class TestFileGetter:
    def test_factory_returns_file_getter_without_protocol(self):
        file_getter = GetterFactory.from_string("/my/file")
        assert isinstance(file_getter, FileGetter)

    def test_factory_returns_file_getter_with_protocol(self):
        file_getter = GetterFactory.from_string("file:///my/file")
        assert isinstance(file_getter, FileGetter)

    def test_get_returns_content(self):
        file_getter = GetterFactory.from_string("/my/file")
        with mock.patch("pathlib.Path.open", mock.mock_open(read_data=b"my content")):
            content = file_getter.get()
            assert content == "my content"

    def test_get_returns_binary_content(self):
        file_getter = GetterFactory.from_string("/my/file")
        with mock.patch(
            "pathlib.Path.open", cast(MagicMock, mock.mock_open(read_data=b"my content"))
        ) as mock_open:
            content = file_getter.get_raw()
            mock_open.assert_called_once()
            assert mock_open.call_args.kwargs["mode"] == "rb"
            assert content == b"my content"

    @pytest.mark.parametrize(
        ("method_name", "input_content", "expected_output"),
        [
            (
                "get_list",
                b"list_element_1\nlist_element_2",
                ["list_element_1", "list_element_2"],
            ),
            (
                "get_yaml",
                b"""---
first_dict:
    key:
        - valid_list_element
        - valid_list_element
                """,
                {"first_dict": {"key": ["valid_list_element", "valid_list_element"]}},
            ),
            (
                "get_yaml",
                b"""---
first_dict:
    key:
        - valid_list_element
        - valid_list_element
---
second_dict:
    key:
        - valid_list_element
        - valid_list_element
                """,
                [
                    {"first_dict": {"key": ["valid_list_element", "valid_list_element"]}},
                    {"second_dict": {"key": ["valid_list_element", "valid_list_element"]}},
                ],
            ),
            (
                "get_json",
                b"""{
                    "first_dict": {
                        "key": [
                            "valid_list_element",
                            "valid_list_element"
                        ]
                    }
                }
                """,
                {"first_dict": {"key": ["valid_list_element", "valid_list_element"]}},
            ),
            (
                "get_json",
                b"""{
                    "first_dict": {
                        "key": [
                            "valid_list_element",
                            "valid_list_element"
                        ]
                    }
                }
                """,
                {"first_dict": {"key": ["valid_list_element", "valid_list_element"]}},
            ),
            (
                "get_json",
                b"""[{
                    "first_dict": {
                        "key": [
                            "valid_list_element",
                            "valid_list_element"
                        ]
                    }
                },
                {
                    "second_dict": {
                        "key": [
                            "valid_list_element",
                            "valid_list_element"
                        ]
                    }
                }]
                """,
                [
                    {"first_dict": {"key": ["valid_list_element", "valid_list_element"]}},
                    {"second_dict": {"key": ["valid_list_element", "valid_list_element"]}},
                ],
            ),
            (
                "get_jsonl",
                b"""{"first_dict": {"key": ["valid_list_element","valid_list_element"]}}
                {"second_dict": {"key": ["valid_list_element","valid_list_element"]}}
                """,
                [
                    {"first_dict": {"key": ["valid_list_element", "valid_list_element"]}},
                    {"second_dict": {"key": ["valid_list_element", "valid_list_element"]}},
                ],
            ),
            (
                "get_yaml",
                b"""""",
                {},
            ),
            (
                "get_yaml",
                b"""test:\n- entry_1: 1\n- entry_2: 2""",
                {"test": [{"entry_1": 1}, {"entry_2": 2}]},
            ),
            (
                "get",
                b""""{"version": '1',"process_count": 1,"logger": {"version":1}}""",
                '"{"version": \'1\',"process_count": 1,"logger": {"version":1}}',
            ),
        ],
    )
    def test_parses_content(self, method_name, input_content, expected_output):
        file_getter = GetterFactory.from_string("/my/file")
        method = getattr(file_getter, method_name)
        with mock.patch("pathlib.Path.open", mock.mock_open(read_data=input_content)):
            output = method()
            assert output == expected_output

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            pytest.param(
                '[ "{ \\"key\\": \\"abc\\" }" ]',
                [['{ "key": "abc" }']],
                id="single-line-json-array-with-serialized-object",
            ),
            pytest.param(
                '{"key": "abc"}\n{"key": "def"}\n',
                [{"key": "abc"}, {"key": "def"}],
                id="json-object-per-line",
            ),
            pytest.param(
                '["[1, 2, 3]", "[3, 4, 5]"]',
                [["[1, 2, 3]", "[3, 4, 5]"]],
                id="does-not-parse-serialized-json-items-inside-json-array",
            ),
        ],
    )
    @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
    def test_get_jsonl_parses_json_object_per_line(self, tmp_path, content, expected):
        testfile = tmp_path / "test_getter.jsonl"
        testfile.write_text(content)

        my_getter = GetterFactory.from_string(str(testfile))

        assert my_getter.get_jsonl() == expected

    @responses.activate
    def test_get_jsonl_raises_for_non_json_line(self):
        http_getter: HttpGetter = GetterFactory.from_string("http://some/test/path")

        responses.add(
            responses.GET,
            "http://some/test/path",
            body="abc: xyz",
            content_type="application/yaml",
        )

        with pytest.raises(json.JSONDecodeError):
            http_getter.get_jsonl()


class TestHttpGetter:
    def test_factory_returns_http_getter_for_http(self):
        http_getter: HttpGetter = GetterFactory.from_string("http://testfile.json")
        assert isinstance(http_getter, HttpGetter)

    def test_factory_returns_http_getter_for_https(self):
        http_getter: HttpGetter = GetterFactory.from_string("https://testfile.json")
        assert isinstance(http_getter, HttpGetter)

    @responses.activate
    def test_get_returns_json_parsable_from_plaintext(self):
        http_getter: HttpGetter = GetterFactory.from_string(
            "https://raw.githubusercontent.com/fkie-cad/Logprep/main/tests/testdata/unit/tree_config.json"
        )
        resp_text = Path("tests/testdata/unit/tree_config.json").read_text()
        responses.add(
            responses.GET,
            "https://raw.githubusercontent.com/fkie-cad/Logprep/main/tests/testdata/unit/tree_config.json",
            resp_text,
        )
        content = http_getter.get_json()
        assert "priority_dict" in content

    @responses.activate
    def test_get_returns_yaml_parsable_from_plaintext(self):
        http_getter: HttpGetter = GetterFactory.from_string(
            "https://raw.githubusercontent.com/fkie-cad/Logprep/main/tests/testdata/config/config.yml"
        )
        resp_text = Path("tests/testdata/config/config.yml").read_text()
        responses.add(
            responses.GET,
            "https://raw.githubusercontent.com/fkie-cad/Logprep/main/tests/testdata/config/config.yml",
            resp_text,
        )
        content = http_getter.get_yaml()
        assert "pipeline" in content
        assert "input" in content
        assert "output" in content

    @responses.activate
    def test_sends_logprep_version_in_user_agent(self):
        resp_text = Path("tests/testdata/config/config.yml").read_text()
        logprep_version = version("logprep")
        responses.add(
            responses.GET,
            "https://the-target/file",
            resp_text,
            {"User-Agent": f"Logprep version {logprep_version}"},
        )
        http_getter: HttpGetter = GetterFactory.from_string("https://the-target/file")
        http_getter.get()

    def test_raises_on_try_to_set_credentials_from_url_string(self):
        with pytest.raises(
            NotImplementedError, match="Basic auth credentials via commandline are not supported"
        ):
            _ = GetterFactory.from_string(
                "https://oauth:ajhsdfpoweiurjdfs239487@the.target.url/targetfile"
            )

    # pylint: disable=unexpected-keyword-arg,no-value-for-parameter
    @responses.activate(registry=OrderedRegistry)
    def test_raises_requestexception_after_3_retries(self):
        responses.get("https://does-not-matter/bar", status=500)
        responses.get("https://does-not-matter/bar", status=500)  # 1st retry
        responses.get("https://does-not-matter/bar", status=502)  # 2nd retry
        responses.get("https://does-not-matter/bar", status=500)  # 3rd retry and exception
        responses.get("https://does-not-matter/bar", status=200)  # works again
        http_getter: HttpGetter = GetterFactory.from_string("https://does-not-matter/bar")
        with pytest.raises(RefreshableGetterError, match="Max retries exceed"):
            http_getter.get()
        http_getter.get()

    @responses.activate(registry=OrderedRegistry)
    def test_get_does_one_successful_request_after_two_failed(self):
        responses.get("https://does-not-matter/bar", status=500)
        responses.get("https://does-not-matter/bar", status=500)  # 1st retry
        responses.get("https://does-not-matter/bar", status=502)  # 2nd retry
        responses.get("https://does-not-matter/bar", status=200)  # works again
        http_getter: HttpGetter = GetterFactory.from_string("https://does-not-matter/bar")
        http_getter.get()

    def test_credentials_returns_credential_object_if_no_credentials(self):
        http_getter: HttpGetter = GetterFactory.from_string("https://does-not-matter/bar")
        assert isinstance(http_getter.credentials, Credentials)

    def test_credentials_returns_credentials_if_set(self, tmp_path):
        credentials_file_content = {
            "getter": {
                "https://does-not-matter": {
                    "username": "myuser",
                    "password": "mypassword",
                }
            }
        }
        credentials_file: Path = tmp_path / "credentials.json"
        credentials_file.write_text(json.dumps(credentials_file_content))
        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            http_getter: HttpGetter = GetterFactory.from_string("https://does-not-matter/bar")
            assert isinstance(http_getter.credentials, Credentials)

    @responses.activate
    def test_get_raw_gets_token_before_request(self, tmp_path):
        domain = str(uuid.uuid4())
        responses.add(
            responses.POST,
            "https://the.krass.endpoint/token",
            json={
                "access_token": "toooooken",
                "expires_in": 3600,
                "refresh_token": "refresh_token123123",
            },
        )
        responses.add(
            responses.GET,
            f"https://{domain}/bar",
            json={"key": "the cooooontent"},
            match=[matchers.header_matcher({"Authorization": "Bearer toooooken"})],
        )
        credentials_file_content = {
            "getter": {
                f"https://{domain}": {
                    "username": "myuser",
                    "password": "mypassword",
                    "endpoint": "https://the.krass.endpoint/token",
                }
            }
        }
        credentials_file: Path = tmp_path / "credentials.json"
        credentials_file.write_text(json.dumps(credentials_file_content))

        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            http_getter: HttpGetter = GetterFactory.from_string(f"https://{domain}/bar")
            return_content = http_getter.get_json()
            assert return_content == {"key": "the cooooontent"}
            responses.assert_call_count("https://the.krass.endpoint/token", 1)
            responses.assert_call_count(f"https://{domain}/bar", 1)

    @responses.activate
    def test_get_raw_reuses_existing_session(self, tmp_path):
        domain = str(uuid.uuid4())
        responses.add(
            responses.POST,
            "https://the.krass.endpoint/token",
            json={
                "access_token": "toooooken",
                "expires_in": 3600,
                "refresh_token": "refresh_token123123",
            },
        )
        responses.add(
            responses.GET,
            f"https://{domain}/bar",
            json={"key": "the cooooontent"},
            match=[matchers.header_matcher({"Authorization": "Bearer toooooken"})],
        )
        credentials_file_content = {
            "getter": {
                f"https://{domain}": {
                    "username": "myuser",
                    "password": "mypassword",
                    "endpoint": "https://the.krass.endpoint/token",
                }
            }
        }
        credentials_file: Path = tmp_path / "credentials.json"
        credentials_file.write_text(json.dumps(credentials_file_content))
        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            http_getter: HttpGetter = GetterFactory.from_string(f"https://{domain}/bar")
            http_getter.get_json()
            return_content = http_getter.get_json()
            assert return_content == {"key": "the cooooontent"}
            responses.assert_call_count("https://the.krass.endpoint/token", 1)
            responses.assert_call_count(f"https://{domain}/bar", 2)

    @responses.activate
    def test_get_raw_refreshes_token_if_expired(self, tmp_path):
        domain = str(uuid.uuid4())
        responses.add(
            responses.POST,
            "https://the.krass.endpoint/token",
            json={
                "access_token": "toooooken",
                "expires_in": 3600,
                "refresh_token": "refresh_token123123",
            },
        )
        responses.add(
            responses.GET,
            f"https://{domain}/bar",
            json={"key": "the cooooontent"},
            match=[matchers.header_matcher({"Authorization": "Bearer toooooken"})],
        )
        credentials_file_content = {
            "getter": {
                f"https://{domain}": {
                    "username": "myuser",
                    "password": "mypassword",
                    "endpoint": "https://the.krass.endpoint/token",
                }
            }
        }
        credentials_file: Path = tmp_path / "credentials.json"
        credentials_file.write_text(json.dumps(credentials_file_content))
        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            http_getter: HttpGetter = GetterFactory.from_string(f"https://{domain}/bar")
            return_content = http_getter.get_json()
            assert return_content == {"key": "the cooooontent"}
            responses.assert_call_count("https://the.krass.endpoint/token", 1)
            responses.assert_call_count(f"https://{domain}/bar", 1)
            # expire token
            http_getter._credentials_registry.get(f"https://{domain}")._token.expiry_time = (
                datetime.now() - timedelta(seconds=3600)
            )
            return_content = http_getter.get_json()

    @responses.activate
    def test_get_raw_raises_if_credential_file_env_not_set_and_unauthorizes(self):
        domain = str(uuid.uuid4())
        responses.add(
            responses.GET,
            f"https://{domain}/bar",
            status=401,
        )
        with pytest.raises(CredentialsEnvNotFoundError):
            http_getter: HttpGetter = GetterFactory.from_string(f"https://{domain}/bar")
            http_getter.get_json()

    @responses.activate
    def test_get_raw_raises_if_credential_file_env_set_and_unauthorizes(self):
        domain = str(uuid.uuid4())
        responses.add(
            responses.GET,
            f"https://{domain}/bar",
            status=401,
        )
        with pytest.raises(RefreshableGetterError, match="401 Client Error: Unauthorized for url"):
            http_getter: HttpGetter = GetterFactory.from_string(f"https://{domain}/bar")
            with mock_env(
                {ENV_NAME_LOGPREP_CREDENTIALS_FILE: "examples/exampledata/config/credentials.yml"}
            ):
                http_getter.get_json()

    @responses.activate
    def test_get_raw_uses_mtls_and_session_cert_is_set_and_used_in_request(self, tmp_path):
        domain = str(uuid.uuid4())
        with responses.RequestsMock(assert_all_requests_are_fired=False):
            req_kwargs = {
                "cert": ("path/to/cert", "path/to/key"),
                "verify": True,
            }
            responses.add(
                responses.GET,
                url=f"https://{domain}/bar",
                match=[matchers.request_kwargs_matcher(req_kwargs)],
            )
        credentials_file_content = {
            "getter": {
                f"https://{domain}": {
                    "client_key": "path/to/key",
                    "cert": "path/to/cert",
                }
            }
        }
        credentials_file: Path = tmp_path / "credentials.json"
        credentials_file.write_text(json.dumps(credentials_file_content))
        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            http_getter: HttpGetter = GetterFactory.from_string(f"https://{domain}/bar")
            http_getter.get_raw()
            assert isinstance(http_getter.credentials, Credentials)
            assert (
                "path/to/cert"
                in http_getter._credentials_registry.get(f"https://{domain}")._session.cert
            )

    @responses.activate
    def test_get_raw_uses_mtls_with_session_cert_and_ca_cert(self, tmp_path):
        domain = str(uuid.uuid4())
        req_kwargs = {
            "cert": ("path/to/cert", "path/to/key"),
            "verify": "path/to/ca/cert",
        }
        responses.add(
            responses.GET,
            url=f"https://{domain}/bar",
            match=[matchers.request_kwargs_matcher(req_kwargs)],
        )
        credentials_file_content = {
            "getter": {
                f"https://{domain}": {
                    "client_key": "path/to/key",
                    "cert": "path/to/cert",
                    "ca_cert": "path/to/ca/cert",
                }
            }
        }
        credentials_file: Path = tmp_path / "credentials.json"
        credentials_file.write_text(json.dumps(credentials_file_content))
        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            http_getter: HttpGetter = GetterFactory.from_string(f"https://{domain}/bar")
            http_getter.get_raw()
            assert isinstance(http_getter.credentials, Credentials)
            assert (
                "path/to/cert"
                in http_getter._credentials_registry.get(f"https://{domain}")._session.cert
            )
            assert (
                "path/to/ca/cert"
                in http_getter._credentials_registry.get(f"https://{domain}")._session.verify
            )
            session = http_getter._credentials_registry.get(f"https://{domain}")._session
            assert session.cert == ("path/to/cert", "path/to/key")
            assert session.verify == "path/to/ca/cert"

    @responses.activate
    def test_get_raw_reuses_mtls_session_and_ca_cert_is_not_updated(self, tmp_path):
        domain = str(uuid.uuid4())
        req_kwargs = {
            "cert": ("path/to/cert", "path/to/key"),
            "verify": "path/to/ca/cert",
        }
        responses.add(
            responses.GET,
            url=f"https://{domain}/bar",
            match=[matchers.request_kwargs_matcher(req_kwargs)],
        )
        credentials_file_content = {
            "getter": {
                f"https://{domain}": {
                    "client_key": "path/to/key",
                    "cert": "path/to/cert",
                    "ca_cert": "path/to/ca/cert",
                }
            }
        }
        credentials_file: Path = tmp_path / "credentials.json"
        credentials_file.write_text(json.dumps(credentials_file_content))
        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            http_getter: HttpGetter = GetterFactory.from_string(f"https://{domain}/bar")
            http_getter.get_raw()
            credentials_file_content.popitem()
            credentials_file_content.update(
                {
                    f"https://{domain}": {
                        "cert": "path/to/other/cert",
                        "client_key": "path/to/client/key",
                        "ca_cert": "path/to/ca/cert/the/second",
                    }
                }
            )
            http_getter.get_raw()
            assert (
                "path/to/cert"
                in http_getter._credentials_registry.get(f"https://{domain}")._session.cert
            )
            assert (
                "path/to/ca/cert"
                in http_getter._credentials_registry.get(f"https://{domain}")._session.verify
            )
            session = http_getter._credentials_registry.get(f"https://{domain}")._session
            assert session.cert == ("path/to/cert", "path/to/key")
            assert session.verify == "path/to/ca/cert"

    @responses.activate
    def test_get_raw_always_requests_if_no_refresh_timer_was_set(self):
        url = f"https://{uuid.uuid4()}/bar"
        mock_response_1 = {"key": "the content 1"}
        mock_response_2 = {"key": "the content 2"}
        responses.add(responses.GET, url, json=mock_response_1)
        responses.add(responses.GET, url, json=mock_response_2)
        http_getter: HttpGetter = GetterFactory.from_string(url)

        assert http_getter.cache is None
        return_content_1 = http_getter.get_json()
        assert _get_cache_as_json(http_getter) == return_content_1
        return_content_2 = http_getter.get_json()
        assert _get_cache_as_json(http_getter) == return_content_2
        assert return_content_1 == mock_response_1
        assert return_content_2 == mock_response_2
        responses.assert_call_count(url, 2)

    @responses.activate
    def test_get_raw_always_requests_if_refresh_timer_is_zero(self, tmp_path):
        target = f"{uuid.uuid4()}"
        url = f"https://{target}"

        mock_response_1 = {"key": "the content 1"}
        mock_response_2 = {"key": "the content 2"}
        responses.add(responses.GET, url, json=mock_response_1)
        responses.add(responses.GET, url, json=mock_response_2)

        getter_file_content = {"${zws}/api/.*": {"refresh_interval": 0}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter: HttpGetter = GetterFactory.from_string(url)
            assert http_getter.cache is None
            return_content_1 = http_getter.get_json()
            assert _get_cache_as_json(http_getter) == return_content_1
            return_content_2 = http_getter.get_json()
            assert _get_cache_as_json(http_getter) == return_content_2
            assert return_content_1 == mock_response_1
            assert return_content_2 == mock_response_2
            responses.assert_call_count(url, 2)

    @responses.activate
    def test_get_raw_raises_exception_if_refresh_interval_is_negative(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"

        getter_file_content = {target: {"refresh_interval": -1}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            with pytest.raises(ValueError, match=r"'refresh_interval' must be >= 0: -1"):
                GetterFactory.from_string(url)

    @responses.activate
    def test_get_raw_raises_exception_if_timeout_interval_is_negative(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"

        getter_file_content = {target: {"timeout_interval": -1}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            with pytest.raises(ValueError, match=r"'timeout_interval' must be >= 0: -1"):
                GetterFactory.from_string(url)

    @responses.activate
    def test_get_raw_sets_cache_before_job_runs_if_cache_is_not_initialized(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"
        responses.add(responses.GET, url, json={"key": "the content"})

        getter_file_content = {target: {"refresh_interval": 100}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter: HttpGetter = GetterFactory.from_string(url)
            assert len(http_getter.scheduler.jobs) == 1
            assert http_getter.scheduler.jobs[0].interval == 100

            assert http_getter.cache is None
            return_content_1 = http_getter.get_json()
            assert _get_cache_as_json(http_getter) == return_content_1
            assert return_content_1 == {"key": "the content"}
            responses.assert_call_count(url, 1)

    @responses.activate
    def test_getter_from_dict_twice_with_refresh_timer_updates_cache_once_with_json(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"
        responses.add(responses.GET, url, json={"key": "the content 1"})
        responses.add(responses.GET, url, json={"key": "the content 2"})

        getter_file_content = {target: {"refresh_interval": 1}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter: HttpGetter = GetterFactory.from_string(url)

            assert len(http_getter.scheduler.jobs) == 1
            assert http_getter.scheduler.jobs[0].interval == 1

            assert http_getter.cache is None
            return_content_1 = http_getter.get_json()
            http_getter.scheduler.run_all()
            return_content_2 = http_getter.get_json()
            assert return_content_1 == {"key": "the content 1"}
            assert return_content_2 == {"key": "the content 2"}
            assert _get_cache_as_json(http_getter) == return_content_2
            responses.assert_call_count(url, 2)

    @responses.activate
    def test_getter_from_dict_twice_with_refresh_timer_updates_cache_once_with_yaml(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"
        responses.add(responses.GET, url, json={"key": "the content 1"})
        responses.add(responses.GET, url, json={"key": "the content 2"})

        getter_file_content = {target: {"refresh_interval": 1}}
        http_getter_conf: Path = tmp_path / "http_getter.yaml"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter: HttpGetter = GetterFactory.from_string(url)

            assert len(http_getter.scheduler.jobs) == 1
            assert http_getter.scheduler.jobs[0].interval == 1

            assert http_getter.cache is None
            return_content_1 = http_getter.get_json()
            http_getter.scheduler.run_all()
            return_content_2 = http_getter.get_json()
            assert return_content_1 == {"key": "the content 1"}
            assert return_content_2 == {"key": "the content 2"}
            assert _get_cache_as_json(http_getter) == return_content_2
            responses.assert_call_count(url, 2)

    @responses.activate
    def test_getter_from_dict_three_times_with_refresh_timer_updates_cache_once(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"
        responses.add(responses.GET, url, json={"key": "the content 1"})
        responses.add(responses.GET, url, json={"key": "the content 2"})
        responses.add(responses.GET, url, json={"key": "the content 3"})

        getter_file_content = {target: {"refresh_interval": 1}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter: HttpGetter = GetterFactory.from_string(url)
            assert len(http_getter.scheduler.jobs) == 1
            assert http_getter.scheduler.jobs[0].interval == 1

            assert http_getter.cache is None
            return_content_1 = http_getter.get_json()
            http_getter.scheduler.run_all()
            return_content_2 = http_getter.get_json()
            return_content_3 = http_getter.get_json()
            assert return_content_1 == {"key": "the content 1"}
            assert return_content_2 == {"key": "the content 2"}
            assert return_content_3 == {"key": "the content 2"}
            assert _get_cache_as_json(http_getter) == return_content_2
            responses.assert_call_count(url, 2)

    @responses.activate
    def test_getter_from_dict_three_times_with_refresh_timer_updates_cache_twice(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"
        responses.add(responses.GET, url, json={"key": "the content 1"})
        responses.add(responses.GET, url, json={"key": "the content 2"})
        responses.add(responses.GET, url, json={"key": "the content 3"})

        getter_file_content = {target: {"refresh_interval": 1}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter: HttpGetter = GetterFactory.from_string(url)
            assert len(http_getter.scheduler.jobs) == 1
            assert http_getter.scheduler.jobs[0].interval == 1

            assert http_getter.cache is None
            return_content_1 = http_getter.get_json()
            http_getter.scheduler.run_all()
            return_content_2 = http_getter.get_json()
            http_getter.scheduler.run_all()
            return_content_3 = http_getter.get_json()
            assert return_content_1 == {"key": "the content 1"}
            assert return_content_2 == {"key": "the content 2"}
            assert return_content_3 == {"key": "the content 3"}
            assert _get_cache_as_json(http_getter) == return_content_3
            responses.assert_call_count(url, 3)

    @responses.activate
    def test_getter_two_getters_with_different_urls_have_different_targets(self):
        target_1 = f"{uuid.uuid4()}/bar"
        url_1 = f"https://{target_1}"

        target_2 = f"{uuid.uuid4()}/bar"
        url_2 = f"https://{target_2}"

        http_getter_1: HttpGetter = GetterFactory.from_string(url_1)
        http_getter_2: HttpGetter = GetterFactory.from_string(url_2)

        assert http_getter_1.target == url_1
        assert http_getter_2.target == url_2

    @responses.activate
    def test_getter_from_dict_with_two_getters_same_url_refresh_updates_cache(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"
        responses.add(responses.GET, url, json={"key": "the content 1"})
        responses.add(responses.GET, url, json={"key": "the content 2"})

        getter_file_content = {target: {"refresh_interval": 10}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter_1: HttpGetter = GetterFactory.from_string(url)
            http_getter_2: HttpGetter = GetterFactory.from_string(url)

            assert len(http_getter_1.scheduler.jobs) == 1
            assert http_getter_1.scheduler.jobs[0].interval == 10

            assert http_getter_1.cache is None
            assert http_getter_2.cache is None

            return_content_1 = http_getter_1.get_json()
            http_getter_1.scheduler.run_all()
            return_content_2 = http_getter_2.get_json()

            assert _get_cache_as_json(http_getter_1) == return_content_2
            assert _get_cache_as_json(http_getter_2) == return_content_2

            assert return_content_1 == {"key": "the content 1"}
            assert return_content_2 == {"key": "the content 2"}

            responses.assert_call_count(url, 2)

    @responses.activate
    def test_getter_from_dict_with_two_getters_different_url_schedules_separately(self, tmp_path):
        target_1 = f"{uuid.uuid4()}/bar"
        url_1 = f"https://{target_1}"
        responses.add(responses.GET, url_1, json={"key": "the content 1"})
        responses.add(responses.GET, url_1, json={"key": "the content 2"})

        target_2 = f"{uuid.uuid4()}/bar"
        url_2 = f"https://{target_2}"
        responses.add(responses.GET, url_2, json={"key": "the content 3"})
        responses.add(responses.GET, url_2, json={"key": "the content 4"})

        getter_file_content = {
            target_1: {"refresh_interval": 10},
            target_2: {"refresh_interval": 10},
        }
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter_1: HttpGetter = GetterFactory.from_string(url_1)
            http_getter_2: HttpGetter = GetterFactory.from_string(url_2)

            assert http_getter_1.cache is None
            assert http_getter_2.cache is None

            return_content_1_1 = http_getter_1.get_json()
            assert _get_cache_as_json(http_getter_1) == return_content_1_1
            http_getter_1.scheduler.run_all()
            return_content_1_2 = http_getter_1.get_json()
            assert _get_cache_as_json(http_getter_1) == return_content_1_2

            return_content_2_1 = http_getter_2.get_json()
            assert _get_cache_as_json(http_getter_2) == return_content_2_1
            http_getter_2.scheduler.run_all()
            return_content_2_2 = http_getter_2.get_json()
            assert _get_cache_as_json(http_getter_2) == return_content_2_2

            assert return_content_1_1 == {"key": "the content 1"}
            assert return_content_1_2 == {"key": "the content 2"}
            assert return_content_2_1 == {"key": "the content 3"}
            assert return_content_2_2 == {"key": "the content 4"}

            responses.assert_call_count(url_1, 2)

    @responses.activate
    def test_getter_etags_with_same_target(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"
        responses.add(
            responses.GET,
            url,
            json={"key": "the content 1"},
            headers={"Content-Type": "application/json", "etag": "1"},
            status=200,
        )
        responses.add(responses.GET, url, headers={"etag": "1"}, status=304)
        responses.add(
            responses.GET,
            url,
            json={"key": "the content 2"},
            headers={"Content-Type": "application/json", "etag": "2"},
            status=200,
        )

        getter_file_content = {target: {"refresh_interval": 0}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter: HttpGetter = GetterFactory.from_string(url)
            assert http_getter.hash is None
            response = http_getter.get_json()
            assert http_getter.hash == "1"
            assert response == {"key": "the content 1"}

            response = http_getter.get_json()
            assert http_getter.hash == "1"
            assert response == {"key": "the content 1"}

            response = http_getter.get_json()
            assert http_getter.hash == "2"
            assert response == {"key": "the content 2"}

    @responses.activate
    def test_getter_etags_with_different_targets(self, tmp_path):
        target_1 = f"{uuid.uuid4()}/bar"
        url_1 = f"https://{target_1}"
        target_2 = f"{uuid.uuid4()}/bar"
        url_2 = f"https://{target_2}"

        config = {
            "json": {"key": "the content 1"},
            "headers": {"Content-Type": "application/json", "etag": "1"},
            "status": 200,
        }
        responses.add(responses.GET, url_1, **config)
        responses.add(responses.GET, url_2, **config)

        config = {"headers": {"etag": "1"}, "status": 304}
        responses.add(responses.GET, url_1, **config)
        responses.add(responses.GET, url_2, **config)

        config = {
            "json": {"key": "the content 2"},
            "headers": {"Content-Type": "application/json", "etag": "2"},
            "status": 200,
        }
        responses.add(responses.GET, url_1, **config)
        responses.add(responses.GET, url_2, **config)

        getter_file_content = {target_1: {"refresh_interval": 0}, target_2: {"refresh_interval": 0}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter_1: HttpGetter = GetterFactory.from_string(url_1)
            http_getter_2: HttpGetter = GetterFactory.from_string(url_2)

            assert http_getter_1.hash is None
            assert http_getter_1.get_json() == {"key": "the content 1"}
            assert http_getter_1.hash == "1"

            assert http_getter_2.hash is None
            assert http_getter_2.get_json() == {"key": "the content 1"}
            assert http_getter_2.hash == "1"

            assert http_getter_1.get_json() == {"key": "the content 1"}
            assert http_getter_1.hash == "1"

            assert http_getter_2.get_json() == {"key": "the content 1"}
            assert http_getter_2.hash == "1"

            assert http_getter_1.get_json() == {"key": "the content 2"}
            assert http_getter_1.hash == "2"

            assert http_getter_2.get_json() == {"key": "the content 2"}
            assert http_getter_2.hash == "2"

    @responses.activate
    def test_getter_etags_with_refresh_interval(self, tmp_path):
        target = f"{uuid.uuid4()}/bar"
        url = f"https://{target}"

        responses.add(
            responses.GET,
            url,
            json={"key": "the content 1"},
            headers={"Content-Type": "application/json", "etag": "1"},
            status=200,
        )
        responses.add(responses.GET, url, headers={"etag": "1"}, status=304)
        responses.add(
            responses.GET,
            url,
            json={"key": "the content 2"},
            headers={"Content-Type": "application/json", "etag": "2"},
            status=200,
        )

        getter_file_content = {target: {"refresh_interval": 100}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter: HttpGetter = GetterFactory.from_string(url)
            assert http_getter.hash is None
            response = http_getter.get_json()
            assert http_getter.hash == "1"
            assert response == {"key": "the content 1"}

            response = http_getter.get_json()
            assert http_getter.hash == "1"
            assert response == {"key": "the content 1"}

            response = http_getter.get_json()
            assert http_getter.hash == "1"
            assert response == {"key": "the content 1"}

    @responses.activate
    def test_getter_with_parameters(self, tmp_path):
        target_1 = f"{uuid.uuid4()}/bar"
        url_1 = f"https://{target_1}"
        responses.add(responses.GET, url_1, json={"key": "the content 1"})
        responses.add(responses.GET, url_1, json={"key": "the content 2"})

        target_2 = f"{uuid.uuid4()}/bar?foo=123&bar=asd"
        url_2 = f"https://{target_2}"
        responses.add(responses.GET, url_2, json={"key": "the content 3"})
        responses.add(responses.GET, url_2, json={"key": "the content 4"})

        getter_file_content = {
            target_1: {"refresh_interval": 10},
            target_2: {"refresh_interval": 10},
        }
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter_1: HttpGetter = GetterFactory.from_string(url_1)
            http_getter_2: HttpGetter = GetterFactory.from_string(url_2)

            assert http_getter_1.cache is None
            assert http_getter_2.cache is None

            return_content_1_1 = http_getter_1.get_json()
            assert _get_cache_as_json(http_getter_1) == return_content_1_1
            http_getter_1.scheduler.run_all()
            return_content_1_2 = http_getter_1.get_json()
            assert _get_cache_as_json(http_getter_1) == return_content_1_2

            return_content_2_1 = http_getter_2.get_json()
            assert _get_cache_as_json(http_getter_2) == return_content_2_1
            http_getter_2.scheduler.run_all()
            return_content_2_2 = http_getter_2.get_json()
            assert _get_cache_as_json(http_getter_2) == return_content_2_2

            assert return_content_1_1 == {"key": "the content 1"}
            assert return_content_1_2 == {"key": "the content 2"}
            assert return_content_2_1 == {"key": "the content 3"}
            assert return_content_2_2 == {"key": "the content 4"}

            responses.assert_call_count(url_1, 2)

    @responses.activate
    def test_getter_refresh(self, tmp_path):
        target_ref_1 = f"{uuid.uuid4()}/bar"
        target_ref_2 = f"{uuid.uuid4()}/bar"
        target_no_ref = f"{uuid.uuid4()}/bar"
        url_ref_1 = f"https://{target_ref_1}"
        url_ref_2 = f"https://{target_ref_2}"
        url_no_ref_3 = f"https://{target_no_ref}"

        getter_file_content = {
            target_ref_1: {"refresh_interval": 10},
            target_ref_2: {"refresh_interval": 10},
            target_no_ref: {"refresh_interval": 0},
        }

        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            GetterFactory.from_string(url_ref_1)
            GetterFactory.from_string(url_ref_1)
            GetterFactory.from_string(url_ref_2)
            GetterFactory.from_string(url_no_ref_3)
            GetterFactory.from_string("http://no_refresh")

            with mock.patch("logprep.util.getter.Scheduler.run_pending") as mock_run_pending:
                HttpGetter.refresh()
                assert mock_run_pending.call_count == 2

    @responses.activate
    def test_getter_callbacks(self, tmp_path):
        target_1 = f"{uuid.uuid4()}/bar"
        url_1 = f"https://{target_1}"
        responses.add(responses.GET, url_1, json={"key": "the content 1"})
        responses.add(responses.GET, url_1, json={"key": "the content 2"})
        responses.add(responses.GET, url_1, json={"key": "the content 3"})

        target_2 = f"{uuid.uuid4()}/bar"
        url_2 = f"https://{target_2}"
        responses.add(responses.GET, url_2, json={"key": "the content 4"})
        responses.add(responses.GET, url_2, json={"key": "the content 5"})

        getter_file_content = {
            target_1: {"refresh_interval": 10},
            target_2: {"refresh_interval": 10},
        }
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter_1: HttpGetter = GetterFactory.from_string(url_1)
            http_getter_2: HttpGetter = GetterFactory.from_string(url_2)

            self._callback_value = 0

            def callback(foo, bar, keyword1=0):
                self._callback_value += foo + bar + keyword1

            http_getter_1.add_callback(
                "test_tag123_1",
                callback,
                fnc_args=[1, 2],
                fnc_kwargs={"keyword1": 3},
            )

            http_getter_1.get_json()
            assert self._callback_value == 0
            http_getter_1.scheduler.run_all()
            assert self._callback_value == 6
            http_getter_1.get_json()
            assert self._callback_value == 6
            http_getter_1.scheduler.run_all()
            http_getter_1.get_json()
            assert self._callback_value == 12

            http_getter_2.get_json()
            assert self._callback_value == 12
            http_getter_2.scheduler.run_all()
            http_getter_2.get_json()
            assert self._callback_value == 12
            http_getter_2.add_callback(
                "test_tag123_2",
                callback,
                fnc_args=[1, 0],
                fnc_kwargs={"keyword1": 1},
            )
            http_getter_2.scheduler.run_all()
            http_getter_2.get_json()
            assert self._callback_value == 14

    @responses.activate
    def test_getter_callbacks_for_target(self, tmp_path):
        target_1 = f"{uuid.uuid4()}/bar"
        url_1 = f"https://{target_1}"
        responses.add(responses.GET, url_1, json={"key": "the content 1"})
        responses.add(responses.GET, url_1, json={"key": "the content 2"})
        responses.add(responses.GET, url_1, json={"key": "the content 3"})

        target_2 = f"{uuid.uuid4()}/bar"
        url_2 = f"https://{target_2}"
        responses.add(responses.GET, url_2, json={"key": "the content 4"})
        responses.add(responses.GET, url_2, json={"key": "the content 5"})

        getter_file_content = {
            target_1: {"refresh_interval": 10},
            target_2: {"refresh_interval": 10},
        }
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter_1: HttpGetter = GetterFactory.from_string(url_1)
            http_getter_2: HttpGetter = GetterFactory.from_string(url_2)

            self._callback_value = 0

            def callback(foo, bar, keyword1=0):
                self._callback_value += foo + bar + keyword1

            HttpGetter.add_callback_for_target(
                url_1,
                "test_tag123_1",
                callback,
                fnc_args=[1, 2],
                fnc_kwargs={"keyword1": 3},
            )

            http_getter_1.get_json()
            assert self._callback_value == 0
            http_getter_1.scheduler.run_all()
            assert self._callback_value == 6
            http_getter_1.get_json()
            assert self._callback_value == 6
            http_getter_1.scheduler.run_all()
            http_getter_1.get_json()
            assert self._callback_value == 12

            http_getter_2.get_json()
            assert self._callback_value == 12
            http_getter_2.scheduler.run_all()
            http_getter_2.get_json()
            assert self._callback_value == 12
            HttpGetter.add_callback_for_target(
                url_2,
                "test_tag123_2",
                callback,
                fnc_args=[1, 0],
                fnc_kwargs={"keyword1": 1},
            )
            http_getter_2.scheduler.run_all()
            http_getter_2.get_json()
            assert self._callback_value == 14

    def test_add_callback_for_target_target_share_none(self):
        HttpGetter._target_to_data_caches["target"] = None
        HttpGetter.add_callback_for_target("target", "test_tag123", lambda: True)
        assert HttpGetter._target_to_data_caches.get("target") is None

    def test_add_callback_for_target_unknown_target_does_not_create_shared_state(self):
        HttpGetter.add_callback_for_target("unknown-target", "test_tag123", lambda: True)

        assert "unknown-target" not in HttpGetter._target_to_data_caches

    def test_callback_with_duplicate_deduplication_key_is_skipped(self):
        http_getter = HttpGetter(protocol="http", target="http://example.test/resource")
        first_callback = mock.MagicMock()
        second_callback = mock.MagicMock()
        deduplication_key = ("tag123", "http://example.test/resource", "rule")

        http_getter.add_callback("tag123", first_callback, deduplication_key=deduplication_key)
        http_getter.add_callback("tag123", second_callback, deduplication_key=deduplication_key)

        assert http_getter.shared.callbacks == [
            {
                "tag": "tag123",
                "key": deduplication_key,
                "function": first_callback,
                "args": [],
                "kwargs": {},
            }
        ]

    def test_cleanup_callback_with_duplicate_deduplication_key_is_skipped(self):
        http_getter = HttpGetter(protocol="http", target="http://example.test/resource")
        first_callback = mock.MagicMock()
        second_callback = mock.MagicMock()
        deduplication_key = ("tag123", "http://example.test/resource", "rule")

        http_getter.add_cleanup_callback(
            "tag123", first_callback, deduplication_key=deduplication_key
        )
        http_getter.add_cleanup_callback(
            "tag123", second_callback, deduplication_key=deduplication_key
        )

        assert http_getter.shared.cleanup_callbacks == [
            {
                "tag": "tag123",
                "key": deduplication_key,
                "function": first_callback,
                "args": [],
                "kwargs": {},
            }
        ]

    def test_callback_for_target_with_duplicate_deduplication_key_is_skipped(self):
        http_getter = HttpGetter(protocol="http", target="http://example.test/resource")
        _ = http_getter.shared
        first_callback = mock.MagicMock()
        second_callback = mock.MagicMock()
        deduplication_key = ("tag123", "http://example.test/resource", "rule")

        HttpGetter.add_callback_for_target(
            "http://example.test/resource",
            "tag123",
            first_callback,
            deduplication_key=deduplication_key,
        )
        HttpGetter.add_callback_for_target(
            "http://example.test/resource",
            "tag123",
            second_callback,
            deduplication_key=deduplication_key,
        )

        assert http_getter.shared.callbacks == [
            {
                "tag": "tag123",
                "key": deduplication_key,
                "function": first_callback,
                "args": [],
                "kwargs": {},
            }
        ]

    def test_set_refresh_interval(self):
        http_getter: HttpGetter = GetterFactory.from_string("http://something")
        assert http_getter._refresh_interval != 123
        http_getter._refresh_interval = 123
        assert http_getter._refresh_interval == 123

    def test_timeout_interval_defaults_to_60(self):
        http_getter: HttpGetter = GetterFactory.from_string("http://something")

        assert http_getter._timeout_interval == 60

    def test_refresh_while_already_refreshing_stops(self):
        http_getter: HttpGetter = GetterFactory.from_string("http://something")
        http_getter.shared.refreshing = True
        with mock.patch("logprep.util.getter.HttpGetter._update_cache") as mock_update_cache:
            http_getter._refresh()
            mock_update_cache.assert_not_called()

    def test_refresh_while_with_refreshable_getter_error_logs(self, caplog):
        caplog.set_level("WARNING")
        http_getter: HttpGetter = GetterFactory.from_string("http://something")
        http_getter.shared.refreshing = False
        http_getter._refresh()
        assert re.search(r"Not updating .+ cache with URI .+", caplog.text)

    @mock.patch("logprep.util.getter.HttpGetter._get_from_target", return_value=(b"", None, False))
    def test_update_cache_raises_error_if_empty(self, _):
        http_getter = GetterFactory.from_string("http://something")
        assert isinstance(http_getter, RefreshableGetter)
        http_getter.cache = None
        with pytest.raises(ValueError, match="HttpGetter cache is empty"):
            http_getter._update_cache()

    @mock.patch("logprep.abc.getter.Getter._parse_yaml", side_effect=YAMLError)
    @responses.activate
    def test_get_collection_parses_json_if_yaml_fails(self, mock_parse_yaml):
        responses.add(
            responses.GET,
            "http://something",
            "{}",
        )

        http_getter = GetterFactory.from_string("http://something")
        http_getter.get_collection()
        mock_parse_yaml.assert_called_once()

    @responses.activate
    def test_get_collection_extracts_content_field(self):
        responses.add(
            responses.GET,
            "http://something",
            json={"payload": {"answer": 42}},
        )

        http_getter = GetterFactory.from_string("http://something")

        assert http_getter.get_collection("payload") == {"answer": 42}

    @responses.activate
    def test_get_collection_rejects_content_field_for_non_mapping_content(self):
        responses.add(
            responses.GET,
            "http://something",
            json=["one", "two"],
        )

        http_getter = GetterFactory.from_string("http://something")

        with pytest.raises(ValueError, match="Expected mapping type when content_field is set"):
            http_getter.get_collection("payload")

    @mock.patch("logprep.abc.getter.Getter.get_collection", return_value="not a dict")
    def test_get_dict_raises_exception_if_result_not_dict(self, _):
        http_getter = GetterFactory.from_string("http://something")
        with pytest.raises(ValueError, match="Expected a dict"):
            http_getter.get_dict()

    @mock.patch("logprep.abc.getter.Getter.get_collection", return_value={"something": "foo"})
    def test_get_dict_returns_if_result_is_dict(self, _):
        http_getter = GetterFactory.from_string("http://something")
        assert http_getter.get_dict() == {"something": "foo"}

    @responses.activate
    def test_get_list_returns_if_result_is_list(self):
        responses.add(
            responses.GET,
            "http://something",
            json.dumps(["something"]),
            content_type="application/json",
        )

        http_getter = GetterFactory.from_string("http://something")
        assert http_getter.get_list() == ["something"]

    @responses.activate
    def test_get_list_raises_if_content_is_not_a_list(self):
        responses.add(
            responses.GET,
            "http://something",
            "",
            content_type="text/plain",
        )

        with mock.patch(
            "logprep.abc.getter.Getter._resolve_content_by_content_type",
            return_value=None,
        ):
            http_getter = GetterFactory.from_string("http://something")

            with pytest.raises(ValueError, match="Content is not a list"):
                http_getter.get_list()

    def test_handle_http_error_401_raises_refreshable_getter_error(self):
        response = MagicMock()
        response.status_code = 123
        http_getter = GetterFactory.from_string("http://something")
        with pytest.raises(RefreshableGetterError, match="^http://something: something$"):
            http_getter._handle_http_error(HTTPError("something", response=response))

    @responses.activate
    def test_error_without_message_names_target_and_cause(self):
        responses.add(responses.GET, "https://example.com/data", body=requests.exceptions.Timeout())
        http_getter = GetterFactory.from_string("https://example.com/data")
        with pytest.raises(RefreshableGetterError) as error:
            http_getter.get_raw()
        assert str(error.value) == "https://example.com/data: Timeout"
        assert isinstance(error.value.__cause__, requests.exceptions.Timeout)

    def test_refresh_interval_for_getter_file_config_always_zero(self, tmp_path):
        target = "something"
        http_getter = GetterFactory.from_string(f"http://{target}")

        getter_file_content = {target: {"refresh_interval": 10}}

        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            assert http_getter._get_refresh_interval() == 10
            http_getter.protocol = "file"
            http_getter.target = str(http_getter_conf)
            assert http_getter._get_refresh_interval() == 0

    @mock.patch(
        "logprep.util.getter.HttpGetter._update_cache", side_effect=RefreshableGetterError("Test")
    )
    def test_get_raw_raises_refreshable_getter_error_from_update_cache(self, _, tmp_path):
        target = "something"
        getter_file_content = {target: {"refresh_interval": 10}}

        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(f"http://{target}")
            with pytest.raises(RefreshableGetterError, match="Test"):
                http_getter.get_raw()

    @mock.patch(
        "logprep.util.getter.HttpGetter._update_cache", side_effect=RefreshableGetterError("Test")
    )
    def test_get_raw_without_interval_logs_warning_on_error_with_empty_cache(self, _, caplog):
        caplog.set_level("WARNING")
        target = "something"
        http_getter = GetterFactory.from_string(f"http://{target}")
        http_getter.cache = "something"
        http_getter.get_raw()
        assert re.search(r"Not updating .+ cache with URI .+", caplog.text)

    @mock.patch("logprep.util.getter.HttpGetter._update_cache")
    def test_get_raw_without_interval_logs_warning_on_empty_cache(self, _):
        target = "something"
        url = f"http://{target}"
        http_getter = GetterFactory.from_string(url)
        with pytest.raises(ValueError, match=f"Cache is empty for HttpGetter with URI '{url}'"):
            http_getter.get_raw()

    def test_get_default_value_only_if_target_not_getter_config(self, tmp_path):
        target = "something"
        url = f"http://{target}"
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps({target: {"default_return_value": "something"}}))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)
            assert isinstance(http_getter, RefreshableGetter)
            assert http_getter._get_default_return_value() == b"something"
            http_getter.protocol = "file"
            http_getter.target = str(http_getter_conf)
            assert http_getter._get_default_return_value() is None

    def test_getter_with_default(self, tmp_path):
        target_ref_no_default = f"{uuid.uuid4()}/bar"
        target_ref_default = f"{uuid.uuid4()}/bar"
        target_no_ref_no_default = f"{uuid.uuid4()}/bar"
        target_no_ref_default = f"{uuid.uuid4()}/bar"
        url_ref_no_default = f"https://{target_ref_no_default}"
        url_ref_default = f"https://{target_ref_default}"
        url_no_ref_no_default = f"https://{target_no_ref_no_default}"
        url_no_ref_default = f"https://{target_no_ref_default}"

        getter_file_content = {
            target_ref_no_default: {"refresh_interval": 10},
            target_ref_default: {"refresh_interval": 10, "default_return_value": '{"foo": "bar"}'},
            target_no_ref_no_default: {},
            target_no_ref_default: {"default_return_value": '{"foo": "bar"}'},
        }

        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            ref_no_default = GetterFactory.from_string(url_ref_no_default)
            ref_default = GetterFactory.from_string(url_ref_default)
            no_ref_no_default = GetterFactory.from_string(url_no_ref_no_default)
            no_ref_default = GetterFactory.from_string(url_no_ref_default)

            with pytest.raises(RefreshableGetterError):
                ref_no_default.get()
                no_ref_no_default.get()
            assert ref_default.get_json() == {"foo": "bar"}
            assert no_ref_default.get_json() == {"foo": "bar"}

    @responses.activate
    def test_refresh_getters(self, tmp_path):
        target_1 = "the-target-1"
        target_2 = "the-target-2"
        url_1 = f"https://{target_1}"
        url_2 = f"https://{target_2}"
        getter_file_content = {
            target_1: {"refresh_interval": 10},
            target_2: {"refresh_interval": 10},
        }
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter_1 = GetterFactory.from_string(url_1)
            http_getter_2 = GetterFactory.from_string(url_2)
        with mock.patch.object(http_getter_1.scheduler, "run_pending") as mock_run_pending:
            mock_run_pending.assert_not_called()
            refresh_getters()
            mock_run_pending.assert_called_once()
        with mock.patch.object(http_getter_2.scheduler, "run_pending") as mock_run_pending:
            mock_run_pending.assert_not_called()
            refresh_getters()
            mock_run_pending.assert_called_once()

    @responses.activate
    @pytest.mark.parametrize(
        ("body", "content_type", "expected"),
        [
            pytest.param(
                '{"content": {"key": "value"}}',
                "application/json",
                {"content": {"key": "value"}},
                id="json-dict-with-content-field-returns-parsed-content",
            ),
            pytest.param(
                '["a", "b"]',
                "application/json",
                ["a", "b"],
                id="json-list-returns-parsed-list",
            ),
            pytest.param(
                "content:\n  key: value",
                "application/yaml",
                {"content": {"key": "value"}},
                id="yaml-returns-parsed-dict",
            ),
            pytest.param(
                "content:\n  - a\n  - b",
                "application/yaml",
                {"content": ["a", "b"]},
                id="yaml-list-returns-parsed-list",
            ),
            pytest.param(
                "content:\n  key: value",
                "text/yaml",
                {"content": {"key": "value"}},
                id="text/yaml-is-supported",
            ),
            pytest.param(
                "plain text content",
                "text/plain",
                "plain text content",
                id="text-plain-ignores-content-field-and-returns-content",
            ),
            pytest.param(
                "fallback content",
                "application/octet-stream",
                "fallback content",
                id="unknown-content-type-ignores-content-field-and-returns-content",
            ),
        ],
    )
    def test_get_parsed_content_with_content_field_returns_expected_content(
        self,
        body,
        content_type,
        expected,
    ):
        responses.add(
            responses.GET,
            "http://something",
            body=body,
            content_type=content_type,
        )

        http_getter = GetterFactory.from_string("http://something")
        assert http_getter._resolve_content_by_content_type() == expected

    def test_http_getter_uri_does_not_duplicate_protocol(self):
        http_getter = GetterFactory.from_string("http://example.test/path")

        assert http_getter.target == "http://example.test/path"
        assert http_getter.uri == "http://example.test/path"

    def test_https_getter_uri_does_not_duplicate_protocol(self):
        http_getter = GetterFactory.from_string("https://example.test/path")

        assert http_getter.target == "https://example.test/path"
        assert http_getter.uri == "https://example.test/path"

    def test_getter_config_prefers_full_url_target_over_legacy_target(self, tmp_path):
        target = f"{uuid.uuid4()}/resource"
        url = f"https://{target}"

        getter_file_content = {
            target: {"refresh_interval": 1},
            url: {"refresh_interval": 10},
        }
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)

        assert isinstance(http_getter, HttpGetter)
        assert http_getter._refresh_interval == 10

    def test_getter_config_matches_full_url_prefix_wildcard(self, tmp_path):
        target = f"{uuid.uuid4()}/api/resource"
        url = f"https://{target}"
        configured_target = f"https://{target.removesuffix('/resource')}/*"

        getter_file_content = {configured_target: {"refresh_interval": 10}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)

        assert isinstance(http_getter, HttpGetter)
        assert http_getter._refresh_interval == 10

    def test_getter_config_matches_legacy_target_prefix_wildcard(self, tmp_path):
        target = f"{uuid.uuid4()}/api/resource"
        url = f"https://{target}"
        configured_target = f"{target.removesuffix('/resource')}/*"

        getter_file_content = {configured_target: {"refresh_interval": 10}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)

        assert isinstance(http_getter, HttpGetter)
        assert http_getter._refresh_interval == 10

    def test_getter_config_timeout_interval_exact_match(self, tmp_path):
        target = f"{uuid.uuid4()}/resource"
        url = f"https://{target}"

        getter_file_content = {target: {"timeout_interval": 10}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)

        assert isinstance(http_getter, HttpGetter)
        assert http_getter._timeout_interval == 10

    def test_getter_config_timeout_interval_matches_full_url_prefix_wildcard(self, tmp_path):
        target = f"{uuid.uuid4()}/api/resource"
        url = f"https://{target}"
        configured_target = f"https://{target.removesuffix('/resource')}/*"

        getter_file_content = {configured_target: {"timeout_interval": 10}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)

        assert isinstance(http_getter, HttpGetter)
        assert http_getter._timeout_interval == 10

    def test_getter_config_timeout_interval_matches_legacy_target_prefix_wildcard(self, tmp_path):
        target = f"{uuid.uuid4()}/api/resource"
        url = f"https://{target}"
        configured_target = f"{target.removesuffix('/resource')}/*"

        getter_file_content = {configured_target: {"timeout_interval": 10}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)

        assert isinstance(http_getter, HttpGetter)
        assert http_getter._timeout_interval == 10

    def test_remove_callbacks_for_tag_only_removes_matching_tag(self):
        http_getter = HttpGetter(protocol="http", target="http://example.test/resource")

        tag123_1_callback = mock.MagicMock()
        tag123_2_callback = mock.MagicMock()
        tag123_1_cleanup = mock.MagicMock()
        tag123_2_cleanup = mock.MagicMock()

        http_getter.add_callback("tag123-1", tag123_1_callback)
        http_getter.add_callback("tag123-2", tag123_2_callback)
        http_getter.add_cleanup_callback("tag123-1", tag123_1_cleanup)
        http_getter.add_cleanup_callback("tag123-2", tag123_2_cleanup)

        RefreshableGetter.remove_callbacks_for_tag("tag123-1")

        assert http_getter.shared.callbacks == [
            {
                "tag": "tag123-2",
                "function": tag123_2_callback,
                "args": [],
                "kwargs": {},
            }
        ]

        assert http_getter.shared.cleanup_callbacks == [
            {
                "tag": "tag123-2",
                "function": tag123_2_cleanup,
                "args": [],
                "kwargs": {},
            }
        ]

    def test_callbacks_are_not_shared_between_targets(self):
        http_getter_1 = HttpGetter(protocol="http", target="http://example.test/one")
        http_getter_2 = HttpGetter(protocol="http", target="http://example.test/two")

        callback = mock.MagicMock()
        cleanup_callback = mock.MagicMock()

        http_getter_1.add_callback("tag123", callback)
        http_getter_1.add_cleanup_callback("tag123", cleanup_callback)

        assert http_getter_1.shared.callbacks
        assert http_getter_1.shared.cleanup_callbacks

        assert http_getter_2.shared.callbacks == []
        assert http_getter_2.shared.cleanup_callbacks == []

    def test_refresh_removes_timed_out_target_and_calls_cleanup_callbacks(self):
        http_getter = HttpGetter(protocol="http", target="http://example.test/resource")
        cleanup_callback = mock.MagicMock()
        scheduler = mock.MagicMock()

        http_getter.add_cleanup_callback(
            "tag123",
            cleanup_callback,
            fnc_args=["foo"],
            fnc_kwargs={"bar": "baz"},
        )
        http_getter.scheduler = scheduler
        http_getter.shared.last_called = 100.0

        with mock.patch("logprep.util.getter.time.monotonic", return_value=161.1):
            RefreshableGetter.refresh()

        cleanup_callback.assert_called_once_with("foo", bar="baz")
        scheduler.run_pending.assert_not_called()
        assert "http://example.test/resource" not in HttpGetter._target_to_data_caches

    def test_refresh_removes_target_after_configured_timeout_interval(self, tmp_path):
        target = "example.test/resource"
        url = f"http://{target}"
        getter_file_content = {target: {"timeout_interval": 120}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)

        cleanup_callback = mock.MagicMock()
        scheduler = mock.MagicMock()
        http_getter.add_cleanup_callback("tag123", cleanup_callback)
        http_getter.scheduler = scheduler
        http_getter.shared.last_called = 100.0

        with mock.patch("logprep.util.getter.time.monotonic", return_value=220.1):
            RefreshableGetter.refresh()

        cleanup_callback.assert_called_once()
        scheduler.run_pending.assert_not_called()
        assert url not in HttpGetter._target_to_data_caches

    def test_refresh_keeps_active_target_and_runs_scheduler(self):
        http_getter = HttpGetter(protocol="http", target="http://example.test/resource")
        cleanup_callback = mock.MagicMock()
        scheduler = mock.MagicMock()

        http_getter.add_cleanup_callback("tag123", cleanup_callback)
        http_getter.scheduler = scheduler
        http_getter.shared.last_called = 100.0

        with mock.patch("logprep.util.getter.time.monotonic", return_value=159.9):
            RefreshableGetter.refresh()

        cleanup_callback.assert_not_called()
        scheduler.run_pending.assert_called_once()
        assert "http://example.test/resource" in HttpGetter._target_to_data_caches

    def test_refresh_keeps_target_until_configured_timeout_interval(self, tmp_path):
        target = "example.test/resource"
        url = f"http://{target}"
        getter_file_content = {target: {"timeout_interval": 120}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            http_getter = GetterFactory.from_string(url)

        cleanup_callback = mock.MagicMock()
        scheduler = mock.MagicMock()
        http_getter.add_cleanup_callback("tag123", cleanup_callback)
        http_getter.scheduler = scheduler
        http_getter.shared.last_called = 100.0

        with mock.patch("logprep.util.getter.time.monotonic", return_value=219.9):
            RefreshableGetter.refresh()

        cleanup_callback.assert_not_called()
        scheduler.run_pending.assert_called_once()
        assert url in HttpGetter._target_to_data_caches


CREDENTIAL_URLS = [
    "https://user:secret@example.com/data",
    "https://user@example.com/data",
    "https://:secret@example.com/data",
    "https://@example.com/data",
    "https://user:p@ss@example.com/data",
    "https://example.com\\@evil.com/data",
]

URLS_WITHOUT_CREDENTIALS = [
    "https://example.com/users/foo@bar.com",
    "https://example.com:8443/list?owner=a@b.org",
    "https://example.com/data#fragment@x",
]


@pytest.mark.parametrize("url", CREDENTIAL_URLS)
def test_http_getter_rejects_credentials_in_url(url):
    with pytest.raises(NotImplementedError, match="Basic auth credentials"):
        GetterFactory.from_string(url)


@pytest.mark.parametrize("url", URLS_WITHOUT_CREDENTIALS)
def test_http_getter_accepts_url_without_credentials(url):
    assert GetterFactory.from_string(url).target == url


def test_http_getter_rejects_invalid_host():
    with pytest.raises(ValueError, match="Invalid IPv6 URL"):
        GetterFactory.from_string("https://[::1/data")


def test_cache_warning_supports_percent_encoded_uris(caplog):
    caplog.set_level("WARNING")
    getter = GetterFactory.from_string("https://example.com/a%20b")
    getter.cache = b"cached"
    error = RefreshableGetterError("unavailable")
    with mock.patch.object(HttpGetter, "_get_from_target", side_effect=error):
        assert getter.get() == "cached"
    assert "cache with URI 'https://example.com/a%20b' due to: unavailable" in caplog.messages[0]
