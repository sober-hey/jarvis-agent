"""Unit/integration tests must not use production reviewer credentials or egress."""

import os
import tempfile

import pytest
import review_io_guard as _guard

# Start before collection; never deactivate between fixtures. Child processes
# share the append-only ledger unless a guard self-test explicitly isolates it.
_log = os.environ.get("JARVIS_TEST_IO_LOG")
if not _log:
    _fd, _log = tempfile.mkstemp(prefix="review-io-", suffix=".jsonl")
    os.close(_fd)
_guard.install(_log)


@pytest.fixture(autouse=True)
def isolated_review_io(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", str(tmp_path / "receipt.key"))
    yield
    violations = _guard.violations()
    assert not violations, "forbidden test I/O: " + "; ".join(
        entry["reason"] for entry in violations
    )


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    # Run the final check after the other sessionfinish hooks, not just fixtures.
    yield
    # Session fixtures may release background threads after function teardown.
    # Also catches children that swallowed their audit-hook AssertionError.
    violations = _guard.violations()
    if violations:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter = session.config.pluginmanager.getplugin("terminalreporter")
        if reporter is not None:
            reporter.write_sep(
                "!",
                "forbidden test I/O: " + "; ".join(entry["reason"] for entry in violations),
                red=True,
            )
