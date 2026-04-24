"""
apply_review_recommendation.py

Cross-verifies a review_agent recommendation against the live settings.base.yaml,
then applies it with full guardrails:

  1. Verifies the field exists in the correct YAML section
  2. Confirms the current value matches the expected old_value
  3. Validates the new_value is within a safe numeric range
  4. Previews the diff (--dry-run stops here)
  5. Creates a timestamped backup of settings.base.yaml
  6. Applies the change in-place (preserves all comments and formatting)
  7. Appends a structured entry to config/config_changelog.json

Usage:
    # Dry-run — show what would change, touch nothing
    python scripts/apply_review_recommendation.py --dry-run recommendations.json

    # Apply with explicit author
    python scripts/apply_review_recommendation.py --applied-by sundeep recommendations.json

recommendations.json format:
    [
      {
        "section": "freshness_gate",
        "field": "put_continuation_break_distance_min",
        "old_value": 0.0075,
        "new_value": 0.005,
        "motivation": "84.6% false rejection rate on late_after_breakdown (2026-04-21 review)",
        "hypothesis": "Lowering break distance from 0.75% to 0.5% will recover missed PUT setups",
        "success_criteria": {
            "late_after_breakdown_missed_opportunity_pct": "< 0.50 (down from 0.846)",
            "put_win_rate": ">= 0.30",
            "evaluation_window_trading_days": 20
        },
        "rollback_triggers": [
            "put win_rate < 0.20 for 5 consecutive trading days",
            "expectancy negative for 10 consecutive trading days"
        ]
      }
    ]
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_FILE = ROOT / "config" / "settings.base.yaml"
CHANGELOG_FILE = ROOT / "config" / "config_changelog.json"

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# Hard limits: values outside these bounds are rejected outright
_BOUNDS: dict[str, tuple[float, float]] = {
    "max_bars_stock": (1, 20),
    "max_bars_index_etf": (1, 10),
    "put_continuation_break_distance_min": (0.001, 0.05),
    "put_continuation_intraday_follow_through_min": (0.001, 0.05),
    "call_continuation_break_distance_min": (0.001, 0.05),
    "call_continuation_intraday_follow_through_min": (0.001, 0.05),
    "first_bar_put_intraday_follow_through_min": (0.001, 0.05),
    "first_bar_put_relative_volume_ratio_min": (0.5, 5.0),
    "first_bar_exception_volume_ratio_min": (1.0, 20.0),
    "late_breakout_live_break_min": (-0.05, 0.05),
}


def _load_changelog() -> dict:
    return json.loads(CHANGELOG_FILE.read_text(encoding="utf-8"))


def _next_change_id(changelog: dict) -> str:
    existing = [int(c["id"].replace("chg-", "")) for c in changelog.get("changes", [])]
    return f"chg-{(max(existing, default=0) + 1):03d}"


def _find_field_in_yaml(section: str, field: str) -> tuple[int, str] | None:
    """
    Find the line number and current raw value of `section.field` in settings.base.yaml.
    Returns (line_index, raw_value_str) or None if not found.
    """
    lines = SETTINGS_FILE.read_text(encoding="utf-8").splitlines()
    in_section = False
    section_indent: int | None = None

    for i, line in enumerate(lines):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)

        # Detect section header (e.g. "freshness_gate:")
        if (
            not stripped.startswith("#")
            and stripped.rstrip().rstrip(":") == section
            and stripped.endswith(":")
        ):
            in_section = True
            section_indent = indent
            continue

        if in_section:
            # Leaving the section if we see a non-comment, non-blank line at same/lower indent
            if stripped and not stripped.startswith("#") and indent <= section_indent:
                break
            # Match field
            m = re.match(rf"^(\s*){re.escape(field)}\s*:\s*(.+?)(?:\s+#.*)?$", line)
            if m:
                return i, m.group(2).strip()

    return None


def _set_field_in_yaml(section: str, field: str, new_value: float | int) -> str:
    """Return updated YAML text with `section.field` set to new_value."""
    lines = SETTINGS_FILE.read_text(encoding="utf-8").splitlines(keepends=True)
    in_section = False
    section_indent: int | None = None

    for i, line in enumerate(lines):
        stripped = line.lstrip()
        stripped_r = stripped.rstrip()
        indent = len(line) - len(stripped)

        if (
            not stripped_r.startswith("#")
            and stripped_r.rstrip(":") == section
            and stripped_r.endswith(":")
        ):
            in_section = True
            section_indent = indent
            continue

        if in_section:
            if stripped_r and not stripped_r.startswith("#") and indent <= section_indent:
                break
            m = re.match(rf"^(\s*{re.escape(field)}\s*:)\s*([^\s#]+)(.*)", line)
            if m:
                prefix, _, rest = m.group(1), m.group(2), m.group(3)
                val_str = str(new_value) if isinstance(new_value, int) else f"{new_value:g}"
                lines[i] = f"{prefix} {val_str}{rest}\n"
                return "".join(lines)

    raise ValueError(f"Field '{section}.{field}' not found in {SETTINGS_FILE}")


def apply_recommendation(rec: dict, dry_run: bool, applied_by: str) -> bool:
    section = rec["section"]
    field = rec["field"]
    old_value = rec["old_value"]
    new_value = rec["new_value"]

    # 1. Field existence check
    found = _find_field_in_yaml(section, field)
    if not found:
        logger.error("FAIL  %s.%s — field not found in %s", section, field, SETTINGS_FILE)
        return False

    line_idx, raw_current = found
    try:
        current_value = float(raw_current)
    except ValueError:
        current_value = raw_current

    # 2. Current value must match expected old_value
    try:
        if abs(float(current_value) - float(old_value)) > 1e-9:
            logger.error(
                "FAIL  %s.%s — current value is %s but recommendation expects %s",
                section,
                field,
                current_value,
                old_value,
            )
            return False
    except (TypeError, ValueError):
        if str(current_value) != str(old_value):
            logger.error(
                "FAIL  %s.%s — value mismatch: current=%s expected=%s",
                section,
                field,
                current_value,
                old_value,
            )
            return False

    # 3. Bounds check
    bounds = _BOUNDS.get(field)
    if bounds:
        lo, hi = bounds
        try:
            nv = float(new_value)
            if not (lo <= nv <= hi):
                logger.error(
                    "FAIL  %s.%s — new_value %s is outside safe bounds [%s, %s]",
                    section,
                    field,
                    new_value,
                    lo,
                    hi,
                )
                return False
        except (TypeError, ValueError):
            pass

    # 4. Preview
    logger.info(
        "OK    %s.%s  %s → %s  (line %d)",
        section,
        field,
        old_value,
        new_value,
        line_idx + 1,
    )
    if dry_run:
        return True

    # 5. Backup
    backup = SETTINGS_FILE.with_suffix(f".yaml.bak-{datetime.now().strftime('%Y%m%dT%H%M%S')}")
    shutil.copy2(SETTINGS_FILE, backup)
    logger.info("Backup → %s", backup)

    # 6. Apply change
    updated_yaml = _set_field_in_yaml(section, field, new_value)
    SETTINGS_FILE.write_text(updated_yaml, encoding="utf-8")
    logger.info("Applied %s.%s = %s", section, field, new_value)

    # 7. Changelog entry
    changelog = _load_changelog()
    change_id = _next_change_id(changelog)
    entry = {
        "id": change_id,
        "status": "active",
        "applied_date": date.today().isoformat(),
        "applied_by": applied_by,
        "config_file": "config/settings.base.yaml",
        "section": section,
        "field": field,
        "old_value": old_value,
        "new_value": new_value,
        "description": rec.get("motivation", ""),
        "motivation": rec.get("motivation", ""),
        "code_change_required": False,
        "hypothesis": rec.get("hypothesis", ""),
        "success_criteria": rec.get("success_criteria", {}),
        "rollback_triggers": rec.get("rollback_triggers", []),
        "baseline_metrics": rec.get("baseline_metrics", {}),
    }
    changelog["changes"].append(entry)
    CHANGELOG_FILE.write_text(json.dumps(changelog, indent=2), encoding="utf-8")
    logger.info("Changelog entry → %s", change_id)

    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply review_agent recommendations to settings.base.yaml"
    )
    parser.add_argument("recommendations", help="JSON file with recommendation list")
    parser.add_argument(
        "--dry-run", action="store_true", help="Validate only — do not modify any files"
    )
    parser.add_argument(
        "--applied-by", default="review_agent", help="Author to record in changelog"
    )
    args = parser.parse_args()

    recs = json.loads(Path(args.recommendations).read_text(encoding="utf-8"))
    if isinstance(recs, dict):
        recs = recs.get("recommendations", [recs])

    if args.dry_run:
        logger.info("=== DRY RUN — no files will be modified ===")

    passed = failed = 0
    for rec in recs:
        if apply_recommendation(rec, dry_run=args.dry_run, applied_by=args.applied_by):
            passed += 1
        else:
            failed += 1

    logger.info("Done: %d applied, %d failed", passed, failed)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
