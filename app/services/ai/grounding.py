"""Checks that generated text adds no facts: numbers and technical terms must come from the sources."""

from __future__ import annotations

import re

NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")
SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")
# Acronyms / mixed-case product names (iOS, AWS, SQL, macOS, UX) and common platforms / stacks.
TERM_RE = re.compile(r"\b(?:[a-z]+[A-Z][A-Za-z]*|[A-Z]{2,}[A-Za-z]*)\b")
PLATFORMS = {
    "android", "ios", "windows", "linux", "macos", "aws", "azure", "gcp", "kubernetes", "docker", "react",
    "angular", "vue", "python", "java", "javascript", "typescript", "sql", "salesforce", "sap", "shopify",
    "wordpress", "tableau", "jira", "photoshop", "illustrator", "unity", "excel", "hubspot",
}
WORD_RE = re.compile(r"[A-Za-zÄÖÜäöüß]+")


def _number_ok(num: str, sources: str) -> bool:
    return num in sources or num.replace(",", ".") in sources or num.replace(".", ",") in sources


def is_grounded(text: str, sources: str) -> bool:
    """``sources`` must be lower-cased. True if every number and technical term in ``text`` is in it."""
    if not all(_number_ok(n, sources) for n in NUMBER_RE.findall(text)):
        return False
    terms = {t.lower() for t in TERM_RE.findall(text)}
    terms |= {w.lower() for w in WORD_RE.findall(text) if w.lower() in PLATFORMS}
    return all(t in sources for t in terms)


def keep_grounded_sentences(text: str, sources: str) -> str:
    return " ".join(s for s in SENTENCE_RE.split(text) if is_grounded(s, sources)).strip()


def keep_grounded_lines(text: str, sources: str) -> str:
    return "\n".join(ln for ln in text.split("\n") if is_grounded(ln, sources)).strip()
