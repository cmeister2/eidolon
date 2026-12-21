"""Shared test fixtures."""

from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def sample_csv() -> str:
    """Load the sample CSV fixture as a string."""
    return (FIXTURES_DIR / "sample.csv").read_text()


@pytest.fixture
def sample_real_format_csv() -> str:
    """Load the real-format CSV fixture as a string."""
    return (FIXTURES_DIR / "sample_real_format.csv").read_text()


@pytest.fixture
def openresolvers_text() -> str:
    """Load the openresolvers plain-list fixture as a string."""
    return (FIXTURES_DIR / "openresolvers.txt").read_text()
