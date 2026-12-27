"""Connects Mojo coverage to pytest-cov, which merges every data file it finds next to its own."""

from __future__ import annotations

import os

import pytest
from coverage import Coverage

from mojo_pytest.coverage import Recorder, SetupError, check_plugin
from mojo_pytest.process import ProcessRunner


def start(config: pytest.Config, processes: ProcessRunner) -> Recorder | None:
    """Makes a recorder, if pytest-cov is on.

    Raises:
        pytest.UsageError: If something it needs is missing.
    """
    option = config.option
    if not getattr(option, "cov_source", None) or option.no_cov:
        return None
    settings = Coverage(config_file=option.cov_config)
    if option.cov_branch or settings.get_option("run:branch"):
        raise pytest.UsageError("mojo_coverage can't measure branches; turn off branch coverage or mojo_coverage")
    try:
        check_plugin(settings)
        return Recorder(
            settings,
            processes,
            root=config.rootpath,
            include=config.getini("mojo_include"),
            sources=[source for source in option.cov_source if isinstance(source, str)],
            suffix=f"mojo.{os.getpid()}",
            per_test=option.cov_context == "test",
            # One process is enough to add these.
            add_untested=not hasattr(config, "workerinput"),
        )
    except SetupError as error:
        raise pytest.UsageError(str(error)) from error
