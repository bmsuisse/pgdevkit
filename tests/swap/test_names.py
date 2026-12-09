"""Names derived from a live schema must not clash (review: a rebuild drops the shadow and old schemas)."""

from __future__ import annotations

import pytest

from pgdevkit.swap.names import MAX_IDENTIFIER_BYTES, validate_schema_names


def test_distinct_short_names_pass() -> None:
    validate_schema_names(["app_source", "app_api"])


def test_a_live_schema_that_is_another_ones_shadow_is_rejected() -> None:
    with pytest.raises(ValueError, match="a__shadow"):
        validate_schema_names(["a", "a__shadow"])


def test_the_same_schema_twice_is_rejected() -> None:
    with pytest.raises(ValueError, match="clash"):
        validate_schema_names(["a", "a"])


def test_a_name_that_is_too_long_once_suffixed_is_rejected() -> None:
    name = "x" * (MAX_IDENTIFIER_BYTES - 3)  # 60 bytes: "__old" and "__shadow" push it over the limit

    with pytest.raises(ValueError, match="longer than"):
        validate_schema_names([name])


def test_the_limit_counts_bytes_not_characters() -> None:
    with pytest.raises(ValueError, match="longer than"):
        validate_schema_names(["é" * 30])  # 30 characters, 60 bytes
