"""Unit tests for secret redaction."""

from __future__ import annotations

from brain_wiki.redaction import redact_secrets


def test_redact_secrets_strips_tokens_keys_and_env_values() -> None:
    sample = "\n".join(
        [
            "Normal engineering prose should remain completely intact.",
            "Task reference task-2026-12-23-auth-refresh-fix must stay untouched.",
            "-----BEGIN RSA PRIVATE KEY-----",
            "MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7M",
            "-----END RSA PRIVATE KEY-----",
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "OPENAI_API_KEY=sk-proj-1234567890abcdefghijklmnop",
            "token=ghp_123456789012345678901234",
            "gkey=AIzaSyD1234567890123456789012",
            "slack_ref xoxb-1234567890-abcdef123456",
            "We finished the auth refactor and all unit tests passed.",
        ]
    )

    redacted, count = redact_secrets(sample)

    assert count >= 5
    assert "Normal engineering prose should remain completely intact." in redacted
    assert "task-2026-12-23-auth-refresh-fix" in redacted
    assert "We finished the auth refactor and all unit tests passed." in redacted
    assert "PRIVATE KEY" not in redacted
    assert "MIIEowIBAAKCAQEA" not in redacted
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted
    assert "Bearer [REDACTED]" in redacted
    assert "OPENAI_API_KEY=[REDACTED]" in redacted
    assert "sk-proj-1234567890abcdefghijklmnop" not in redacted
    assert "ghp_123456789012345678901234" not in redacted
    assert "AIzaSyD1234567890123456789012" not in redacted
    assert "xoxb-1234567890-abcdef123456" not in redacted
    assert "token=[REDACTED]" in redacted
    assert "gkey=[REDACTED]" in redacted


def test_redact_secrets_preserves_env_key_names_and_quotes() -> None:
    sample = "\n".join(
        [
            'DB_PASSWORD="supersecretpassword"',
            "APP_SECRET: 'my-very-secret-value'",
            "API_KEY = abcdefghijklmnop",
            "Direct Anthropic key: sk-ant-api03-1234567890abcdefghijklmnop",
        ]
    )

    redacted, count = redact_secrets(sample)

    assert count == 4
    assert 'DB_PASSWORD="[REDACTED]"' in redacted
    assert "APP_SECRET: '[REDACTED]'" in redacted
    assert "API_KEY = [REDACTED]" in redacted
    assert "sk-ant-api03-1234567890abcdefghijklmnop" not in redacted


def test_redact_secrets_is_idempotent_and_safe_on_clean_text() -> None:
    clean = "Refactored vault store with atomic os.replace writes and YAML frontmatter."
    redacted_clean, clean_count = redact_secrets(clean)
    assert redacted_clean == clean
    assert clean_count == 0

    dirty = "OPENAI_API_KEY=sk-proj-1234567890abcdefghijklmnop and token=ghp_123456789012345678901234"
    once, count_once = redact_secrets(dirty)
    twice, count_twice = redact_secrets(once)
    assert count_once == 2
    assert twice == once
    assert count_twice == 0


def test_redact_secrets_preserves_bearer_prose_and_redacts_real_tokens() -> None:
    prose = "Use Bearer authentication and Bearer token-based auth for API routes."
    redacted_prose, prose_count = redact_secrets(prose)
    assert redacted_prose == prose
    assert prose_count == 0

    more_prose = "Check Bearer authorization, Bearer credentials, and Bearer middleware."
    assert redact_secrets(more_prose) == (more_prose, 0)

    tokens = "\n".join(
        [
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "Header: Bearer abc123def456xyz",
        ]
    )
    redacted_tokens, token_count = redact_secrets(tokens)
    assert token_count == 2
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted_tokens
    assert "abc123def456xyz" not in redacted_tokens
    assert redacted_tokens == "Authorization: Bearer [REDACTED]\nHeader: Bearer [REDACTED]"


def test_redact_secrets_handles_truncated_pem_fine_grained_pat_hyphens_and_spaces() -> None:
    truncated_pem = "\n".join(
        [
            "Log prefix stays.",
            "-----BEGIN EC PRIVATE KEY-----",
            "MHcCAQEEIJ1234567890truncatedwithoutendfooter",
            "trailing-secret-fragment",
        ]
    )
    redacted_pem, pem_count = redact_secrets(truncated_pem)
    assert pem_count == 1
    assert "Log prefix stays." in redacted_pem
    assert "BEGIN EC PRIVATE KEY" not in redacted_pem
    assert "truncatedwithoutendfooter" not in redacted_pem
    assert "trailing-secret-fragment" not in redacted_pem
    assert redacted_pem.endswith("[REDACTED]")
    assert redact_secrets(redacted_pem) == (redacted_pem, 0)

    sample = "\n".join(
        [
            "pat=github_pat_11ABCDEFGH0123456789_abcdefghijklmnop",
            "x-api-key: my-hyphenated-key-value",
            "auth-token: supersecretvalue123",
            'client-secret="top secret value with spaces"',
            'MY_SECRET="my secret phrase"',
            "MY_SECRET='another secret phrase'",
        ]
    )
    redacted, count = redact_secrets(sample)
    assert count == 6
    assert "github_pat_" not in redacted
    assert "pat=[REDACTED]" in redacted
    assert "x-api-key: [REDACTED]" in redacted
    assert "auth-token: [REDACTED]" in redacted
    assert 'client-secret="[REDACTED]"' in redacted
    assert 'MY_SECRET="[REDACTED]"' in redacted
    assert "MY_SECRET='[REDACTED]'" in redacted
    assert redact_secrets(redacted) == (redacted, 0)


def test_redact_secrets_additional_patterns_prose_safety_and_idempotency() -> None:
    prose = (
        "Use Basic authentication and Basic Authentication headers; "
        "token = None in Python; visit https://example.com/docs/path."
    )
    assert redact_secrets(prose) == (prose, 0)

    sample = "\n".join(
        [
            "aws_a=AKIAIOSFODNN7EXAMPLE",
            "aws_b=ASIA1234567890ABCDEF",
            "Authorization: Basic dXNlcjpwYXNzMTIzNDU2",
            "Authorization: Basic YWxhZGRpbjpvcGVuc2VzYW1l",
            "jwt=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "db=postgres://admin:s3cr3tpass@db.internal:5432/app",
            "https://user:pass123@git.example.com/repo.git",
            "stripe1=sk_live_1234567890abcdef1234",
            "stripe2=rk_test_1234567890abcdef1234",
            "npm_tok=npm_1234567890abcdefghijklmnopqrstuvwxyz",
            "nim=nvapi-1234567890abcdefghij_klmnop",
            "groq=gsk_1234567890abcdefghijklmnop",
        ]
    )
    redacted, count = redact_secrets(sample)
    assert count == 12
    for leaked in (
        "AKIAIOSFODNN7EXAMPLE",
        "ASIA1234567890ABCDEF",
        "dXNlcjpwYXNzMTIzNDU2",
        "YWxhZGRpbjpvcGVuc2VzYW1l",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "admin:s3cr3tpass",
        "user:pass123",
        "sk_live_1234567890abcdef1234",
        "rk_test_1234567890abcdef1234",
        "npm_1234567890abcdefghijklmnopqrstuvwxyz",
        "nvapi-1234567890abcdefghij_klmnop",
        "gsk_1234567890abcdefghijklmnop",
    ):
        assert leaked not in redacted, f"secret leaked: {leaked}"

    assert "Authorization: Basic [REDACTED]" in redacted
    assert "db=postgres://[REDACTED]@db.internal:5432/app" in redacted
    assert "https://[REDACTED]@git.example.com/repo.git" in redacted
    assert redact_secrets(redacted) == (redacted, 0)


def test_redact_secrets_catches_short_passwords_without_redacting_benign_sentinels() -> None:
    sample = "\n".join(
        [
            "password: hunter2",
            "api_key=abc123",
            'db_password="s3cr3t"',
            "token = None",
            "password: false",
            "password: disabled",
            "api_key: placeholder",
        ]
    )
    redacted, count = redact_secrets(sample)
    assert count == 3
    assert "hunter2" not in redacted
    assert "abc123" not in redacted
    assert "s3cr3t" not in redacted
    assert "password: [REDACTED]" in redacted
    assert "api_key=[REDACTED]" in redacted
    assert 'db_password="[REDACTED]"' in redacted
    assert "token = None" in redacted
    assert "password: false" in redacted
    assert "password: disabled" in redacted
    assert "api_key: placeholder" in redacted
    assert redact_secrets(redacted) == (redacted, 0)


