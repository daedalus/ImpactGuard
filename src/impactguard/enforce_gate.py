import json
import sys
from typing import Any

from . import _tla
from ._logging import get_logger

_log = get_logger(__name__)

# TLA+ model (tools/tla_extract.py gate): the exit code follows the HIGH /
# UNKNOWN items the gate saw, whatever the report holds.
__tla_machine__ = _tla.spec(
    model={
        "run": _tla.Op.REPORT,
        "cfg_get": _tla.Op.FLAG,
        "open": _tla.Op.OPEN,
        "json.load": _tla.Op.LOAD_ITEMS,
    },
    ignore=("print", "_log.", "_print_unknown_warning"),
    invariants={
        "GateSound": 'ret != 0 or ("HIGH" not in labels'
        ' and not (block_unknown and "UNKNOWN" in labels))',
        "GateComplete": 'ret != 1 or "HIGH" in labels'
        ' or (block_unknown and "UNKNOWN" in labels)',
    },
)
_BLOCK_UNKNOWN_VALUES = (None, True, False)


def _print_risk_item(item: dict[str, Any]) -> tuple[bool, bool]:
    """Print a single risk item and return (is_high, is_unknown)."""
    risk = item.get("risk", "LOW")
    func = item.get("function", "unknown")

    if risk == "HIGH":
        _log.warning("HIGH-risk change detected: %s — %s", func, item.get("change", ""))
        print(f"🔴 HIGH — {func}")
        print(f"   change: {item.get('change', '')}")
        print(f"   exposure: {item.get('exposure', 0):.2%}")
        print(f"   confidence: {item.get('confidence', 0):.2f}")
        print()
        return True, False

    if risk == "UNKNOWN":
        _log.warning("UNKNOWN-risk change: %s — %s", func, item.get("change", ""))
        reason = (
            "insufficient runtime data"
            if item.get("confidence", 0) < 0.3
            else "below confidence threshold"
        )
        print(f"🟡 UNKNOWN — {func}")
        print(f"   change: {item.get('change', '')}")
        print(f"   reason: {reason}")
        print()
        return False, True

    return False, False


def _evaluate_blocking(
    has_high: bool, has_unknown: bool, block_unknown: bool
) -> tuple[bool, int]:
    """Return (blocked, exit_code) based on risk flags."""
    if has_high:
        _log.error("Gate BLOCKED: HIGH risk API changes detected")
        print("❌ Blocking: HIGH risk API changes detected")
        return True, 1

    if has_unknown and block_unknown:
        _log.error("Gate BLOCKED: UNKNOWN risk API changes (block_unknown=true)")
        print("❌ Blocking: UNKNOWN risk API changes detected (block_unknown=true)")
        return True, 1

    return False, 0


# risk_gate.run raises OSError for an unreadable diff; the CLI reports it.
@_tla.entry(
    raises=("OSError",),
    params={"block_unknown": _BLOCK_UNKNOWN_VALUES},
    observe=("block_unknown",),
)
def enforce(
    diff_path: str,
    runtime_path: str,
    output_path: str | None = None,
    block_unknown: bool | None = None,
    lambda_: float = 1.0,
) -> int:
    """Enforce gate - block on HIGH risk.

    Args:
        diff_path: Path to diff text file.
        runtime_path: Path to runtime data JSON.
        output_path: Optional output path for report JSON.
        block_unknown: When *True*, treat UNKNOWN risk as blocking just like
            HIGH.  When *None* (default) the value is read from the config
            file (``[impactguard.risk] block_unknown``).
        lambda_: Sensitivity multiplier (default 1.0). Values >1 increase
            sensitivity (more changes flagged HIGH); values <1 decrease it.

    Returns:
        1 if HIGH risk detected (or UNKNOWN when blocking), 0 otherwise.
    """
    from .config import get as cfg_get
    from .risk_gate import run

    if block_unknown is None:
        block_unknown = bool(cfg_get("risk", "block_unknown", True))

    report: list[dict[str, Any]] = run(
        diff_path, runtime_path, output_path, lambda_=lambda_
    )

    _log.debug(
        "Enforcement gate running: %d risk item(s), block_unknown=%s",
        len(report),
        block_unknown,
    )
    has_high = False
    has_unknown = False

    for item in report:
        item_high, item_unknown = _print_risk_item(item)
        has_high = has_high or item_high
        has_unknown = has_unknown or item_unknown

    blocked, exit_code = _evaluate_blocking(has_high, has_unknown, block_unknown)
    if blocked:
        return exit_code

    if has_unknown:
        _log.warning("Unknown risk areas detected — not blocking")
        _print_unknown_warning()

    _log.info("API risk acceptable — gate passed")
    print("✅ API risk acceptable")
    return 0


def _print_unknown_warning() -> None:
    """Print a hard-to-miss warning about UNKNOWN risk items passing the gate."""
    line = "=" * 72
    print()
    print(line, file=sys.stderr)
    print("  ⚠️  UNKNOWN RISK CHANGES DETECTED — NOT BLOCKING", file=sys.stderr)
    print(file=sys.stderr)
    print(
        "  One or more API changes could not be classified because runtime",
        file=sys.stderr,
    )
    print(
        "  data is absent or confidence is below the threshold. These changes",
        file=sys.stderr,
    )
    print("  may be HIGH risk but have been allowed through.", file=sys.stderr)
    print(file=sys.stderr)
    print("  To block on UNKNOWN, set `block_unknown = true` in", file=sys.stderr)
    print(
        "  [impactguard.risk] config, or pass --block-unknown on the CLI.",
        file=sys.stderr,
    )
    print(line, file=sys.stderr)
    print()


def _print_risk_item_brief(
    item: dict[str, Any], block_unknown: bool
) -> tuple[bool, bool]:
    """Print a single risk item (brief mode) and return (is_high, is_unknown)."""
    risk = item.get("risk", "LOW")
    func = item.get("function", "unknown")

    if risk == "HIGH":
        print(f"🔴 HIGH — {func}")
        return True, False

    if risk == "UNKNOWN":
        reason = (
            "insufficient runtime data"
            if item.get("confidence", 0) < 0.3
            else "below confidence threshold"
        )
        print(f"🟡 UNKNOWN — {func}  ({reason})")
        if block_unknown:
            print(f"   change: {item.get('change', '')}")
        return False, True

    return False, False


@_tla.entry(params={"block_unknown": _BLOCK_UNKNOWN_VALUES}, observe=("block_unknown",))
def enforce_report(report_path: str, block_unknown: bool | None = None) -> int:
    """Backward-compatible: enforce from pre-generated report JSON.

    Args:
        report_path: Path to the risk report JSON.
        block_unknown: When *True*, UNKNOWN risk is treated as blocking.
            Defaults to the config value.
    """
    from .config import get as cfg_get

    if block_unknown is None:
        block_unknown = bool(cfg_get("risk", "block_unknown", True))

    try:
        with open(report_path) as f:
            report = json.load(f)
    except OSError as exc:
        _log.error("Could not read report '%s': %s", report_path, exc)
        print(f"⚠️ Could not read report: {exc}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        _log.error("Could not parse report '%s' (invalid JSON): %s", report_path, exc)
        print(f"⚠️ Could not parse report (invalid JSON): {exc}", file=sys.stderr)
        return 2

    if not isinstance(report, list):
        _log.error("Report '%s' is not a JSON array", report_path)
        print("⚠️ Could not parse report: expected a JSON array", file=sys.stderr)
        return 2

    has_high = False
    has_unknown = False

    for item in report:
        if not isinstance(item, dict):
            continue
        item_high, item_unknown = _print_risk_item_brief(item, block_unknown)
        has_high = has_high or item_high
        has_unknown = has_unknown or item_unknown

    blocked, exit_code = _evaluate_blocking(has_high, has_unknown, block_unknown)
    if blocked:
        return exit_code

    if has_unknown:
        _print_unknown_warning()

    print("✅ API risk acceptable")
    return 0
