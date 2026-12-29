"""
Authentication for HTTP Getters
-------------------------------

In order for Logprep to choose the correct authentication method the
:code:`LOGPREP_CREDENTIALS_FILE` environment variable has to be set.
This file should provide the credentials that are needed and can either be
in yaml or in json format.
To use the authentication, the given credentials file has to be
filled with the correct values that correspond to the method you want to use.

.. code-block:: yaml
    :caption: Example for credentials file

    getter:
        "https://target.url":
            # example for an unauthenticated target with a dedicated ca cert
            ca_cert: <path/to/ca/cert>
        "https://public.target.url":
            # example for an unauthenticated target and trusting public CAs
            trust_public_cas: true
        "http://target.url":
            # example for token given directly via file
            token_file: <path/to/token/file> # won't be refreshed if expired
        "http://target.url":
            # example for token given directly inline
            token: <token> # won't be refreshed if expired
        "http://target.url":
            # example for OAuth2 Client Credentials Grant
            endpoint: <endpoint>
            client_id: <id>
            client_secret_file: <path/to/secret/file>
        "http://target.url":
            # example for OAuth2 Client Credentials Grant with inline secret
            endpoint: <endpoint>
            client_id: <id>
            client_secret: <secret>
        "http://target.url":
            # example for OAuth2 Resource Owner Password Credentials Grant with
            # authentication for a confidential client
            endpoint: <endpoint>
            username: <username>
            password_file: <path/to/password/file>
            client_id: <client_id> # optional, only together with client_secret
            client_secret_file: <path/to/secret/file> # optional, only together with client_id
            timeout: <seconds> # optional, defaults to 1
        "http://target.url":
            # example for OAuth2 Resource Owner Password Credentials Grant for a
            # public not confidential client
            endpoint: <endpoint>
            username: <username>
            password_file: <path/to/password/file>
        "http://target.url":
            # example for OAuth2 Resource Owner Password Credentials Grant for a
            # public not confidential client with inline password
            endpoint: <endpoint>
            username: <username>
            password: <password>
        "http://target.url":
            # example for Basic Authentication
            username: <username>
            password_file: <path/to/password/file>
        "http://target.url":
            # example for Basic Authentication with inline password
            username: <username>
            password: <plaintext password>
        "http://target.url":
            # example for mTLS authentication
            client_key: <path/to/client/key/file>
            cert: <path/to/certificate/file>
        "http://target.url":
            # example for mTLS authentication with ca cert given
            client_key: <path/to/client/key/file>
            cert: <path/to/certificate/file>
            ca_cert: <path/to/ca/cert>
    input:
      endpoints:
        /firstendpoint:
          username: <username>
          password_file: <path/to/password/file>
        /second*:
          username: <username>
          password: <password>


TLS Verification:
^^^^^^^^^^^^^^^^^

Logprep never trusts the system CA store for getters and oauth endpoints.
Trusted CA sources are:

* :code:`ca_cert` (file or directory) of the first matching :code:`getter` entry,
  else :code:`REQUESTS_CA_BUNDLE`, else :code:`CURL_CA_BUNDLE` (file or directory)
* plus the public CAs bundled with certifi, unless disabled

The :code:`ca_cert` of an entry also applies to the token endpoint of its oauth credentials.

Public CAs are enabled by default.
Set :code:`LOGPREP_TRUST_PUBLIC_CAS=false` to disable them for all targets,
or :code:`trust_public_cas=true/false` in a :code:`getter` entry to
configure them for that specific target and its token endpoint only.

Input endpoints only support basic authentication with :code:`username` and
:code:`password` (or :code:`password_file`).

Note on non-ng vs ng:
Public CAs are only controlled for ng components.
Non-ng requests sessions use :code:`ca_cert` instead of the default bundle
and otherwise keep using certifi.
Clients with their own TLS settings, e.g. opensearch, S3 or Kafka, are not affected.

Options for the credentials file are:
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. autoclass:: logprep.util.credentials.BasicAuthCredentials
   :members: username, password
   :no-index:
.. autoclass:: logprep.util.credentials.OAuth2ClientFlowCredentials
   :members: endpoint, client_id, client_secret, timeout
   :no-index:
.. autoclass:: logprep.util.credentials.OAuth2PasswordFlowCredentials
   :members: endpoint, client_id, client_secret, username, password, timeout
   :no-index:
.. autoclass:: logprep.util.credentials.MTLSCredentials
   :members: client_key, cert
   :no-index:
.. autoclass:: logprep.util.credentials.Credentials
   :members: ca_cert, trust_public_cas
   :no-index:

Authentication Process:
^^^^^^^^^^^^^^^^^^^^^^^
.. figure:: ../_images/Credentials.svg
    :align: left

"""

import json
import logging
import ssl
from base64 import b64encode
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlparse

import aiohttp
import attrs
import requests
from attrs import define, field, validators
from requests import HTTPError, Session
from requests.adapters import HTTPAdapter
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from urllib3 import Retry

from logprep.factory_error import InvalidConfigurationError
from logprep.util.defaults import ENV_NAME_LOGPREP_CREDENTIALS_FILE
from logprep.util.environ import ENV_VARS
from logprep.util.tls import TlsConfigurationError, create_ssl_context

yaml = YAML(typ="safe", pure=True)


class CredentialsBadRequestError(Exception):
    """Raised when the API returns a 400 Bad Request error"""


class CredentialsEnvNotFoundError(Exception):
    """Raised when the API returns a 401 Not Found"""


class CredentialsFactory:
    """Factory class to create credentials for a given target URL."""

    _logger = logging.getLogger("Credentials")

    @classmethod
    def from_target(cls, target_url: str) -> "Credentials | None":
        """Factory method to create a credentials object based on the credentials stored in the
        environment variable :code:`LOGPREP_CREDENTIALS_FILE`.
        Based on these credentials the expected authentication method is chosen and represented
        by the corresponding credentials object.

        Parameters
        ----------
        target_url : str
           target against which to authenticate with the given credentials

        Returns
        -------
        credentials: Credentials
            Credentials object representing the correct authorization method

        """
        credentials_file_path = ENV_VARS.get(ENV_NAME_LOGPREP_CREDENTIALS_FILE)
        if credentials_file_path is None:
            return None
        credentials_file: CredentialsFileSchema = cls.get_content(Path(credentials_file_path))
        domain = urlparse(target_url).netloc
        scheme = urlparse(target_url).scheme
        credential_mapping = credentials_file.getter.get(f"{scheme}://{domain}")
        credentials = cls.from_dict(credential_mapping)
        return credentials

    @classmethod
    def from_endpoint(cls, target_endpoint: str) -> "Sequence[EndpointCredentials] | None":
        """Read the basic authentication credentials an input endpoint accepts from the
        credentials file in environment variable :code:`LOGPREP_CREDENTIALS_FILE`.

        Parameters
        ----------
        target_endpoint : str
           path of the input endpoint

        Returns
        -------
        credentials: Sequence[EndpointCredentials] | None
            accepted credentials; None if the endpoint requires no authentication
        """
        credentials_file_path = ENV_VARS.get(ENV_NAME_LOGPREP_CREDENTIALS_FILE)
        if credentials_file_path is None:
            return None
        credentials_file: CredentialsFileSchema = cls.get_content(Path(credentials_file_path))
        credential_mapping = credentials_file.input.get("endpoints", {}).get(target_endpoint)
        mappings = (
            credential_mapping if isinstance(credential_mapping, list) else [credential_mapping]
        )
        credentials = [
            cls._endpoint_credentials(target_endpoint, mapping) for mapping in mappings if mapping
        ]
        return credentials or None

    @classmethod
    def _endpoint_credentials(
        cls, target_endpoint: str, credential_mapping: Any
    ) -> "EndpointCredentials":
        if not isinstance(credential_mapping, dict):
            raise InvalidConfigurationError(
                f"Invalid credentials for input endpoint '{target_endpoint}': {credential_mapping}"
            )
        if unsupported := credential_mapping.keys() - {"username", "password", "password_file"}:
            raise InvalidConfigurationError(
                f"Unsupported options {sorted(map(str, unsupported))} "
                f"for input endpoint '{target_endpoint}'"
            )
        mapping = dict(credential_mapping)
        cls._resolve_secret_content(mapping)
        try:
            return EndpointCredentials(**mapping)
        except TypeError as error:
            raise InvalidConfigurationError(
                f"Invalid credentials for input endpoint '{target_endpoint}': {error}"
            ) from error

    @staticmethod
    def get_content(file_path: Path) -> "CredentialsFileSchema":
        """gets content from credentials file
        file can be either json or yaml

        Parameters
        ----------
        file_path : Path
            path to credentials file given in :code:`LOGPREP_CREDENTIALS_FILE`

        Returns
        -------
        file_content: dict
            content from file

        Raises
        ------
        InvalidConfigurationError
            raises when credentials have wrong type or when credentials file
            is invalid
        """
        try:
            file_content = file_path.read_text(encoding="utf-8")
            try:
                return CredentialsFileSchema(**json.loads(file_content))
            except (json.JSONDecodeError, ValueError):
                return CredentialsFileSchema(**yaml.load(file_content))
        except (TypeError, YAMLError) as error:
            raise InvalidConfigurationError.from_error(
                f"Invalid credentials file: {file_path}", error
            ) from error
        except FileNotFoundError as error:
            raise InvalidConfigurationError(
                f"Environment variable has wrong credentials file path: {file_path}"
            ) from error

    @staticmethod
    def _resolve_secret_content(credential_mapping: dict[str, Any]) -> None:
        """gets content from given secret_file in credentials file and updates
        credentials_mapping with this content.

        This file should only contain the content of the given secret e.g. the client secret.
        Giving a secret and its file is rejected before any file is read.

        Parameters
        ----------
        credentials_mapping : dict
            content from given credentials mapping
        """
        secret_files = {
            key.removesuffix("_file"): value
            for key, value in credential_mapping.items()
            if key.endswith("_file")
        }
        if duplicates := secret_files.keys() & credential_mapping.keys():
            raise InvalidConfigurationError(
                f"Both secret and secret file given for {sorted(duplicates)}"
            )
        secret_content = {
            key: Path(path).read_text(encoding="utf-8") for key, path in secret_files.items()
        }
        for credential_type in secret_content:
            credential_mapping.pop(f"{credential_type}_file")
        credential_mapping.update(secret_content)

    @classmethod
    def from_dict(cls, credential_mapping: dict[str, Any] | None) -> "Credentials | None":
        """matches the given credentials of the credentials mapping
        with the expected credential object"""
        if credential_mapping:
            cls._resolve_secret_content(credential_mapping)
        try:
            return cls._match_credentials(credential_mapping)
        except TypeError as error:
            raise InvalidConfigurationError.from_error(
                "Wrong type in given credentials file on argument", error
            ) from error
        except ValueError as error:
            raise InvalidConfigurationError.from_error(
                "Invalid value in given credentials file", error
            ) from error

    @classmethod
    def _match_credentials(cls, credential_mapping: dict[str, Any] | None) -> "Credentials | None":
        """matches the given credentials of a given mapping to the expected credential object

        The first type in :code:`CREDENTIALS_PRIORITY` whose required init fields are all given
        is chosen. Given keys that are no init field of the chosen type are ignored with a warning.

        Parameters
        ----------
        credential_mapping : dict
            mapping of given credentials used for authentication against target

        Returns
        -------
        Credentials
           expected credentials object representing the correct authentication method
        """
        credential_mapping = credential_mapping or {}
        for credentials_class in CREDENTIALS_PRIORITY:
            fields = {f.alias: f for f in attrs.fields(credentials_class) if f.init}
            required = {name for name, f in fields.items() if f.default is attrs.NOTHING}
            given = fields.keys() & credential_mapping.keys()
            if given and required <= given:
                if extra_params := credential_mapping.keys() - given:
                    cls._logger.warning(
                        "Other parameters were given: %s but %s was chosen",
                        sorted(map(str, extra_params)),
                        credentials_class.__name__,
                    )
                return credentials_class(**{key: credential_mapping[key] for key in given})
        cls._logger.warning("No matching credentials authentication could be found.")
        return None


@define(kw_only=True)
class AccessToken:
    """A simple dataclass to hold the token and its expiry time."""

    token: str = field(validator=validators.instance_of(str), repr=False)
    """token used for authentication against the target"""
    expiry_time: datetime = field(
        validator=validators.instance_of(datetime), init=False, default=datetime.now()
    )
    """time when token is expired"""
    refresh_token: str | None = field(
        validator=validators.instance_of((str, type(None))), default=None, repr=False
    )
    """is used incase the token is expired"""
    expires_in: int = field(
        validator=validators.instance_of(int),
        default=0,
        converter=lambda x: 0 if x is None else int(x),
    )
    """time the token stays valid"""

    def __attrs_post_init__(self):
        self.expiry_time = datetime.now() + timedelta(seconds=self.expires_in)

    def __str__(self) -> str:
        return self.token

    @property
    def is_expired(self) -> bool:
        """Checks if the token is already expired."""
        if self.expires_in == 0:
            return False
        return datetime.now() > self.expiry_time


@define(kw_only=True)
class Credentials:
    """Abstract Base Class for Credentials"""

    _logger = logging.getLogger("Credentials")

    _session: Session | None = field(default=None, init=False, repr=False)
    _aiohttp_session: aiohttp.ClientSession | None = field(default=None, init=False, repr=False)

    ca_cert: str | None = field(validator=validators.instance_of((str, type(None))), default=None)
    """path to a CA file or directory trusted for this target instead of the default bundle"""

    trust_public_cas: bool | None = field(
        validator=validators.instance_of((bool, type(None))), default=None
    )
    """additionally trust public CAs for this target; defaults to LOGPREP_TRUST_PUBLIC_CAS"""

    def _create_ssl_context(self) -> ssl.SSLContext:
        return create_ssl_context(self.ca_cert, self.trust_public_cas)

    @staticmethod
    def get_retry_config() -> Retry:
        """Return the HTTP retry configuration"""
        return Retry(
            total=3,
            status_forcelist=[500, 502, 503, 504],
        )

    def get_session(self) -> Session:
        """Return the requests session with retry configuration"""
        if self._session is None:
            self._session = Session()
            retries = self.get_retry_config()
            self._session.mount("https://", HTTPAdapter(max_retries=retries))
            self._session.mount("http://", HTTPAdapter(max_retries=retries))
            if self.ca_cert:
                self._session.verify = self.ca_cert
        return self._session

    async def get_aiohttp_session(self) -> aiohttp.ClientSession:
        """Return the shared aiohttp session."""
        if self._aiohttp_session is None or self._aiohttp_session.closed:
            connector = aiohttp.TCPConnector(ssl=self._create_ssl_context())
            self._aiohttp_session = aiohttp.ClientSession(connector=connector, trust_env=True)

        return self._aiohttp_session

    def _no_authorization_header(self, session):
        """checks if authorization header already exists in the given request session"""
        return session.headers.get("Authorization") is None

    def _handle_bad_requests_errors(self, response):
        """handles requests with status code 400 and raises Error

        Parameters
        ----------
        response : Response
            signifies the response from the post request sent while retrieving the token

        Raises
        ------
        CredentialsBadRequestError
            raises error with status code 400
        """
        try:
            response.raise_for_status()
        except HTTPError as error:
            if response.status_code == 400:
                raise CredentialsBadRequestError(
                    "Authentication failed with status"
                    f" code 400 Bad Request: {response.json().get('error')}"
                ) from error
            raise

    async def _handle_aiohttp_bad_requests_errors(
        self,
        response: aiohttp.ClientResponse,
    ) -> None:
        """Handle aiohttp requests with status code 400"""
        try:
            response.raise_for_status()
        except aiohttp.ClientResponseError as error:
            if response.status == 400:
                response_data = await response.json()
                raise CredentialsBadRequestError(
                    "Authentication failed with status"
                    f" code 400 Bad Request: {response_data.get('error')}"
                ) from error
            raise


@define(kw_only=True)
class CredentialsFileSchema:
    """class for credentials file"""

    input: dict = field(
        validator=[
            validators.instance_of(dict),
            validators.deep_mapping(
                key_validator=validators.in_(["endpoints"]),
                value_validator=validators.instance_of(dict),
            ),
        ],
        default={"endpoints": {}},
    )
    getter: dict = field(validator=validators.instance_of(dict), default={})


@define(kw_only=True)
class BasicAuthCredentials(Credentials):
    """Basic Authentication Credentials
    This is used for authenticating with Basic Authentication"""

    username: str = field(validator=validators.instance_of(str))
    """The username for the basic authentication."""
    password: str = field(validator=validators.instance_of(str), repr=False)
    """The password for the basic authentication."""

    def get_session(self) -> Session:
        """the request session used for basic authentication containing the username and password
        which are set as the authentication parameters

        :meta private:

        Returns
        -------
        session: Session
           session with username and password used for the authentication
        """
        session = super().get_session()
        session.auth = (self.username, self.password)
        return session

    async def get_aiohttp_session(self) -> aiohttp.ClientSession:
        """Return the shared aiohttp session configured for basic authentication"""
        session = await super().get_aiohttp_session()
        session.headers["Authorization"] = aiohttp.encode_basic_auth(
            self.username,
            self.password,
        )
        return session


@define(kw_only=True)
class OAuth2TokenCredentials(Credentials):
    """OAuth2 Bearer Token Credentials
    This is used for authenticating with an API that uses OAuth2 Bearer Tokens.
    The Token is not refreshed automatically. If it expires, the requests will
    fail with http status code `401`.
    """

    token: AccessToken = field(
        validator=validators.instance_of(AccessToken),
        converter=lambda token: AccessToken(**{"token": token}),
        repr=False,
    )
    """The OAuth2 Bearer Token. This is used to authenticate."""

    def get_session(self) -> Session:
        """request session with Bearer Token set in the authorization header"""
        session = super().get_session()
        session.headers["Authorization"] = f"Bearer {self.token}"
        return session

    async def get_aiohttp_session(self) -> aiohttp.ClientSession:
        """Return the shared aiohttp session with Bearer Token authorization"""
        session = await super().get_aiohttp_session()
        session.headers["Authorization"] = f"Bearer {self.token}"
        return session


@define(kw_only=True)
class OAuth2PasswordFlowCredentials(Credentials):
    """OAuth2 Resource Owner Password Credentials Grant as described in
    https://datatracker.ietf.org/doc/html/rfc6749#section-4.3

    Token refresh is implemented as described in
    https://datatracker.ietf.org/doc/html/rfc6749#section-6
    """

    endpoint: str = field(validator=validators.instance_of(str))
    """The token endpoint for the OAuth2 server. This is used to request the token."""
    password: str = field(validator=validators.instance_of(str), repr=False)
    """the password for the token request"""
    username: str = field(validator=validators.instance_of(str))
    """the username for the token request"""
    timeout: int = field(validator=validators.instance_of(int), default=1)
    """The timeout for the token request. Defaults to 1 second."""
    client_id: str | None = field(validator=validators.instance_of((str, type(None))), default=None)
    """The client id for the token request. This is used to identify the client. (Optional)"""
    client_secret: str | None = field(
        validator=validators.instance_of((str, type(None))), default=None, repr=False
    )
    """The client secret for the token request.
    This is used to authenticate the client. (Optional)"""
    _token: AccessToken | None = field(
        validator=validators.instance_of((AccessToken, type(None))),
        init=False,
        repr=False,
    )

    @client_secret.validator
    def _validate_client_pair(self, _: "attrs.Attribute[str | None]", value: str | None) -> None:
        if bool(self.client_id) != bool(value):
            raise ValueError("client_id and client_secret must be given together")

    def get_session(self) -> Session:
        session = super().get_session()

        if self._no_authorization_header(session):
            payload = {
                "grant_type": "password",
                "username": self.username,
                "password": self.password,
            }
            session.headers["Authorization"] = f"Bearer {self._get_token(payload)}"

        if self._token and self._token.is_expired and self._token.refresh_token is not None:
            payload = {
                "grant_type": "refresh_token",
                "refresh_token": self._token.refresh_token,
            }
            session.headers["Authorization"] = f"Bearer {self._get_token(payload)}"
        return session

    async def get_aiohttp_session(self) -> aiohttp.ClientSession:
        """Return the shared aiohttp session with OAuth2 password flow authorization"""
        session = await super().get_aiohttp_session()

        if self._no_authorization_header(session):
            payload = {
                "grant_type": "password",
                "username": self.username,
                "password": self.password,
            }
            session.headers["Authorization"] = f"Bearer {await self._get_aiohttp_token(payload)}"

        if self._token and self._token.is_expired and self._token.refresh_token is not None:
            payload = {
                "grant_type": "refresh_token",
                "refresh_token": self._token.refresh_token,
            }
            session.headers["Authorization"] = f"Bearer {await self._get_aiohttp_token(payload)}"

        return session

    # TODO(async-followup): unify both methods '_get_aiohttp_token'
    #   This code is duplicated with the other _get_aiohttp_token and this one should be used rather than the other.
    #   Simply have a fallback that when the payload is not provided to produce it yourself or something
    async def _get_aiohttp_token(self, payload: dict[str, str]) -> AccessToken:
        """Retrieve the token asynchronously from the OAuth2 token endpoint"""
        headers: dict[str, str] = {}

        if self.client_id and self.client_secret:
            client_secrets = b64encode(
                f"{self.client_id}:{self.client_secret}".encode("utf-8")
            ).decode("utf-8")
            headers |= {"Authorization": f"Basic {client_secrets}"}

        session = await super().get_aiohttp_session()

        async with session.post(
            url=self.endpoint,
            data=payload,
            timeout=aiohttp.ClientTimeout(total=self.timeout),
            headers=headers,
        ) as response:
            await self._handle_aiohttp_bad_requests_errors(response)
            token_response = await response.json()

        access_token = token_response.get("access_token")
        refresh_token = token_response.get("refresh_token")
        expires_in = token_response.get("expires_in")
        kwargs = {
            "token": access_token,
            "refresh_token": refresh_token,
            "expires_in": expires_in,
        }
        self._token = AccessToken(**kwargs)
        return self._token

    def _get_token(self, payload: dict[str, str]) -> AccessToken:
        """sends a post request containing the payload to the token endpoint to retrieve
        the token.
        If status code 400 is received a Bad Request Error is raised.

        Parameters
        ----------
        payload : dict[str, str]
            contains credentials and the OAuth2 grant type for the given token endpoint to retrieve
            the token
        Returns
        -------
        _token: AccessToken
           returns access token to be used, refresh token to be used when
            token is expired and the expiry time of the given access token
        """
        headers: dict[str, str] = {}
        if self.client_id and self.client_secret:
            client_secrets = b64encode(
                f"{self.client_id}:{self.client_secret}".encode("utf-8")
            ).decode("utf-8")
            headers |= {"Authorization": f"Basic {client_secrets}"}
        response = requests.post(
            url=self.endpoint,
            data=payload,
            timeout=self.timeout,
            headers=headers,
        )
        self._handle_bad_requests_errors(response)
        token_response = response.json()
        access_token = token_response.get("access_token")
        refresh_token = token_response.get("refresh_token")
        expires_in = token_response.get("expires_in")
        kwargs = {
            "token": access_token,
            "refresh_token": refresh_token,
            "expires_in": expires_in,
        }
        self._token = AccessToken(**kwargs)
        return self._token


@define(kw_only=True)
class OAuth2ClientFlowCredentials(Credentials):
    """OAuth2 Client Credentials Flow Implementation as described in
    https://datatracker.ietf.org/doc/html/rfc6749#section-1.3.4
    """

    endpoint: str = field(validator=validators.instance_of(str))
    """The token endpoint for the OAuth2 server. This is used to request the token."""
    client_id: str = field(validator=validators.instance_of(str))
    """The client id for the token request. This is used to identify the client."""
    client_secret: str = field(validator=validators.instance_of(str), repr=False)
    """The client secret for the token request. This is used to authenticate the client."""
    timeout: int = field(validator=validators.instance_of(int), default=1)
    """The timeout for the token request. Defaults to 1 second."""
    _token: AccessToken | None = field(
        validator=validators.instance_of((AccessToken, type(None))), init=False, repr=False
    )

    def get_session(self) -> Session:
        """Retrieves or creates session with token in authorization header.
        If no authorization header is set yet, a post request containing only
        the grant type as payload is sent to the token endpoint given in the
        credentials file to retrieve the token.

        The client secret and a client id given in the credentials file are used to
        authenticate against the token endpoint.

        Returns
        -------
        Session
            a request session with the retrieved token set in the authorization header

        """
        session = super().get_session()
        if "Authorization" in session.headers and (not self._token or self._token.is_expired):
            session.headers["Authorization"] = f"Bearer {self._get_token()}"
        if self._no_authorization_header(session):
            session.headers["Authorization"] = f"Bearer {self._get_token()}"

        return session

    async def get_aiohttp_session(self) -> aiohttp.ClientSession:
        """Return the shared aiohttp session with OAuth2 client flow authorization"""
        session = await super().get_aiohttp_session()

        if "Authorization" in session.headers and (not self._token or self._token.is_expired):
            session.headers["Authorization"] = f"Bearer {await self._get_aiohttp_token()}"

        if self._no_authorization_header(session):
            session.headers["Authorization"] = f"Bearer {await self._get_aiohttp_token()}"

        return session

    async def _get_aiohttp_token(self) -> AccessToken:
        """Retrieve the token asynchronously from the OAuth2 token endpoint"""
        payload = {
            "grant_type": "client_credentials",
        }
        client_secrets = b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode(
            "utf-8"
        )
        headers = {"Authorization": f"Basic {client_secrets}"}
        session = await super().get_aiohttp_session()

        async with session.post(
            url=self.endpoint,
            data=payload,
            timeout=aiohttp.ClientTimeout(total=self.timeout),
            headers=headers,
        ) as response:
            await self._handle_aiohttp_bad_requests_errors(response)
            token_response = await response.json()

        access_token = token_response.get("access_token")
        expires_in = token_response.get("expires_in")
        kwargs = {
            "token": access_token,
            "expires_in": expires_in,
        }
        self._token = AccessToken(**kwargs)
        return self._token

    def _get_token(self) -> AccessToken:
        """send post request to token endpoint
         to retrieve access token using the client credentials grant.
         If received status code is 400 a Bad Request Error is raised.

        Returns
        -------
        _token: AccessToken
            AccessToken object containing the token, the refresh token and the expiry time
        """
        payload = {
            "grant_type": "client_credentials",
        }
        client_secrets = b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode(
            "utf-8"
        )
        headers = {"Authorization": f"Basic {client_secrets}"}
        response = requests.post(
            url=self.endpoint,
            data=payload,
            timeout=self.timeout,
            headers=headers,
        )
        self._handle_bad_requests_errors(response)
        token_response = response.json()
        access_token = token_response.get("access_token")
        expires_in = token_response.get("expires_in")
        kwargs = {
            "token": access_token,
            "expires_in": expires_in,
        }
        self._token = AccessToken(**kwargs)
        return self._token


@define(kw_only=True)
class MTLSCredentials(Credentials):
    """class for mTLS authentication"""

    client_key: str = field(validator=validators.instance_of(str))
    """path to the client key"""
    cert: str = field(validator=validators.instance_of(str))
    """path to the client certificate"""

    def get_session(self):
        session = super().get_session()
        if session.cert is None:
            cert = (self.cert, self.client_key)
            session.cert = cert

        return session

    async def get_aiohttp_session(self) -> aiohttp.ClientSession:
        """Return the shared aiohttp session configured for mTLS authentication"""
        if self._aiohttp_session is None or self._aiohttp_session.closed:
            ssl_context = self._create_ssl_context()
            try:
                ssl_context.load_cert_chain(certfile=self.cert, keyfile=self.client_key)
            except OSError as error:
                raise TlsConfigurationError(f"Invalid client certificate: {error}") from error
            connector = aiohttp.TCPConnector(ssl=ssl_context)
            self._aiohttp_session = aiohttp.ClientSession(
                connector=connector,
                trust_env=True,
            )
        return self._aiohttp_session


@define(kw_only=True)
class EndpointCredentials:
    """Basic authentication credentials accepted by an input endpoint"""

    username: str = field(validator=validators.instance_of(str))
    """The username for the basic authentication"""
    password: str = field(validator=validators.instance_of(str), repr=False)
    """The password for the basic authentication"""

    @property
    def basicauth_b64(self) -> str:
        """value of the basic authorization header for these credentials"""
        return b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("utf-8")


CREDENTIALS_PRIORITY: Final[Sequence[type[Credentials]]] = (
    OAuth2TokenCredentials,
    MTLSCredentials,
    OAuth2PasswordFlowCredentials,
    OAuth2ClientFlowCredentials,
    BasicAuthCredentials,
    Credentials,
)
"""Credential types in matching order; the first one whose required fields are given wins"""
