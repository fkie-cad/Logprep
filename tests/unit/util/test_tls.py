# pylint: disable=missing-docstring
import ssl
from collections.abc import Iterator

import certifi
import pytest

from logprep.util.defaults import ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS
from logprep.util.tls import TlsConfigurationError, create_ssl_context
from tests.utils import mock_env

TEST_CA = "tests/testdata/unit/tls/ca.crt"
PUBLIC_CA_COUNT = len(ssl.create_default_context(cafile=certifi.where()).get_ca_certs())


NO_PUBLIC_CAS = {ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS: "false"}


@pytest.fixture(autouse=True)
def clean_env() -> Iterator[None]:
    with mock_env(NO_PUBLIC_CAS):
        yield


def ca_count(context: ssl.SSLContext) -> int:
    return len(context.get_ca_certs())


class TestCreateSslContext:
    @mock_env({})
    def test_trusts_public_cas_by_default(self):
        assert ca_count(create_ssl_context()) == PUBLIC_CA_COUNT

    def test_trusts_nothing_without_public_cas(self):
        assert ca_count(create_ssl_context()) == 0

    def test_ignores_system_store_env(self, monkeypatch):
        monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
        assert ca_count(create_ssl_context()) == 0

    def test_invalid_env_value_raises(self):
        with mock_env({ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS: "maybe"}):
            with pytest.raises(TlsConfigurationError, match=ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS):
                create_ssl_context()

    def test_missing_bundle_raises(self):
        with pytest.raises(TlsConfigurationError, match="No such file"):
            create_ssl_context("/missing.pem")

    def test_invalid_bundle_raises(self, tmp_path):
        bundle = tmp_path / "ca.pem"
        bundle.write_text("no certificate")
        with pytest.raises(TlsConfigurationError):
            create_ssl_context(str(bundle))

    def test_env_enables_public_cas(self):
        with mock_env({ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS: "true"}):
            assert ca_count(create_ssl_context()) == PUBLIC_CA_COUNT

    def test_argument_enables_public_cas(self):
        assert ca_count(create_ssl_context(trust_public_cas=True)) == PUBLIC_CA_COUNT

    def test_argument_disables_public_cas_despite_env(self):
        with mock_env({ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS: "true"}):
            assert ca_count(create_ssl_context(trust_public_cas=False)) == 0

    @mock_env({"REQUESTS_CA_BUNDLE": TEST_CA, "CURL_CA_BUNDLE": certifi.where()} | NO_PUBLIC_CAS)
    def test_requests_ca_bundle(self):
        assert ca_count(create_ssl_context()) == 1

    @mock_env({"CURL_CA_BUNDLE": TEST_CA} | NO_PUBLIC_CAS)
    def test_curl_ca_bundle_is_fallback(self):
        assert ca_count(create_ssl_context()) == 1

    @mock_env({"REQUESTS_CA_BUNDLE": certifi.where()} | NO_PUBLIC_CAS)
    def test_explicit_bundle_replaces_env_bundle(self):
        assert ca_count(create_ssl_context(TEST_CA)) == 1

    def test_env_bundle_is_read_from_snapshot(self, monkeypatch):
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", TEST_CA)
        assert ca_count(create_ssl_context()) == 0

    def test_public_cas_are_added_to_bundle(self):
        assert ca_count(create_ssl_context(TEST_CA, True)) == PUBLIC_CA_COUNT + 1

    def test_directory_is_used_as_capath(self, tmp_path, monkeypatch):
        loaded = []
        monkeypatch.setattr(
            ssl.SSLContext, "load_verify_locations", lambda self, **kw: loaded.append(kw)
        )
        create_ssl_context(str(tmp_path))
        assert loaded == [{"capath": str(tmp_path)}]

    def test_matches_default_context_hardening(self):
        context = create_ssl_context()
        default = ssl.create_default_context()
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname
        assert context.verify_flags == default.verify_flags
        assert context.options == default.options
        assert context.minimum_version == default.minimum_version
