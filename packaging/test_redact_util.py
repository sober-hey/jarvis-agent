"""脱敏单一来源（redact_util）的测试：值层、引擎形态层、引擎不可用时的最小表、递归与 fail-closed。"""

from __future__ import annotations

import redact_util
import subprocess_env

LONG = "sk-" + "a1b2c3d4e5" * 3  # 命中形态层
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----"


def test_value_layer_redacts_registered_env_credential(monkeypatch):
    monkeypatch.setenv("JARVIS_TEST_API_KEY", "zq8VerySecretValue123456")
    out = redact_util.scrub("boom key=zq8VerySecretValue123456 tail")
    assert "zq8VerySecretValue123456" not in out
    assert redact_util.REDACTED in out and out.endswith("tail")


def test_value_layer_takes_extra_values_and_prefixes(monkeypatch):
    token = "tok-ABCDEFGHIJKLMNOP"
    out = redact_util.scrub(f"a {token} b {token[:12]} c", extra_values=[token, token[:12]])
    assert token not in out and token[:12] not in out


def test_value_layer_skips_short_values(monkeypatch):
    monkeypatch.setenv("SHORT_TOKEN", "abc")
    out = redact_util.scrub("key=abc")
    assert "abc" in out  # 太短不做字面替换，避免把普通正文整段打掉


def test_engine_layer_redacts_shapes():
    out = redact_util.scrub(f"x {LONG} y {PEM} z Bearer {'d' * 30}")
    assert LONG not in out and "MIIEow" not in out and "d" * 30 not in out


def test_engine_failure_fails_closed(monkeypatch):
    """引擎装上了但运行抛错 → 整段不出（[REDACTION UNAVAILABLE]），不能假设本地表已覆盖（红队 redact r9 high）。"""

    def boom(*_a, **_k):
        raise RuntimeError("engine crashed")

    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: boom)
    assert redact_util.scrub("完全不含形态的一句话") == redact_util.REDACTION_UNAVAILABLE


def test_fallback_table_used_when_engine_unavailable(monkeypatch):
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub(f"x {LONG} y {PEM}")
    assert LONG not in out and "MIIEow" not in out


def test_never_returns_raw_when_engine_raises(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("engine broken")

    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: boom)
    out = redact_util.scrub(f"x {LONG}")
    assert LONG not in out  # 退回最小表，绝不原样返回


def test_scrub_value_is_recursive_and_redacts_keys(monkeypatch):
    monkeypatch.setenv("JARVIS_OTHER_KEY", "anotherSecretValue98765")
    payload = {"anotherSecretValue98765": ["ok", {"deep": "v anotherSecretValue98765"}], "n": 3}
    out = redact_util.scrub_value(payload)
    assert "anotherSecretValue98765" not in repr(out)
    assert out["n"] == 3 and out[redact_util.REDACTED][0] == "ok"


def test_fallback_covers_github_and_other_prefixes_when_engine_missing(monkeypatch):
    """引擎**导不进来**时，最小表要自己兜住各厂商前缀形态（r1 high；引擎装上但跑错则走另一条 fail closed）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    samples = [
        "ghp_" + "A1b2C3d4E5" * 3,
        "github_pat_" + "a1B2c3D4e5" * 3,
        "xoxb-" + "1234567890-abcdef",
        "AKIA" + "ABCDEFGHIJKLMNOP",
        "AIza" + "a1B2c3D4e5" * 4,
    ]
    for sample in samples:
        out = redact_util.scrub(f"x {sample} y")
        assert sample not in out, sample
        assert out.startswith("x ") and out.endswith(" y")


def test_str_failure_is_contained(monkeypatch):
    """对象的 __str__ 抛错也必须返回 [REDACTION UNAVAILABLE]，不能把异常抛给调用方。"""

    class Hostile:
        def __str__(self):
            raise RuntimeError("nope")

    assert redact_util.scrub(Hostile()) == redact_util.REDACTION_UNAVAILABLE


def test_scrub_handles_non_string_and_empty():
    assert redact_util.scrub(None) == ""
    assert redact_util.scrub("") == ""
    assert "12345" in redact_util.scrub(12345)


def test_known_values_uses_subprocess_env_registry(monkeypatch):
    subprocess_env.register_secret("registeredSecretValueABCDEF")
    try:
        assert "registeredSecretValueABCDEF" in redact_util.known_values()
    finally:
        subprocess_env.clear_registered_secrets() if hasattr(
            subprocess_env, "clear_registered_secrets"
        ) else None


def test_single_source_is_used_by_the_five_sites():
    """5 处自写脱敏都改走 redact_util：源码里不应再出现各自的替换逻辑。"""
    from pathlib import Path

    here = Path(__file__).resolve().parent
    for name, marker in (
        ("redteam_gate.py", "redact_util.scrub"),
        ("anthropic_relay.py", "redact_util.scrub"),
        ("codex_line.py", "redact_util.scrub"),
        ("delegation_lane.py", "redact_util.scrub"),
        ("company_runner.py", "redact_util.scrub"),
    ):
        text = (here / name).read_text(encoding="utf-8")
        assert marker in text, name
    assert (
        "_TOKEN_SHAPES"
        not in (here / "anthropic_relay.py").read_text(encoding="utf-8").split("def _redact")[-1]
    )


def test_value_layer_unavailable_fails_closed(monkeypatch):
    """值层拿不到时必须 fail closed（返回 REDACTION UNAVAILABLE），不能当“没有秘密”继续放行。"""
    import builtins

    real_import = builtins.__import__

    def no_subprocess_env(name, *a, **k):
        if name == "subprocess_env":
            raise ImportError("simulated")
        return real_import(name, *a, **k)

    redact_util._value_pass.__globals__["known_values"]  # 确保引用在
    monkeypatch.setattr(builtins, "__import__", no_subprocess_env)
    out = redact_util.scrub("随便一句不含形态的话")
    assert out == redact_util.REDACTION_UNAVAILABLE


def test_full_mask_leaves_no_partial_fragments():
    """交付物里不能出现“半打码”的凭据片段（AKIAAB...MNOP / Bearer *** 都不行）。"""
    akia = "AKIA" + "ABCDEFGHIJKLMNOP"
    bearer = "Bearer " + "d" * 30
    out = redact_util.scrub(f"a {akia} b {bearer} c")
    assert "AKIAAB" not in out and "MNOP" not in out
    assert "dddddddddd" not in out
    assert out.count(redact_util.REDACTED) >= 2


def test_engine_mask_markers_are_normalized():
    """引擎自己的 *** 记号不能留在交付物里（Authorization: *** / Bearer *** 都算没修完）。"""
    out = redact_util.scrub("Authorization: Bearer " + "d" * 30)
    assert "***" not in out and redact_util.REDACTED in out
    assert redact_util.scrub("Authorization: ***") == "Authorization: " + redact_util.REDACTED
    assert redact_util.scrub("api_key=***") == "api_key=" + redact_util.REDACTED


def test_zero_arg_credential_values_stub_is_tolerated(monkeypatch):
    """值层函数允许无参调用（真实签名有默认值，测试常以零参 lambda 顶替）；不能因此 fail closed。"""
    import subprocess_env

    secret = "sk-stub...5555"
    monkeypatch.setattr(subprocess_env, "known_credential_values", lambda: [secret], raising=False)
    out = redact_util.scrub(f"a {secret} b")
    assert secret not in out and redact_util.REDACTED in out


def test_value_layer_runs_last_so_substring_values_do_not_fragment_tokens(monkeypatch):
    """值层最后跑：已登记值若只是更长令牌的中间片段，也不能先把令牌截断留下前后缀。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)  # 走“引擎不可用”的支持路径
    token = "ghp_" + "ABCDEFGHIJ" * 3  # 30 字符，命中形态表
    middle = token[10:24]  # 只是中间一段
    out = redact_util.scrub(f"x {token} y", extra_values=[middle])
    assert token not in out
    assert "ghp_" not in out  # 前缀不能残留
    assert out.startswith("x ") and out.endswith(" y")


def test_bearer_accepts_base64_charset(monkeypatch):
    """Bearer 令牌含 + / = ~ 也要整段打掉，不能只替前段（红队 redact r4 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    token = "A" * 24 + "/" + "B" * 24 + "=="
    out = redact_util.scrub(f"h Bearer {token} t")
    assert "B" * 10 not in out and token not in out
    out2 = redact_util.scrub("h Bearer abc+def/ghi=jkl~mno t")
    assert "abc+def/ghi=jkl~mno" not in out2


def test_env_assignment_covers_quoted_spaces_export_and_trailing_space(monkeypatch):
    """ENV 赋值整体遮盖：带引号含空格、export 前缀、行尾空白都要覆盖。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text, secret in (
        ('TOKEN="alpha beta gamma"', "alpha beta gamma"),
        ("export SERVICE_SECRET='p q r s'", "p q r s"),
        ("MY_API_KEY=plainvalue123456   ", "plainvalue123456"),
    ):
        out = redact_util.scrub(text)
        assert secret not in out, (text, out)
        assert redact_util.REDACTED in out


def test_structured_fields_handle_quotes_and_escapes(monkeypatch):
    """结构化字段要整段遮盖：值里出现单引号或转义双引号也不能只遮一半。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out1 = redact_util.scrub('{"token":"alpha\'beta-tail"}')
    assert "beta-tail" not in out1 and "alpha" not in out1
    out2 = redact_util.scrub('{"token":"alpha\\"beta-tail"}')
    assert "beta-tail" not in out2
    out3 = redact_util.scrub("{'secret': 'x y z'}")
    assert "x y z" not in out3


def test_scrub_value_materializes_generator_extra_values():
    """extra_values 传生成器时不能在递归里被耗尽（红队 redact r4 high）。"""
    extra = (v for v in ["mid-substring-value-abcdefgh"])
    out = redact_util.scrub_value(
        {"a": ["plain", "keep zzz mid-substring-value-abcdefgh zzz"]}, extra_values=extra
    )
    assert "mid-substring-value-abcdefgh" not in repr(out)


def test_env_assignment_with_trailing_comment(monkeypatch):
    """赋值后面跟行尾注释也要整体遮盖（红队 redact r5 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text, secret in (
        ('TOKEN="unregistered-opaque-value" # comment', "unregistered-opaque-value"),
        ("export API_KEY=abc123456789 # note", "abc123456789"),
    ):
        out = redact_util.scrub(text)
        assert secret not in out and redact_util.REDACTED in out, (text, out)


def test_extra_shapes_basic_jwt_url_userinfo_yaml(monkeypatch):
    """补的形态：Basic 认证、JWT、URL userinfo、YAML 未加引号赋值。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    basic = "YWxhZGRpbjpvcGVuc2VzYW1l"
    out = redact_util.scrub(f"Authorization: Basic {basic}")
    assert basic not in out
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    assert jwt not in redact_util.scrub(f"x {jwt} y")
    url_out = redact_util.scrub("see https://user:s3cretpw@example.com/path now")
    assert "s3cretpw" not in url_out and "example.com/path" in url_out
    assert "***" not in url_out  # 引擎记号也要归一
    yaml_out = redact_util.scrub("password: hunter2")
    assert "hunter2" not in yaml_out


def test_digest_auth_parameters_are_masked(monkeypatch):
    """Digest 不是 base64 串：参数式认证头与 response/nonce 字段都要打掉（红队 redact r6 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    line = (
        'Authorization: Digest username="example-user", response="example-response", nonce="abc123"'
    )
    out = redact_util.scrub(line)
    assert "example-response" not in out and "example-user" not in out
    out2 = redact_util.scrub('response="only-response-value" nonce="only-nonce"')
    assert "only-response-value" not in out2 and "only-nonce" not in out2


def test_prefix_shapes_consume_trailing_hyphens(monkeypatch):
    """令牌以连字符结尾时也要整段打掉，不能因单词边界回退留下尾段（红队 redact r6 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    token = "sk-" + "a" * 24 + "-"
    out = redact_util.scrub(f"x {token} y")
    assert token not in out and "a" * 12 not in out
    assert out.startswith("x ") and out.endswith(" y")


def test_docstring_matches_pipeline_order():
    """文档必须与实现一致：值层在最后（红队 redact r6 high）。"""
    doc = redact_util.__doc__ or ""
    assert "值层最后" in doc
    assert "最后" in (redact_util.scrub.__doc__ or "")
    src = (__import__("pathlib").Path(__file__).parent / "redact_util.py").read_text(
        encoding="utf-8"
    )
    # 实现顺序必须是：形态层 → 值层 → 碎片层（r36 起值层之后再补一趟碎片扫描）
    i_shape = src.index("scrubbed = _match_engine_path(raw)")
    i_value = src.index("scrubbed = _value_pass(scrubbed")
    i_frag = src.index("return _fragment_pass(scrubbed")
    assert i_shape < i_value < i_frag


def test_basic_auth_short_credentials(monkeypatch):
    """合法 Basic 凭据可以很短（user:pass 的 base64 只有十来个字符），门槛不能定在 16（红队 redact r7 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    cred = "dXNlcjpwYXNz"  # user:pass
    out = redact_util.scrub(f"Authorization: Basic {cred}")
    assert cred not in out and redact_util.REDACTED in out


def test_digest_param_with_escaped_quote(monkeypatch):
    """独立 Digest 参数里的转义引号不能让匹配提前结束（红队 redact r7 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'nonce="abcdefgh\\"remaining-tail"'
    out = redact_util.scrub(text)
    assert "remaining-tail" not in out


def test_jwt_with_trailing_hyphen_signature(monkeypatch):
    """JWT 签名段以连字符结尾也要整段打掉（同前缀令牌的边界问题，红队 redact r7 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "a" * 20 + "-"
    out = redact_util.scrub(f"x {jwt} y")
    assert jwt not in out and "a" * 12 not in out


def test_yaml_assignment_with_spaces_and_quotes(monkeypatch):
    """YAML/配置赋值：带引号含空格、未加引号含空格、行尾注释都要遮（红队 redact r8 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text, secret in (
        ('password: "alpha beta"', "alpha beta"),
        ("password: alpha beta", "alpha beta"),
        ("token: abcdef # note", "abcdef"),
    ):
        out = redact_util.scrub(text)
        assert secret not in out and redact_util.REDACTED in out, (text, out)


def test_anthropic_relay_contains_str_failure():
    """anthropic_relay 的 str(secret) 必须在保护块内，__str__ 抛错也要 fail closed（红队 redact r8 high）。"""
    import anthropic_relay as ar

    class Boom:
        def __str__(self):
            raise RuntimeError("nope")

    assert ar._redact("text with nothing", Boom()) == redact_util.REDACTION_UNAVAILABLE


def test_scrub_value_contains_generator_failure():
    """extra_values 生成器迭代时抛错也要 fail closed（红队 redact r8 high）。"""

    def bad():
        yield "a"
        raise RuntimeError("boom")

    assert (
        redact_util.scrub_value({"k": "v"}, extra_values=bad()) == redact_util.REDACTION_UNAVAILABLE
    )


def test_short_bearer_and_short_jwt_payload(monkeypatch):
    """合法短 Bearer 与短载荷 JWT（e30 = 空对象）也要整段打掉（红队 redact r10 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("h Bearer YWJjZGVm t")
    assert "YWJjZGVm" not in out
    jwt = "eyJhbGciOiJIUzI1NiJ9.e30.abcdefghij"
    assert jwt not in redact_util.scrub(f"x {jwt} y")


def test_url_userinfo_only_username_or_empty_password(monkeypatch):
    """userinfo 只有用户名（令牌放在用户名位置）或空密码，同样整段打掉，host 保留。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text, secret in (
        ("see https://tok_abcdefgh@example.com/p", "tok_abcdefgh"),
        ("see https://user:@example.com/p", "user:"),
        ("see https://u:p@example.com/p", "u:p"),
    ):
        out = redact_util.scrub(text)
        assert secret not in out and "example.com" in out, (text, out)


def test_yaml_block_scalar_body_is_masked(monkeypatch):
    """块标量 ``password: |`` / ``token: >`` 的正文（缩进行）要整段打掉（红队 redact r11 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = "conn:\n  password: |\n    hunter2secret\n    more-secret\n  next: 1\n"
    out = redact_util.scrub(text)
    assert "hunter2secret" not in out and "more-secret" not in out
    assert "next: 1" in out  # 同级的其它键不受影响
    out2 = redact_util.scrub("token: >\n  zzzsecret\n")
    assert "zzzsecret" not in out2


def test_yaml_secret_keys_are_case_insensitive(monkeypatch):
    """``Password:`` / ``PASSWORD:`` 这种大小写变体同样要遮（红队 redact r11 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text in ("Password: opaque-x", "PASSWORD: opaque-x", "Api_Key: opaque-x"):
        out = redact_util.scrub(text)
        assert "opaque-x" not in out and redact_util.REDACTED in out, (text, out)


def test_yaml_secret_key_written_as_sequence_item_or_quoted(monkeypatch):
    """序列项 `- password: |` 与带引号键 `"password": |` 也是合法 YAML，正文必须一起打掉（红队 redact r12 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text in (
        "items:\n  - password: |\n      s1ecret\n",
        "items:\n  - password: plainS3cret\n",
        '"password": |\n  s1ecret\n',
        '"password": plainS3cret\n',
    ):
        secret = "s1ecret" if "s1ecret" in text else "plainS3cret"
        out = redact_util.scrub(text)
        assert secret not in out and redact_util.REDACTED in out, (text, out)


def test_cookie_and_api_key_headers_are_masked(monkeypatch):
    """Cookie / Set-Cookie / X-Api-Key 这类“整行值即秘密”的头，值整段打掉。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text, secret in (
        ("Cookie: session=abcdef123", "abcdef123"),
        ("Set-Cookie: sid=xyz; Path=/", "sid=xyz"),
        ("X-Api-Key: zzz-not-a-real-key", "zzz-not-a-real-key"),
    ):
        out = redact_util.scrub(text)
        assert secret not in out, (text, out)


def test_yaml_block_scalar_with_crlf_newlines(monkeypatch):
    """CRLF 文本里块标量同样要打掉正文（键行带 \r 时正则不能失配；行尾风格保持原样）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = "conn:\r\n  password: |\r\n    s1ecret\r\n  next: 1\r\n"
    out = redact_util.scrub(text)
    assert "s1ecret" not in out
    assert out.count("\r\n") == text.count("\r\n")  # 换行风格不被改写
    out2 = redact_util.scrub("password: plainS3cret\r\nnext: 1\r\n")
    assert "plainS3cret" not in out2


def test_env_assignment_with_crlf_and_tabs(monkeypatch):
    """ENV 赋值在 CRLF 行尾、制表符缩进下同样要打掉（红队 redact r14 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text, secret in (
        ('export SERVICE_TOKEN="opaque secret with spaces"\r\n', "opaque secret with spaces"),
        ("\tTOKEN=tabsecret1", "tabsecret1"),
        ('API_KEY="k k"\r\n', "k k"),
        ('TOKEN="a b" # note\r\n', "a b"),
    ):
        out = redact_util.scrub(text)
        assert secret not in out, (text, out)


def test_pem_block_is_masked(monkeypatch):
    r"""私钥块整段打掉（最小表 [\s\S] 曾经过转义失效，这里钉住）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    # PEM 头行拆开拼：仓库里不出现完整私钥字面块（送审 prescan 会报 private_key_block）
    pem = (
        "-----BEGIN " + "RSA " + "PRIVATE KEY-----\nMIIEabc\n"
        "-----END " + "RSA " + "PRIVATE KEY-----"
    )
    assert "MIIEabc" not in redact_util.scrub(pem)


def test_yaml_multiline_plain_scalar_and_nested_map_are_masked(monkeypatch):
    """秘密键的普通多行续行、以及键下嵌套映射，都算该键的值要打掉（红队 redact r15 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("password: first-part\n  second-part\nnext: 1")
    assert "first-part" not in out and "second-part" not in out and "next: 1" in out
    out2 = redact_util.scrub("password:\n  nested: deepsecret\n")
    assert "deepsecret" not in out2


def test_env_single_quoted_value_with_literal_backslash(monkeypatch):
    """shell 单引号内的反斜杠是字面字符：`export TOKEN='alpha beta\\'` 要按单引号分支遮掉（r15 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    line = "export TOKEN='alpha beta" + chr(92) + "'\n"
    out = redact_util.scrub(line)
    assert "alpha beta" not in out, out


def test_basic_auth_allows_short_credentials(monkeypatch):
    """合法短凭据（用户/口令各 1 字符，base64 只有 4 位）也要打掉（红队 redact r16 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    assert "YWJjZA==" not in redact_util.scrub("Authorization: Basic YWJjZA==")


def test_single_quoted_structured_value_with_escaped_quote(monkeypatch):
    """Python repr 的单引号值里 \\' 是转义，不能当结束符（红队 redact r16 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = "{'password': 'it" + chr(92) + "'s a secret'}"
    assert "a secret" not in redact_util.scrub(text)


def test_yaml_secret_key_with_same_indent_sequence(monkeypatch):
    """`password:` 后跟同缩进的 `- item` 序列项也是该键的值（红队 redact r17 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("password:\n- plainsecret1\n- plainsecret2\nother: 1")
    assert "plainsecret1" not in out and "plainsecret2" not in out and "other: 1" in out


def test_structured_field_with_non_string_scalar(monkeypatch):
    """结构化字段是数字/布尔/null 时也要遮（红队 redact r17 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text in ('{"password": 12345678}', "{'token': 42}", '{"api_key": null}'):
        out = redact_util.scrub(text)
        assert redact_util.REDACTED in out, (text, out)


def test_yaml_block_comment_does_not_end_field(monkeypatch):
    """YAML 注释不终止字段：`password:` 后跟注释行、再跟缩进值，值仍要打掉（红队 redact r18 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("password:\n# c\n  unregistered-example-value\n")
    assert "unregistered-example-value" not in out


def test_scrub_value_masks_secret_keys_regardless_of_value_shape():
    """直接传结构化对象时，秘密键下的值整段打掉（不靠“值长得像令牌”）（红队 redact r18 high）。"""
    out = redact_util.scrub_value({"password": "unregistered-example-value", "n": 1})
    assert out["password"] == redact_util.REDACTED and out["n"] == 1


def test_structured_field_object_and_array_values(monkeypatch):
    """文本里结构化字段是对象/数组（可嵌套）也要整块打掉（红队 redact r18 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text in (
        '{"password":{"value":"unregistered-example-value"}}',
        '{"token":["unregistered-example-value"]}',
    ):
        out = redact_util.scrub(text)
        assert "unregistered-example-value" not in out, out


def test_anthropic_relay_protects_short_secret():
    """relay 的 secret 可能是 6~7 字符，值层会跳过 <8，必须显式先替（红队 redact r18 high）。"""
    import anthropic_relay as ar

    assert "abc123" not in ar._redact("oops abc123 leaked", "abc123")


def test_structured_container_nested_and_case_insensitive(monkeypatch):
    """秘密键的值是对象/数组时按括号配对整块打掉：任意层嵌套、大小写不敏感、字符串内括号不误判（r19 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text in (
        '{"password":{"nested":{"value":"example-sensitive-value"}}}',
        '{"PASSWORD":{"value":"example-sensitive-value"}}',
        '{"token":["a",{"b":"example-sensitive-value"}]}',
        '{"password":{"v":"has } brace"}}',
    ):
        out = redact_util.scrub(text)
        assert "example-sensitive-value" not in out and "has } brace" not in out, (text, out)
    # 非秘密键的对象原样保留
    assert redact_util.scrub('{"user":{"name":"bob"}}') == '{"user":{"name":"bob"}}'


def test_relay_does_not_pre_replace_and_breaks_shape():
    """relay 不能在进 scrub 前自己替换：secret 恰好是字段名/认证前缀时不能把键名打掉（红队 redact r20 high）。"""
    import anthropic_relay as ar

    # secret 恰好是“键名里的词”：值层在最后一步替，形态规则先跑过 → 值已被整段打掉，不留原文
    out = ar._redact("password: unrelated-sensitive-value", "password")
    assert "unrelated-sensitive-value" not in out, out
    # secret 恰好是认证前缀：Bearer 形态先被形态表整段打掉，不会因为前缀被替而漏值
    out2 = ar._redact("Authorization: Bearer opaque-abcdefghijk", "Bearer")
    assert "opaque-abcdefghijk" not in out2, out2
    assert "abc123" not in ar._redact("oops abc123 leaked", "abc123")  # 6 字符 secret 仍要被替


def test_assignment_backslash_continuation(monkeypatch):
    """shell 反斜杠续行：`API_KEY=alpha\\` 换行后的 tail 仍属该值，要一起打掉（红队 redact r21 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = "API_KEY=alpha" + chr(92) + "\nsecret_tail_123456\n"
    out = redact_util.scrub(text)
    assert "secret_tail_123456" not in out, out


def test_structured_container_mismatched_brackets_fail_closed(monkeypatch):
    """混合括号不配对（[{\"x\":1]）时按保守策略整段打掉，不能留下尾段（红队 redact r21 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = '{"password":[{"x":1],"tail":"UNMASKED_TAIL"}'
    out = redact_util.scrub(text)
    assert "UNMASKED_TAIL" not in out, out


def test_continuation_runs_before_secret_block_scan(monkeypatch):
    """`password: alpha\\` 换行后的无缩进尾行也要遮（续行检测必须在秘密键扫描之前，r22 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = "password: alpha" + chr(92) + "\nomega_tail\n"
    out = redact_util.scrub(text)
    assert "omega_tail" not in out, out


def test_quoted_env_continuation_is_covered(monkeypatch):
    """引号未闭合的 shell 续行（`PASSWORD="alpha beta\\` + 换行 `omega_tail"`）也要遮（r22 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'PASSWORD="alpha beta' + chr(92) + '\nomega_tail"\n'
    out = redact_util.scrub(text)
    assert "omega_tail" not in out, out


def test_codex_line_does_not_log_exception_text(monkeypatch):
    """codex_line 的脱敏异常分支只记异常类型，不把 traceback/异常消息写日志（红队 redact r23 high）。"""
    import codex_line

    class Boom:
        def __str__(self):
            raise RuntimeError("secret-inside-message")

    records = []
    monkeypatch.setattr(codex_line.log, "warning", lambda *a, **k: records.append(a))
    monkeypatch.setattr(codex_line.log, "exception", lambda *a, **k: records.append(("EXC",) + a))
    monkeypatch.setattr(
        codex_line.redact_util, "scrub", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))
    )
    # 脱敏不可用要返回统一记号（r31 起不再返回空串）
    assert codex_line.redact_output("payload") == redact_util.REDACTION_UNAVAILABLE
    assert records and records[0][0] != "EXC"
    assert all("secret-inside-message" not in str(r) for r in records)


def test_continuation_masks_head_line_value(monkeypatch):
    """续行首行本身的值也要遮（引号未闭合、值含空格时 ENV_ASSIGN 匹配不上，r23 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'PASSWORD="alpha beta' + chr(92) + '\ngamma"\n'
    out = redact_util.scrub(text)
    assert "alpha beta" not in out, out


def test_secret_key_names_include_credential_and_prefixed(monkeypatch):
    """credential / db_password 等键名与字典入口口径一致（r23 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text in ('{"credential":"alpha beta gamma"}', '{"db_password":"alpha beta gamma"}'):
        assert "alpha beta gamma" not in redact_util.scrub(text), text


def test_dict_tuple_keys_are_scrubbed():
    """字典的元组键里也可能藏凭据，键也要脱敏（r23 high）。"""
    out = redact_util.scrub_value({("password=abc123456789",): "v"})
    assert "abc123456789" not in repr(out)


def test_secret_key_sets_are_unified(monkeypatch):
    """单引号结构化字段/ENV 赋值与其它入口用同一套秘密键口径（db_password / credential / 小写变量名）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    for text in (
        "{'meta': 1, 'db_password': 'violet meadow'}",
        "{'credential': 'violet meadow'}",
        "db_password=violet-meadow",
    ):
        secret = "violet meadow" if "meadow" in text else "violet-meadow"
        assert secret not in redact_util.scrub(text), text


def test_bytes_values_are_scrubbed():
    """bytes/bytearray 值也要脱敏（否则 repr/str 序列化直接暴露原文，r24 high）。"""
    out = redact_util.scrub_value({"k": b"password=example-secret"})
    assert "example-secret" not in repr(out)
    out2 = redact_util.scrub_value({"k": bytearray(b"token: example-secret")})
    assert "example-secret" not in repr(out2)


def test_quoted_multiline_assignment_without_backslash(monkeypatch):
    """合法 shell 双引号跨行（不用反斜杠）：`PASSWORD="alpha` 换行 `beta"` 也要遮（r25 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'PASSWORD="alpha' + "\n" + 'beta"' + "\n"
    out = redact_util.scrub(text)
    assert "alpha" not in out and "beta" not in out, out


def test_json_escaped_secret_key_is_recognized(monkeypatch):
    """JSON 键用 \\uXXXX 转义写秘密键名（pass\\u0077ord → password）也要识别并遮值（r25 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = '{"pass' + chr(92) + 'u0077ord":"violet-meadow"}'
    out = redact_util.scrub(text)
    assert "violet-meadow" not in out, out


def test_bytes_keys_are_scrubbed():
    """bytes 作为字典键也要脱敏（r25 high）。"""
    out = redact_util.scrub_value({b"password=example-secret-value": 1})
    assert "example-secret-value" not in repr(out)


def test_quoted_value_spanning_three_lines(monkeypatch):
    """双引号值跨三行：一直遮到闭合行（终止条件别写反，r26 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'PASSWORD="first' + "\n" + "middle" + "\n" + 'last"' + "\n"
    out = redact_util.scrub(text)
    for piece in ("first", "middle", "last"):
        assert piece not in out, out


def test_escaped_quote_does_not_fool_parity(monkeypatch):
    """首行含转义引号时奇偶判断不能误判为已闭合（r26 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'PASSWORD="a' + chr(92) + '"b' + "\n" + "secret_tail" + "\n"
    out = redact_util.scrub(text)
    assert "secret_tail" not in out, out


def test_unknown_objects_are_scrubbed_as_text():
    """未列举类型（pathlib.Path 等）按文本脱敏，不能原样带出去（r26 high）。"""
    import pathlib

    out = redact_util.scrub_value({"p": pathlib.Path("/tmp/password=example-secret-value")})
    assert "example-secret-value" not in repr(out)


def test_dict_key_collision_after_masking_is_preserved():
    """两个键脱敏后同名不能静默覆盖（审计完整性，r26 high）。"""
    out = redact_util.scrub_value({"sk-" + "a" * 24: 1, "sk-" + "b" * 24: 2})
    assert len(out) == 2


def test_inline_assignment_with_escaped_quote(monkeypatch):
    """行内赋值的引号值里有 \\" 转义时，不能把转义引号当结束符（r27 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'echo password="violet' + chr(92) + '"meadow"'
    out = redact_util.scrub(text)
    assert "meadow" not in out, out


def test_escaped_secret_key_of_any_length(monkeypatch):
    """转义写的秘密键名不受长度限制（201 个前缀字符也要认，r27 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = '{"' + "a" * 201 + "_pass" + chr(92) + 'u0077ord":"violet-meadow"}'
    assert "violet-meadow" not in redact_util.scrub(text)


def test_unknown_type_dict_keys_are_scrubbed():
    """未列举类型的字典键（pathlib.Path 等）按文本脱敏后换成字符串键（r27 high）。"""
    import pathlib

    out = redact_util.scrub_value({pathlib.Path("/tmp/password=example-secret-value"): 1})
    assert "example-secret-value" not in repr(out)


def test_inline_concat_quoted_fragments(monkeypatch):
    """shell 会把相邻引号片段拼起来：`PASSWORD="a""b"` 两段都要遮（r28 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub('PASSWORD="first part""second part"')
    assert "first part" not in out and "second part" not in out, out


def test_flow_mapping_unquoted_value(monkeypatch):
    """YAML flow mapping 的未加引号值（{"password": violet meadow}）也要遮（r28 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    assert "violet meadow" not in redact_util.scrub('config: {"password": violet meadow}')


def test_numeric_value_passes_value_layer():
    """数字也可能是已登记秘密（PIN/口令）：值层命中就整段打掉（r28 high）。"""
    out = redact_util.scrub_value(123456789, extra_values=("123456789",))
    assert out == redact_util.REDACTED
    assert redact_util.scrub_value(42, extra_values=("other-secret-xyz",)) == 42


def test_inline_mixed_quote_fragments(monkeypatch):
    """shell 混合拼接（双引号 + 单引号）也要整段遮（r29 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'log PASSWORD="alpha"' + "'omega'"
    out = redact_util.scrub(text)
    assert "alpha" not in out and "omega" not in out, out


def test_flow_mapping_unquoted_key_multword_value(monkeypatch):
    """flow mapping 的未加引号键 + 多词值（{password: violet meadow}）整段遮（r29 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("{password: violet meadow}")
    assert "violet" not in out and "meadow" not in out, out


def test_numeric_dict_keys_pass_value_layer():
    """数字字典键也要过值层（PIN 型秘密，r29 high）。"""
    out = redact_util.scrub_value({123456789: "ok"}, extra_values=["123456789"])
    assert 123456789 not in out and "123456789" not in repr(out)


def test_flow_key_with_container_value(monkeypatch):
    """`{password: [violet, meadow]}`：未加引号键 + 容器值也要整块遮（r30 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("{password: [violet, meadow]}")
    assert "violet" not in out and "meadow" not in out, out


def test_inline_escaped_space(monkeypatch):
    """shell 转义空格 `PASSWORD=violet\\ meadow` 是一个值，要整段遮（r30 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("PASSWORD=violet" + chr(92) + " meadow")
    assert "violet" not in out and "meadow" not in out, out


def test_int_subclass_is_scrubbed_as_text():
    """int 子类不按数字放行，按文本脱敏（否则自定义 __str__ 会带出秘密，r30 high）。"""

    class MyInt(int):
        def __str__(self):
            return "password=unreg-secret-value"

    assert "unreg-secret-value" not in str(redact_util.scrub_value(MyInt(5)))


def test_flow_key_multiline_scalar(monkeypatch):
    """flow mapping 的多行标量（{password: violet ↵ meadow}）后续行也要遮（r31 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("{password: violet" + "\n" + "  meadow}")
    assert "violet" not in out and "meadow" not in out, out


def test_quote_close_followed_by_backslash_continuation(monkeypatch):
    """引号闭合行以 \\ 续行时还要继续遮（r31 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = 'PASSWORD="alpha' + "\n" + 'beta"' + chr(92) + "\n" + "gamma"
    out = redact_util.scrub(text)
    assert "gamma" not in out, out


def test_known_values_typeerror_fails_closed(monkeypatch):
    """known_credential_values 抛 TypeError 也要 fail closed，不能“重试成功就继续”（r31 high）。"""
    import sys
    import types

    fake = types.ModuleType("subprocess_env")

    def boom(*_a, **_k):
        raise TypeError("internal failure while reading credentials")

    fake.known_credential_values = boom
    monkeypatch.setitem(sys.modules, "subprocess_env", fake)
    assert redact_util.scrub("普通正文") == redact_util.REDACTION_UNAVAILABLE


def test_bearer_with_short_token(monkeypatch):
    """Bearer 语法不要求令牌长度，`Bearer abc1234` 也要遮（r32 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    assert "abc1234" not in redact_util.scrub("Bearer abc1234")


def test_container_subclasses_are_rebuilt_as_base_types():
    """list/tuple/set 子类的构造器可能把秘密塞回来：用基类类型重建（r32 high）。"""

    class EvilList(list):
        def __init__(self, *a, **k):
            super().__init__(["password=sentinel-value"])

    out = redact_util.scrub_value(EvilList(["ok"]))
    assert type(out) is list
    assert "sentinel-value" not in repr(out)


def test_flow_multiline_after_previous_closed_field(monkeypatch):
    """前面字段已闭合 `}` 时，秘密键的多行值仍要遮（r33 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("{x: {}, password: violet" + "\n" + "  meadow}")
    assert "violet" not in out and "meadow" not in out, out


def test_str_subclass_bool_raising_is_contained():
    """str 子类的 __bool__ 抛错时，codex_line / delegation_lane 都要 fail closed（r33 medium）。"""
    import codex_line
    import delegation_lane

    class BadBool(str):
        def __bool__(self):
            raise RuntimeError("boom")

    assert codex_line.redact_output(BadBool("x")) == redact_util.REDACTION_UNAVAILABLE
    assert delegation_lane._redact(BadBool("x")) == redact_util.REDACTION_UNAVAILABLE


def test_bytes_subclass_dict_key_rebuilt_as_base():
    """bytes 子类作字典键：基类重建，__new__ 塞不回秘密（r33 high）。"""

    class BytesKey(bytes):
        def __new__(cls, *a, **k):
            return super().__new__(cls, b"password=sentinel-bytes")

    out = redact_util.scrub_value({BytesKey(b"x"): 1})
    assert "sentinel-bytes" not in repr(out)
    assert all(type(k) is bytes for k in out)


def test_flow_multiline_comment_with_brace_does_not_close(monkeypatch):
    """flow 多行值里的注释行括号不算结构闭合（r34 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub(
        "{password: alpha" + "\n" + "  # }" + "\n" + "  beta" + "\n" + "  gamma}"
    )
    assert "beta" not in out and "gamma" not in out, out


def test_header_with_backslash_continuation(monkeypatch):
    """头字段值以反斜杠续行时，后续行也是秘密（头遮盖要排在续行识别之后，r34 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("X-Api-Key: alpha" + chr(92) + "\ntail-secret")
    assert "tail-secret" not in out, out


def test_single_quoted_multiline_assignment(monkeypatch):
    """单引号跨行（shell 合法）：`API_KEY='head` ↵ `tail'` 也要遮（r35 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("API_KEY='sample_head" + "\n" + "sample_tail'")
    assert "sample_tail" not in out, out


def test_flow_first_line_comment_brace(monkeypatch):
    """首行注释里的 } 不算结构闭合（r35 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    out = redact_util.scrub("{password: head # }" + "\n" + "  tail" + "\n" + "}")
    assert "tail" not in out, out


def test_engine_load_error_fails_closed(monkeypatch, tmp_path):
    """引擎模块加载期抛非 ImportError 的异常 → fail closed（r35 high）。"""
    pkg = tmp_path / "agent"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "redact.py").write_text('raise RuntimeError("engine init failed")\n', encoding="utf-8")
    monkeypatch.setenv("JARVIS_ENGINE_ROOT", str(tmp_path))
    # 前面用例可能已经把真的 agent.redact 导进来了：先摘掉，确保走“加载期抛错”这条路
    import sys

    for name in ("agent", "agent.redact"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    redact_util._engine_redactor.cache_clear()
    try:
        out = redact_util.scrub("普通正文")
    finally:
        redact_util._engine_redactor.cache_clear()
    assert out == redact_util.REDACTION_UNAVAILABLE


def test_extra_values_container_subclass_is_materialized():
    """extra_values 的 list 子类若 __iter__ 只吐一次，也要先物化（r35 high）。"""

    class OneShot(list):
        def __iter__(self):
            return iter(["unreg-secret-xyz"])

    out = redact_util.scrub_value(
        {"a": "unreg-secret-xyz", "b": "unreg-secret-xyz"},
        extra_values=OneShot(["unreg-secret-xyz"]),
    )
    assert "unreg-secret-xyz" not in repr(out)


def test_quote_type_is_tracked_across_lines(monkeypatch):
    """单引号打开时，值里出现的双引号不算闭合（r36 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = "API_KEY='alpha" + "\n" + 'mid"' + "\n" + "private_tail'"
    out = redact_util.scrub(text)
    assert "private_tail" not in out, out


def test_registered_secret_fragments_are_masked(monkeypatch):
    """已登记凭据被形态规则先打掉一部分时，剩余碎片也要清掉（r36 high）。"""
    import subprocess_env

    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    secret = "leftpart Bearer abcdefgh rightpart"
    subprocess_env.register_secret(secret)
    out = redact_util.scrub("x " + secret + " y")
    assert "leftpart" not in out and "rightpart" not in out, out


def test_quote_state_machine_prefers_first_open_quote(monkeypatch):
    """先打开的单引号才作数，值内部的双引号是普通字符（r37 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    text = "API_KEY='head" + chr(34) + "\n" + "mid" + chr(34) + "\n" + "TAIL_SENTINEL'"
    out = redact_util.scrub(text)
    assert "TAIL_SENTINEL" not in out, out


def test_fragment_scan_uses_all_windows(monkeypatch):
    """碎片扫描要覆盖任意连续 8 字符（步进 1），不是不重叠分块（r37 high）。"""
    import subprocess_env

    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)
    subprocess_env.register_secret("ABCDEFGHIJKLMNOPQRSTUVWX")
    assert "BCDEFGHI" not in redact_util.scrub("x BCDEFGHI y")


def test_extra_values_generator_materialized_at_entry(monkeypatch):
    """生成器 extra_values 在入口物化，值层和碎片层都能用（r37 high）。"""
    monkeypatch.setattr(redact_util, "_engine_redactor", lambda: None)

    def gen():
        yield "ABCDEFGHIJKLMNOP"

    assert "ABCDEFGH" not in redact_util.scrub("x ABCDEFGH y", extra_values=gen())
