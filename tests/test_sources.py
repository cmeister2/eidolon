"""Tests for the resolver source registry."""

import pytest

from eidolon.sources import SOURCES, resolve_source_names


def test_registry_contains_expected_sources() -> None:
    """The registry exposes the pdns and openresolvers sources."""
    assert set(SOURCES) == {"pdns", "openresolvers"}


def test_resolve_source_names_normalises() -> None:
    """Source names are stripped, de-duplicated and validated."""
    assert resolve_source_names(["pdns", "openresolvers"]) == [
        "pdns",
        "openresolvers",
    ]
    assert resolve_source_names([" pdns ", "pdns", "openresolvers "]) == [
        "pdns",
        "openresolvers",
    ]


def test_resolve_source_names_unknown() -> None:
    """Unknown source names raise a ValueError."""
    with pytest.raises(ValueError, match="Unknown source"):
        resolve_source_names(["pdns", "nope"])
