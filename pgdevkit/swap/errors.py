"""Exceptions of the swap package, in one place so every module can raise them without importing the others."""

from __future__ import annotations


class SchemaRewriteError(ValueError):
    """The SQL cannot be rewritten safely."""


class SwapLockError(RuntimeError):
    """The schemas could not be swapped: a lock was not released within the retries."""


class RebuildInProgressError(RuntimeError):
    """Another rebuild of the same schemas is running."""


class ExternalDependentsError(RuntimeError):
    """Objects outside the swapped schemas depend on objects inside them.

    The old schemas are dropped with CASCADE after the swap, which would drop these dependents too.
    """

    def __init__(self, dependents: list[str]) -> None:
        super().__init__("objects outside the swapped schemas depend on them: " + ", ".join(dependents))
        self.dependents = dependents


class StaleReferencesError(RuntimeError):
    """The shadow schemas still refer to the live ones (or to themselves by name): they would break after the swap."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("shadow schemas are not self-contained: " + "; ".join(problems))
        self.problems = problems


class InsufficientPrivilegesError(PermissionError):
    """The role running the rebuild cannot swap the schemas (it would fail halfway, after the build)."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("this role cannot rebuild the schemas: " + "; ".join(problems))
        self.problems = problems
