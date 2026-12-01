"""health_upload_v1 storage, validation and business logic.

Contract sources, in precedence order:
  1. docs/contracts/CLIENT_REPLY_20261111.md §2 - the client already decodes
     against this document; where the older draft disagrees, it wins.
  2. docs/contracts/HEALTH_UPLOAD_CONTRACT.md §3-§7 - protocol, transactions,
     privacy, deletion, error codes.
  3. docs/contracts/health_supported_types_v1.json (version "2026-11-11.1") -
     the type whitelist, transcribed into TYPE_TABLE below. The production
     deployment ships packaging/ without docs/, so the table is embedded
     instead of read from disk at runtime.

Single-tenant assumption: the gateway authenticates devices against one
htpasswd account, so exactly one owner exists. OWNER_NAMESPACE is the constant
"owner" and every registered device belongs to it. If the gateway ever grows a
second account, device-to-owner binding must be designed before any of this
becomes multi-tenant; nothing in this module can tell owners apart today.

Idempotency follows draft-ietf-httpapi-idempotency-key-header §2.6 and
Stripe's idempotent-request rules: same key + same request fingerprint
returns the stored response from the first execution; same key + different
fingerprint is an error. Here the batch_id (or deletion_id) is the key and
the SHA-256 of the canonicalized envelope (excluding sent_at, which is a
diagnostic clock only) is the fingerprint; the mismatch error is 409
batch_conflict / deletion_conflict because the client-visible contract is
frozen, not the draft's 422.

Concurrency: one SQLite connection guarded by a single module lock, with
BEGIN IMMEDIATE for every write (sqlite.org/isolation.html: BEGIN IMMEDIATE
takes the write lock up front so a later upgrade can never hit
SQLITE_BUSY_SNAPSHOT) and WAL mode, which lets the tests read the database
while the server holds it. The lock serializes writers inside the process;
BEGIN IMMEDIATE also guards against any second process.

Fusion with the senses health database (this module must not keep a second
copy of the data): when the resolved path is a database that carries the
senses_hub tables (points/daily), the store creates its own tables beside
them with an upload_ prefix (upload_batches, upload_records,
upload_deletions, upload_owner_state, upload_device_cursor,
upload_sleep_nights) - the senses batches/events/findings tables are never
touched, and a table that merely shares a name with a legacy upload table
(senses batches) is never renamed. Beside points/daily, this store also maintains the senses sleep
table for the nights it itself projects (life-memory-r1 A4: a SleepAnalysis
batch rebuilds that night's row from our records), and an owner deletion
removes exactly the nights recorded in upload_sleep_nights, so no derived
sleep row outlives the records it came from. A night that already exists and
was NOT projected by us is left untouched; a night we already own is
recomputed from our records, which means a later foreign write to that same
night is replaced — see _project_sleep_night. Accepted quantity records are projected into points
(source='watch-upload:<device>') and daily (the scripts/senses_hub
aggregation semantics, transcribed below) inside the very same
transaction, so a projection failure rolls the whole batch back; an owner
deletion removes the watch-upload points and recomputes the affected daily
rows. The database path resolves through resolve_db_path(): the gateway's
JARVIS_WATCH_HEALTH_DB override, then JARVIS_SENSES_HEALTH_DB (the fused
senses health database, the production value), then the pre-fusion
<state>/health/health_upload.sqlite3.

Privacy: this module never writes health values, types, timestamps or
sources to stderr; the gateway's own _log line carries device, bucket,
status and elapsed milliseconds only.

Collection floor (S1 / 2026-11-25): collection_not_before is pinned at the
first database creation and every record starting before it is refused with
before_collection_epoch, so a re-installed or replaced phone could never
backfill older history. lower_collection_not_before() lowers that floor
(never raises it), bumps data_epoch by one so clients re-reconcile, and
writes an owner_state_audit row (same database, never a path outside data/)
in the same BEGIN IMMEDIATE transaction. sync_status carries
collection_floor_adjustable / backfill_hint so a client can tell the user
that backfilling is possible at all.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import sqlite3
import stat
import struct
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
CONTRACT = "health-upload/1"
SUPPORTED_TYPES_VERSION = "2026-11-11.1"

# Single-tenant owner namespace (see module docstring).
OWNER_NAMESPACE = "owner"

# Database path resolution (see module docstring and resolve_db_path):
# JARVIS_WATCH_HEALTH_DB (the gateway's own explicit override, already
# resolved into the constructor argument by the caller) >
# JARVIS_SENSES_HEALTH_DB (the fused senses health database - production
# value {base}/data/senses/health/health.db, configured by the supervisor)
# > the caller's pre-fusion default <state>/health/health_upload.sqlite3.
WATCH_HEALTH_DB_ENV = "JARVIS_WATCH_HEALTH_DB"
SENSES_HEALTH_DB_ENV = "JARVIS_SENSES_HEALTH_DB"

# Projection identity: every row this store writes into the senses points
# table carries this source prefix, and a deletion removes exactly those.
# HealthKit identifier -> (senses_hub metric, multiplier). The hub's REGISTRY
# (scripts/senses_hub/hub_lib.py) names metrics in snake_case and in ITS units, so
# a projected point has to arrive in that name and that unit or the digest and the
# health rules would read it as an unknown metric - or worse, as a number in the
# wrong scale (the upload sends % as 0..1, kcal for energy, m and m/s for distance
# and speed, while the hub stores %, kJ, km and km/hr). Metrics absent from this
# table keep their HealthKit identifier and are never rescaled.
HUB_METRIC_BY_TYPE: dict[str, tuple[str, float]] = {
    "HKQuantityTypeIdentifierHeartRate": ("heart_rate", 1.0),
    "HKQuantityTypeIdentifierRestingHeartRate": ("resting_heart_rate", 1.0),
    "HKQuantityTypeIdentifierWalkingHeartRateAverage": ("walking_heart_rate_average", 1.0),
    "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": ("heart_rate_variability", 1.0),
    "HKQuantityTypeIdentifierRespiratoryRate": ("respiratory_rate", 1.0),
    "HKQuantityTypeIdentifierOxygenSaturation": ("blood_oxygen_saturation", 100.0),
    "HKQuantityTypeIdentifierAppleSleepingWristTemperature": ("apple_sleeping_wrist_temperature", 1.0),
    "HKQuantityTypeIdentifierStepCount": ("step_count", 1.0),
    "HKQuantityTypeIdentifierActiveEnergyBurned": ("active_energy", 4.184),
    "HKQuantityTypeIdentifierBasalEnergyBurned": ("basal_energy_burned", 4.184),
    "HKQuantityTypeIdentifierAppleExerciseTime": ("apple_exercise_time", 1.0),
    "HKQuantityTypeIdentifierAppleStandTime": ("apple_stand_time", 1.0),
    "HKQuantityTypeIdentifierPhysicalEffort": ("physical_effort", 1.0),
    "HKQuantityTypeIdentifierDistanceWalkingRunning": ("walking_running_distance", 0.001),
    "HKQuantityTypeIdentifierWalkingSpeed": ("walking_speed", 3.6),
    "HKQuantityTypeIdentifierWalkingStepLength": ("walking_step_length", 100.0),
    "HKQuantityTypeIdentifierWalkingAsymmetryPercentage": ("walking_asymmetry_percentage", 100.0),
    "HKQuantityTypeIdentifierWalkingDoubleSupportPercentage": ("walking_double_support_percentage", 100.0),
    "HKQuantityTypeIdentifierVO2Max": ("vo2_max", 1.0),
    "HKCategoryTypeIdentifierAppleStandHour": ("apple_stand_hour", 1.0),
}
UPLOAD_SOURCE_PREFIX = "watch-upload:"
UPLOAD_SOURCE_LIKE = "watch-upload:%"

# 两类需要额外投影的类别记录（life-memory A4）：站立小时的 0/1 类别值当作
# points 的 qty；睡眠分析按「夜」汇总进 senses 的 sleep 表（与 HAE 导出同单位：
# 小时）。夜的归属按上海日期算——中国无夏令时，固定 +08:00 即可。
STAND_HOUR_TYPE = "HKCategoryTypeIdentifierAppleStandHour"
SLEEP_ANALYSIS_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
_SHANGHAI = timezone(timedelta(hours=8))
# SleepAnalysis 类别值 -> sleep 表的桶（1=asleepUnspecified 并入 core）
_SLEEP_STAGE_OF = {0: "in_bed", 2: "awake", 3: "core", 4: "deep", 5: "rem"}

# The senses_hub tables this store projects into (hub_lib.py SCHEMA); the
# fused library is detected by their exact column sets.
SENSES_POINTS_COLUMNS = frozenset({"metric", "ts", "day", "qty", "vmin",
                                   "vmax", "source"})
SENSES_DAILY_COLUMNS = frozenset({"day", "metric", "val", "val_min",
                                  "val_max", "n"})


def resolve_db_path(passed: str | Path) -> Path:
    """Effective database path of a health_upload store (fused or not).

    Precedence: JARVIS_WATCH_HEALTH_DB (the gateway's own explicit
    override - in the gateway flow the caller has already resolved it into
    the argument it passes here, so re-reading it yields the same file),
    then JARVIS_SENSES_HEALTH_DB (fuse the uploads into the existing senses
    health database), then the caller's argument - the pre-fusion
    <state>/health/health_upload.sqlite3 standalone store.
    """
    watch = os.environ.get(WATCH_HEALTH_DB_ENV)
    if watch:
        return Path(watch)
    senses = os.environ.get(SENSES_HEALTH_DB_ENV)
    if senses:
        return Path(senses)
    return Path(passed)


# Daily aggregation semantics, transcribed verbatim from
# scripts/senses_hub/hub_lib.py (REGISTRY, metric -> day aggregation) and
# hub_ingest.py (AGG_SQL): val is AGG(qty) with the metric's registered
# aggregation (avg for unregistered metrics - every watch-upload type
# identifier, which hub never ingests, lands here), val_min/val_max are
# MIN(qty)/MAX(qty) and n is COUNT(*), all over the points of that
# (day, metric). Aggregations without an AGG_SQL expression ("hr",
# "sleep") get no daily row from hub either, so the projection maintains
# nothing for them; scripts/senses_hub is deliberately not imported at
# runtime (packaging ships without it).
_HUB_AGG_OF: dict[str, str] = {
    "sleep_analysis": "sleep",
    "apple_sleeping_wrist_temperature": "avg",
    "resting_heart_rate": "min",
    "heart_rate_variability": "avg",
    "heart_rate": "hr",
    "respiratory_rate": "avg",
    "blood_oxygen_saturation": "avg",
    "step_count": "sum",
    "active_energy": "sum",
    "apple_exercise_time": "sum",
    "time_in_daylight": "sum",
    "physical_effort": "avg",
    "basal_energy_burned": "sum",
    "apple_stand_hour": "count",
    "apple_stand_time": "sum",
    "walking_running_distance": "sum",
    "walking_speed": "avg",
    "walking_step_length": "avg",
    "walking_asymmetry_percentage": "avg",
    "walking_double_support_percentage": "avg",
    "walking_heart_rate_average": "avg",
    "vo2_max": "max",
    "environmental_audio_exposure": "avg",
    "headphone_audio_exposure": "avg",
}
_HUB_AGG_SQL: dict[str, str] = {
    "sum": "SUM(qty)",
    "avg": "AVG(qty)",
    "min": "MIN(qty)",
    "max": "MAX(qty)",
    "count": "COUNT(DISTINCT substr(ts, 1, 13))",
}


def _daily_agg_sql(metric: str) -> str | None:
    """The hub's aggregation expression for a metric, or None if hub keeps
    no daily row for it (hub_ingest.rebuild_daily skips those)."""
    return _HUB_AGG_SQL.get(_HUB_AGG_OF.get(metric, "avg"))


def _day_of(ts: str) -> str:
    """'2026-11-11T13:45:00.123Z' -> '2026-11-11' (UTC date), the same
    first-ten-chars rule as hub_lib.day_of()."""
    return ts.strip()[:10]


def _night_of(ts: str) -> str:
    """'2026-11-22T23:10:00.000Z' -> 那一夜归属的上海日期（'2026-11-23'）。"""
    moment = parse_rfc3339(ts)
    return "" if moment is None else moment.astimezone(_SHANGHAI).date().isoformat()


# A brand-new account must not start with an empty analysis window. The floor
# is now "now minus this many days" instead of "now":
#   * Apple Health builds a personal baseline from at least 90 days of history
#     and compares the last 7 days against the previous 90;
#   * home blood-pressure guidelines average 7 days (minimum 3);
#   * sleep-regularity / actigraphy needs >= 7 days, 14 preferred;
#   * an HRV baseline needs 14-21 days of consistent morning readings.
# 90 days covers every one of those. A yearly comparison is the only thing that
# wants more, and that stays an explicit lower_collection_not_before() call
# rather than something every new install pays for.
INITIAL_WINDOW_DAYS = int(os.environ.get("JARVIS_HEALTH_INITIAL_WINDOW_DAYS", "90"))

MAX_RECORDS = 500
MAX_BODY_BYTES = 1048576
MAX_CLIENT_CURSOR_BYTES = 16384
MAX_DELETE_BODY_BYTES = 4096
FUTURE_SKEW_SECONDS = 300
RETRY_AFTER_SECONDS = 30

LIMIT_HEADERS = {"X-Max-Records": str(MAX_RECORDS),
                 "X-Max-Body-Bytes": str(MAX_BODY_BYTES)}

UUID4_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
CLIENT_RECORD_ID_RE = re.compile(r"[!-~]{1,128}")  # printable ASCII, no space
HEX64_RE = re.compile(r"[0-9a-f]{64}")

ENVELOPE_FIELDS = frozenset({
    "schema_version", "batch_id", "data_epoch", "client_cursor",
    "base_server_cursor", "sent_at", "records", "resume_after_deletion",
})
RECORD_FIELDS = frozenset({
    "client_record_id", "type", "kind", "unit", "value",
    "start_at", "end_at", "source", "metadata_digest",
})
SOURCE_FIELDS = frozenset({"bundle_id", "device_ref"})
WORKOUT_FIELDS = frozenset({"activity", "duration_s", "energy_kj", "distance_m"})
DELETION_FIELDS = frozenset({"schema_version", "deletion_id", "scope", "expected_data_epoch"})

# Workout plausibility caps: duration <= 24 h, energy <= 50000 kJ
# (≈ 12000 kcal, far above any single-session burn), distance <= 1e6 m.
MAX_WORKOUT_DURATION_S = 86400
MAX_WORKOUT_ENERGY_KJ = 50000
MAX_WORKOUT_DISTANCE_M = 1000000

# The contract pins value.activity to "int(HKWorkoutActivityType rawValue)"
# (docs/contracts/health_supported_types_v1.json, rules.workout), so the
# server only accepts raw values of Apple's enum. Whitelist transcribed from
# Apple's public HKWorkoutActivityType documentation:
#   https://developer.apple.com/documentation/healthkit/hkworkoutactivitytype
# and cross-checked against the .NET-for-iOS binding of the same enum
# (AmericanFootball=1 ... Cooldown=80, SwimBikeRun=82, Transition=83,
# UnderwaterDiving=84, Other=3000):
#   https://learn.microsoft.com/en-us/dotnet/api/healthkit.hkworkoutactivitytype
# The enum has no case 0 and skips 81; 3000 is the catch-all "other".
# Deprecated cases (14 dance, 15 danceInspiredTraining, 29 mindAndBody,
# 30 mixedMetabolicCardioTraining, 31 paddleSports, 39 skatingSports,
# 40 snowSports, 55 waterSports) stay whitelisted: they are still valid
# rawValues a real HealthKit client can produce today.
WORKOUT_ACTIVITIES = frozenset(range(1, 81)) | {82, 83, 84, 3000}


class HealthError(Exception):
    """A refusal that maps to a documented status/code pair (gateway converts).

    code stays the frozen ascii vocabulary the client decodes; message is the
    optional 中文人话 for the operator/log line beside it (S1 / 2026-11-25).
    The gateway's error body is still exactly {"error", "code"} - a message is
    never smuggled into the wire contract.
    """

    def __init__(self, status: int, code: str, retry_after: int | None = None,
                 headers: dict[str, str] | None = None,
                 message: str | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.headers = headers
        self.message = message


def _log_swallowed(where: str) -> None:
    """Record the stack behind a 503 without widening the wire contract.

    The client must keep seeing the frozen `health_unavailable` code, but a
    refusing write whose cause never reaches the service log cannot be fixed:
    the handler used to raise `_unavailable() from None` and drop the original
    exception entirely.
    """
    try:
        sys.stderr.write("%s health_upload %s failed:\n%s" % (
            time.strftime("%Y-%m-%dT%H:%M:%S"), where, traceback.format_exc()))
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 - logging must never raise
        pass


def _unavailable() -> HealthError:
    return HealthError(503, "health_unavailable", retry_after=RETRY_AFTER_SECONDS)


# ---------------------------------------------------------------- type table

# Transcribed from docs/contracts/health_supported_types_v1.json
# (supported_types_version "2026-11-11.1"): unit strings match exactly, no
# server-side unit conversion; min/max are plausibility gates.
_QUANTITY_SPEC: tuple[tuple[str, str, float, float], ...] = (
    ("HKQuantityTypeIdentifierHeartRate", "count/min", 20, 250),
    ("HKQuantityTypeIdentifierRestingHeartRate", "count/min", 20, 200),
    ("HKQuantityTypeIdentifierHeartRateVariabilitySDNN", "ms", 0, 500),
    ("HKQuantityTypeIdentifierHeartRateVariabilityRMSSD", "ms", 0, 500),
    ("HKQuantityTypeIdentifierHeartRateRecoveryOneMinute", "count/min", 0, 150),
    ("HKQuantityTypeIdentifierWalkingHeartRateAverage", "count/min", 20, 250),
    ("HKQuantityTypeIdentifierAtrialFibrillationBurden", "%", 0, 1),
    ("HKQuantityTypeIdentifierOxygenSaturation", "%", 0.5, 1),
    ("HKQuantityTypeIdentifierRespiratoryRate", "count/min", 1, 80),
    ("HKQuantityTypeIdentifierAppleSleepingBreathingDisturbances", "count", 0, 500),
    ("HKQuantityTypeIdentifierBloodPressureSystolic", "mmHg", 40, 300),
    ("HKQuantityTypeIdentifierBloodPressureDiastolic", "mmHg", 20, 200),
    ("HKQuantityTypeIdentifierBloodGlucose", "mg/dL", 10, 1000),
    ("HKQuantityTypeIdentifierInsulinDelivery", "IU", 0, 300),
    ("HKQuantityTypeIdentifierAppleSleepingWristTemperature", "degC", -5, 5),
    ("HKQuantityTypeIdentifierStepCount", "count", 0, 100000),
    ("HKQuantityTypeIdentifierDistanceWalkingRunning", "m", 0, 200000),
    ("HKQuantityTypeIdentifierActiveEnergyBurned", "kcal", 0, 20000),
    ("HKQuantityTypeIdentifierBasalEnergyBurned", "kcal", 0, 20000),
    ("HKQuantityTypeIdentifierAppleExerciseTime", "min", 0, 1440),
    ("HKQuantityTypeIdentifierAppleStandTime", "min", 0, 1440),
    ("HKQuantityTypeIdentifierFlightsClimbed", "count", 0, 1000),
    ("HKQuantityTypeIdentifierVO2Max", "ml/(kg*min)", 5, 100),
    ("HKQuantityTypeIdentifierPhysicalEffort", "kcal/(hr*kg)", 0, 30),
    ("HKQuantityTypeIdentifierSixMinuteWalkTestDistance", "m", 0, 2000),
    ("HKQuantityTypeIdentifierBodyMass", "kg", 1, 500),
    ("HKQuantityTypeIdentifierHeight", "m", 0.3, 2.8),
    ("HKQuantityTypeIdentifierBodyMassIndex", "count", 5, 100),
    ("HKQuantityTypeIdentifierBodyFatPercentage", "%", 0, 1),
    ("HKQuantityTypeIdentifierWaistCircumference", "m", 0.2, 3),
    ("HKQuantityTypeIdentifierLeanBodyMass", "kg", 1, 300),
    ("HKQuantityTypeIdentifierWalkingSpeed", "m/s", 0, 10),
    ("HKQuantityTypeIdentifierWalkingStepLength", "m", 0, 3),
    ("HKQuantityTypeIdentifierWalkingAsymmetryPercentage", "%", 0, 1),
    ("HKQuantityTypeIdentifierWalkingDoubleSupportPercentage", "%", 0, 1),
    ("HKQuantityTypeIdentifierStairAscentSpeed", "m/s", 0, 10),
    ("HKQuantityTypeIdentifierStairDescentSpeed", "m/s", 0, 10),
    ("HKQuantityTypeIdentifierAppleWalkingSteadiness", "%", 0, 1),
    ("HKQuantityTypeIdentifierNumberOfTimesFallen", "count", 0, 100),
    ("HKQuantityTypeIdentifierDietaryEnergyConsumed", "kcal", 0, 20000),
    ("HKQuantityTypeIdentifierDietaryProtein", "g", 0, 2000),
    ("HKQuantityTypeIdentifierDietaryCarbohydrates", "g", 0, 2000),
    ("HKQuantityTypeIdentifierDietaryFatTotal", "g", 0, 2000),
    ("HKQuantityTypeIdentifierDietaryFiber", "g", 0, 2000),
    ("HKQuantityTypeIdentifierDietarySodium", "mg", 0, 100000),
    ("HKQuantityTypeIdentifierDietarySugar", "g", 0, 2000),
    ("HKQuantityTypeIdentifierDietaryWater", "mL", 0, 20000),
)

_CATEGORY_SPEC: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("HKCategoryTypeIdentifierSleepAnalysis", (0, 1, 2, 3, 4, 5)),
    ("HKCategoryTypeIdentifierHighHeartRateEvent", (0,)),
    ("HKCategoryTypeIdentifierLowHeartRateEvent", (0,)),
    ("HKCategoryTypeIdentifierIrregularHeartRhythmEvent", (0,)),
    ("HKCategoryTypeIdentifierLowCardioFitnessEvent", (1,)),
    ("HKCategoryTypeIdentifierSleepApneaEvent", (0,)),
    ("HKCategoryTypeIdentifierAppleStandHour", (0, 1)),
    ("HKCategoryTypeIdentifierAppleWalkingSteadinessEvent", (1, 2, 3, 4)),
    ("HKCategoryTypeIdentifierMindfulSession", (0,)),
    ("HKCategoryTypeIdentifierHypertensionEvent", (0,)),
)

TYPE_TABLE: dict[str, dict[str, Any]] = {}
for _type, _unit, _lo, _hi in _QUANTITY_SPEC:
    TYPE_TABLE[_type] = {"kind": "quantity", "unit": _unit, "min": _lo, "max": _hi}
for _type, _values in _CATEGORY_SPEC:
    TYPE_TABLE[_type] = {"kind": "category", "values": frozenset(_values)}
TYPE_TABLE["HKWorkoutTypeIdentifier"] = {"kind": "workout"}


# ---------------------------------------------------------------- time & json

_RFC3339_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(\.\d+)?"
    r"(?:([Zz])|([+-]\d{2}):(\d{2}))$"
)


def parse_rfc3339(value: object) -> datetime | None:
    """RFC3339 with a mandatory timezone; returns the instant in UTC or None."""
    if not isinstance(value, str):
        return None
    m = _RFC3339_RE.fullmatch(value)
    if m is None:
        return None
    if m.group(8) is None:
        # RFC3339 time-numoffset: hours 00-23, minutes 00-59, enforced here
        # instead of trusting datetime.fromisoformat, which normalizes
        # out-of-range minutes (+00:60 -> +01:00) and would silently
        # reinterpret the timestamp as a different instant.
        if int(m.group(9)) > 23 or int(m.group(10)) > 59:
            return None
    frac = (m.group(7) or "")[:7]  # "." plus at most 6 digits for fromisoformat
    offset = "+00:00" if m.group(8) else "%s:%s" % (m.group(9), m.group(10))
    iso = "%s-%s-%sT%s:%s:%s%s%s" % (m.group(1), m.group(2), m.group(3),
                                     m.group(4), m.group(5), m.group(6), frac, offset)
    try:
        moment = datetime.fromisoformat(iso)
        if moment.tzinfo is None:
            return None
        # The UTC conversion itself can overflow at the calendar edges
        # (0001-01-01T00:00:00+00:01 subtracts into year 0): every parse
        # failure, including that one, is "not a timestamp", never a
        # crashed batch (OverflowError is not a ValueError).
        return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _has_sqlite_header(fd: int) -> bool:
    """True when the descriptor starts with the SQLite file signature."""
    try:
        return os.pread(fd, 16, 0) == b"SQLite format 3\x00"
    except OSError:
        return False


def _utc_ms(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03dZ" % (moment.microsecond // 1000))


def _utc_s(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical(obj: object) -> bytes:
    # "surrogatepass": a lone surrogate arriving in client JSON (escape
    # "\ud800") must not crash the fingerprint - the offending record is
    # rejected later by its own validation. For clean strings the bytes
    # are identical to strict UTF-8, so stored fingerprints are unaffected.
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8", "surrogatepass")


def _utf8_bytes(text: str) -> bytes | None:
    """UTF-8 encoding, or None when the string has no UTF-8 form at all.

    JSON escapes like "\\ud800" decode to Python strings holding lone
    surrogate code points, which str.encode("utf-8") refuses with
    UnicodeEncodeError. Client strings that cannot be encoded are invalid
    input (per-record invalid_record, or 400 at the envelope level),
    never a crashed batch.
    """
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return None


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_number(value: object) -> bool:
    """A real number that a finite float can represent; bool never counts.

    math.isfinite() converts its argument to float and raises OverflowError
    on ints like 10**400 (CPython: "int too large to convert to float"), so
    ints are range-checked against float max directly - the comparison is
    exact and never converts. Out-of-range ints are invalid records.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return -sys.float_info.max <= value <= sys.float_info.max
    return isinstance(value, float) and math.isfinite(value)


# ---------------------------------------------------------------- record check


def _validate_record(record: object, now: datetime,
                     collection_not_before: datetime) -> tuple[dict[str, Any] | None, str | None]:
    """One record -> (row, None) or (None, reject code). Never raises."""
    if not isinstance(record, dict):
        return None, "invalid_record"
    if set(record) - RECORD_FIELDS:
        return None, "invalid_record"
    rid = record.get("client_record_id")
    if not isinstance(rid, str) or CLIENT_RECORD_ID_RE.fullmatch(rid) is None:
        return None, "invalid_record"
    rtype = record.get("type")
    if not isinstance(rtype, str) or not rtype:
        return None, "invalid_record"
    # A lone surrogate ("\ud800") has no UTF-8 form: invalid_record, never a
    # UnicodeEncodeError crashing the batch.
    rtype_bytes = _utf8_bytes(rtype)
    if rtype_bytes is None or len(rtype_bytes) > 128:
        return None, "invalid_record"
    spec = TYPE_TABLE.get(rtype)
    if spec is None:
        return None, "unsupported_type"
    if record.get("kind") != spec["kind"]:
        return None, "invalid_record"
    unit = record.get("unit")
    value = record.get("value")
    if spec["kind"] == "quantity":
        if unit != spec["unit"]:
            return None, "invalid_record"
        if not _is_number(value):
            return None, "invalid_record"
        if not spec["min"] <= value <= spec["max"]:
            return None, "value_out_of_range"
    elif spec["kind"] == "category":
        if unit is not None:
            return None, "invalid_record"
        if isinstance(value, bool) or not isinstance(value, int) or value not in spec["values"]:
            return None, "invalid_record"
    else:  # workout
        if unit is not None:
            return None, "invalid_record"
        if not isinstance(value, dict) or set(value) - WORKOUT_FIELDS:
            return None, "invalid_record"
        activity = value.get("activity")
        if isinstance(activity, bool) or not isinstance(activity, int):
            return None, "invalid_record"
        # activity must be an actual HKWorkoutActivityType rawValue
        # (0, 81, negative and unassigned codes are not enum members).
        if activity not in WORKOUT_ACTIVITIES:
            return None, "invalid_record"
        duration = value.get("duration_s")
        if not _is_number(duration) or duration <= 0:
            return None, "invalid_record"
        if duration > MAX_WORKOUT_DURATION_S:
            return None, "value_out_of_range"
        for optional, cap in (("energy_kj", MAX_WORKOUT_ENERGY_KJ),
                              ("distance_m", MAX_WORKOUT_DISTANCE_M)):
            amount = value.get(optional)
            if optional in value:
                if not _is_number(amount) or amount < 0:
                    return None, "invalid_record"
                if amount > cap:
                    return None, "value_out_of_range"
    start = parse_rfc3339(record.get("start_at"))
    end = parse_rfc3339(record.get("end_at"))
    if start is None or end is None:
        return None, "invalid_record"
    if end < start:
        return None, "invalid_record"
    if end > now + timedelta(seconds=FUTURE_SKEW_SECONDS):
        return None, "future_timestamp"
    if start < collection_not_before:
        return None, "before_collection_epoch"
    source = record.get("source")
    if not isinstance(source, dict) or set(source) != SOURCE_FIELDS:
        return None, "invalid_record"
    bundle = source["bundle_id"]
    device_ref = source["device_ref"]
    for text in (bundle, device_ref):
        if not isinstance(text, str) or not text:
            return None, "invalid_record"
        text_bytes = _utf8_bytes(text)
        if text_bytes is None or len(text_bytes) > 128:
            return None, "invalid_record"
    digest_text = record.get("metadata_digest")
    if digest_text is not None and (not isinstance(digest_text, str)
                                    or HEX64_RE.fullmatch(digest_text) is None):
        return None, "invalid_record"
    return {
        "client_record_id": rid,
        "content_digest": _sha256_hex(_canonical(record)),
        "type": rtype,
        "kind": spec["kind"],
        "unit": unit,
        "value_json": _canonical(value).decode("utf-8"),
        "start_at": _utc_ms(start),
        "end_at": _utc_ms(end),
        "source_bundle": bundle,
        "source_device_ref": device_ref,
        "metadata_digest": digest_text,
        "qty": value if spec["kind"] == "quantity" else None,
    }, None


# ---------------------------------------------------------------- store

# Owner-state audit ledger (S1 / 2026-11-25): every change to the collection
# lower bound leaves one row here - who (actor), why (reason), what was asked
# (before), the old and the new floor, and the epoch pair it moved. The module
# had no audit table, so the brief's name is used verbatim; the table lives in
# the very same database as the upload_* tables (never a path outside data/),
# and the DDL sits in _SCHEMA so an older database grows it on next open.
_OWNER_STATE_AUDIT_DDL = """
    CREATE TABLE IF NOT EXISTS owner_state_audit (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        actor TEXT NOT NULL,
        reason TEXT NOT NULL,
        "before" TEXT NOT NULL,
        "old" TEXT NOT NULL,
        "new" TEXT NOT NULL,
        epoch_before INTEGER NOT NULL,
        epoch_after INTEGER NOT NULL
    )
    """

# The store's own tables, prefixed upload_* so they can live beside the
# senses_hub tables in the fused health database (senses owns the plain
# batches/events/findings/sleep/points/daily names; "batches" is the senses
# batch ledger, not ours).
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS upload_owner_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        epoch INTEGER NOT NULL,
        collection_not_before TEXT NOT NULL,
        ingest_paused INTEGER NOT NULL DEFAULT 0,
        deletion_state TEXT NOT NULL DEFAULT 'none'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS upload_batches (
        device TEXT NOT NULL,
        epoch INTEGER NOT NULL,
        batch_id TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        receipt_json TEXT NOT NULL,
        committed_at TEXT NOT NULL,
        client_cursor TEXT,
        PRIMARY KEY (device, epoch, batch_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS upload_records (
        owner TEXT NOT NULL,
        epoch INTEGER NOT NULL,
        device TEXT NOT NULL,
        client_record_id TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        type TEXT NOT NULL,
        kind TEXT NOT NULL,
        unit TEXT,
        value_json TEXT NOT NULL,
        start_at TEXT NOT NULL,
        end_at TEXT NOT NULL,
        source_bundle TEXT NOT NULL,
        source_device_ref TEXT NOT NULL,
        metadata_digest TEXT,
        batch_id TEXT NOT NULL,
        PRIMARY KEY (owner, epoch, device, client_record_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS upload_records_device_epoch
        ON upload_records (device, epoch)
    """,
    """
    CREATE TABLE IF NOT EXISTS upload_deletions (
        owner TEXT NOT NULL,
        device TEXT NOT NULL DEFAULT '',
        deletion_id TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        state TEXT NOT NULL,
        counts_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        completed_at TEXT,
        epoch_before INTEGER NOT NULL,
        epoch_after INTEGER NOT NULL,
        PRIMARY KEY (owner, deletion_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS upload_device_cursor (
        device TEXT PRIMARY KEY,
        epoch INTEGER NOT NULL,
        server_seq INTEGER NOT NULL,
        last_client_cursor TEXT,
        last_batch_id TEXT,
        last_accepted_at TEXT
    )""",
    # Which nights this store projected into the senses sleep table. The sleep
    # table has no source column, so this marker is the only way an owner
    # deletion can remove exactly the rows it created (never a hub-written row).
    """
    CREATE TABLE IF NOT EXISTS upload_sleep_nights (
        day TEXT PRIMARY KEY,
        device TEXT NOT NULL,
        projected_at TEXT NOT NULL
    )
    """,
    # The collection-floor audit ledger (S1 / 2026-11-25), created with the
    # rest of the schema so no caller can ever update the floor unrecorded.
    _OWNER_STATE_AUDIT_DDL,
)

# One-shot rename of the pre-fusion table names onto the upload_ prefix:
# (legacy table, its new name, required columns, columns that a pre-scoping
# legacy schema may legitimately lack). The column fingerprint decides
# whether a same-named table is really ours: the senses "batches" (file,
# sha, received_at, n_metrics, n_points) does not match and is never
# touched.
_LEGACY_TABLES: tuple[tuple[str, str, frozenset[str], frozenset[str]], ...] = (
    ("owner_state", "upload_owner_state", frozenset({
        "id", "epoch", "collection_not_before", "ingest_paused",
        "deletion_state"}), frozenset()),
    ("batches", "upload_batches", frozenset({
        "device", "epoch", "batch_id", "request_digest", "receipt_json",
        "committed_at", "client_cursor"}), frozenset()),
    ("records", "upload_records", frozenset({
        "owner", "epoch", "device", "client_record_id", "content_digest",
        "type", "kind", "unit", "value_json", "start_at", "end_at",
        "source_bundle", "source_device_ref", "metadata_digest",
        "batch_id"}), frozenset()),
    ("deletions", "upload_deletions", frozenset({
        "owner", "deletion_id", "request_digest", "state", "counts_json",
        "created_at", "completed_at", "epoch_before", "epoch_after"}),
     frozenset({"device"})),
    ("device_cursor", "upload_device_cursor", frozenset({
        "device", "epoch", "server_seq", "last_client_cursor",
        "last_batch_id", "last_accepted_at"}), frozenset()),
)


class HealthUpload:
    """SQLite-backed store for the five health_upload_v1 routes.

    The database is created lazily on the first store operation, so a gateway
    with the capability switched off never touches the filesystem.

    File security: every file operation goes through one directory
    descriptor opened with O_DIRECTORY|O_NOFOLLOW (a symlinked or
    group/other-accessible directory is refused), and every store file is
    opened relative to that descriptor (dir_fd) with O_NOFOLLOW, so there is
    no path-based check-then-use window to race. The database and its
    -wal/-shm sidecars are pre-created 0600 with open(O_CREAT|O_EXCL|
    O_NOFOLLOW, dir_fd=...) before SQLite ever opens anything, so no file of
    this store is ever created under the process umask (SQLite would apply
    0644 & ~umask, sqlite.org's SQLITE_DEFAULT_FILE_PERMISSIONS).
    os.umask() is deliberately not used: it is process-global state and
    unsafe to flip from request threads. Right before and right after
    sqlite3.connect (the one path-based open that SQLite requires) the
    configured path is re-verified to still resolve to the held directory
    and to the database file inside it, so a directory or file swapped onto
    the path is refused instead of followed. Because even that cannot prove
    which file SQLite actually opened (a swapped file can be restored
    before the post-open check), the connection's binding to the verified
    file is proven through the file itself before any write: SQLite echoes
    a fresh random header nonce through the main database file, read back
    on the descriptor held since before sqlite3.connect. Any symlink
    found on the db, -wal, -shm or -journal name is refused with 503
    before anything is opened through it.
    """

    # -journal is never created in WAL mode, but a leftover or planted one
    # must still be refused rather than followed.
    _SIDECAR_SUFFIXES = ("", "-wal", "-shm", "-journal")
    _CREATED_SUFFIXES = ("", "-wal", "-shm")

    def __init__(self, path: str | Path) -> None:
        # Fused or standalone target is decided by the environment chain
        # (see resolve_db_path); the argument is the caller's default.
        self.path = resolve_db_path(path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        # True once the database has been identified as the senses health
        # library (points/daily with the hub column sets): accepted
        # quantity records are then projected into it.
        self._fused = False
        # True when that library also carries the senses sleep table.
        self._sleep = False

    # -- connection ------------------------------------------------------

    def _open_store_dir(self) -> int:
        """Open the store directory itself, refusing symlinks via O_NOFOLLOW.

        Every later file operation is issued relative to this verified
        descriptor (dir_fd), so the path-based lstat-then-open sequence
        (check, then use) cannot be raced: there is no checked path left to
        swap, only a descriptor we already hold.
        https://docs.python.org/3/library/os.html#os.open
        """
        directory = self.path.parent
        for _attempt in range(2):
            try:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                # First use in a fresh state dir: create it without parents
                # (the state dir itself must already exist) and retry; a
                # 0700 mkdir cannot be loosened by any umask.
                try:
                    os.mkdir(directory, mode=0o700)
                except FileExistsError:
                    pass
                except OSError:
                    raise _unavailable() from None
                continue
            except OSError:
                raise _unavailable() from None
            info = os.fstat(fd)
            if (not stat.S_ISDIR(info.st_mode)
                    or info.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
                    or info.st_uid != os.geteuid()):
                os.close(fd)
                raise _unavailable()
            return fd
        raise _unavailable()

    def _check_file(self, dir_fd: int, name: str) -> None:
        """An existing store file must be a regular file, never a symlink.

        O_NONBLOCK keeps a planted FIFO from hanging the open; the fstat
        then refuses it (and anything else that is not a regular file).
        """
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=dir_fd)
        except FileNotFoundError:
            return
        except OSError:
            raise _unavailable() from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise _unavailable()
            # A hard link is a second name for the same inode: it passes every
            # symlink check and still aliases the file outside the store, so a
            # link count above 1 is refused too.
            if info.st_nlink != 1:
                raise _unavailable()
            if info.st_uid != os.geteuid() or (info.st_mode & 0o077):
                raise _unavailable()
            if (name == self.path.name and info.st_size
                    and not _has_sqlite_header(fd)):
                # Only the main database carries the signature. An empty file is
                # fine (we are about to initialise it); a non-empty one must
                # really be a SQLite database. Sidecars (-wal/-shm) have their
                # own formats and are checked for type, link count and mode.
                raise _unavailable()
        finally:
            os.close(fd)

    def _prepare_files(self, dir_fd: int) -> None:
        """Pre-create the db, -wal and -shm 0600 through the held directory
        descriptor so SQLite never creates a file under the process umask
        and no store file is ever opened by a swappable path."""
        name = self.path.name
        for suffix in self._SIDECAR_SUFFIXES:
            self._check_file(dir_fd, name + suffix)
        for suffix in self._CREATED_SUFFIXES:
            try:
                fd = os.open(name + suffix, os.O_RDWR | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
            except FileExistsError:
                # Appeared since the check: a symlink fails the O_NOFOLLOW
                # re-open with ELOOP, a regular file is fine.
                self._check_file(dir_fd, name + suffix)
            except OSError:
                raise _unavailable() from None
            else:
                os.close(fd)

    def _secure_files(self) -> None:
        # With pre-creation nothing here should ever be loose; this only
        # tightens a file an older deployment may have left behind. Opened
        # only through an O_NOFOLLOW handle on the held directory, never by
        # a path a symlink could redirect.
        fd = self._open_store_dir()
        try:
            for suffix in self._SIDECAR_SUFFIXES:
                try:
                    handle = os.open(self.path.name + suffix,
                                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                     dir_fd=fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    raise _unavailable() from None
                try:
                    info = os.fstat(handle)
                    if not stat.S_ISREG(info.st_mode):
                        raise _unavailable()
                    if info.st_mode & 0o077:
                        os.fchmod(handle, 0o600)
                finally:
                    os.close(handle)
        finally:
            os.close(fd)

    def _verify_paths(self, dir_fd: int) -> None:
        """The configured path must still resolve into the directory (and to
        the database file) this store holds open; a directory or file swapped
        onto the path between preparation and SQLite's own open is refused
        here instead of being followed."""
        held_dir = os.fstat(dir_fd)
        try:
            by_path = os.stat(self.path.parent)  # follows a swapped symlink
            fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=dir_fd)
        except OSError:
            raise _unavailable() from None
        try:
            held_db = os.fstat(fd)
            db_by_path = os.stat(self.path)
        except OSError:
            raise _unavailable() from None
        finally:
            os.close(fd)
        if (by_path.st_dev, by_path.st_ino) != (held_dir.st_dev, held_dir.st_ino):
            raise _unavailable()
        if not stat.S_ISREG(held_db.st_mode) or \
                (db_by_path.st_dev, db_by_path.st_ino) != (held_db.st_dev, held_db.st_ino):
            raise _unavailable()

    @staticmethod
    def _discard(conn: sqlite3.Connection | None) -> None:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,)).fetchone() is not None

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, name: str) -> list[str]:
        # Names are module constants, never user input.
        return [str(row[1]) for row in conn.execute(
            'PRAGMA table_info("%s")' % name)]

    @staticmethod
    def _rename_legacy_tables(conn: sqlite3.Connection) -> None:
        """One-shot rename of the pre-fusion table names onto upload_*.

        Must run before the CREATE IF NOT EXISTS statements (renaming onto
        an existing table is an error). The column fingerprint decides
        whether a same-named table is ours: the senses "batches" ledger
        never matches and is left untouched; a table that both matches ours
        and already has its upload_* twin is an impossible state (the rename
        and the create share one transaction) and is refused rather than
        silently orphaning the legacy rows.
        """
        renamed: list[str] = []
        for old, new, required, optional in _LEGACY_TABLES:
            if not HealthUpload._table_exists(conn, old):
                continue
            cols = set(HealthUpload._table_columns(conn, old))
            if not (required <= cols <= required | optional):
                # Somebody else's table with the same name (senses batches):
                # never renamed, never read, never written.
                continue
            if HealthUpload._table_exists(conn, new):
                raise _unavailable()
            conn.execute('ALTER TABLE "%s" RENAME TO "%s"' % (old, new))
            renamed.append(old)
        if "records" in renamed:
            # Indexes survive a table rename under their old names, so the legacy
            # index name may still exist. Drop it ONLY if it belongs to the table
            # we just renamed: the database is shared, and an index of the same
            # name on somebody else's table must never be touched.
            row = conn.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?",
                ("records_device_epoch",)).fetchone()
            if row is not None and str(row[0]) == "upload_records":
                conn.execute("DROP INDEX IF EXISTS records_device_epoch")

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Additive migrations only; old rows keep device='' (pre-scoping)."""
        cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(upload_deletions)")}
        if "device" not in cols:
            conn.execute(
                "ALTER TABLE upload_deletions ADD COLUMN device TEXT NOT NULL"
                " DEFAULT ''")

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        conn: sqlite3.Connection | None = None
        dir_fd: int | None = None
        db_fd: int | None = None
        try:
            dir_fd = self._open_store_dir()
            self._prepare_files(dir_fd)
            self._verify_paths(dir_fd)
            # A second handle on the verified database file, held open across
            # SQLite's own path-based open: whatever happens to the pathname
            # during sqlite3.connect, this descriptor stays bound to the file
            # this store prepared and verified.
            db_fd = os.open(self.path.name, os.O_RDWR | os.O_NOFOLLOW,
                            dir_fd=dir_fd)
            conn = sqlite3.connect(str(self.path), timeout=15.0,
                                   check_same_thread=False, isolation_level=None)
            # SQLite opened by path: re-verify immediately that it landed on
            # the file we prepared, before any schema write happens.
            self._verify_paths(dir_fd)
            conn.execute("PRAGMA busy_timeout=15000")
            # Path checks alone cannot prove which file SQLite actually holds
            # (a file swapped onto the path during sqlite3.connect can be
            # restored before the post-open check), so the binding itself is
            # verified through the file before any schema or data write.
            self._verify_identity(conn, db_fd)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._init_schema(conn)
            self._secure_files()
        except HealthError:
            self._discard(conn)
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            self._discard(conn)
            _log_swallowed("connect")
            raise _unavailable() from None
        finally:
            if db_fd is not None:
                os.close(db_fd)
            if dir_fd is not None:
                os.close(dir_fd)
        # Published only after the schema transaction committed: a failed
        # initialization is closed and discarded, never cached, so the next
        # request re-initializes from scratch.
        self._conn = conn
        return conn

    def _verify_identity(self, conn: sqlite3.Connection, db_fd: int) -> None:
        """Prove that SQLite's connection writes the file held in db_fd.

        sqlite3.connect is the one open SQLite insists on doing by path
        name, and a path is not an identity: a file swapped onto the name
        during the connect and restored before any path-based re-check
        leaves the connection attached to the attacker's file while every
        check passes. So SQLite is made to state which file it holds: it
        writes a fresh random nonce into the database header (PRAGMA
        user_version, 4 big-endian bytes at offset 60), the write is
        flushed into the main database file (in WAL mode the nonce lives
        in a -wal frame until a checkpoint moves it), and the same offset
        is read back through the independently held, verified descriptor.
        Only the file SQLite is really writing to can echo the nonce. A
        dev/inode comparison against PRAGMA database_list runs first, so the
        nonce write can no longer be the first write into an unidentified
        database; it only covers the narrower window after that comparison. No
        schema or data write happens before both checks pass; a connection on
        any other file is refused with 503 and never cached. Two store
        instances connecting at exactly the same moment can make each
        other's nonce stale; that rare collision is answered with the
        same safe refusal, and the next attempt succeeds.
        """
        # Path-level identity check FIRST, so no byte is ever written to a
        # database we have not identified: ask SQLite which file it opened and
        # compare its (dev, inode) with the descriptor we created ourselves.
        try:
            opened = [str(row[2]) for row in conn.execute("PRAGMA database_list")
                      if str(row[1]) == "main"]
            if not opened:
                raise _unavailable()
            held = os.fstat(db_fd)
            landed = os.stat(opened[0])
            if (landed.st_dev, landed.st_ino) != (held.st_dev, held.st_ino):
                # The name was swapped between connect and here: refuse before
                # writing anything, and never cache the connection.
                raise _unavailable()
        except HealthError:
            raise
        except Exception as exc:  # noqa: BLE001 - never leak internals
            _log_swallowed("upload")
            if isinstance(exc, sqlite3.Error):
                self._drop_connection()
            raise _unavailable() from None

        # Remember the field we are about to borrow: user_version is a real
        # schema-version slot, so it is restored once the probe is done instead
        # of being left holding a random number forever.
        try:
            saved_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        except Exception:  # noqa: BLE001
            saved_version = 0
        nonce = random.SystemRandom().randrange(1, 2 ** 31)
        try:
            conn.execute("PRAGMA user_version=%d" % nonce)
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode == "wal":
                # Move the nonce from the -wal sidecar into the main file so
                # the held descriptor can see it.
                flushed = False
                for attempt in range(5):
                    row = conn.execute(
                        "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if int(row[0]) == 0 and int(row[1]) == int(row[2]):
                        flushed = True
                        break
                    time.sleep(0.05 * (attempt + 1))
                if not flushed:
                    raise _unavailable()
            raw = os.pread(db_fd, 4, 60)
            try:
                conn.execute("PRAGMA user_version=%d" % saved_version)
            except Exception:  # noqa: BLE001 - best effort, the probe result stands
                pass
            if len(raw) != 4 or struct.unpack(">I", raw)[0] != nonce:
                # The connection is writing some other file. Refuse it and,
                # best effort, truncate the sidecar WAL so the refused
                # connection's frames cannot poison the real database.
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                raise _unavailable()
        except HealthError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise _unavailable() from None

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Legacy table renames first: ALTER TABLE RENAME TO fails if the
            # target already exists, so it must precede the CREATEs.
            self._rename_legacy_tables(conn)
            for statement in _SCHEMA:
                conn.execute(statement)
            self._migrate(conn)
            row = conn.execute(
                "SELECT epoch FROM upload_owner_state WHERE id=1").fetchone()
            if row is None:
                # First creation: epoch 1 and the collection lower bound set to
                # the analysis window ending now, not to now itself. Pinning it
                # at "this instant" left a fresh install with zero history, so
                # every trend, baseline and 7-versus-90 comparison had nothing
                # to compare against until months of data accumulated.
                conn.execute(
                    "INSERT INTO upload_owner_state (id, epoch, collection_not_before,"
                    " ingest_paused, deletion_state) VALUES (1, 1, ?, 0, 'none')",
                    (_utc_ms(datetime.now(timezone.utc)
                             - timedelta(days=INITIAL_WINDOW_DAYS)),))
            self._detect_projection_target(conn)
            conn.execute("COMMIT")
        except BaseException:
            self._rollback(conn)
            raise

    def _detect_projection_target(self, conn: sqlite3.Connection) -> None:
        """Fused-library detection: points/daily with the senses_hub column
        sets mean this store projects into them; both absent means the
        pre-fusion standalone database (no projection); anything else is an
        unknown schema the store refuses to write beside.
        """
        points = set(self._table_columns(conn, "points"))
        daily = set(self._table_columns(conn, "daily"))
        if not points and not daily:
            self._fused = False
            self._sleep = False
        elif points == SENSES_POINTS_COLUMNS and daily == SENSES_DAILY_COLUMNS:
            self._fused = True
            self._sleep = self._table_exists(conn, "sleep")
        else:
            raise _unavailable()

    def _drop_connection(self) -> None:
        """Forget the cached connection so the next request rebuilds it.

        A SQLite-level failure can leave the handle inside an open transaction;
        because the handle is cached, the next write would then fail with
        "cannot start a transaction within a transaction" - a permanent 503
        outliving its transient cause. Take the lock without waiting: if another
        request is mid-flight, leave its handle alone (it will fail, and the
        request after it rebuilds).
        """
        if not self._lock.acquire(blocking=False):
            return
        try:
            conn, self._conn = self._conn, None
            self._discard(conn)
        finally:
            self._lock.release()

    def _begin_immediate(self, conn: sqlite3.Connection) -> None:
        """BEGIN IMMEDIATE on a connection that must be idle.

        Defence in depth for the case above: if a previous request left a
        transaction open, roll it back first instead of failing every write
        from then on.
        """
        if conn.in_transaction:
            self._rollback(conn)
        conn.execute("BEGIN IMMEDIATE")

    def _rollback(self, conn: sqlite3.Connection) -> None:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    # -- senses fusion ---------------------------------------------------

    def _project_point(self, conn: sqlite3.Connection, row: dict[str, Any],
                       device: str) -> tuple[str, str]:
        """Mirror one accepted quantity record into the senses points table
        (INSERT OR REPLACE, the hub's write semantics for points). A category
        record (the stand-hour 0/1 value) projects with that value as its
        quantity. Returns the affected (day, metric) for the daily recompute."""
        ts = row["start_at"]
        day = _day_of(ts)
        metric, factor = HUB_METRIC_BY_TYPE.get(row["type"], (row["type"], 1.0))
        qty = row["qty"]
        if qty is None:
            qty = float(json.loads(row["value_json"]))
        qty = qty if factor == 1.0 else qty * factor
        # points is PRIMARY KEY(metric, ts) and SHARED with the senses hub, so a
        # plain INSERT OR REPLACE would silently overwrite a hub-written sample
        # at the same instant - and the later deletion would then remove the
        # hub's data for good. Only a row this store owns may be replaced; a
        # foreign row wins and the upload keeps its own copy in upload_records.
        conn.execute(
            "INSERT INTO points(metric,ts,day,qty,vmin,vmax,source)"
            " VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(metric,ts) DO UPDATE SET day=excluded.day,"
            " qty=excluded.qty, vmin=excluded.vmin, vmax=excluded.vmax,"
            " source=excluded.source"
            " WHERE points.source LIKE ?",
            (metric, ts, day, qty, None, None,
             UPLOAD_SOURCE_PREFIX + device, UPLOAD_SOURCE_LIKE))
        return day, metric

    def _project_sleep_night(self, conn: sqlite3.Connection, device: str,
                             night_day: str) -> None:
        """Rebuild one night's row in the senses sleep table from this device's
        SleepAnalysis records (durations in hours, the HAE export unit).

        Recomputing from every upload_records row of that night - never adding
        a delta - keeps a replay or a duplicate upload from double counting.
        A night with no records is never called here, so a hub-written row for
        a night this store knows nothing about is left alone.
        """
        if not self._sleep:
            return
        buckets = {"in_bed": 0.0, "awake": 0.0, "core": 0.0, "deep": 0.0, "rem": 0.0}
        first: datetime | None = None
        last: datetime | None = None
        epoch = self._state(conn)[0]
        rows = conn.execute(
            "SELECT value_json, start_at, end_at FROM upload_records"
            " WHERE owner=? AND epoch=? AND device=? AND type=?",
            (OWNER_NAMESPACE, epoch, device, SLEEP_ANALYSIS_TYPE)).fetchall()
        for value_json, start_at, end_at in rows:
            start, end = parse_rfc3339(start_at), parse_rfc3339(end_at)
            if start is None or end is None:
                continue
            if end.astimezone(_SHANGHAI).date().isoformat() != night_day:
                continue
            stage = json.loads(value_json)
            if isinstance(stage, bool) or not isinstance(stage, int):
                continue
            bucket = _SLEEP_STAGE_OF.get(3 if stage == 1 else stage)
            if bucket is None:
                continue
            buckets[bucket] += (end - start).total_seconds() / 3600.0
            first = start if first is None or start < first else first
            last = end if last is None or end > last else last
        if first is None or last is None:
            return
        # 别覆盖别人的夜：sleep 表没有 source 列，靠标记表区分。已有行且标记不是我们
        # 写的（HAE / hub 写的），就地让开——否则一次手机上传会静默改写另一路的数据。
        owned = conn.execute(
            "SELECT 1 FROM upload_sleep_nights WHERE day=?", (night_day,)).fetchone()
        foreign = conn.execute(
            "SELECT 1 FROM sleep WHERE day=?", (night_day,)).fetchone()
        if foreign is not None and owned is None:
            return
        values = (round(buckets["core"], 4), round(buckets["deep"], 4),
                  round(buckets["rem"], 4), round(buckets["awake"], 4),
                  round(buckets["in_bed"], 4))
        conn.execute(
            "INSERT INTO sleep(day,sleep_start,sleep_end,total,deep,core,rem,awake,in_bed)"
            " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET"
            " sleep_start=excluded.sleep_start, sleep_end=excluded.sleep_end,"
            " total=excluded.total, deep=excluded.deep, core=excluded.core,"
            " rem=excluded.rem, awake=excluded.awake, in_bed=excluded.in_bed",
            (night_day,
             first.astimezone(_SHANGHAI).isoformat(timespec="seconds"),
             last.astimezone(_SHANGHAI).isoformat(timespec="seconds"),
             round(values[0] + values[1] + values[2], 4), values[1], values[0],
             values[2], values[3], values[4]))
        conn.execute(
            "INSERT INTO upload_sleep_nights(day,device,projected_at)"
            " VALUES(?,?,?) ON CONFLICT(day) DO UPDATE SET"
            " device=excluded.device, projected_at=excluded.projected_at",
            (night_day, device, _utc_s(datetime.now(timezone.utc))))

    def _recompute_daily(self, conn: sqlite3.Connection, day: str,
                         metric: str) -> None:
        """Rebuild the daily row of one (day, metric) from the points table,
        with the hub's aggregation semantics (hub_ingest.rebuild_daily /
        hub_lib.REGISTRY + AGG_SQL). Recomputing from points - instead of
        adding a delta - keeps a replay or duplicate from double-counting
        and keeps hub-written points in the same aggregate. A (day, metric)
        left with no points loses its daily row outright.
        """
        agg = _daily_agg_sql(metric)
        if agg is None:
            # hub keeps no daily row for this aggregation either (hr/sleep).
            return
        val, val_min, val_max, count = conn.execute(
            "SELECT %s, MIN(qty), MAX(qty), COUNT(*) FROM points"
            " WHERE metric=? AND day=?" % agg, (metric, day)).fetchone()
        if int(count) == 0:
            conn.execute("DELETE FROM daily WHERE day=? AND metric=?",
                         (day, metric))
            return
        conn.execute(
            "INSERT INTO daily(day,metric,val,val_min,val_max,n)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(day,metric) DO UPDATE SET"
            " val=excluded.val, val_min=excluded.val_min,"
            " val_max=excluded.val_max, n=excluded.n",
            (day, metric, val, val_min, val_max, int(count)))

    def _projected_residual(self, conn: sqlite3.Connection) -> int:
        """watch-upload points still present (must be zero after a deletion)."""
        if not self._fused:
            return 0
        return int(conn.execute(
            "SELECT COUNT(*) FROM points WHERE source LIKE ?",
            (UPLOAD_SOURCE_LIKE,)).fetchone()[0])

    def _state(self, conn: sqlite3.Connection) -> tuple[int, str, int, str]:
        row = conn.execute(
            "SELECT epoch, collection_not_before, ingest_paused, deletion_state"
            " FROM upload_owner_state WHERE id=1").fetchone()
        return int(row[0]), str(row[1]), int(row[2]), str(row[3])

    def _cursor_row(self, conn: sqlite3.Connection, device: str) -> tuple[int, str, str | None, str | None, str | None] | None:
        return conn.execute(
            "SELECT epoch, server_seq, last_client_cursor, last_batch_id,"
            " last_accepted_at FROM upload_device_cursor WHERE device=?", (device,)).fetchone()

    def _server_cursor(self, row: tuple | None) -> str:
        if row is None or row[1] == 0:
            return ""
        return "c-%012d" % int(row[1])

    # -- read routes -----------------------------------------------------

    def sync_status(self, device: str) -> dict[str, Any]:
        """CLIENT_REPLY_20261111 §2.1: per-device counters, epoch and limits."""
        try:
            with self._lock:
                conn = self._connect()
                # One explicit read transaction: epoch, cursor and counts come
                # from the same snapshot, so another connection cannot commit a
                # delete or upload between them and hand back an old epoch with
                # new counters.
                conn.execute("BEGIN DEFERRED")
                try:
                    epoch, cnb, paused, deletion_state = self._state(conn)
                    row = self._cursor_row(conn, device)
                    if row is not None and row[0] != epoch:
                        row = None  # stale cursor from a vanished epoch
                    accepted = int(conn.execute(
                        "SELECT COUNT(*) FROM upload_records WHERE owner=? AND epoch=? AND device=?",
                        (OWNER_NAMESPACE, epoch, device)).fetchone()[0])
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
        except HealthError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise _unavailable() from None
        return {
            "schema_version": SCHEMA_VERSION,
            "enabled": True,  # reaching this route means the switch is on
            "data_epoch": epoch,
            "collection_not_before": cnb,
            "server_cursor": self._server_cursor(row),
            "last_client_cursor": row[2] if row else None,
            "last_batch_id": row[3] if row else None,
            "last_accepted_at": row[4] if row else None,
            "accepted_records": accepted,
            "pending_batches": 0,
            "deletion_state": deletion_state,
            "ingest_paused": bool(paused),
            "supported_types_version": SUPPORTED_TYPES_VERSION,
            # S1 / 2026-11-25: 客户端据此得知「补传下限能往下调」。老客户端忽略
            # 这两个新字段（客户端按名字解码，未知字段不作数），所以是纯增量。
            "collection_floor_adjustable": True,
            "backfill_hint": "采集下限可以往下调（只降不升），换手机或重装后更早的健康历史也能补传。",
            "limits": {"max_records": MAX_RECORDS,
                       "max_body_bytes": MAX_BODY_BYTES,
                       "max_client_cursor_bytes": MAX_CLIENT_CURSOR_BYTES},
        }

    def batch_receipt(self, device: str, batch_id: str) -> dict[str, Any] | None:
        try:
            with self._lock:
                conn = self._connect()
                row = conn.execute(
                    "SELECT receipt_json FROM upload_batches WHERE device=? AND batch_id=?",
                    (device, batch_id)).fetchone()
        except HealthError:
            raise
        except Exception:  # noqa: BLE001
            raise _unavailable() from None
        return json.loads(row[0]) if row else None

    def deletion_status(self, device: str, deletion_id: str) -> dict[str, Any] | None:
        """Deletion receipt for THIS device.

        The row is scoped to the device that opened the deletion, so another
        device holding a leaked deletion_id cannot read someone else's receipt.
        """
        try:
            with self._lock:
                conn = self._connect()
                row = conn.execute(
                    "SELECT owner, deletion_id, request_digest, state, counts_json,"
                    " created_at, completed_at, epoch_before, epoch_after"
                    " FROM upload_deletions WHERE owner=? AND deletion_id=? AND device=?",
                    (OWNER_NAMESPACE, deletion_id, device)).fetchone()
        except HealthError:
            raise
        except Exception:  # noqa: BLE001
            raise _unavailable() from None
        return self._deletion_receipt(row) if row else None

    # -- upload ----------------------------------------------------------

    def upload(self, device: str, device_kind: str, envelope: object) -> dict[str, Any]:
        """POST /v1/health/records; returns the (possibly replayed) receipt."""
        if not isinstance(envelope, dict):
            raise HealthError(400, "invalid_request")
        if "device_id" in envelope or "owner_id" in envelope:
            raise HealthError(409, "device_mismatch")
        if set(envelope) - ENVELOPE_FIELDS:
            raise HealthError(400, "invalid_request")
        version = envelope.get("schema_version")
        if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
            raise HealthError(409, "schema_version_unsupported")
        batch_id = envelope.get("batch_id")
        if not isinstance(batch_id, str) or UUID4_RE.fullmatch(batch_id) is None:
            raise HealthError(400, "invalid_request")
        epoch_claim = envelope.get("data_epoch")
        if isinstance(epoch_claim, bool) or not isinstance(epoch_claim, int):
            raise HealthError(400, "invalid_request")
        client_cursor = envelope.get("client_cursor")
        if client_cursor is not None:
            cursor_bytes = (_utf8_bytes(client_cursor)
                            if isinstance(client_cursor, str) else None)
            if cursor_bytes is None or len(cursor_bytes) > MAX_CLIENT_CURSOR_BYTES:
                raise HealthError(400, "invalid_request")
        base_cursor = envelope.get("base_server_cursor")
        if base_cursor is not None and not isinstance(base_cursor, str):
            raise HealthError(400, "invalid_request")
        if envelope.get("sent_at") is not None and parse_rfc3339(envelope.get("sent_at")) is None:
            raise HealthError(400, "invalid_request")
        resume = envelope.get("resume_after_deletion")
        if resume is not None and not isinstance(resume, bool):
            raise HealthError(400, "invalid_request")
        records = envelope.get("records")
        if not isinstance(records, list):
            raise HealthError(400, "invalid_request")
        if len(records) > MAX_RECORDS:
            raise HealthError(413, "too_many_records", headers=dict(LIMIT_HEADERS))
        digest = _sha256_hex(_canonical(
            {k: v for k, v in envelope.items() if k != "sent_at"}))

        try:
            with self._lock:
                conn = self._connect()
                self._begin_immediate(conn)
                try:
                    receipt = self._upload_txn(conn, device, device_kind, batch_id,
                                               digest, epoch_claim, base_cursor,
                                               client_cursor, resume, records)
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
                self._secure_files()
                return receipt
        except HealthError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise _unavailable() from None

    def _upload_txn(self, conn: sqlite3.Connection, device: str, device_kind: str,
                    batch_id: str, digest: str, epoch_claim: int,
                    base_cursor: str | None, client_cursor: str | None,
                    resume: object, records: list) -> dict[str, Any]:
        epoch, cnb, paused, _deletion_state = self._state(conn)
        if epoch_claim != epoch:
            raise HealthError(409, "data_epoch_mismatch")
        prior = conn.execute(
            "SELECT request_digest, receipt_json FROM upload_batches"
            " WHERE device=? AND epoch=? AND batch_id=?",
            (device, epoch, batch_id)).fetchone()
        if prior is not None:
            if prior[0] != digest:
                raise HealthError(409, "batch_conflict")
            # Same key + same fingerprint: the first receipt verbatim, with
            # only the replayed flag flipped (CLIENT_REPLY §2.2).
            receipt = json.loads(prior[1])
            receipt["replayed"] = True
            return receipt
        cursor_row = self._cursor_row(conn, device)
        if cursor_row is not None and cursor_row[0] != epoch:
            cursor_row = None
        if base_cursor is not None and base_cursor != self._server_cursor(cursor_row):
            # Body carries only error/code; the client refetches 2.1.
            raise HealthError(409, "cursor_conflict")
        resuming = False
        if paused:
            if device_kind == "phone" and resume is True:
                resuming = True
            else:
                raise HealthError(409, "ingest_paused")
        elif resume is True:
            # Unpaused and the flag is still set: stale client state.
            raise HealthError(400, "invalid_request")

        now = datetime.now(timezone.utc)
        cnb_dt = parse_rfc3339(cnb)
        if cnb_dt is None:
            raise _unavailable() from None
        accepted = 0
        duplicates = 0
        rejected: list[dict[str, Any]] = []
        seen: dict[str, str] = {}
        # (day, metric) pairs the projection touched, for the daily recompute.
        projected: set[tuple[str, str]] = set()
        # 这一批新受理的睡眠记录涉及的夜（上海日期），循环后统一重算。
        nights: set[str] = set()
        for index, record in enumerate(records):
            row, code = _validate_record(record, now, cnb_dt)
            if code is not None:
                rejected.append({"index": index, "code": code})
                continue
            rid = row["client_record_id"]
            content_digest = row["content_digest"]
            prior_digest = seen.get(rid)
            if prior_digest is None:
                # Dedupe is per device: a HealthKit sample belongs to the
                # device that recorded it, and a per-device key means another
                # device's ids can never be probed (no accepted-vs-duplicates
                # oracle) nor overwritten.
                existing = conn.execute(
                    "SELECT content_digest FROM upload_records"
                    " WHERE owner=? AND epoch=? AND device=? AND client_record_id=?",
                    (OWNER_NAMESPACE, epoch, device, rid)).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO upload_records (owner, epoch, device, client_record_id,"
                        " content_digest, type, kind, unit, value_json, start_at,"
                        " end_at, source_bundle, source_device_ref, metadata_digest,"
                        " batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (OWNER_NAMESPACE, epoch, device, rid, content_digest,
                         row["type"], row["kind"], row["unit"], row["value_json"],
                         row["start_at"], row["end_at"], row["source_bundle"],
                         row["source_device_ref"], row["metadata_digest"], batch_id))
                    accepted += 1
                    seen[rid] = content_digest
                    if self._fused and (
                            row["kind"] == "quantity" or row["type"] == STAND_HOUR_TYPE):
                        # Projection into the senses points table, in the
                        # very same transaction: a failure below rolls the
                        # whole batch back (never "accepted but not
                        # projected"). Stand-hour is a 0/1 category record
                        # and projects with that value as its quantity;
                        # workout records stay in upload_records only.
                        projected.add(self._project_point(conn, row, device))
                    if self._sleep and row["type"] == SLEEP_ANALYSIS_TYPE:
                        night = _night_of(row["end_at"])
                        if night:
                            nights.add(night)
                elif existing[0] == content_digest:
                    duplicates += 1
                    seen[rid] = content_digest
                else:
                    rejected.append({"index": index, "code": "record_conflict"})
            elif prior_digest == content_digest:
                duplicates += 1
            else:
                rejected.append({"index": index, "code": "record_conflict"})
        assert accepted + duplicates + len(rejected) == len(records)
        if projected:
            # Daily follows points, exactly like hub_ingest.rebuild_daily
            # derives daily from points per (day, metric) - so a replayed or
            # duplicate record never double-counts.
            for day, metric in sorted(projected):
                self._recompute_daily(conn, day, metric)
        for night in sorted(nights):
            # 同一夜的多条睡眠记录整夜重算一次（幂等，见 _project_sleep_night）。
            self._project_sleep_night(conn, device, night)

        seq = (int(cursor_row[1]) if cursor_row else 0) + 1
        server_cursor = "c-%012d" % seq
        accepted_at = _utc_s(now)
        conn.execute(
            "INSERT INTO upload_device_cursor (device, epoch, server_seq, last_client_cursor,"
            " last_batch_id, last_accepted_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(device) DO UPDATE SET epoch=excluded.epoch,"
            " server_seq=excluded.server_seq, last_client_cursor=excluded.last_client_cursor,"
            " last_batch_id=excluded.last_batch_id,"
            " last_accepted_at=excluded.last_accepted_at",
            (device, epoch, seq, client_cursor, batch_id, accepted_at))
        if resuming and accepted > 0:
            # The unpause is durable only together with a first accepted record
            # (contract §6); an all-rejected resume leaves the pause on.
            conn.execute("UPDATE upload_owner_state SET ingest_paused=0 WHERE id=1")
        receipt = {
            "schema_version": SCHEMA_VERSION,
            "batch_id": batch_id,
            "state": "committed",
            "replayed": False,
            "accepted": accepted,
            "duplicates": duplicates,
            "rejected": rejected,
            "accepted_at": accepted_at,
            "server_cursor": server_cursor,
            "data_epoch": epoch,
            "rule_state": "pending",
        }
        conn.execute(
            "INSERT INTO upload_batches (device, epoch, batch_id, request_digest,"
            " receipt_json, committed_at, client_cursor) VALUES (?,?,?,?,?,?,?)",
            (device, epoch, batch_id, digest,
             json.dumps(receipt, separators=(",", ":"), ensure_ascii=False),
             accepted_at, client_cursor))
        return receipt

    # -- deletion --------------------------------------------------------

    def request_deletion(self, device: str, body: object) -> tuple[dict[str, Any], bool]:
        """DELETE /v1/health/records; returns (receipt, is_new)."""
        if not isinstance(body, dict):
            raise HealthError(400, "invalid_request")
        if set(body) - DELETION_FIELDS:
            raise HealthError(400, "invalid_request")
        version = body.get("schema_version")
        if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
            raise HealthError(409, "schema_version_unsupported")
        deletion_id = body.get("deletion_id")
        if not isinstance(deletion_id, str) or UUID4_RE.fullmatch(deletion_id) is None:
            raise HealthError(400, "invalid_request")
        if body.get("scope") != "owner":
            raise HealthError(400, "invalid_request")
        expected = body.get("expected_data_epoch")
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise HealthError(400, "invalid_request")
        digest = _sha256_hex(_canonical(body))

        try:
            with self._lock:
                conn = self._connect()
                # The write lock is taken first and everything - the
                # deletion row, the epoch/pause/deletion_state checks, the
                # wipe and the new epoch - happens inside that one
                # transaction. A request whose checks passed on another
                # connection's older snapshot (a second store instance or
                # process; this object's lock serializes only itself) is
                # re-validated against the committed state before it may
                # delete anything, and the new epoch is computed from the
                # in-transaction value, never from a pre-lock read.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    action, row = self._deletion_txn(
                        conn, device, deletion_id, digest, expected)
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
                if action == "replay":
                    # Completed identical retry: the stored receipt verbatim.
                    return self._deletion_receipt(row), False
                # "retry" (unfinished identical key) and "new" both finish
                # through the verified checkpoint/VACUUM/recount completion.
                return self._complete(device, deletion_id), True
        except HealthError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise _unavailable() from None

    def _row_counts(self, conn: sqlite3.Connection) -> dict[str, int]:
        return {
            "records": int(conn.execute(
                "SELECT COUNT(*) FROM upload_records WHERE owner=?", (OWNER_NAMESPACE,)).fetchone()[0]),
            "batches": int(conn.execute("SELECT COUNT(*) FROM upload_batches").fetchone()[0]),
            "device_cursor": int(conn.execute("SELECT COUNT(*) FROM upload_device_cursor").fetchone()[0]),
        }

    def _delete_rows(self, conn: sqlite3.Connection) -> None:
        if self._fused:
            # The projection goes with the records: remove exactly the
            # watch-upload points, then recompute (or delete) the daily rows
            # of every (day, metric) they touched. Senses-owned points -
            # and daily rows derived from them - are untouched, because
            # _recompute_daily rebuilds from whatever points remain.
            affected = conn.execute(
                "SELECT DISTINCT day, metric FROM points"
                " WHERE source LIKE ?", (UPLOAD_SOURCE_LIKE,)).fetchall()
            conn.execute(
                "DELETE FROM points WHERE source LIKE ?", (UPLOAD_SOURCE_LIKE,))
            for day, metric in affected:
                self._recompute_daily(conn, str(day), str(metric))
            # A4 projected SleepAnalysis into the senses sleep table. The rows
            # carry no source, so remove exactly the nights recorded in
            # upload_sleep_nights: deleting the records but keeping their
            # derived sleep let health_analyzer still report a night Sir erased.
            nights = [str(row[0]) for row in conn.execute(
                "SELECT day FROM upload_sleep_nights").fetchall()]
            for night in nights:
                conn.execute("DELETE FROM sleep WHERE day=?", (night,))
            conn.execute("DELETE FROM upload_sleep_nights")
        conn.execute("DELETE FROM upload_records WHERE owner=?", (OWNER_NAMESPACE,))
        conn.execute("DELETE FROM upload_batches")
        conn.execute("DELETE FROM upload_device_cursor")

    def _deletion_txn(self, conn: sqlite3.Connection, device: str,
                      deletion_id: str, digest: str,
                      expected: int) -> tuple[str, tuple | None]:
        """Decide replay, retry or new deletion; runs inside BEGIN IMMEDIATE.

        Everything this needs - the stored deletion row, the owner_state
        epoch/pause/deletion_state, the row counts - is read under the
        write transaction the caller already holds, so no decision is made
        on state that another connection could have replaced since the
        request started.
        """
        # Scoped to the requesting device: a device that learns another
        # device's deletion_id cannot replay it into that device's receipt.
        row = conn.execute(
            "SELECT owner, deletion_id, request_digest, state, counts_json,"
            " created_at, completed_at, epoch_before, epoch_after"
            " FROM upload_deletions WHERE owner=? AND deletion_id=? AND device=?",
            (OWNER_NAMESPACE, deletion_id, device)).fetchone()
        if row is not None:
            if row[2] != digest:
                raise HealthError(409, "deletion_conflict")
            if row[3] == "completed":
                return "replay", row
            # Identical retry of an unfinished deletion: only while it is
            # still the owner's current deletion (epoch unchanged since it
            # bumped it, ingest still paused). Once a later deletion bumped
            # the epoch again or a resume lifted the pause, the key is
            # expired: 409 deletion_key_expired, never a second execution
            # (contract §6: "完成、失败恢复、恢复采集及后续新删除均
            # 不得复活或重新执行旧键").
            epoch, _cnb, paused, _state = self._state(conn)
            if (int(row[8]) != int(row[7]) + 1
                    or epoch != int(row[8]) or not paused):
                raise HealthError(409, "deletion_key_expired")
            # Re-execute the wipe of the still-current deletion and keep it
            # the active one; the completion runs after this transaction.
            self._delete_rows(conn)
            conn.execute(
                "UPDATE upload_owner_state SET ingest_paused=1,"
                " deletion_state='deleting' WHERE id=1")
            return "retry", row
        # New deletion key. The state was read under the write lock, so a
        # request that passed its epoch check on an older snapshot is
        # caught here, after the lock, before anything is deleted.
        epoch, _cnb, _paused, deletion_state = self._state(conn)
        if deletion_state == "deleting":
            raise HealthError(409, "deletion_in_progress")
        if expected != epoch:
            raise HealthError(409, "data_epoch_mismatch")
        deleted = self._row_counts(conn)
        self._delete_rows(conn)
        new_epoch = epoch + 1
        now = datetime.now(timezone.utc)
        new_cnb = _utc_ms(now)
        conn.execute(
            "UPDATE upload_owner_state SET epoch=?, collection_not_before=?,"
            " ingest_paused=1, deletion_state='deleting' WHERE id=1",
            (new_epoch, new_cnb))
        counts = {
            "deleted_counts": deleted,
            "remaining_counts": {"records": 0, "batches": 0,
                                 "device_cursor": 0},
            "collection_not_before": new_cnb,
        }
        conn.execute(
            "INSERT INTO upload_deletions (owner, device, deletion_id, request_digest,"
            " state, counts_json, created_at, completed_at,"
            " epoch_before, epoch_after) VALUES (?,?,?,?,'deleting',?,?"
            ",NULL,?,?)",
            (OWNER_NAMESPACE, device, deletion_id, digest,
             json.dumps(counts, separators=(",", ":")),
             _utc_s(now), epoch, new_epoch))
        return "new", None

    # Checkpoint retry policy: a blocked TRUNCATE checkpoint is expected to
    # clear within a few short attempts, not to hold the request for the
    # full 15 s write timeout.
    _CHECKPOINT_ATTEMPTS = 5
    _CHECKPOINT_BUSY_MS = 250

    def _checkpoint(self, conn: sqlite3.Connection) -> None:
        """wal_checkpoint(TRUNCATE) with its result row checked and retried.

        The pragma returns (busy, log, checkpointed) and does NOT raise when
        another connection blocks it: busy != 0 means the checkpoint was
        blocked (e.g. by a concurrent read) and log != checkpointed means it
        did not run to completion - in both cases the WAL was not truncated
        and the caller must not proceed as if it had been.
        https://sqlite.org/pragma.html#pragma_wal_checkpoint
        """
        try:
            saved = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        except sqlite3.Error:
            raise _unavailable() from None
        try:
            conn.execute("PRAGMA busy_timeout=%d" % self._CHECKPOINT_BUSY_MS)
            for attempt in range(self._CHECKPOINT_ATTEMPTS):
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                busy, log, checkpointed = int(row[0]), int(row[1]), int(row[2])
                if busy == 0 and log == checkpointed:
                    return
                time.sleep(0.05 * (attempt + 1))
        finally:
            try:
                conn.execute("PRAGMA busy_timeout=%d" % saved)
            except sqlite3.Error:
                pass
        raise HealthError(503, "delete_incomplete", retry_after=RETRY_AFTER_SECONDS)

    def _complete(self, device: str, deletion_id: str) -> dict[str, Any]:
        """Verified checkpoints around VACUUM, then a from-scratch reopen and
        recount, before the deletion may be marked completed.

        VACUUM's rewrite lives in the WAL: without a checkpoint that runs
        afterwards, the main database file keeps the pre-VACUUM pages. And
        logical zero counts on the live connection are not proof the files
        are empty, so the connection is closed and the database reopened
        from the files before the final count (contract §6: verifiable
        physical deletion).
        """
        conn = self._connect()
        try:
            try:
                self._checkpoint(conn)
                conn.execute("VACUUM")
                self._checkpoint(conn)
            except HealthError:
                self._mark(conn, deletion_id, "failed")
                raise
            except sqlite3.Error:
                self._mark(conn, deletion_id, "failed")
                raise HealthError(503, "delete_incomplete",
                                  retry_after=RETRY_AFTER_SECONDS) from None
        except HealthError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise HealthError(503, "delete_incomplete",
                              retry_after=RETRY_AFTER_SECONDS) from None
        # Reopen from the files before believing any count: the live
        # connection's view is not evidence about what is on disk.
        self._discard(conn)
        self._conn = None
        try:
            conn = self._connect()
            remaining = self._row_counts(conn)
            if any(remaining.values()) or self._projected_residual(conn):
                self._mark(conn, deletion_id, "failed")
                raise HealthError(503, "delete_incomplete",
                                  retry_after=RETRY_AFTER_SECONDS)
            completed_at = _utc_s(datetime.now(timezone.utc))
            self._mark(conn, deletion_id, "completed", completed_at)
        except HealthError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise HealthError(503, "delete_incomplete",
                              retry_after=RETRY_AFTER_SECONDS) from None
        self._secure_files()
        row = conn.execute(
            "SELECT owner, deletion_id, request_digest, state, counts_json,"
            " created_at, completed_at, epoch_before, epoch_after"
            " FROM upload_deletions WHERE owner=? AND deletion_id=? AND device=?",
            (OWNER_NAMESPACE, deletion_id, device)).fetchone()
        return self._deletion_receipt(row)

    def _mark(self, conn: sqlite3.Connection, deletion_id: str, state: str,
              completed_at: str | None = None) -> None:
        """Record a deletion outcome; global state only while still current.

        The deletions row is this deletion's own record, but
        owner_state.deletion_state is global for the owner. It may only be
        rewritten while this deletion is still the current one - its
        epoch_after is still the live epoch. A completion that lost that
        race (a newer deletion has since bumped the epoch) is refused with
        409 deletion_key_expired and marks nothing: an old key must never
        flip a newer deletion's state to completed, and a newer deletion
        mid-flight must survive an old completion landing on it
        (contract §6: "完成、失败恢复、恢复采集及后续新删除均不得复活或
        重新执行旧键").
        """
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT epoch_after FROM upload_deletions WHERE owner=?"
                    " AND deletion_id=?",
                    (OWNER_NAMESPACE, deletion_id)).fetchone()
                if row is None:
                    raise _unavailable() from None
                epoch, _cnb, paused, deletion_state = self._state(conn)
                # "Current" means: this deletion is the one that bumped the
                # epoch, ingest is still paused for it, and the owner's deletion
                # state still belongs to it. A client that already resumed
                # uploads means another instance finished this key first.
                current = (int(row[0]) == epoch and paused
                           and deletion_state in ("deleting", "deleted"))
                if state == "completed" and not current:
                    raise HealthError(409, "deletion_key_expired")
                conn.execute(
                    "UPDATE upload_deletions SET state=?, completed_at=?"
                    " WHERE owner=? AND deletion_id=?",
                    (state, completed_at, OWNER_NAMESPACE, deletion_id))
                if current:
                    conn.execute(
                        "UPDATE upload_owner_state SET deletion_state=? WHERE id=1",
                        (state,))
                conn.execute("COMMIT")
            except BaseException:
                self._rollback(conn)
                raise
        except sqlite3.Error:
            raise _unavailable() from None

    def _deletion_receipt(self, row: tuple) -> dict[str, Any]:
        counts = json.loads(row[4])
        return {
            "schema_version": SCHEMA_VERSION,
            "deletion_id": row[1],
            "state": row[3],
            "deleted_counts": counts["deleted_counts"],
            "remaining_counts": counts["remaining_counts"],
            "completed_at": row[6],
            "collection_not_before": counts["collection_not_before"],
            "data_epoch": int(row[8]),
            "ingest_paused": True,
            "external_delivered_notice_retraction": False,
        }

    # -- collection floor (S1 / 2026-11-25) ------------------------------

    def lower_collection_not_before(self, *, before: str, reason: str,
                                    actor: str) -> dict[str, Any]:
        """把采集下限往下调一格；契约与理由见模块级 lower_collection_not_before。

        写入沿用本模块既有写法：进程内一把锁 + BEGIN IMMEDIATE，旧值、判断、
        UPDATE 与审计行都在同一个写事务里完成，所以并发调用只会串行成功一次，
        下限单调不增、epoch 只在真下调时 +1。
        """
        note_actor = _floor_note(actor, "actor")
        note_reason = _floor_note(reason, "reason")
        new_dt = parse_rfc3339(before)
        if new_dt is None:
            raise HealthError(
                400, "invalid_request",
                message="before 必须是带时区的 RFC3339 时间，例如 2026-01-01T00:00:00Z")
        try:
            with self._lock:
                conn = self._connect()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    # 旧版本建的库里未必有这张审计表：同一事务里补建，让「改了
                    # 但没记账」不可能发生（审计行与 UPDATE 一起提交或一起回滚）。
                    conn.execute(_OWNER_STATE_AUDIT_DDL)
                    # 旧值在写锁内读：另一个连接/进程在这之前提交的下调不会被
                    # 这次调用覆盖回去（epoch 也从事务内的值算）。
                    epoch, old_iso, _paused, _deletion_state = self._state(conn)
                    old_dt = parse_rfc3339(old_iso)
                    if old_dt is None:
                        # 库里的下限不是合法时间：不猜、不覆盖，按不可用处理。
                        raise _unavailable()
                    now = datetime.now(timezone.utc)
                    # 未来时刻先判：它同时 >= 旧值，若后判就会被当成「没变化」
                    # 静悄悄放过。
                    if new_dt > now:
                        raise HealthError(
                            400, "collection_floor_in_future",
                            message="新的采集下限是未来时间，只能把补传下限调到过去")
                    changed = new_dt < old_dt
                    new_iso = old_iso
                    new_epoch = epoch
                    if changed:
                        new_iso = _utc_ms(new_dt)
                        new_epoch = epoch + 1
                        conn.execute(
                            "UPDATE upload_owner_state SET epoch=?,"
                            " collection_not_before=? WHERE id=1",
                            (new_epoch, new_iso))
                        conn.execute(
                            "INSERT INTO owner_state_audit (at, actor, reason,"
                            " \"before\", \"old\", \"new\", epoch_before, epoch_after)"
                            " VALUES (?,?,?,?,?,?,?,?)",
                            (_utc_s(now), note_actor, note_reason, new_iso,
                             old_iso, new_iso, epoch, new_epoch))
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
                if changed:
                    # 与 upload() 同一口径：提交后、还握着锁时收紧文件权限。
                    self._secure_files()
        except HealthError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise _unavailable() from None
        return {"changed": changed, "collection_not_before": new_iso,
                "data_epoch": new_epoch}


# --------------------------------------- collection floor adjust (S1/2026-11-25)

# actor / reason 的上限（UTF-8 字节）：审计行是给自己人看的一句话，不是正文。
MAX_FLOOR_NOTE_BYTES = 200


def _floor_note(text: object, field: str) -> str:
    """审计用过的一句话：非空、可编码、长度有限，否则中文报错回 400。"""
    if not isinstance(text, str) or not text.strip():
        raise HealthError(
            400, "invalid_request",
            message="%s 必须是非空字符串：审计要知道是谁、为什么改了采集下限" % field)
    encoded = _utf8_bytes(text)
    if encoded is None or len(encoded) > MAX_FLOOR_NOTE_BYTES:
        raise HealthError(
            400, "invalid_request",
            message="%s 不合法：必须是可编码的普通文字，且不超过 %d 字节"
                    % (field, MAX_FLOOR_NOTE_BYTES))
    return text


def _store_for_root(root: object) -> HealthUpload:
    """把 root 解析成一个 HealthUpload。

    root 可以是已经建好的 HealthUpload（直接用它，共用那把锁）、数据库路径，
    或者网关的状态目录（按网关的布局拼 <root>/health/health_upload.sqlite3）。
    数据库路径随后仍走 resolve_db_path()，环境变量覆盖的口径与本模块一致。
    """
    if isinstance(root, HealthUpload):
        return root
    if not isinstance(root, (str, os.PathLike)):
        raise HealthError(
            400, "invalid_request",
            message="root 必须是 HealthUpload 实例、数据库路径或状态目录")
    path = Path(root)
    if path.is_dir():
        path = path / "health" / "health_upload.sqlite3"
    return HealthUpload(path)


def lower_collection_not_before(root: object, *, before: str, reason: str,
                                actor: str) -> dict[str, Any]:
    """把采集下限 collection_not_before 往下调，让更早的历史也能补传。

    S1 / 2026-11-25

    背景：upload() 对每条记录做 `start < collection_not_before ->
    before_collection_epoch`，而这条下限在首次建库时就钉死在「当时」，于是换
    手机、重装、卸载后再装回来的人，想补更早的历史永远补不进来（生产上 sleep
    表 0 行、历史缺失的真因之一）。本函数只做**下调**：

    * before 是带时区的 RFC3339 时刻，且必须是过去（未来时刻拒绝，错误码
      collection_floor_in_future - 下限不能落在还没发生的时间上）；
    * 只降不升：新值 >= 旧值时什么都不写，返回 changed=False（不涨 epoch、
      不写审计行）；
    * 下调、epoch+1、审计行在同一个 BEGIN IMMEDIATE 事务里（沿用本模块既有
      写法：进程内一把锁 + BEGIN IMMEDIATE），所以并发调用被串行化，下限单调
      不增、epoch 只在真改的时候加 1，绝不会多算；
    * epoch + 1 是给客户端对账用的：下限变了 data_epoch 就得变，客户端重新取
      sync-status 再补传。老客户端不受影响 - 它们顶多收到一次既有的 409
      data_epoch_mismatch，按既有约定重新对账后继续。

    审计落 owner_state_audit（同一数据库内，绝不写到 data/ 之外的路径）：
    {at, actor, reason, before, old, new} 外加 epoch_before/epoch_after；
    只降不升的请求不写审计行（没改就没什么可记的）。

    返回 {"changed": bool, "collection_not_before": <ISO8601 ...Z>,
          "data_epoch": <int>}。拒绝时抛 HealthError：code 用既有 ascii 词表
    （invalid_request / collection_floor_in_future / health_unavailable），
    message 是给人看的中文。
    """
    return _store_for_root(root).lower_collection_not_before(
        before=before, reason=reason, actor=actor)


def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "health_upload",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
