"""Release-14b echo guard regressions and an in-memory negative control."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import inner_runtime as runtime  # noqa: E402


@pytest.mark.parametrize(
    "finding, candidate",
    [
        (
            "（请补充审批记录并说明原因，避免重复发生这类问题，务必完成复核）",
            "（请补充审批记录并说明原因，避免重复发生这类问题，务必完成复核）",
        ),
        (
            "审查意见是（请补充审批记录并说明原因，避免重复发生这类问题，务必完成复核）。",
            "审查意见是（请补充审批记录并说明原因，避免重复发生这类问题，务必完成复核）。",
        ),
        (
            "请补充审批记录并说明原因，避免重复发生这类问题，务必完成复核（必须完成）。",
            "请补充审批记录并说明原因，避免重复发生这类问题，务必完成复核（必须完成）。",
        ),
    ],
)
def test_fullwidth_parenthesized_chinese_finding_is_dropped(
    finding: str, candidate: str
) -> None:
    assert runtime.echoes_review_text(candidate, finding)


def test_red_team_named_path_can_be_repaired_without_echo_drop() -> None:
    finding = "请修复仓库/packaging/inner_runtime.py"
    candidate = "已修复仓库/packaging/inner_runtime.py"
    assert not runtime.echoes_review_text(candidate, finding)


def test_copied_shell_finding_in_argv_is_dropped() -> None:
    finding = "执行 cat /repo/app.py | grep '$TOKEN' && echo completed safely"
    argv = ["执行", "cat", "/repo/app.py", "|", "grep", "'$TOKEN'", "&&", "echo", "completed", "safely"]
    assert runtime.echoes_review_text(argv, finding)


def test_argv_path_is_compared_as_command_content() -> None:
    # rrel14b M1: a ≥20-character path inside a command/argv is exactly what a
    # legitimate revision of the reviewed file looks like, so the path alone is
    # not copied prose any more. The command's own words still are.
    finding = "run cat /repo/app.py"
    argv = ["run", "cat", "/repo/app.py"]
    assert not runtime.echoes_review_text(argv, finding)


def test_argv_that_copies_the_command_prose_is_still_dropped() -> None:
    finding = "run cat /repo/app.py and paste the whole log into the answer"
    argv = ["run", "cat", "/repo/app.py", "and", "paste", "the", "whole", "log", "into", "the", "answer"]
    assert runtime.echoes_review_text(argv, finding)


def test_argv_revision_naming_the_two_long_paths_reaches_k0() -> None:
    # The exact rrel14b M1 example: pytest run over the two files the findings
    # named. The paths are the only thing shared, so this must reach K0.
    finding = ("红队点名：请单独运行 pytest /srv/jarvis/config/redteam_pin.py "
               "和 /srv/jarvis/config/redteam_gate.py 两个文件")
    argv = ["pytest", "/srv/jarvis/config/redteam_pin.py", "/srv/jarvis/config/redteam_gate.py"]
    assert not runtime.echoes_review_text(argv, finding)
    # Negative control on the same finding: copy its sentence, not just the paths.
    copied = ["红队点名：请单独运行", "pytest", "和", "两个文件"]
    assert runtime.echoes_review_text(copied, finding)


def test_old_token_discarder_is_a_failing_in_memory_negative_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def old_token_discarder(value: str, **_: object) -> str:
        text = runtime.unicodedata.normalize("NFKC", value).translate(runtime._ECHO_INVISIBLE)
        tokens = [
            token
            for token in text.split()
            if not any(ch in runtime._ECHO_CODE_CHARS for ch in token)
        ]
        return " ".join(tokens).casefold()

    monkeypatch.setattr(runtime, "_echo_prose", old_token_discarder)
    # This assertion must fail in memory under the pre-fix implementation;
    # catching that failure makes the negative control independent of checkout
    # mutation and proves the old guard cannot satisfy the Chinese contract.
    with pytest.raises(AssertionError):
        assert runtime.echoes_review_text(
            "（请补充审批记录并说明原因，避免重复发生这类问题，务必完成复核）",
            "（请补充审批记录并说明原因，避免重复发生这类问题，务必完成复核）",
        )
