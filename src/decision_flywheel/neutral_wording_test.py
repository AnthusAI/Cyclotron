"""The general engine says item, reviewer and binding; news words live only in the Papyrus adapter modules.

Every string literal in the engine modules is scanned for the words docs/general-decision-engine.md retires. The
Papyrus adapter modules are exempt. Strings that still use a retired word are listed in
docs/neutral-wording-baseline.txt; the list may shrink and may never grow.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENGINE_SOURCE = ROOT / "src" / "decision_flywheel"
BASELINE = ROOT / "docs" / "neutral-wording-baseline.txt"

PAPYRUS_ADAPTER_MODULE_PREFIXES = (
    "hosted_curation_routes",
    "hosted_publications",
    "hosted_machine_publications",
    "publication_",
    "site_credentials",
)
ARXIV_REVIEW_APPLICATION_MODULE_PREFIXES = (
    "reviewer",
    "review_storage",
    "s3_review_storage",
    "application_runtime",
)
EXEMPT_MODULE_PREFIXES = PAPYRUS_ADAPTER_MODULE_PREFIXES + ARXIV_REVIEW_APPLICATION_MODULE_PREFIXES

RETIRED_NEWS_WORD = re.compile(
    r"\b(stor(y|ies)|articles?|newsrooms?|editors?|editorial|publications?|sites?|doctrine|journalists?|headlines?)\b",
    re.IGNORECASE,
)
NOT_ENGLISH_PROSE_MARKERS = ("<!doctype", "SELECT * FROM", "publication uncertain")


def strings_in_source(source: str) -> list[str]:
    tree = ast.parse(source)
    docstring_nodes = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    return [
        " ".join(node.value.split())
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstring_nodes
        and " " in node.value
    ]


def retired_news_words_in_strings(source: str) -> list[str]:
    return [
        text
        for text in strings_in_source(source)
        if RETIRED_NEWS_WORD.search(text) and not any(marker in text for marker in NOT_ENGLISH_PROSE_MARKERS)
    ]


def baseline_entries() -> set[tuple[str, str]]:
    entries = set()
    for line in BASELINE.read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            module, text = line.split("\t", 1)
            entries.add((module, text))
    return entries


def test_scanner_flags_news_words_in_prompt_strings_and_skips_docstrings() -> None:
    source = (
        '"""A module about a story."""\n'
        'PROMPT = "Say why the editor disagreed about this story"\n'
        'FINE = "Say why the reviewer disagreed about this item"\n'
        'SINGLE = "story"\n'
    )
    assert retired_news_words_in_strings(source) == ["Say why the editor disagreed about this story"]


def test_engine_strings_use_no_news_words_beyond_the_shrinking_baseline() -> None:
    allowed = baseline_entries()
    offenders = []
    for path in sorted(ENGINE_SOURCE.glob("*.py")):
        if path.name.endswith("_test.py") or path.name.startswith(EXEMPT_MODULE_PREFIXES):
            continue
        for text in retired_news_words_in_strings(path.read_text()):
            if (path.name, text) not in allowed:
                offenders.append(f"{path.name}: {text}")
    assert not offenders, "News words in general engine strings (see docs/general-decision-engine.md):\n" + "\n".join(offenders)


def test_baseline_lists_only_strings_that_still_exist() -> None:
    present = set()
    for path in ENGINE_SOURCE.glob("*.py"):
        for text in retired_news_words_in_strings(path.read_text()):
            present.add((path.name, text))
    stale = sorted(baseline_entries() - present)
    assert not stale, "Delete these fixed lines from docs/neutral-wording-baseline.txt:\n" + "\n".join(map(str, stale))
