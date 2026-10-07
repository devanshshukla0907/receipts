"""What a PR says about itself.

Claims are *descriptive only*. They are shown in the report ("claims to fix
#12") so a reviewer can compare words with evidence, but no verdict rule reads
them: trusting a PR's description is exactly the failure mode Receipts exists
to avoid.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from irtg.receipts.models import Claims

# GitHub's documented closing keywords: close(s|d), fix(es|ed), resolve(s|d).
_CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+(?:[\w.-]+/[\w.-]+)?#(\d+)",
    re.IGNORECASE,
)
# Conventional Commits: `fix(parser)!: message`
_CONVENTIONAL = re.compile(r"^\s*([a-z]+)(?:\([^)]*\))?!?:\s", re.IGNORECASE)


def parse_claims(title: str = "", body: str = "", commits: Iterable[str] = ()) -> Claims:
    texts = [title, body, *commits]
    refs: list[int] = []
    for text in texts:
        refs.extend(int(n) for n in _CLOSING.findall(text or ""))

    conventional: str | None = None
    for text in [title, *commits]:
        match = _CONVENTIONAL.match(text or "")
        if match:
            conventional = match.group(1).lower()
            break

    return Claims(
        issue_refs=sorted(set(refs)),
        conventional_type=conventional,
        claims_fix=bool(refs) or conventional == "fix",
    )
