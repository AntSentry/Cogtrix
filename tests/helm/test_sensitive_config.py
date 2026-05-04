"""Helm chart lint rule: prevent sensitive values in ConfigMap.

This test validates that:
1. ConfigMap content in values.yaml doesn't contain sensitive values (API keys, secrets, passwords)
2. Secret values are only in the secrets section of values.yaml, not in config.content

The test loads the values.yaml and checks config.content against sensitive patterns.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

# Sensitive patterns to detect in ConfigMap content
SENSITIVE_PATTERNS = [
    # API keys (broad patterns)
    (r"\bapi[_-]?key\b", "Potential API key reference"),
    (r"\bapikey\b", "Potential API key reference"),
    (r"\bapi[_-]?key[^:]*[:=]", "Potential API key assignment"),
    # Secrets
    (r"\bsecret[_-]?(?:value)?\b", "Potential secret definition"),
    (r"\bsecret[_-]?key\b", "Potential secret key definition"),
    # Passwords
    (r"\bpassword\b", "Potential password reference"),
    # Database URLs (often contain credentials)
    (r"\bdb_url\b", "Potential database URL reference"),
    (r"\bdatabase[_-]?url\b", "Potential database URL reference"),
    (r"\bpostgres(ql)?://[^@]+@", "Embedded credentials in PostgreSQL URL"),
    (r"\bmysql://[^@]+@", "Embedded credentials in MySQL URL"),
    (r"\bpostgresql://[^@]+@", "Embedded credentials in PostgreSQL URL"),
    # Generic secret-like patterns
    (r"\bsk[_-]?live[_-]?", "Potential live secret key prefix"),
    (r"\bsk[_-]?test[_-]?", "Potential test secret key prefix"),
    (r"\bsk-[a-zA-Z0-9]{3,}", "Potential Stripe/OpenAI secret key"),
    (r"\bsk_live_[a-zA-Z0-9]{3,}", "Potential live Stripe key"),
    (r"\bsk_test_[a-zA-Z0-9]{3,}", "Potential test Stripe key"),
    (r"\bsk-123", "Potential OpenAI key pattern"),
    # Tokens
    (r"\btoken\b", "Potential token reference"),
    (r"\btoken[_-]?(?:secret)?\b", "Potential token definition"),
    (r"\baccess[_-]?token\b", "Potential access token"),
]


def load_values_yaml() -> dict[str, Any]:
    """Load the Helm values.yaml file."""
    values_path = Path(__file__).parent.parent.parent / "helm" / "cogtrix" / "values.yaml"
    with open(values_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def extract_config_content(values: dict[str, Any]) -> str:
    """Extract the config.content string from values."""
    config = values.get("config", {})
    if not config.get("enabled", False):
        return ""
    content = config.get("content", "")
    if isinstance(content, list):
        return "\n".join(str(line) for line in content)
    return str(content)


def find_sensitive_values(content: str) -> list[tuple[str, str]]:
    """Check ConfigMap content for sensitive patterns."""
    findings: list[tuple[str, str]] = []
    lines = content.split("\n") if content else []

    for line_num, line in enumerate(lines, 1):
        for pattern, description in SENSITIVE_PATTERNS:
            if re.search(pattern, line, re.IGNORECASE):
                findings.append((line_num, description))
                break  # Only report one finding per line

    return findings


@pytest.mark.helm
def test_config_content_has_no_sensitive_values() -> None:
    """ConfigMap content should not contain API keys, secrets, or passwords.

    Sensitive values must go in the secrets section of values.yaml, not in
    config.content which is mounted as a ConfigMap (visible in kubectl).
    """
    values = load_values_yaml()
    content = extract_config_content(values)

    if not content:
        pytest.skip("ConfigMap is disabled (config.enabled: false)")

    findings = find_sensitive_values(content)

    if findings:
        lines = content.split("\n")
        error_lines = [f"Line {ln}: {desc}" for ln, desc in findings]
        error_msg = (
            "ConfigMap content contains sensitive values. Move these to the secrets section:\n\n"
        ) + "\n".join(error_lines)
        pytest.fail(error_msg)


@pytest.mark.helm
def test_sensitive_patterns_detect_common_secrets() -> None:
    """Validate that the pattern detection works correctly."""
    # Test cases that should trigger findings
    test_cases = [
        ("api_key: sk-12345", "api_key"),
        ("secret: my-secret-value", "secret"),
        ("password: secret123", "password"),
        ("database_url: postgres://user:pass@db:5432", "database URL"),
        ("token: xyz789", "token"),
    ]

    for sample, desc in test_cases:
        findings = find_sensitive_values(sample)
        assert len(findings) > 0, f"Pattern should detect {desc} in: {sample}"


@pytest.mark.helm
def test_safe_config_content_passes() -> None:
    """Non-sensitive ConfigMap content should pass."""
    safe_content = """# Cogtrix configuration
memory:
  mode: reasoning
  modes:
    reasoning:
      working_memory_size: 30
"""
    findings = find_sensitive_values(safe_content)
    assert len(findings) == 0, f"Safe content should have no findings, got: {findings}"


@pytest.mark.helm
def test_secrets_section_not_in_config_content() -> None:
    """Verify that secrets.enabled: false means no secrets should be in config.content."""
    values = load_values_yaml()

    secrets_config = values.get("secrets", {})
    if secrets_config.get("enabled", False):
        pytest.skip("Secrets are enabled - this test applies when secrets are disabled")

    config_content = extract_config_content(values)
    if not config_content:
        pytest.skip("ConfigMap is disabled")

    # Check for secret-related patterns in config content
    sensitive_keywords = ["secret", "password", "api_key", "api-key", "token", "jwt"]
    lower_content = config_content.lower()

    secret_lines = []
    for line_num, line in enumerate(config_content.split("\n"), 1):
        if any(kw in line.lower() for kw in sensitive_keywords):
            secret_lines.append((line_num, line.strip()))

    if secret_lines:
        error_msg = (
            "Found secret-related content in config.content (should be in secrets section):\n"
        )
        error_msg += "\n".join(f"  Line {ln}: {line}" for ln, line in secret_lines)
        pytest.fail(error_msg)
