import re

_PATTERNS = (
    r"(?i)\b(?:bearer)\s+[\w./+=-]+",
    r"\b(?:sk-|ghp_|github_pat_|AKIA)[\w-]{8,}\b",
    r"""(?i)(?:["']?(?:api[_-]?key|access[_-]?token|password|authorization|secret)["']?)\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;}]+)""",
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
    r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b",
)


def redact(value: str) -> str:
    for pattern in _PATTERNS:
        value = re.sub(pattern, "[redacted]", value, flags=re.DOTALL)
    return value


def redact_data(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_data(item) for item in value]
    if isinstance(value, dict):
        return {
            key: "[redacted]" if re.fullmatch(
                r"(?i)(?:api[_-]?key|access[_-]?token|password|authorization|secret|email)", key
            ) else redact_data(item)
            for key, item in value.items()
        }
    return value
