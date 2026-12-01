"""Ledger stream identities, importable without any dependency.

Why this module exists: the think scheduler has to recognise health alerts and
cost-cap crossings by their ``(category, source)`` pair, and those pairs must be
the *writers'* own strings rather than copies (red-team rts1 #3, rts2 medium).
Importing the writers to read them was the obvious way, but it made importing
``think_schedule`` pull in ``health_alert`` -> ``inner_loop`` -> the whole mind
stack, so the default ``off`` mode stopped being a plain, side-effect-free
import (red-team rts3 medium). The identities live here instead: no imports at
all, so both the writers and the readers can import them in any order, in any
mode, and an ``off`` daemon never loads a writer module.

Only *identities* belong here. Behaviour, thresholds and wording stay in the
modules that own them.
"""

from __future__ import annotations

# health_alert.HealthAlertManager appends critical alerts under this pair.
HEALTH_ALERT_CATEGORY = "health_alert"
HEALTH_ALERT_SOURCE = "health_alert_manager"
# cost_ledger.emit_crossings appends upward cap crossings under this pair.
COST_EVENT_CATEGORY = "event"
COST_EVENT_SOURCE = "cost"

# The pairs a health alert / cost crossing may legitimately come from. A reader
# that grants early-wake rights imports this instead of restating the strings.
TRUSTED_ALERT_PRODUCERS = frozenset(
    {
        (HEALTH_ALERT_CATEGORY, HEALTH_ALERT_SOURCE),
        (COST_EVENT_CATEGORY, COST_EVENT_SOURCE),
    }
)


def self_evaluate() -> dict[str, object]:
    """Check that trusted alert identities have complete category/source pairs."""
    pairs = TRUSTED_ALERT_PRODUCERS
    valid = all(category and source for category, source in pairs)
    return {
        "ok": valid and len(pairs) == 2,
        "producer_count": len(pairs),
        "health_alert_registered": (HEALTH_ALERT_CATEGORY, HEALTH_ALERT_SOURCE) in pairs,
        "cost_crossing_registered": (COST_EVENT_CATEGORY, COST_EVENT_SOURCE) in pairs,
    }
