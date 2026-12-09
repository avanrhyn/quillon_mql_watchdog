"""Shared test setup: one database loaded from data/, in a temporary file."""

import pytest

import load


@pytest.fixture(scope="session")
def db(tmp_path_factory):
    return load.load("data/", str(tmp_path_factory.mktemp("db") / "test.db"))
