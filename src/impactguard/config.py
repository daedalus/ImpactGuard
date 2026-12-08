"""Configuration loader for ImpactGuard.

Reads ``impactguard.toml`` from the current directory or any parent directory.
Falls back to built-in defaults when no config file is found.
All public API reads values through :func:`get`, so the rest of the package
never needs to hard-code thresholds.
"""

import sys
import tomllib
from pathlib import Path
from typing import Any

from ._logging import get_logger

_log = get_logger(__name__)

# ── Built-in defaults ─────────────────────────────────────────────────────────
_DEFAULTS: dict[str, Any] = {
    "impactguard": {
        "severity_scores": {
            "REMOVED": 1.0,
            "REQUIRED": 0.9,
            "POSITIONAL_REORDER": 0.8,
            "KWONLY_REMOVED": 0.8,
            "*args_REMOVED": 0.7,
            "**kwargs_REMOVED": 0.7,
            "OPTIONAL": 0.3,
            "ADDED": 0.1,
            "TYPE_CHANGED": 0.6,
            "RETURN_TYPE_CHANGED": 0.5,
            "DECORATOR_REMOVED": 0.6,
            "DECORATOR_ADDED": 0.1,  # Adding decorators is typically non-breaking
        },
        "risk": {
            "confidence_threshold": 0.3,
            "confidence_samples_threshold": 100,
            "high_exposure_min": 0.1,
            "medium_exposure_min": 0.01,
            "block_unknown": True,
            "exposure_max_count": 0,
            "conservative_mode": False,
        },
        "git": {
            "timeout": 30,
        },
        "patches": {
            "target_file_match": 1.0,
            "target_lineno_match": 1.0,
            "target_name_only": 0.5,
            "target_default": 0.2,
            "structural_default": 1.0,
            "structural_optional": 1.0,
            "structural_kwarg": 0.8,
            "structural_positional": 0.3,
            "semantic_required": 0.6,
            "semantic_default": 1.0,
            "complexity_multiline": 0.7,
            "complexity_decorators": 0.5,
            "complexity_annotations": 0.5,
            "complexity_nested": 0.5,
        },
        "tracing": {
            "sample_rate": 0.01,
            "flush_interval": 10,
        },
        "output": {
            "report_title": "API Risk Report",
            "default_html_output": "api_report.html",
            "default_json_output": "report.json",
            "default_runtime_output": ".runtime_calls.json",
        },
        "cli": {
            "verbose": False,
            "auto_open": False,
        },
        "logging": {
            # Logging level for the "impactguard" logger hierarchy.
            # Recognised values: DEBUG, INFO, WARNING, ERROR, CRITICAL.
            "level": "WARNING",
            # Log record format string (Python logging format).
            "format": "%(levelname)s [%(name)s] %(message)s",
            # Optional path for a log file.  Empty string means stderr only.
            "log_file": "",
        },
        "analysis": {
            "base_path": "",
            "include_private": False,
            "suppress": [],
            "transitive_depth": 0,
        },
        "call_graph": {
            # Enable persistent call graph caching (opt-in).
            # When enabled, pre-indexed call data is re-used across runs
            # instead of re-extracting from source files every time.
            "enabled": False,
            # Directory for the call graph SQLite database (relative to
            # the project root, determined by impactguard.toml or CWD).
            "cache_dir": ".impactguard",
            # Automatically sync changed files before each pipeline run.
            "auto_sync": True,
            # Default transitive impact traversal depth.
            "transitive_depth": 3,
            # Default BFS depth for affected test file detection.
            "affected_test_depth": 5,
            # Maximum age (seconds) of the call graph DB before a full rebuild
            # is forced instead of an incremental sync.  Set to 0 to always
            # force a full rebuild.  Default: 1 hour.
            "max_staleness_seconds": 3600,
        },
        "languages": {
            # Canonical language names to enable.  "python" is always available.
            # "typescript" requires tree-sitter-typescript (pip install impactguard[languages]).
            "enabled": ["python", "typescript"],
            # Extension-to-language overrides.  Useful when non-standard extensions
            # (e.g. ".mts") should be treated as a known language.
            # Example: {"extension_overrides": {".mts": "typescript"}}
            "extension_overrides": {},
        },
    }
}


# ── Helpers ───────────────────────────────────────────────────────────────────


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a new dict that is *override* deep-merged on top of *base*."""
    result: dict[str, Any] = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _find_config_file(start: Path | None = None) -> Path | None:
    """Walk up from *start* (default: cwd) looking for ``impactguard.toml``.

    Stops at the project root (where ``.git`` exists), the filesystem root,
    or after 4 parent directories when no ``.git`` is found — preventing
    configuration poisoning from shared parent directories on CI workspaces,
    monorepos, or filesystems where sibling projects share a common ancestor.

    Use ``impactguard --config <path>`` to specify an explicit config file.
    """
    search = start or Path.cwd()

    # First pass: find the project root (.git boundary), if any.
    project_root: Path | None = None
    for directory in [search, *search.parents]:
        if (directory / ".git").is_dir():
            project_root = directory
            break
        if directory == directory.parent:
            break

    # Second pass: search from CWD up to project root, or up to 4
    # parent levels when no project root was detected.
    max_depth: int | None = None if project_root else 4
    for i, directory in enumerate([search, *search.parents]):
        if max_depth is not None and i > max_depth:
            _log.debug(
                "No .git found within %d parent levels; stopped at '%s'. "
                "Use --config to set an explicit path.",
                max_depth, directory,
            )
            break
        candidate = directory / "impactguard.toml"
        if candidate.is_file():
            return candidate
        if directory == project_root:
            break
        if directory == directory.parent:
            break
    return None


# ── Public API ────────────────────────────────────────────────────────────────


def load_config(config_path: str | None = None) -> dict[str, Any]:
    """Load ImpactGuard configuration, merging with built-in defaults.

    Args:
        config_path: Explicit path to a TOML config file.  If *None* the
            function searches for ``impactguard.toml`` starting at the current
            working directory and walking up to the filesystem root.

    Returns:
        Merged configuration dictionary with all defaults applied.
    """
    if config_path:
        path: Path | None = Path(config_path)
    else:
        path = _find_config_file()

    if path is None or not path.is_file():
        _log.debug("No impactguard.toml found; using built-in defaults")
        return _DEFAULTS

    try:
        with open(path, "rb") as f:
            raw: dict[str, Any] = tomllib.load(f)
    except Exception as exc:
        _log.warning(
            "Could not parse config file '%s': %s; using built-in defaults.",
            path,
            exc,
        )
        print(
            f"Warning: impactguard: could not parse config file '{path}': {exc}; "
            "using built-in defaults.",
            file=sys.stderr,
        )
        return _DEFAULTS

    _log.debug("Loaded configuration from '%s'", path)
    return _deep_merge(_DEFAULTS, raw)


# Module-level singleton — loaded lazily, shared across the package.
_config: dict[str, Any] | None = None


def get_config() -> dict[str, Any]:
    """Return the current configuration, loading it on first access."""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def reload_config(config_path: str | None = None) -> dict[str, Any]:
    """Force re-load configuration from disk.

    Args:
        config_path: Explicit path to config file.

    Returns:
        Freshly loaded configuration dictionary.
    """
    global _config
    _config = load_config(config_path)
    return _config


def reset_config() -> None:
    """Reset the configuration singleton to force reload on next access.

    Useful for test isolation — call this in test teardown to ensure
    each test starts with a fresh configuration.
    """
    global _config
    _config = None


def get(section: str, key: str, default: Any = None) -> Any:
    """Convenience accessor for ``config["impactguard"][section][key]``.

    Args:
        section: Sub-section name under ``[impactguard]``.
        key: Key within the sub-section.
        default: Value returned when the key is absent.

    Returns:
        Configuration value or *default*.
    """
    cfg = get_config()
    return cfg.get("impactguard", {}).get(section, {}).get(key, default)


def _resolve_validation_path(config_path: str | None) -> Path | None:
    """Resolve the config path used by :func:`validate_config`."""
    if config_path:
        return Path(config_path)
    return _find_config_file()


def _load_validation_config(path: Path, issues: list[str]) -> dict[str, Any] | None:
    """Load and type-check the raw TOML config for validation."""
    try:
        with open(path, "rb") as f:
            raw: dict[str, Any] = tomllib.load(f)
    except Exception as exc:
        issues.append(f"TOML parse error in '{path}': {exc}")
        return None
    return raw


def _append_top_level_issues(raw: dict[str, Any], issues: list[str]) -> None:
    """Record informational issues for unused top-level keys."""
    for top_key in raw:
        if top_key != "impactguard":
            issues.append(
                f"INFO: top-level key '{top_key}' is not used by ImpactGuard "
                "(only 'impactguard' is read)."
            )


def _validate_float_value(key_prefix: str, value: Any, issues: list[str]) -> None:
    if not (0.0 <= float(value) <= 10.0):
        issues.append(
            f"ERROR: {key_prefix} = {value!r} is outside the expected range [0.0, 10.0]."
        )


def _validate_bool_value(key_prefix: str, value: Any, issues: list[str]) -> None:
    if not isinstance(value, bool):
        issues.append(
            f"ERROR: {key_prefix} should be a boolean (true/false), got {type(value).__name__!r}."
        )


def _validate_int_value(key_prefix: str, value: Any, issues: list[str]) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        issues.append(
            f"ERROR: {key_prefix} should be an integer, got {type(value).__name__!r}."
        )
    elif value <= 0:
        issues.append(
            f"ERROR: {key_prefix} = {value!r} must be a positive integer."
        )


def _validate_config_value(
    section_name: str,
    key_name: str,
    default_val: Any,
    value: Any,
    issues: list[str],
) -> None:
    """Validate a single config value against its default's shape."""
    key_prefix = f"[impactguard.{section_name}].{key_name}"
    if isinstance(default_val, float) and isinstance(value, int | float):
        _validate_float_value(key_prefix, value, issues)
        return

    if isinstance(default_val, bool):
        _validate_bool_value(key_prefix, value, issues)
        return

    if isinstance(default_val, int) and not isinstance(default_val, bool):
        _validate_int_value(key_prefix, value, issues)
        return

    if isinstance(default_val, list) and not isinstance(value, list):
        issues.append(
            f"ERROR: {key_prefix} should be a TOML array, got {type(value).__name__!r}."
        )


def _validate_config_section(
    section_name: str,
    user_section: Any,
    known_sections: set[str],
    issues: list[str],
) -> None:
    """Validate one ``[impactguard.<section>]`` table."""
    if section_name not in known_sections:
        issues.append(
            f"WARN: Unknown section '[impactguard.{section_name}]' — "
            f"known sections are: {', '.join(sorted(known_sections))}."
        )
        return

    default_section = _DEFAULTS["impactguard"][section_name]
    if not isinstance(user_section, dict):
        issues.append(f"ERROR: '[impactguard.{section_name}]' must be a TOML table.")
        return

    known_keys = (
        set(default_section.keys()) if isinstance(default_section, dict) else set()
    )
    # invariant across the loop: sort once, not once per unknown key
    known_keys_str = ", ".join(sorted(known_keys))
    for key_name, value in user_section.items():
        if known_keys and key_name not in known_keys:
            issues.append(
                f"WARN: Unknown key '[impactguard.{section_name}].{key_name}' — "
                f"known keys are: {known_keys_str}."
            )
            continue

        default_val = (
            default_section.get(key_name) if isinstance(default_section, dict) else None
        )
        _validate_config_value(section_name, key_name, default_val, value, issues)


def validate_config(config_path: str | None = None) -> list[str]:
    """Validate an ``impactguard.toml`` configuration file.

    Checks that:

    * The file can be parsed as valid TOML.
    * All top-level sections under ``[impactguard]`` are recognised.
    * All keys within each section are recognised.
    * Numeric values fall within sensible bounds (0.0–1.0 for weights and
      fractions; positive integers for ``flush_interval``).

    Args:
        config_path: Explicit path to a TOML config file.  When *None*, the
            function searches for ``impactguard.toml`` from the current
            working directory upward, just like :func:`load_config`.

    Returns:
        A list of human-readable warning/error strings.  An empty list means
        the configuration is valid.  The caller decides whether to treat the
        return value as warnings or fatal errors.
    """
    issues: list[str] = []
    path = _resolve_validation_path(config_path)

    if path is None or not path.is_file():
        issues.append("No impactguard.toml found; all defaults will be used.")
        return issues

    raw = _load_validation_config(path, issues)
    if raw is None:
        return issues

    _append_top_level_issues(raw, issues)

    ig_raw = raw.get("impactguard", {})
    if not isinstance(ig_raw, dict):
        issues.append("ERROR: '[impactguard]' must be a TOML table.")
        return issues

    known_sections = set(_DEFAULTS["impactguard"].keys())
    for section_name, user_section in ig_raw.items():
        _validate_config_section(section_name, user_section, known_sections, issues)

    return issues
