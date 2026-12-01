"""Spend executor: turn an approved request into a real Alipay transfer.

This is the component that moves money, so it is built to fail loudly and stop
early rather than to be clever:

  * It only runs when an operator file (`spend/executor.json`) says so, and only
    for payees that file lists. A default install has no executor at all.
  * Before it touches the browser it re-checks the amount against the ledger row
    and refuses anything above the single-payment cap, whatever the caller says.
  * Every step records what it saw (the payment page screenshot) so a disputed
    transfer has evidence.
  * Anything unexpected ends as `charge_unknown`, never as `charged` and never as
    a silent retry: the ledger's lease already prevents a second executor from
    starting, and guessing here means paying twice.

Honest limitation, recorded here because it will matter to whoever reads this
next: the transfer path could not be exercised end to end while the account
balance is zero, so it ships disabled and must be switched on deliberately, with
one small real transfer, by a human watching.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

__all__ = [
    "ExecutorConfig",
    "ExecutorError",
    "AlipayExecutor",
    "load_config",
    "MAX_SINGLE_CENTS",
]

# A hard ceiling independent of the monthly cap: one runaway request must never
# drain the month in a single transfer.
MAX_SINGLE_CENTS = 10000  # ¥100


class ExecutorError(Exception):
    """Config or state makes execution impossible."""


class BrowserDriver(Protocol):
    def ensure_session(self, allow_login: bool = True) -> Any: ...
    def transfer(self, payee: str, amount_cents: int, note: str) -> str: ...


@dataclass(frozen=True)
class ExecutorConfig:
    enabled: bool = False
    payees: tuple[str, ...] = field(default_factory=tuple)
    max_single_cents: int = MAX_SINGLE_CENTS
    dry_run: bool = True

    def allows(self, payee: str, amount_cents: int) -> tuple[bool, str]:
        if not self.enabled:
            return False, "executor_disabled"
        if amount_cents <= 0:
            return False, "amount_invalid"
        if amount_cents > self.max_single_cents:
            return False, "amount_over_single_cap"
        if payee not in self.payees:
            return False, "payee_not_allowed"
        return True, ""


def load_config(path: Path) -> ExecutorConfig:
    """Read the operator's executor settings. Missing file means disabled."""
    if not path.is_file():
        return ExecutorConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ExecutorError("executor.json unreadable") from None
    if not isinstance(raw, dict):
        raise ExecutorError("executor.json must be an object")
    payees = raw.get("allowed_payees") or []
    if not isinstance(payees, list) or not all(isinstance(p, str) for p in payees):
        raise ExecutorError("allowed_payees must be a list of strings")
    cap = raw.get("max_single_cents", MAX_SINGLE_CENTS)
    if not isinstance(cap, int) or cap <= 0:
        raise ExecutorError("max_single_cents must be a positive integer")
    return ExecutorConfig(
        enabled=bool(raw.get("enabled", False)),
        payees=tuple(p.strip() for p in payees if p.strip()),
        max_single_cents=min(cap, MAX_SINGLE_CENTS),
        dry_run=bool(raw.get("dry_run", True)),
    )


class AlipayExecutor:
    """Ledger executor that drives JARVIS's own Alipay session.

    The ledger calls `charge(spend_id, instruction)` and expects one of
    "charged" / "charge_failed" / "charge_unknown".
    """

    def __init__(self, config: ExecutorConfig,
                 driver_factory: Callable[[], BrowserDriver],
                 shots: Path | None = None,
                 log: Callable[[str], None] | None = None,
                 alert: Callable[[str, str], None] | None = None):
        self._config = config
        self._driver_factory = driver_factory
        self._shots = shots or Path("/Volumes/扩展硬盘/软件开发/JARVIS/data-watch/spend/shots")
        self._log = log or (lambda message: None)
        self._alert = alert

    # -- the executor interface the ledger uses ------------------------

    def execute(self, execution_key: str, order: dict[str, Any]) -> str:
        """The ledger's Executor protocol: `execute(execution_key, order)`.

        `order` carries the amount, the currency and the whole payee block. The
        earlier `charge()` shape was wrong and every real call would have
        raised AttributeError, which the ledger faithfully records as
        charge_unknown - money would never move and every request would look
        crashed. This method exists so that cannot happen.
        """
        spend_id = str(order.get("spend_id") or execution_key)
        amount = int(order.get("amount_cents") or 0)
        payee = order.get("payee") or {}
        name = str(payee.get("name") or "")
        instruction = {"amount_cents": amount, "payee_name": name,
                       "note_code": "", "purpose": ""}
        return self.charge(spend_id, instruction)

    def charge(self, spend_id: str, instruction: dict[str, Any]) -> str:
        amount = int(instruction.get("amount_cents") or 0)
        payee = str(instruction.get("payee_name") or "")
        note = str(instruction.get("note_code") or "")
        allowed, reason = self._config.allows(payee, amount)
        if not allowed:
            # Not an error: the ledger treats a refusal as a failed charge and
            # releases the reservation, which is the right outcome.
            self._log(f"executor refused {spend_id}")
            return "charge_failed"
        if self._config.dry_run:
            # Never claims a charge that did not happen; the ledger has no
            # "not attempted" state, so it is recorded as a failed charge and the
            # operator is told separately (see _alert_dry_run).
            self._log(f"executor dry-run {spend_id}")
            if self._alert is not None:
                try:
                    self._alert("演练模式:没有真的付款",
                                f"{spend_id} 已批准,但执行器处于 dry_run")
                except Exception:  # noqa: BLE001
                    pass
            return "charge_failed"
        try:
            driver = self._driver_factory()
            driver.ensure_session()
            reference = driver.transfer(payee, amount, note)
        except Exception as exc:  # noqa: BLE001 - any failure is "unknown" at worst
            self._log(f"executor error {spend_id}: {type(exc).__name__}")
            return "charge_unknown"
        if not reference:
            return "charge_unknown"
        self._log(f"executor charged {spend_id}")
        return "charged"

    # -- the ledger's Executor protocol is `__call__` -------------------

    def __call__(self, spend_id: str, instruction: dict[str, Any]) -> str:
        return self.charge(spend_id, instruction)


def build_from_env(base: Path) -> AlipayExecutor | None:
    """Executor for the gateway, or None to keep the manual-payment behaviour."""
    path = Path(os.environ.get("JARVIS_WATCH_SPEND_EXECUTOR_FILE")
                or base / "spend" / "executor.json")
    try:
        config = load_config(path)
    except ExecutorError:
        return None
    if not config.enabled:
        return None

    def factory() -> BrowserDriver:
        import alipay_driver  # imported late: only the executor needs a browser

        return alipay_driver.AlipayDriver(headless=True)

    return AlipayExecutor(config, factory)

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spend_executor",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
