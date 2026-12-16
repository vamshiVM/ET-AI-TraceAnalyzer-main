"""Small deterministic token-similarity helpers shared by triage stages."""

import re


_SIGNATURE_STOPWORDS = {
    "n",
    "value",
    "a",
    "an",
    "and",
    "be",
    "for",
    "if",
    "in",
    "is",
    "it",
    "of",
    "or",
    "the",
    "to",
    "with",
}


def signature_tokens(signature: str) -> set[str]:
    return set(re.findall(r"[a-z_]+", signature.lower())) - _SIGNATURE_STOPWORDS


def jaccard(set_a: set[str], set_b: set[str]) -> float:
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def signature_parts(signature: str) -> tuple[str, str, str]:
    parts = signature.split("/", 2)
    return tuple((parts + [""] * (3 - len(parts)))[:3])
