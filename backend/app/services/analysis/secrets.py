"""Hard-coded secret detection (heuristic). Matched values are masked before they are stored."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.services.analysis.base import RawFinding, SourceIndex


@dataclass(frozen=True)
class Rule:
    id: str
    pattern: re.Pattern[str]
    severity: str
    description: str
    # Index of the regex group holding the secret value.
    group: int = 0
    min_entropy: float = 0.0
    # Optional extra check on the captured value (e.g. unquoted assignments must look like a secret).
    accept: Callable[[str], bool] | None = None


def _looks_like_secret(value: str) -> bool:
    """Unquoted assignments are common in code (`token = Tokenizer(`): require a digit or real length."""
    return any(ch.isdigit() for ch in value) or len(value) >= 16


RULES = (
    # Whole PEM block first: the single-line rule below would otherwise hide the BEGIN line the block needs.
    Rule("pem-private-key-block",
         re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "high",
         "私鑰區塊（整段）"),
    Rule("private-key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"), "high",
         "私鑰內容"),
    Rule("aws-access-key", re.compile(r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b"), "high", "AWS Access Key ID", 1),
    Rule("github-token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36,})\b"), "high", "GitHub Token", 1),
    Rule("slack-token", re.compile(r"\b(xox[abposr]-[A-Za-z0-9-]{10,})\b"), "high", "Slack Token", 1),
    Rule("openai-key", re.compile(r"\b(sk-[A-Za-z0-9_-]{32,})\b"), "high", "OpenAI 樣式 API Key", 1),
    Rule("google-api-key", re.compile(r"\b(AIza[0-9A-Za-z_-]{35})\b"), "high", "Google API Key", 1),
    Rule("jwt", re.compile(r"\b(eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"), "medium",
         "JWT", 1),
    Rule("connection-string-password",
         re.compile(r"(?i)\b(?:[a-z][a-z0-9+.-]*)://[^\s:/@'\"]+:([^\s@'\"]{4,})@"), "high",
         "連線字串含密碼", 1),
    # Unquoted key/value forms: YAML `password: X`, .env `DB_PASSWORD=X`, ini, ADO.NET `Password=X;`,
    # Azure `AccountKey=...==`. The value stops at quotes, separators, parentheses and whitespace.
    Rule("unquoted-secret-assignment",
         re.compile(r"""(?i)\b[\w.-]*(?:password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|"""
                    r"""client_?secret|accountkey|sharedaccesskey|auth)[\w.-]*\s*[:=]\s*([^\s'";,()]{6,})"""),
         "medium", "疑似未加引號的密碼/金鑰", 1, 0.0, _looks_like_secret),
    Rule("bearer-token",
         re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/-]{16,}=*)"), "medium", "Bearer 權杖", 1),
    Rule("hardcoded-password",
         # Key names containing the keyword anywhere (API_TOKEN, db_password, "clientSecret": ...).
         re.compile(r"""(?i)\b[\w.-]*(?:password|passwd|pwd|secret|token|api_?key)\w*['"]?"""
                    r"""\s*[:=]\s*['"]([^'"\s]{6,})['"]"""),
         "medium", "疑似硬編碼密碼/金鑰", 1, 2.5),
)
PLACEHOLDER = re.compile(
    r"(?i)^(?:x+|\*+|changeme|change_me|password|secret|example|sample|dummy|test|testing|placeholder|"
    r"your[_-]?\w*|<[^>]+>|\$\{[^}]+\}|\{\{[^}]+\}\}|%\(?\w+\)?s?|none|null|todo|fixme|\.\.\.)$"
)
SKIP_PATH = re.compile(r"(?i)(^|/)(test|tests|__tests__|fixtures?|examples?|docs?)/|\.(md|lock)$|package-lock\.json$")


def shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def mask(value: str) -> str:
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}…{value[-2:]}（長度 {len(value)}）"


def redact(text: str, values: set[str]) -> str:
    """Mask known secret values and anything matching a secret rule before text is persisted."""
    for v in sorted(values, key=len, reverse=True):
        if v and v in text:
            text = text.replace(v, mask(v))
    for rule in RULES:
        text = rule.pattern.sub(lambda m, r=rule: _mask_match(m, r), text)
    return text


def redact_obj(obj: Any, values: set[str]) -> Any:
    """Recursively redact strings (dict keys included) without a JSON round-trip, which would
    hide quoted secrets behind escapes and corrupt backslashes."""
    if isinstance(obj, str):
        return redact(obj, values)
    if isinstance(obj, dict):
        return {redact_obj(k, values): redact_obj(v, values) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [redact_obj(v, values) for v in obj]
    return obj


def _mask_match(m: re.Match[str], rule: Rule) -> str:
    value = m.group(rule.group)
    if rule.group and PLACEHOLDER.match(value):
        return m.group(0)
    if rule.accept is not None and not rule.accept(value):
        return m.group(0)
    start, end = m.start(rule.group) - m.start(), m.end(rule.group) - m.start()
    whole = m.group(0)
    return whole[:start] + mask(value) + whole[end:]


def scan_secrets(index: SourceIndex) -> tuple[list[RawFinding], set[str]]:
    """Returns findings (messages already masked) and the raw values, for redacting other outputs."""
    findings: list[RawFinding] = []
    values: set[str] = set()
    for f in index.files.values():
        in_test_path = bool(SKIP_PATH.search(f.rel))
        for lineno, line in enumerate(f.lines, start=1):
            if len(line) > 2000:
                continue
            for rule in RULES:
                for m in rule.pattern.finditer(line):
                    value = m.group(rule.group)
                    if rule.group and PLACEHOLDER.match(value):
                        continue
                    if rule.accept is not None and not rule.accept(value):
                        continue
                    if rule.min_entropy and shannon_entropy(value) < rule.min_entropy:
                        continue
                    values.add(value)
                    severity = "low" if in_test_path else rule.severity
                    findings.append(RawFinding(
                        tool="builtin-secrets", rule_id=rule.id, severity=severity, category="secret",
                        message=f"{rule.description}：{mask(value)}", file_path=f.rel, line=lineno,
                        column=m.start(rule.group) + 1, confidence="heuristic",
                        extra={"in_test_path": in_test_path},
                    ))
    return findings, values
