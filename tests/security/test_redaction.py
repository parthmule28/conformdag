from __future__ import annotations

import time

import pytest

from conformdag.security.redaction import (
    CREDENTIAL_NAME_MARKERS,
    credential_name_like,
    redact_credentials,
    redact_evidence,
)


@pytest.mark.parametrize(
    "name",
    [
        "password",
        "passwd",
        "token",
        "secret",
        "api_key",
        "api-key",
        "apikey",
        "credential",
        "PASSWORD",
        "db_password",
        "db-password",
        "auth_token",
        "clientSecret",
        "apiKey",
        "githubCredential",
    ],
)
def test_credential_name_like_detects_credential_identifier_components(name: str) -> None:
    assert credential_name_like(name)


@pytest.mark.parametrize(
    "name",
    ["secretary", "tokenizer", "passwordless", "credentials_counted"],
)
def test_credential_name_like_does_not_match_benign_words(name: str) -> None:
    assert not credential_name_like(name)


@pytest.mark.parametrize(
    "text,secret",
    [
        ("password=c15-test-password-value", "c15-test-password-value"),
        ("password = c15-test-password-value", "c15-test-password-value"),
        ("password: c15-test-password-value", "c15-test-password-value"),
        ("password='c15-test-password-value'", "c15-test-password-value"),
        ('password = "c15-test-password-value"', "c15-test-password-value"),
        ('"password": "c15-test-password-value"', "c15-test-password-value"),
        ("'token': 'c15-test-token-value'", "c15-test-token-value"),
        ("api_key=c15-test-api-key-value", "c15-test-api-key-value"),
        ("api-key: c15-test-api-key-value", "c15-test-api-key-value"),
        ("apikey = c15-test-api-key-value", "c15-test-api-key-value"),
        ("credential=c15-test-credential-value", "c15-test-credential-value"),
        ("clientSecret=c15-test-client-secret-value", "c15-test-client-secret-value"),
        ("auth_token=c15-test-auth-token-value", "c15-test-auth-token-value"),
        (
            "Authorization: Bearer c15-test-bearer-value",
            "c15-test-bearer-value",
        ),
        ("Bearer c15-test-bearer-value", "c15-test-bearer-value"),
        (
            "postgresql://user:c15-test-dsn-password@database/db",
            "c15-test-dsn-password",
        ),
        (
            "https://user:c15-test-url-password@example.test/path",
            "c15-test-url-password",
        ),
    ],
)
def test_redact_credentials_removes_supported_credential_values(text: str, secret: str) -> None:
    redacted = redact_credentials(text)

    assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_redact_credentials_handles_multiple_values_and_is_idempotent() -> None:
    text = (
        "password=c15-test-password-value; token='c15-test-token-value'; "
        "https://user:c15-test-url-password@example.test/path"
    )

    redacted = redact_credentials(text)

    assert "c15-test-password-value" not in redacted
    assert "c15-test-token-value" not in redacted
    assert "c15-test-url-password" not in redacted
    assert redact_credentials(redacted) == redacted


def test_redact_credentials_preserves_already_redacted_content() -> None:
    text = 'password="[REDACTED]" and token=[REDACTED]'

    assert redact_credentials(text) == text


@pytest.mark.parametrize(
    "text,secret",
    [
        ("password=[REDACTED]c15-test-unquoted-suffix", "c15-test-unquoted-suffix"),
        ('password="[REDACTED]c15-test-quoted-suffix"', "c15-test-quoted-suffix"),
    ],
)
def test_redact_credentials_does_not_trust_a_redaction_marker_prefix(text: str, secret: str) -> None:
    redacted = redact_credentials(text)

    assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_redact_credentials_finds_nested_assignment_in_noncredential_value() -> None:
    text = "owner='password=c15-test-password-value'"

    redacted = redact_credentials(text)

    assert redacted == "owner='password=[REDACTED]'"
    assert "c15-test-password-value" not in redacted
    assert "[REDACTED]" in redacted


def test_redact_evidence_redacts_quoted_value_before_truncating() -> None:
    text = 'password="c15-test-password-value"'
    max_chars = 19

    redacted = redact_evidence(text, max_chars=max_chars)

    assert redacted == redact_credentials(text)[:max_chars]
    assert "c15-test-password-value" not in redacted
    assert "c15-test-" not in redacted


@pytest.mark.parametrize(
    "text",
    [
        *("QUJD", "ab_", "ab-", "ab.", "a://", "a=", "a.b://", "http://a:b", "a=' b=\" ", "a : ", "a+"),
        *("password='\\\n", "password=(", "password: a |", "password ", "'password',", 'password=\\"', "--password "),
        *('password="""', "password=Bearer ", "password='a' ", "password]"),
    ],
)
def test_redaction_time_grows_with_the_length_of_the_text(text: str) -> None:
    long_text = text * (300_000 // len(text))
    started = time.perf_counter()

    redacted = redact_credentials(f"{long_text} password=c15-test-password-value")

    # About 0.1 s. Time that grows with the square of the length would make this many minutes.
    assert time.perf_counter() - started < 10
    assert "c15-test-password-value" not in redacted


@pytest.mark.parametrize(
    "text,expected",
    [
        ("9password=v", "9password=[REDACTED]"),
        ("'a'password=v", "'a'password=[REDACTED]"),
        ("'a'token'=v", "'a'token'=[REDACTED]"),
        ("a=password=v", "a=password=[REDACTED]"),
        ("password=token=v", "password=[REDACTED]"),
        ("password=,token=v", "password=,token=[REDACTED]"),
        ('password="a\\"b" token=\'c\'', "password=\"[REDACTED]\" token='[REDACTED]'"),
        ("token='a\nb'", "token='[REDACTED]'"),
        ("token='never closed\nx = 1", "token='[REDACTED]\nx = 1"),
        ("password=v if x else 'y'", "password=[REDACTED] if x else 'y'"),
        ('["password", \'token\', "user"]', '["password", \'token\', "user"]'),
        ("--password --user me", "--password --user me"),
        ("password: a, user = 'b'", "password: [REDACTED], user = 'b'"),
        ('password = \'v\'\n"""Doc."""', 'password = \'[REDACTED]\'\n"""Doc."""'),
        ("_a.http://u:p@h", "_a.http://u:[REDACTED]@h"),
        ("1+http://u:p@h http://v:q@h", "1+http://u:[REDACTED]@h http://v:[REDACTED]@h"),
        ("http://u:p@http://v:q@h", "http://u:[REDACTED]@http://v:[REDACTED]@h"),
    ],
)
def test_redaction_keeps_the_text_around_a_value(text: str, expected: str) -> None:
    assert redact_credentials(text) == expected


_VALUE = "c15-test-password-value"


@pytest.mark.parametrize(
    "text",
    [
        "password=b'{}'",
        'password=f"{}"',
        "password=Rb'''{}'''",
        'password = """{}"""',
        'password = """a "quoted" word\n{}"""',
        'password="a\\\n{}"',
        'password="a\\"{}"',
        'password="a" "{}"',
        'password = "a" + "{}"',
        'password = "a" \\\n    "{}"',
        'password = ("{}")',
        'password = (\n    "a"  # first part\n    "{}"\n)',
        '+password = (\n+    "a"\n+    "{}"\n+)',
        'password: str = "{}"',
        'password: str | None = "{}"',
        'password: Optional[str] = ("{}")',
        'password: "SecretStr" = SecretStr("{}")',
        'password=SecretStr(\n    "{}"\n)',
        'password=dict(a="{}")',
        'config["password"] = "{}"',
        "config[ 'db' ][ 'password' ] = '{}'",
        '{{"password": b"{}"}}',
        'if password == "{}":',
        'if password != "{}":',
        'if (password := "{}"):',
        'reader.option("password", "{}")',
        'setattr(connection, "password", "{}")',
        'curl -d "{{\\"password\\": \\"{}\\"}}"',
        "mysql --user me --password {} db",
        'mysql --db-password "{}"',
        "token: Bearer {}",
        "auth_token = Basic {}",
    ],
)
def test_a_value_is_redacted_in_every_form_a_dag_file_gives_it(text: str) -> None:
    redacted = redact_credentials(text.format(_VALUE))

    assert _VALUE not in redacted
    assert "[REDACTED]" in redacted
    assert redacted.count("\n") == text.count("\n") or "\\\n{" in text or "word\n" in text
    assert redact_credentials(redacted) == redacted


@pytest.mark.parametrize("marker", CREDENTIAL_NAME_MARKERS)
def test_every_marker_makes_a_credential_name(marker: str) -> None:
    first, *rest = marker.split("_")
    camel = first.capitalize() + "".join(part.capitalize() for part in rest)

    for name in (marker, marker.upper(), f"my{camel}", f"db-{marker}-2", f"service.{marker}"):
        assert credential_name_like(name), name
    assert not credential_name_like(f"x{marker}")
