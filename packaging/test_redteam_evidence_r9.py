"""R9 evidence formatting regressions; synthetic text, no models or production I/O."""
import json
import re
import unicodedata

import pytest
import redteam_gate as rg


FORMATTING_CASES = [
    pytest.param('通知，\n但该请求尚未审批。', '通知，但该请求尚未审批。', id='cjk-newline'),
    pytest.param('该请求\r\n尚未审批。', '该请求尚未审批。', id='cjk-crlf'),
    pytest.param('通知，\n但该请求尚未审批。', '通知， 但该请求尚未审批。', id='collapsed-newline'),
    pytest.param('通知，但该请求尚未审批。', '通知，\n但该请求尚未审批。', id='proof-newline'),
    pytest.param('the request\nneeds approval', 'the request needs approval', id='english-newline'),
    pytest.param('通知，\t 但该请求  尚未审批。', ' 通知， 但该请求\t尚未审批。 ', id='whitespace'),
    pytest.param('该请求“尚未审批”不能执行。', '该请求"尚未审批"不能执行。', id='double-quotes'),
    pytest.param('该请求"尚未审批"不能执行。', '该请求“尚未审批”不能执行。', id='double-quotes-reverse'),
    pytest.param('该请求‘尚未审批’不能执行。', "该请求'尚未审批'不能执行。", id='single-quotes'),
    pytest.param("该请求'尚未审批'不能执行。", '该请求‘尚未审批’不能执行。', id='single-quotes-reverse'),
    pytest.param('该请求＂尚未审批＂不能执行。', '该请求“尚未审批”不能执行。', id='fullwidth-quotes'),
    pytest.param('- 通知，\n- 但该请求尚未审批。', '通知， 但该请求尚未审批。', id='source-list-prefix'),
    pytest.param('通知，\n但该请求尚未审批。', '- 通知，\n- 但该请求尚未审批。', id='proof-list-prefix'),
    pytest.param('  - 通知，\n  - 但该请求“尚未审批”。', '通知，但该请求"尚未审批"。', id='combined-formatting'),
]


def assert_valid_evidence(source, proof):
    assert rg.evidence_grounded(proof, [source]), 'format-only quote must remain grounded'
    raw = json.dumps({'verdict': 'fail', 'severity': 'high', 'findings': [
        {'issue': '需要审批', 'evidence': proof, 'fix': '补审批'},
    ]}, ensure_ascii=False)
    result = rg.parse_judgement(raw, sources=[source])
    assert result['verdict'] == 'fail'
    assert 'evidence_invalid' not in result['findings'][0]
    assert result['findings'][0]['evidence'] == proof.strip()


@pytest.mark.parametrize('source,proof', FORMATTING_CASES)
def test_format_only_quotes_are_grounded(source, proof):
    assert_valid_evidence(source, proof)


@pytest.mark.parametrize('source,proof', [
    ('通知，\n但该请求尚未审批。', '通知，但该请求已经审批。'),
    ('该请求“尚未审批”不能执行。', '该请求"已经审批"不能执行。'),
    ('- 通知，\n- 但该请求尚未审批。', '通知，但该请求无需审批。'),
    ('the request needs approval', 'therequestneedsapproval'),
    ('通知， 但该请求尚未审批。', '通知，但该请求尚未审批。'),
    ('通知，\n但该请求尚未审批。', '通知但该请求尚未审批。'),
    ('该请求尚未- 审批不能执行。', '该请求尚未审批不能执行。'),
    ('该请求尚未审批不能执行。', '该请求尚未- 审批不能执行。'),
    ('该请求尚未审批不能执行。', '该请求尚未审批可以执行。'),
])
def test_changed_text_is_not_grounded(source, proof):
    assert not rg.evidence_grounded(proof, [source])
    raw = json.dumps({'verdict': 'fail', 'findings': [
        {'issue': '需要审批', 'evidence': proof, 'fix': '补审批'},
    ]}, ensure_ascii=False)
    result = rg.parse_judgement(raw, sources=[source])
    assert result['verdict'] == 'fail', 'format repair must not alter fail verdict'
    assert result['findings'][0]['evidence_invalid'] is True


def _legacy_evidence_grounded(proof, sources):
    """Exact pre-R9 matcher, restored in memory only for the negative control."""
    pairs = {'"': '"', "'": "'", '“': '”', '‘': '’', '`': '`', '「': '」', '『': '』'}

    def normalise(text):
        text = unicodedata.normalize('NFKC', text)
        text = text.replace('\u200b', '').replace('\ufeff', '')
        text = re.sub(r'\s+', ' ', text).strip()
        for _ in range(3):
            if len(text) < 2 or text[0] not in pairs or text[-1] != pairs[text[0]]:
                break
            text = text[1:-1].strip()
        return text

    needle = normalise(proof)
    if len(needle) < rg.MIN_EVIDENCE_QUOTE:
        return False
    haystack = '\n'.join(normalise(source) for source in sources if source)
    if not haystack:
        return False
    if needle in haystack:
        return True
    fragments = [fragment.strip() for fragment in re.split(r'(?:…+|\.{3,})', needle)
                 if len(fragment.strip()) >= rg.MIN_EVIDENCE_QUOTE]
    return bool(fragments) and all(fragment in haystack for fragment in fragments)


@pytest.mark.parametrize('source,proof', [
    ('通知，\n但该请求尚未审批。', '通知，但该请求尚未审批。'),
    ('该请求“尚未审批”不能执行。', '该请求"尚未审批"不能执行。'),
    ('该请求‘尚未审批’不能执行。', "该请求'尚未审批'不能执行。"),
    ('- 通知，\n- 但该请求尚未审批。', '通知， 但该请求尚未审批。'),
])
def test_old_matcher_turns_same_assertion_red(monkeypatch, source, proof):
    assert_valid_evidence(source, proof)
    monkeypatch.setattr(rg, 'evidence_grounded', _legacy_evidence_grounded)
    with pytest.raises(AssertionError, match='format-only quote must remain grounded'):
        assert_valid_evidence(source, proof)


def test_short_quotes_still_rejected():
    assert not rg.evidence_grounded('“审批”', ['该请求“审批”后执行。'])


def test_existing_ellipsis_requires_every_literal_fragment():
    source = '第一段“真实证据”；第二段\n尚未审批。'
    assert rg.evidence_grounded('第一段"真实证据"……第二段 尚未审批。', [source])
    assert not rg.evidence_grounded('第一段"真实证据"……第二段 已经审批。', [source])
