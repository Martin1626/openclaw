"""Log scrubber: nothing secret or personal may reach the journal.

Every line the sync prints goes through `log()`. Patterns cover the Plaud v4
credential shapes (JWT, token JSON keys, bearer headers, workspace ids) and
presigned S3 URLs.
"""

import re
import sys

_PATTERNS = [
    (re.compile(r"(?i)bearer\s+[^\s\"',}]+"), "bearer <redacted>"),
    (
        re.compile(
            r"(?i)([\"']?(?:refresh_token|workspace_token|access_token|refreshToken|token)[\"']?"
            r"\s*[:=]\s*[\"']?)[^\s\"',}]+"
        ),
        r"\1<redacted>",
    ),
    (re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), "<jwt>"),
    (re.compile(r"\bws_[A-Za-z0-9_-]+"), "ws_<redacted>"),
    (
        re.compile(r"https?://[^\s\"'<>]*(?:amazonaws\.com|X-Amz-)[^\s\"'<>]*", re.IGNORECASE),
        "<presigned-url>",
    ),
]


def scrub(text):
    text = str(text)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def log(*parts, err=False):
    line = scrub(" ".join(str(p) for p in parts))
    print(line, file=sys.stderr if err else sys.stdout, flush=True)
