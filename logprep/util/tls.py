"""TLS trust configuration for aiohttp clients.

The system trust store is never used. Trusted are the CAs from an explicit bundle
(else :code:`REQUESTS_CA_BUNDLE`, else :code:`CURL_CA_BUNDLE`) and, unless disabled, the
public CAs bundled with certifi.
"""

import os
import ssl
import sys

import certifi

from logprep.util.defaults import ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS
from logprep.util.environ import ENV_VARS, get_env_bool


class TlsConfigurationError(Exception):
    """Raised if the configured trust or client certificates cannot be loaded"""


def create_ssl_context(
    ca_bundle: str | None = None, trust_public_cas: bool | None = None
) -> ssl.SSLContext:
    """Create a verifying SSL context.

    Trusts :code:`ca_bundle`, else :code:`REQUESTS_CA_BUNDLE`, else :code:`CURL_CA_BUNDLE`,
    plus the certifi CAs if :code:`trust_public_cas` is set. :code:`None` defers to
    :code:`LOGPREP_TRUST_PUBLIC_CAS`, which defaults to true.
    Without any CA, every TLS handshake fails.

    Raises :code:`TlsConfigurationError` if a CA bundle or the env var is invalid.
    """
    try:
        if trust_public_cas is None:
            trust_public_cas = get_env_bool(ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS, default=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if sys.version_info >= (3, 13):
            # match ssl.create_default_context, which cannot be used without the system store
            context.verify_flags |= (
                ssl.VerifyFlags.VERIFY_X509_PARTIAL_CHAIN | ssl.VerifyFlags.VERIFY_X509_STRICT
            )
        bundle = ca_bundle or ENV_VARS.get("REQUESTS_CA_BUNDLE") or ENV_VARS.get("CURL_CA_BUNDLE")
        if bundle:
            if os.path.isdir(bundle):
                context.load_verify_locations(capath=bundle)
            else:
                context.load_verify_locations(cafile=bundle)
        if trust_public_cas:
            context.load_verify_locations(cafile=certifi.where())
    except (OSError, ValueError) as error:
        raise TlsConfigurationError(f"Invalid TLS configuration: {error}") from error
    return context
