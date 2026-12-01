"""Shared pytest fixtures: keep logs and locks of every test inside its tmp dir."""

from __future__ import annotations

import logging

import pytest


@pytest.fixture(autouse=True)
def _isolate_workbench_logs(tmp_path_factory, monkeypatch):
    # CLI tests call load_settings(); never let them write into the real project's output/logs.
    log_dir = tmp_path_factory.mktemp("logs")
    monkeypatch.setenv("LOG_DIR", str(log_dir))
    yield
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_workbench_handler", False):
            root.removeHandler(handler)
            handler.close()
