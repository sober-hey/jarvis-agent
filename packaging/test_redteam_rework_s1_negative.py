"""In-memory negative controls: the real S1 assertions must reject both regressions."""
import inspect
import traceback

import pytest

import mind_governance
from test_redteam_rework_s1 import (
    test_invalid_receipt_never_relays_claims_or_findings as invalid_assertion,
    test_shadow_fail_production_shape_reaches_bounded_thought_context as forward_assertion,
)


def mutate(source):
    namespace = dict(mind_governance.__dict__)
    exec(compile(source, "<in-memory-k0-feedback-negative>", "exec"), namespace)
    return namespace["k0_feedback"]


def forwarding_removed(tmp_path, monkeypatch):
    source = inspect.getsource(mind_governance.k0_feedback)
    start = source.index('        redteam = payload.get("redteam")')
    end = source.index('        if payload.get("state") == "UNKNOWN":', start)
    monkeypatch.setattr(mind_governance, "k0_feedback", mutate(source[:start] + source[end:]))
    with pytest.raises(KeyError, match="redteam") as caught:
        forward_assertion(tmp_path)
    return "NEGATIVE forwarding removed -> " + "".join(traceback.format_exception(caught.value))


def receipt_gate_removed(tmp_path, monkeypatch):
    source = inspect.getsource(mind_governance.k0_feedback)
    guard = 'redteam.get("receipt_valid") is not True or redteam.get("trusted") is False'
    assert source.count(guard) == 1
    monkeypatch.setattr(mind_governance, "k0_feedback", mutate(source.replace(guard, "False")))
    with pytest.raises(AssertionError) as caught:
        invalid_assertion(tmp_path, False)
    return "NEGATIVE receipt_valid gate removed -> " + "".join(traceback.format_exception(caught.value))


def test_negative_forwarding(tmp_path, monkeypatch):
    print(forwarding_removed(tmp_path, monkeypatch))


def test_negative_receipt_gate(tmp_path, monkeypatch):
    print(receipt_gate_removed(tmp_path, monkeypatch))


# -------------------------------------------- rrtp8 guard negative controls


import inner_runtime  # noqa: E402 - negative controls below need the module handle

from test_redteam_rework_s1b import (  # noqa: E402
    ECHO_PROSE,
    test_belief_update_copying_the_findings_never_reaches_the_ledger as belief_case,
    test_next_round_is_told_why_a_request_was_dropped as feedback_case,
    test_obfuscated_echo_is_still_dropped as obfuscation_case,
    test_revision_of_the_path_the_review_named_is_queued as named_path_case,
)


def rrtp8_guard(params, text):
    """The guard as it shipped before this round: raw text, string params only.

    No path/identifier stripping (so a revision of the reviewed file is dropped),
    no container recursion, no NFKC/zero-width/case folding.
    """
    haystack = " ".join(text.split())
    for value in (params or {}).values():
        if not isinstance(value, str):
            continue
        needle = " ".join(value.split())
        for start in range(len(needle) - inner_runtime.UNTRUSTED_ECHO_CHARS + 1):
            if needle[start:start + inner_runtime.UNTRUSTED_ECHO_CHARS] in haystack:
                return True
    return False


def test_named_path_revision_negative(tmp_path, monkeypatch):
    """rrtp8 M1: the pre-fix comparison drops the very revision the review asked for."""
    monkeypatch.setattr(inner_runtime, "_echoes_review_text", rrtp8_guard)
    with pytest.raises(AssertionError) as caught:
        named_path_case(tmp_path)
    print("NEGATIVE M8: path-inclusive comparison is RED ->", caught.value)


@pytest.mark.parametrize(("label", "kind", "params"), [
    ("nested_argv", "sandbox.exec", {"argv": ["sh", "-c", ECHO_PROSE]}),
    ("zero_width", "workspace.write", {"path": "notes/s1b.txt", "content": ""}),
])
def test_obfuscated_echo_negative(tmp_path, monkeypatch, label, kind, params):
    """rrtp8 M2: containers and invisible padding walked straight past the old guard."""
    if label == "zero_width":
        text = ECHO_PROSE
        params = {"path": "notes/s1b.txt",
                  "content": "\u200b".join(text[i:i + 4] for i in range(0, len(text), 4))}
    monkeypatch.setattr(inner_runtime, "_echoes_review_text", rrtp8_guard)
    target = tmp_path / label
    target.mkdir()
    with pytest.raises(AssertionError) as caught:
        obfuscation_case(target, label, kind, params)
    print(f"NEGATIVE M9 {label}: bypass is RED ->", caught.value)


def test_belief_ledger_negative(tmp_path, monkeypatch):
    """rrtp8 M5: without the guard the copied finding lands in the belief ledger."""
    monkeypatch.setattr(inner_runtime, "drop_belief_echoes",
                        lambda updates, text: (updates, []))
    with pytest.raises(AssertionError) as caught:
        belief_case(tmp_path, monkeypatch)
    print("NEGATIVE M10: unguarded belief ledger is RED ->", caught.value)


def test_drop_feedback_negative(tmp_path, monkeypatch):
    """rrtp8 M1: a silent drop is never explained to the next round."""
    monkeypatch.setattr(inner_runtime.InnerLoop, "review_echo_drops", lambda self: [])
    with pytest.raises(AssertionError) as caught:
        feedback_case(tmp_path)
    print("NEGATIVE M11: silent drop is RED ->", caught.value)


if __name__ == "__main__":
    import json
    import tempfile
    from pathlib import Path
    from test_redteam_rework_s1 import seeded
    with tempfile.TemporaryDirectory() as root:
        root = Path(root)
        for name, probe in (("forward", forwarding_removed), ("receipt", receipt_gate_removed)):
            directory = root / name
            directory.mkdir()
            with pytest.MonkeyPatch.context() as patch:
                print(probe(directory, patch))
        directory = root / "render"
        directory.mkdir()
        context = seeded(directory).context()
        print("RENDERED_THOUGHT_CONTEXT")
        print(json.dumps({"k0_feedback": context["k0_feedback"],
                          "review_instruction": [line for line in context["instructions"].splitlines()
                                                 if "红队意见" in line]}, ensure_ascii=False, indent=2))
