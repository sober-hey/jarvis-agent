"""Company R2 fallback travels through signed receipt and existing ledger JSON."""

import pytest
import redteam_gate as rg
import redteam_pin
from test_ceo_integ_contracts import (
    redteam_on,
    available_planning_models,
    plan_two_steps,
    run_company_task,
    ScriptedReviewer,
)


def test_official_fallback_is_signed_and_recorded_in_company(redteam_on, monkeypatch):
    class OutageReviewer(ScriptedReviewer):
        def __call__(self, **kwargs):
            if not self.calls:
                self.calls.append(f"{kwargs['provider']}/{kwargs['model']}")
                self.efforts.append(kwargs["effort"])
                raise rg.ReviewUnavailable("http_503")
            return super().__call__(**kwargs)

    reviewer = OutageReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    _, detail = run_company_task(redteam_on, plan_two_steps())
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert reviewer.calls == [
        f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}",
        f"{redteam_pin.FALLBACK_PROVIDER}/{redteam_pin.FALLBACK_MODEL}",
    ]
    assert reviewer.efforts == ["high", "high"]  # 主备都是所有者钉的 high
    receipt = detail["reviews"][0]
    assert receipt["reviewer_model"] == redteam_pin.FALLBACK_MODEL
    metadata = next(row for row in receipt["findings"] if "raw_verdict" in row)
    assert metadata["fallback_used"] is True
    assert metadata["fallback_reason"] == "http_503"
    assert metadata["reviewer_provider"] == redteam_pin.FALLBACK_PROVIDER
    assert metadata["effort"] == redteam_pin.FALLBACK_EFFORT
    assert metadata["attempts"][0]["unavailable"] == "http_503"
