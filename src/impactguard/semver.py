"""Semantic-version bump suggestion based on API comparison results.

Given the output of :func:`compare_signatures.compare`, this module maps
breaking vs. non-breaking changes to the appropriate semver bump level.

Rules:
    * Any breaking change → **major** bump (incompatible API change).
    * Only non-breaking additions/changes → **minor** bump (backward-compatible).
    * No observable API changes → **patch** bump (internal / bug-fix only).
"""

from typing import Any

# Change prefixes that indicate a breaking API change
_BREAKING_PREFIXES = (
    "REMOVED:",
    "OVERLOAD_REMOVED:",
    "ASYNC_CHANGED:",
    "POSITIONAL_REMOVED:",
    "POSITIONAL_REORDER",
    "REQUIRED_POSITIONAL_ADDED:",
    "REQUIRED_KWONLY_ADDED:",
    "KWONLY_REMOVED:",
    "DEFAULT_REMOVED:",
    "*args_REMOVED:",
    "**kwargs_REMOVED:",
    "TYPE_CHANGED:",
    "RETURN_TYPE_CHANGED:",
    "DECORATOR_REMOVED:",
    "DECORATOR_ADDED:",
    # NOTE: "DEPRECATED_REMOVED:" is intentionally excluded — it is non-breaking.
    # NOTE: "TYPE_WIDENED:" and "RETURN_TYPE_WIDENED:" are non-breaking.
)


def suggest_semver(comparison: dict[str, list[str]]) -> str:
    """Suggest a semver bump level from a signature comparison result.

    Args:
        comparison: Dictionary with ``"breaking"`` and ``"nonbreaking"`` lists
            as returned by :func:`compare_signatures.compare`.

    Returns:
        One of ``"major"``, ``"minor"``, or ``"patch"``.
    """
    breaking = comparison.get("breaking", [])
    nonbreaking = comparison.get("nonbreaking", [])

    if breaking:
        return "major"
    if nonbreaking:
        return "minor"
    return "patch"


def format_semver_recommendation(
    comparison: dict[str, list[str]],
    current_version: str | None = None,
) -> dict[str, Any]:
    """Build a structured semver recommendation.

    Args:
        comparison: Signature comparison result.
        current_version: Optional current version string (e.g. ``"1.2.3"``).

    Returns:
        Dictionary with keys:
            * ``bump``: ``"major"``, ``"minor"``, or ``"patch"``
            * ``reason``: Human-readable explanation
            * ``breaking_count``: Number of breaking changes
            * ``nonbreaking_count``: Number of non-breaking changes
            * ``next_version``: Suggested next version (if *current_version* is given)
    """
    bump = suggest_semver(comparison)
    breaking = comparison.get("breaking", [])
    nonbreaking = comparison.get("nonbreaking", [])

    reasons: dict[str, str] = {
        "major": f"{len(breaking)} breaking change(s) detected — callers must update",
        "minor": f"{len(nonbreaking)} backward-compatible addition(s) — callers unaffected",
        "patch": "No public API changes detected",
    }

    result: dict[str, Any] = {
        "bump": bump,
        "reason": reasons[bump],
        "breaking_count": len(breaking),
        "nonbreaking_count": len(nonbreaking),
    }

    if current_version:
        result["next_version"] = _increment(current_version, bump)

    return result


_MIN_SEMVER_PARTS = 3  # major.minor.patch


def bump(version: str, level: str) -> str:
    """Bump a semver string by the given level.

    Alias for :func:`_increment` with a public, user-friendly name.

    Args:
        version: Current version string (e.g. ``"1.2.3"`` or ``"v1.2.3"``).
        level: One of ``"major"``, ``"minor"``, or ``"patch"``.

    Returns:
        New version string, or the original string with ``"-next"`` appended
        when *version* cannot be parsed as semver.
    """
    return _increment(version, level)


def _increment(version: str, bump: str) -> str:
    """Increment a semver string by *bump* level.

    Non-semver strings are returned unchanged with ``"-next"`` appended.
    """
    parts = version.lstrip("v").split(".")
    if len(parts) < _MIN_SEMVER_PARTS:
        return version + "-next"
    try:
        major, minor, patch = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return version + "-next"

    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"
