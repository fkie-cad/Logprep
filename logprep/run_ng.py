# pylint: disable=logging-fstring-interpolation
"""This module can be used to start the logprep."""

import asyncio
import logging
import signal
import sys
import warnings
from functools import partial
from multiprocessing import set_start_method

import click
import uvloop

from logprep.factory_error import InvalidConfigurationError
from logprep.ng.runner import Runner
from logprep.ng.util.async_helpers import asyncio_exception_handler
from logprep.ng.util.configuration import Configuration
from logprep.ng.util.defaults import DEFAULT_LOG_CONFIG
from logprep.registry import Registry
from logprep.util.defaults import ENV_NAME_LOGPREP_GETTER_CONFIG, EXITCODES
from logprep.util.environ import ENV_VARS
from logprep.util.getter_config import GetterConfig
from logprep.util.helper import get_versions_string
from logprep.util.tag_yaml_loader import init_yaml_loader_tags

EPILOG_STR = "Check out our docs at https://logprep.readthedocs.io/en/latest/"
init_yaml_loader_tags("safe", "rt")


logger = logging.getLogger("root")


def _print_version(config: "Configuration") -> None:
    print(get_versions_string(config))


async def _get_configuration(config_paths: tuple[str]) -> Configuration:
    config = await Configuration.from_sources(config_paths)
    logger.info("Log level set to '%s'", config.logger.level)
    return config


def _load_getter_config() -> None:
    try:
        GetterConfig.load(ENV_VARS.get(ENV_NAME_LOGPREP_GETTER_CONFIG))
    except InvalidConfigurationError as error:
        logger.error("Failed to load getter config: %s", error)
        sys.exit(EXITCODES.CONFIGURATION_ERROR)


@click.group(name="logprep")
@click.version_option(version=get_versions_string(), message="%(version)s")
def cli() -> None:
    """
    Logprep allows to collect, process and forward log messages from various data sources.
    Log messages are being read and written by so-called connectors.
    """

    logging.captureWarnings(True)
    logging.config.dictConfig(DEFAULT_LOG_CONFIG)
    warnings.simplefilter("always", DeprecationWarning)

    set_start_method("fork", force=True)
    Registry.set_ng_active(True)
    _load_getter_config()


@cli.command(short_help="Run logprep ng to process log messages", epilog=EPILOG_STR)
@click.argument("configs", nargs=-1, required=False)
@click.option(
    "--version",
    is_flag=True,
    default=False,
    help="Print version and exit (includes also config version)",
)
def run(configs: tuple[str], version=None) -> None:
    """
    Run Logprep with the given configuration.

    CONFIG is a path to configuration file (filepath or URL).
    """

    async def _run() -> int | str | None:
        if (task := asyncio.current_task()) is not None:
            task.set_name("root")

        try:
            configuration = await _get_configuration(configs)
        except Exception as error:  # pylint: disable=broad-exception-caught
            logger.error("Failed to load configuration: %s", error)
            return EXITCODES.CONFIGURATION_ERROR

        runner = Runner(configuration)
        with runner.with_configured_logging():
            if version:
                _print_version(configuration)
                return EXITCODES.SUCCESS
            for v in get_versions_string(configuration).split("\n"):
                logger.info(v)
            logger.debug("Metric export enabled: %s", configuration.metrics.enabled)
            logger.debug("Config path: %s", configs)
            try:
                if "pytest" not in sys.modules:
                    # needed for not blocking tests
                    loop = asyncio.get_running_loop()
                    loop.add_signal_handler(signal.SIGTERM, runner.stop)
                    loop.add_signal_handler(signal.SIGINT, runner.stop)
                logger.debug("Configuration loaded")
                await runner.run()
            except Exception as error:  # pylint: disable=broad-exception-caught
                logger.error("A critical error occurred: %s", error)
                return EXITCODES.ERROR
            return EXITCODES.SUCCESS

    with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
        handler = partial(asyncio_exception_handler, logger=logger)
        loop = runner.get_loop()
        loop.set_exception_handler(handler)
        exit_code = runner.run(_run())
    sys.exit(exit_code)


if __name__ == "__main__":
    cli()
