"""D6: ``workers.max_parallel_tasks`` and ``workers.max_parallel_steps`` are split."""

from __future__ import annotations

import company_ledger


def test_tasks_reads_new_field():
    policy = {"workers": {"max_parallel_tasks": 2, "max_parallel_steps": 5}}
    assert company_ledger.max_parallel_tasks(policy) == 2
    assert company_ledger.max_parallel_steps(policy) == 5


def test_fallback_to_legacy():
    policy = {"workers": {"max_parallel": 4}}
    assert company_ledger.max_parallel_tasks(policy) == 4
    assert company_ledger.max_parallel_steps(policy) == 4
    assert company_ledger.max_parallel(policy) == 4


def test_clamp_1_to_8():
    policy = {"workers": {"max_parallel_tasks": 99, "max_parallel_steps": 0}}
    assert company_ledger.max_parallel_tasks(policy) == 8
    assert company_ledger.max_parallel_steps(policy) == 1


def test_defaults_without_workers():
    assert company_ledger.max_parallel_tasks({}) == 3
    assert company_ledger.max_parallel_steps({}) == 3
    # bool is not an int here: True must not silently mean 1
    assert company_ledger.max_parallel_tasks({"workers": {"max_parallel_tasks": True}}) == 3
