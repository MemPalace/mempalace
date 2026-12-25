"""Tests for mempalace.entity_detector."""

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import given, strategies as st

from mempalace.entity_detector import (
    _MAX_CANDIDATE_TOKEN_LEN,
    PROSE_EXTENSIONS,
    STOPWORDS,
    _collapse_long_ascii_runs,
    _print_entity_list,
    classify_entity,
    confirm_entities,
    detect_entities,
    extract_candidates,
    scan_for_detection,
    score_entity,
)

# ── extract_candidates ──────────────────────────────────────────────────


def test_extract_candidates_finds_frequent_names():
    text = "Riley said hello. Riley laughed. Riley smiled. Riley waved."
    result = extract_candidates(text)
    assert "Riley" in result
    assert result["Riley"] >= 3


def test_extract_candidates_ignores_stopwords():
    # "The" appears many times but is a stopword
    text = "The The The The The The"
    result = extract_candidates(text)
    assert "The" not in result


def test_extract_candidates_ignores_technical_terms():
    """Generic code/architecture terms are not entities (#476)."""
    terms = [
        "Handler",
        "Node",
        "Manager",
        "Plugin",
        "Module",
        "Interface",
        "Builder",
        "Factory",
        "Config",
    ]
    text = " ".join(f"The {t} runs. Later the {t} stops. Then {t} restarts." for t in terms)
    text += " Riley said hi. Riley laughed. Riley smiled."
    result = extract_candidates(text)
    for term in terms:
        assert term not in result, f"{term!r} should be a stopword; got: {list(result)!r}"
        assert term.lower() in STOPWORDS
    assert "Riley" in result


def test_extract_candidates_requires_min_frequency():
    text = "Riley said hi. Devon waved."
    result = extract_candidates(text)
    # Each name appears only once, below the threshold of 3
    assert "Riley" not in result
    assert "Devon" not in result


def test_extract_candidates_finds_multi_word_names():
    # Multi-word names need 3+ occurrences and no stopwords
    text = "Claude Code is great. Claude Code rocks. Claude Code works. Claude Code rules."
    result = extract_candidates(text)
    assert "Claude Code" in result


def test_extract_candidates_empty_text():
    result = extract_candidates("")
    assert result == {}


# ── COCA content-word filter (Tier 2 linguistics cleanup) ───────────────


def test_extract_candidates_filters_code_as_common_content_word():
    """'Code' appearing 5x must NOT be detected — it's a common English
    content word, not a proper noun. The current palace's known_entities.json
    has 'Code' falsely listed as a person; this filter prevents that.
    """
    text = "Code is fun. Code works. Code helps. Code rules. Code wins."
    result = extract_candidates(text)
    assert "Code" not in result, (
        f"'Code' should be filtered by COCA content-word list; got result keys: {list(result.keys())!r}"
    )


def test_extract_candidates_filters_all_known_aya_palace_false_positives():
    """Every known false-positive entity in Aya's real palace must be
    filtered. Empirical list from 2026-05-21 linguistics audit."""
    false_positives = [
        "Code",
        "Brutal",
        "Phase",
        "Chat",
        "Mar",
        "Backups",
        "Planning",
        "Line",
        "Note",
    ]
    for fp in false_positives:
        text = " ".join([f"{fp} appears here."] * 5)
        result = extract_candidates(text)
        assert fp not in result, (
            f"False positive '{fp}' should be filtered; got result keys: {list(result.keys())!r}"
        )


def test_extract_candidates_filter_is_case_insensitive():
    """Capitalization variants of a COCA-blocked word must all be filtered."""
    text = "CODE one. CODE two. CODE three. CODE four. CODE five."
    result = extract_candidates(text)
    assert "CODE" not in result, (
        f"All-caps 'CODE' should be filtered case-insensitively; got: {list(result.keys())!r}"
    )


def test_extract_candidates_does_not_filter_real_names():
    """Real proper-noun names appearing 3+ times must still be detected —
    they're not in the COCA content-word list."""
    text = "Riley said hi. Riley laughed. Riley smiled. Aya watched. Aya laughed. Aya smiled."
    result = extract_candidates(text)
    assert "Riley" in result, (
        f"Real name 'Riley' should NOT be filtered; got: {list(result.keys())!r}"
    )
    assert "Aya" in result, f"Real name 'Aya' should NOT be filtered; got: {list(result.keys())!r}"


def test_extract_candidates_does_not_filter_multi_word_phrases_with_coca_components():
    """Multi-word phrase whose words include a COCA-filtered word must still
    be detected. 'Code' alone is filtered, but 'Claude Code' as a compound
    is a legitimate product name and stays.
    """
    text = (
        "Claude Code is great. Claude Code rocks. Claude Code works. "
        "Claude Code rules. Claude Code wins."
    )
    result = extract_candidates(text)
    assert "Claude Code" in result, (
        f"'Claude Code' multi-word phrase should NOT be filtered even though "
        f"'code' is in COCA filter (Tier 3 will refine compound handling); "
        f"got: {list(result.keys())!r}"
    )


def test_coca_wordlist_file_loads_with_expected_shape():
    """The data file ships with a stable schema."""
    import json
    from pathlib import Path

    import mempalace

    pkg_dir = Path(mempalace.__file__).parent
    p = pkg_dir / "data" / "coca_content_words.json"
    assert p.exists(), f"COCA wordlist must exist at {p}"
    d = json.loads(p.read_text(encoding="utf-8"))
    assert d.get("schema_version") == 1, (
        f"schema_version must be 1; got {d.get('schema_version')!r}"
    )
    words = d.get("words")
    assert isinstance(words, list), f"'words' must be a list; got {type(words).__name__}"
    assert len(words) >= 500, f"wordlist must have >=500 entries; got {len(words)}"
    # All words must be lowercase strings (filter normalizes candidate to lowercase before lookup)
    non_lower = [w for w in words if not isinstance(w, str) or w != w.lower()]
    assert not non_lower, f"all words must be lowercase strings; offenders: {non_lower[:5]!r}"


def test_coca_wordlist_contains_all_known_aya_false_positives():
    """Direct data-level assertion: the wordlist must contain every known
    false positive from Aya's real palace, lowercased."""
    import json
    from pathlib import Path

    import mempalace

    pkg_dir = Path(mempalace.__file__).parent
    p = pkg_dir / "data" / "coca_content_words.json"
    words = set(json.loads(p.read_text(encoding="utf-8"))["words"])
    must_have = ["code", "brutal", "phase", "chat", "mar", "backups", "planning", "line", "note"]
    missing = [w for w in must_have if w not in words]
    assert not missing, f"COCA wordlist missing known false positives: {missing!r}"


# ── Known-systems lexicon + compound matcher (Tier 3 linguistics cleanup) ─


def test_extract_candidates_detects_claude_code_as_atomic_compound():
    """The flagship Tier 3 case: 'Claude Code' must be detected as a single
    atomic compound, NOT decomposed into 'Claude' + 'Code' (where 'Code'
    would then get COCA-filtered, leaving 'Claude' alone with wrong count).
    """
    text = (
        "Claude Code helped fix the bug. Claude Code refactored the loop. "
        "Claude Code wrote the tests. Claude Code shipped clean."
    )
    result = extract_candidates(text)
    assert "Claude Code" in result, (
        f"'Claude Code' must be detected as a single compound; got: {list(result.keys())!r}"
    )
    assert result["Claude Code"] >= 4


def test_extract_candidates_does_not_decompose_known_compound():
    """When 'Claude Code' appears as a compound, the single-word 'Claude'
    and 'Code' must NOT appear in results (would be wrong attribution +
    COCA-filtered respectively)."""
    text = (
        "Claude Code wrote the patch. Claude Code reviewed it. "
        "Claude Code ran the tests. Claude Code merged. Claude Code shipped."
    )
    result = extract_candidates(text)
    assert "Claude Code" in result
    assert "Claude" not in result, (
        f"'Claude' alone should NOT appear when only mentioned as part of "
        f"'Claude Code'; got: {list(result.keys())!r}"
    )
    # 'Code' would be COCA-filtered anyway, but assert defensively.
    assert "Code" not in result


def test_extract_candidates_compound_matching_is_case_insensitive():
    """'claude code' (lowercase) and 'CLAUDE CODE' (uppercase) and mixed
    case all match the canonical 'Claude Code' compound."""
    text = (
        "claude code is great. CLAUDE CODE works. Claude Code rocks. "
        "Claude code rules. CLaudE coDe wins."
    )
    result = extract_candidates(text)
    assert "Claude Code" in result, (
        f"Case-insensitive compound matching must work; got: {list(result.keys())!r}"
    )


def test_extract_candidates_real_single_word_name_still_detected():
    """Tier 3 does NOT regress single-word proper-noun detection.
    'Aya' appearing as a standalone name 3+ times still gets detected."""
    text = "Aya wrote the spec. Aya reviewed Cedar's PR. Aya shipped to develop."
    result = extract_candidates(text)
    assert "Aya" in result, (
        f"Single-word real name 'Aya' should still be detected; got: {list(result.keys())!r}"
    )


def test_extract_candidates_single_word_code_still_coca_filtered():
    """Tier 3 must not regress Tier 2. 'Code' alone is still a content
    word and filtered by COCA, regardless of the compound pre-pass."""
    text = "Code is fun. Code works. Code helps. Code rules. Code wins."
    result = extract_candidates(text)
    assert "Code" not in result, (
        f"'Code' standalone should still be COCA-filtered; got: {list(result.keys())!r}"
    )


def test_extract_candidates_detects_multiple_distinct_compounds():
    """Multiple known compounds in the same text are each detected
    independently."""
    text = (
        "Claude Code wrote the code. Claude Code reviewed.\n"
        "GitHub Copilot suggested a fix. GitHub Copilot autocompleted.\n"
        "Claude Code merged. GitHub Copilot helped.\n"
    )
    result = extract_candidates(text)
    assert "Claude Code" in result, f"'Claude Code' missing; got: {list(result.keys())!r}"
    assert "GitHub Copilot" in result, f"'GitHub Copilot' missing; got: {list(result.keys())!r}"


def test_known_systems_file_loads_with_expected_shape():
    """The data file ships with a stable schema."""
    import json
    from pathlib import Path

    import mempalace

    pkg_dir = Path(mempalace.__file__).parent
    p = pkg_dir / "data" / "known_systems.json"
    assert p.exists(), f"known_systems.json must exist at {p}"
    d = json.loads(p.read_text(encoding="utf-8"))
    assert d.get("schema_version") == 1, (
        f"schema_version must be 1; got {d.get('schema_version')!r}"
    )
    compounds = d.get("compounds")
    assert isinstance(compounds, list), (
        f"'compounds' must be a list; got {type(compounds).__name__}"
    )
    assert len(compounds) >= 20, f"known_systems must have >=20 entries; got {len(compounds)}"
    # Every entry must be multi-token (space or hyphen separated)
    single_word = [c for c in compounds if " " not in c and "-" not in c]
    assert not single_word, (
        f"All entries must be multi-token compounds; single-word entries found: {single_word[:5]!r}"
    )


def test_known_systems_file_contains_expected_high_value_entries():
    """The file must contain the most-common AI/dev product compounds
    users mention in real palaces."""
    import json
    from pathlib import Path

    import mempalace

    pkg_dir = Path(mempalace.__file__).parent
    p = pkg_dir / "data" / "known_systems.json"
    compounds = set(json.loads(p.read_text(encoding="utf-8"))["compounds"])
    must_have = [
        "Claude Code",
        "GitHub Copilot",
        "Visual Studio Code",
        "Gemini Code Assist",
        "Docker Desktop",
        "GitHub Actions",
    ]
    missing = [c for c in must_have if c not in compounds]
    assert not missing, f"known_systems missing high-value entries: {missing!r}"


def test_extract_candidates_unknown_two_word_phrase_still_works():
    """Tier 3 does NOT regress the multi-word regex path. A two-word
    proper-noun phrase NOT in known_systems still gets detected via
    the existing multi-word pattern."""
    text = "Jane Smith wrote it. Jane Smith reviewed. Jane Smith shipped. Jane Smith merged."
    result = extract_candidates(text)
    assert "Jane Smith" in result, (
        f"Unknown compound 'Jane Smith' should still be detected via "
        f"multi-word regex; got: {list(result.keys())!r}"
    )


# ── score_entity ────────────────────────────────────────────────────────


def test_score_entity_person_verbs():
    text = "Riley said hello. Riley asked why. Riley told me."
    lines = text.splitlines()
    result = score_entity("Riley", text, lines)
    assert result["person_score"] > 0
    assert len(result["person_signals"]) > 0


def test_score_entity_project_verbs():
    text = "We are building ChromaDB. We deployed ChromaDB. Install ChromaDB."
    lines = text.splitlines()
    result = score_entity("ChromaDB", text, lines)
    assert result["project_score"] > 0
    assert len(result["project_signals"]) > 0


def test_score_entity_dialogue_markers():
    text = "Riley: Hey, how are you?\nRiley: I'm fine."
    lines = text.splitlines()
    result = score_entity("Riley", text, lines)
    assert result["person_score"] > 0


def test_score_entity_code_ref():
    text = "Check out ChromaDB.py for details. Also ChromaDB.js is good."
    lines = text.splitlines()
    result = score_entity("ChromaDB", text, lines)
    assert result["project_score"] > 0


def test_score_entity_no_signals():
    text = "Nothing interesting here at all."
    lines = text.splitlines()
    result = score_entity("Riley", text, lines)
    assert result["person_score"] == 0
    assert result["project_score"] == 0


# ── classify_entity ─────────────────────────────────────────────────────


def test_classify_entity_no_signals_gives_uncertain():
    scores = {
        "person_score": 0,
        "project_score": 0,
        "person_signals": [],
        "project_signals": [],
    }
    result = classify_entity("Foo", 10, scores)
    assert result["type"] == "uncertain"
    assert result["name"] == "Foo"


def test_classify_entity_strong_project():
    scores = {
        "person_score": 0,
        "project_score": 10,
        "person_signals": [],
        "project_signals": ["project verb (5x)", "code file reference (2x)"],
    }
    result = classify_entity("ChromaDB", 5, scores)
    assert result["type"] == "project"


def test_classify_entity_strong_person_needs_two_signal_types():
    scores = {
        "person_score": 10,
        "project_score": 0,
        "person_signals": [
            "dialogue marker (3x)",
            "'Riley ...' action (4x)",
        ],
        "project_signals": [],
    }
    result = classify_entity("Riley", 8, scores)
    assert result["type"] == "person"


def test_classify_entity_pronoun_only_is_uncertain():
    scores = {
        "person_score": 8,
        "project_score": 0,
        "person_signals": ["pronoun nearby (4x)"],
        "project_signals": [],
    }
    result = classify_entity("Riley", 5, scores)
    assert result["type"] == "uncertain"


def test_classify_entity_high_pronoun_signal_is_person():
    """A diary's main character hit by many pronouns should still classify
    as a person even with only the pronoun signal category. Example from
    real data: `Lu` has 16 pronoun hits out of 30 mentions."""
    scores = {
        "person_score": 32,
        "project_score": 0,
        "person_signals": ["pronoun nearby (16x)"],
        "project_signals": [],
    }
    result = classify_entity("Lu", 30, scores)
    assert result["type"] == "person"


def test_classify_entity_low_pronoun_proximity_is_uncertain():
    """Common sentence-start words (Never, Before) get a few pronouns nearby
    incidentally. The ratio stays low (<20%), so they stay uncertain."""
    scores = {
        "person_score": 4,
        "project_score": 0,
        "person_signals": ["pronoun nearby (2x)"],
        "project_signals": [],
    }
    result = classify_entity("Never", 21, scores)
    assert result["type"] == "uncertain"


def test_classify_entity_mixed_signals():
    scores = {
        "person_score": 5,
        "project_score": 5,
        "person_signals": ["pronoun nearby (2x)"],
        "project_signals": ["project verb (2x)"],
    }
    result = classify_entity("Lantern", 5, scores)
    assert result["type"] == "uncertain"
    assert "mixed signals" in result["signals"][-1]


# ── detect_entities (integration) ───────────────────────────────────────


def test_detect_entities_with_person_file(tmp_path):
    f = tmp_path / "notes.txt"
    content = "\n".join(
        [
            "Riley said hello today.",
            "Riley asked about the project.",
            "Riley told me she was happy.",
            "Riley: I think we should go.",
            "Hey Riley, thanks for the help.",
            "Riley laughed and smiled.",
            "Riley decided to join.",
            "Riley pushed the change.",
        ]
    )
    f.write_text(content)
    result = detect_entities([f])
    all_names = [e["name"] for cat in result.values() for e in cat]
    assert "Riley" in all_names


def test_detect_entities_with_project_file(tmp_path):
    f = tmp_path / "readme.txt"
    # "ChromaDB" has uppercase+lowercase mix but extract_candidates looks
    # for /[A-Z][a-z]{1,19}/ — so we need a name that matches that regex.
    # Use "Lantern" which matches the capitalized-word pattern.
    content = "\n".join(
        [
            "The Lantern project is great.",
            "Building Lantern was fun.",
            "We deployed Lantern today.",
            "Install Lantern with pip install Lantern.",
            "Check Lantern.py for the source.",
            "Lantern v2 is faster.",
        ]
    )
    f.write_text(content)
    result = detect_entities([f])
    all_names = [e["name"] for cat in result.values() for e in cat]
    assert "Lantern" in all_names


def test_detect_entities_empty_files(tmp_path):
    f = tmp_path / "empty.txt"
    f.write_text("")
    result = detect_entities([f])
    assert result == {"people": [], "projects": [], "topics": [], "uncertain": []}


def test_detect_entities_handles_missing_file(tmp_path):
    missing = tmp_path / "nonexistent.txt"
    result = detect_entities([missing])
    assert result == {"people": [], "projects": [], "topics": [], "uncertain": []}


def test_detect_entities_respects_max_files(tmp_path):
    files = []
    for i in range(5):
        f = tmp_path / f"file{i}.txt"
        f.write_text("Riley said hello. " * 10)
        files.append(f)
    # max_files=2 should only read 2 files
    result = detect_entities(files, max_files=2)
    # Should still work without error
    assert isinstance(result, dict)


# ── scan_for_detection ──────────────────────────────────────────────────


def test_scan_for_detection_finds_prose(tmp_path):
    (tmp_path / "notes.md").write_text("hello")
    (tmp_path / "data.txt").write_text("world")
    (tmp_path / "code.py").write_text("import os")
    files = scan_for_detection(str(tmp_path))
    extensions = {os.path.splitext(str(f))[1] for f in files}
    # Prose files should be found
    assert ".md" in extensions or ".txt" in extensions


def test_scan_for_detection_skips_git_dir(tmp_path):
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config.txt").write_text("git config")
    (tmp_path / "readme.md").write_text("hello")
    files = scan_for_detection(str(tmp_path))
    file_strs = [str(f) for f in files]
    assert not any(".git" in f for f in file_strs)


def test_scan_for_detection_includes_latex_prose(tmp_path):
    # .tex and .bib are prose-heavy (author names, abstracts, citations) and
    # belong in the preferred PROSE_EXTENSIONS bucket alongside .md / .rst,
    # not the code-file fallback. .bib in particular is almost entirely
    # author names — high entity density per byte.
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\\author{Leslie Lamport}\\begin{document}Body.\\end{document}"
    )
    (tmp_path / "refs.bib").write_text(
        "@article{l86, author={Leslie Lamport}, title={LaTeX}, year={1986}}"
    )
    (tmp_path / "code.py").write_text("import os")
    files = scan_for_detection(str(tmp_path))
    extensions = {os.path.splitext(str(f))[1] for f in files}
    assert ".tex" in extensions
    assert ".bib" in extensions


# ── module-level constants ──────────────────────────────────────────────


def test_stopwords_contains_common_words():
    assert "the" in STOPWORDS
    assert "import" in STOPWORDS
    assert "class" in STOPWORDS


def test_prose_extensions():
    assert ".txt" in PROSE_EXTENSIONS
    assert ".md" in PROSE_EXTENSIONS
    assert ".tex" in PROSE_EXTENSIONS
    assert ".bib" in PROSE_EXTENSIONS


# ── _print_entity_list ─────────────────────────────────────────────────


def test_print_entity_list_with_entities(capsys):
    entities = [
        {"name": "Alice", "confidence": 0.9, "signals": ["dialogue marker (3x)"]},
        {"name": "Bob", "confidence": 0.5, "signals": []},
    ]
    _print_entity_list(entities, "PEOPLE")
    out = capsys.readouterr().out
    assert "PEOPLE" in out
    assert "Alice" in out
    assert "Bob" in out


def test_print_entity_list_empty(capsys):
    _print_entity_list([], "PEOPLE")
    out = capsys.readouterr().out
    assert "none detected" in out


# ── confirm_entities ───────────────────────────────────────────────────


def test_confirm_entities_yes_mode():
    detected = {
        "people": [{"name": "Alice", "confidence": 0.9, "signals": ["test"]}],
        "projects": [{"name": "Acme", "confidence": 0.8, "signals": ["test"]}],
        "uncertain": [{"name": "Foo", "confidence": 0.4, "signals": ["test"]}],
    }
    result = confirm_entities(detected, yes=True)
    assert result["people"] == ["Alice"]
    assert result["projects"] == ["Acme"]


def test_confirm_entities_accept_all():
    detected = {
        "people": [{"name": "Alice", "confidence": 0.9, "signals": ["test"]}],
        "projects": [],
        "uncertain": [],
    }
    with patch("builtins.input", side_effect=["", "n"]):
        result = confirm_entities(detected, yes=False)
    assert "Alice" in result["people"]


def test_confirm_entities_edit_reclassify_uncertain():
    detected = {
        "people": [],
        "projects": [],
        "uncertain": [
            {"name": "Foo", "confidence": 0.4, "signals": ["test"]},
            {"name": "Bar", "confidence": 0.4, "signals": ["test"]},
        ],
    }
    with patch(
        "builtins.input",
        side_effect=[
            "edit",  # choice
            "p",  # Foo -> person
            "s",  # Bar -> skip
            "",  # no removals from people
            "",  # no removals from projects
            "n",  # don't add missing
        ],
    ):
        result = confirm_entities(detected, yes=False)
    assert "Foo" in result["people"]
    assert "Bar" not in result["people"]
    assert "Bar" not in result["projects"]


def test_confirm_entities_add_mode():
    detected = {
        "people": [],
        "projects": [],
        "uncertain": [],
    }
    with patch(
        "builtins.input",
        side_effect=[
            "add",  # choice = add
            "NewPerson",  # name
            "p",  # person
            "NewProj",  # name
            "r",  # project
            "",  # stop adding
        ],
    ):
        result = confirm_entities(detected, yes=False)
    assert "NewPerson" in result["people"]
    assert "NewProj" in result["projects"]


# ── scan_for_detection fallback ────────────────────────────────────────


def test_scan_for_detection_fallback_to_all_readable(tmp_path):
    """When fewer than 3 prose files, falls back to include all readable files."""
    (tmp_path / "one.md").write_text("hello")
    (tmp_path / "two.txt").write_text("world")
    # Only 2 prose files, so it should also include code files
    (tmp_path / "code.py").write_text("import os")
    (tmp_path / "app.js").write_text("console.log()")
    files = scan_for_detection(str(tmp_path))
    extensions = {os.path.splitext(str(f))[1] for f in files}
    assert ".py" in extensions or ".js" in extensions


def test_scan_for_detection_never_samples_mempalace_project_files(tmp_path):
    """The rooms and entities a previous ``mempalace init`` wrote are not
    source prose; sampling them made a second init detect different names."""
    (tmp_path / "notes.md").write_text("Alice met Bob.")
    for name in ("mempalace.yaml", "mempalace.yml", "mempal.yaml", "entities.json"):
        (tmp_path / name).write_text("people: [Carol]")
    names = {f.name for f in scan_for_detection(str(tmp_path))}
    assert names == {"notes.md"}


def test_scan_for_detection_max_files(tmp_path):
    """Caps to max_files."""
    for i in range(20):
        (tmp_path / f"note{i}.md").write_text(f"content {i}")
    files = scan_for_detection(str(tmp_path), max_files=5)
    assert len(files) <= 5


# ── multi-language infra ───────────────────────────────────────────────


@contextlib.contextmanager
def _temp_locale(locale_code: str, entity_section: dict):
    """Context manager that drops a locale JSON into mempalace/i18n/ for the test body.

    Cleans up the file and clears every cache that depends on locale data on exit,
    even if the test fails or the entity section is invalid.

    Note: writes into the real mempalace/i18n/ directory. If a test process is
    SIGKILLed mid-test the orphan zz-test-*.json file will break test_all_languages_load
    on the next run (the fixture lacks the required terms/cli/aaak sections).
    Recover with `rm mempalace/i18n/zz-test-*.json`.
    """
    from mempalace import entity_detector, i18n

    locale_path = Path(i18n.__file__).parent / f"{locale_code}.json"
    if locale_path.exists():
        raise RuntimeError(f"Test locale {locale_code} collides with an existing file")

    payload = {
        "lang": locale_code,
        "label": locale_code,
        "terms": {},
        "cli": {},
        "aaak": {"instruction": "test"},
        "entity": entity_section,
    }
    locale_path.write_text(json.dumps(payload), encoding="utf-8")

    def _clear_caches():
        i18n._entity_cache.clear()
        entity_detector._build_patterns.cache_clear()
        entity_detector._pronoun_re.cache_clear()
        entity_detector._get_stopwords.cache_clear()

    _clear_caches()
    try:
        yield locale_path
    finally:
        try:
            locale_path.unlink()
        except OSError:
            pass
        _clear_caches()


def test_extract_candidates_default_languages_is_english_only():
    """Default languages tuple = ('en',) — accented names dropped (as today)."""
    text = "João said hi. João laughed. João waved. João decided."
    result = extract_candidates(text)  # default ("en",)
    assert "João" not in result


def test_extract_candidates_with_extra_locale_picks_up_new_charset():
    """A locale with a Latin+diacritics candidate_pattern catches accented names."""
    locale = {
        "candidate_pattern": "[A-ZÀ-Ú][a-zà-ÿ]{1,19}",
        "multi_word_pattern": "[A-ZÀ-Ú][a-zà-ÿ]+(?:\\s+[A-ZÀ-Ú][a-zà-ÿ]+)+",
        "person_verb_patterns": [],
        "pronoun_patterns": [],
        "dialogue_patterns": [],
        "project_verb_patterns": [],
        "stopwords": [],
    }
    with _temp_locale("zz-test-latin", locale):
        text = "João said hi. João laughed. João waved. João decided."
        result = extract_candidates(text, languages=("en", "zz-test-latin"))
        assert "João" in result
        assert result["João"] >= 3


def test_extract_candidates_with_cyrillic_locale():
    """A locale with a Cyrillic candidate_pattern catches Russian names."""
    locale = {
        "candidate_pattern": "[А-ЯЁ][а-яё]{1,19}",
        "multi_word_pattern": "[А-ЯЁ][а-яё]+(?:\\s+[А-ЯЁ][а-яё]+)+",
        "person_verb_patterns": [],
        "pronoun_patterns": [],
        "dialogue_patterns": [],
        "project_verb_patterns": [],
        "stopwords": [],
    }
    with _temp_locale("zz-test-cyrillic", locale):
        text = "Иван сказал привет. Иван засмеялся. Иван помахал. Иван решил."
        result = extract_candidates(text, languages=("en", "zz-test-cyrillic"))
        assert "Иван" in result


def test_score_entity_unions_person_verbs_across_languages():
    """A non-English person-verb pattern fires when its locale is enabled."""
    locale = {
        "candidate_pattern": "[A-Z][a-z]{1,19}",
        "multi_word_pattern": "[A-Z][a-z]+(?:\\s+[A-Z][a-z]+)+",
        "person_verb_patterns": [
            "\\b{name}\\s+disse\\b",
            "\\b{name}\\s+falou\\b",
            "\\b{name}\\s+riu\\b",
        ],
        "pronoun_patterns": [],
        "dialogue_patterns": [],
        "project_verb_patterns": [],
        "stopwords": [],
    }
    with _temp_locale("zz-test-verbs", locale):
        text = "Maria disse oi. Maria falou. Maria riu."
        lines = text.splitlines()

        en_only = score_entity("Maria", text, lines, languages=("en",))
        multi = score_entity("Maria", text, lines, languages=("en", "zz-test-verbs"))

        assert multi["person_score"] > en_only["person_score"]
        assert any("action" in s for s in multi["person_signals"])


def test_get_entity_patterns_unknown_lang_falls_back_to_english():
    """Asking for a non-existent language returns English defaults."""
    from mempalace.i18n import get_entity_patterns

    patterns = get_entity_patterns(("zz-does-not-exist",))
    assert len(patterns["stopwords"]) > 0
    assert patterns["candidate_patterns"]  # English fallback


def test_get_entity_patterns_dedupes_across_overlapping_languages():
    """Loading ('en', 'en') doesn't double-count patterns or stopwords."""
    from mempalace.i18n import get_entity_patterns

    single = get_entity_patterns(("en",))
    doubled = get_entity_patterns(("en", "en"))
    assert len(doubled["person_verb_patterns"]) == len(single["person_verb_patterns"])
    assert len(doubled["stopwords"]) == len(single["stopwords"])


def test_build_patterns_cache_is_keyed_by_language():
    """Same name with different language tuples yields different compiled sets."""
    from mempalace.entity_detector import _build_patterns

    locale = {
        "candidate_pattern": "[A-Z][a-z]+",
        "multi_word_pattern": "[A-Z][a-z]+(?:\\s+[A-Z][a-z]+)+",
        "person_verb_patterns": ["\\b{name}\\s+ranxx\\b"],
        "pronoun_patterns": [],
        "dialogue_patterns": [],
        "project_verb_patterns": [],
        "stopwords": [],
    }
    with _temp_locale("zz-test-cache", locale):
        en_patterns = _build_patterns("Sam", ("en",))
        multi_patterns = _build_patterns("Sam", ("en", "zz-test-cache"))
        assert len(multi_patterns["person_verbs"]) > len(en_patterns["person_verbs"])


def test_normalize_langs_handles_string_input():
    """Passing a bare string instead of a tuple still works."""
    from mempalace.entity_detector import _normalize_langs

    assert _normalize_langs("en") == ("en",)
    assert _normalize_langs(["en", "pt-br"]) == ("en", "pt-br")
    assert _normalize_langs(None) == ("en",)
    assert _normalize_langs(()) == ("en",)


def test_config_entity_languages_defaults_to_english(tmp_path, monkeypatch):
    """MempalaceConfig.entity_languages defaults to ['en'] with no config file."""
    from mempalace.config import MempalaceConfig

    monkeypatch.delenv("MEMPALACE_ENTITY_LANGUAGES", raising=False)
    monkeypatch.delenv("MEMPAL_ENTITY_LANGUAGES", raising=False)
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.entity_languages == ["en"]


def test_config_entity_languages_from_env(tmp_path, monkeypatch):
    """Env var overrides config file."""
    from mempalace.config import MempalaceConfig

    monkeypatch.setenv("MEMPALACE_ENTITY_LANGUAGES", "en,pt-br,ru")
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.entity_languages == ["en", "pt-br", "ru"]


def test_config_set_entity_languages_persists(tmp_path, monkeypatch):
    """set_entity_languages writes to disk and is read back."""
    from mempalace.config import MempalaceConfig

    monkeypatch.delenv("MEMPALACE_ENTITY_LANGUAGES", raising=False)
    monkeypatch.delenv("MEMPAL_ENTITY_LANGUAGES", raising=False)
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    cfg.set_entity_languages(["en", "pt-br"])
    cfg2 = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg2.entity_languages == ["en", "pt-br"]


def test_config_set_entity_languages_empty_falls_back_to_english(tmp_path, monkeypatch):
    """An empty list normalizes to ['en']."""
    from mempalace.config import MempalaceConfig

    monkeypatch.delenv("MEMPALACE_ENTITY_LANGUAGES", raising=False)
    monkeypatch.delenv("MEMPAL_ENTITY_LANGUAGES", raising=False)
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    result = cfg.set_entity_languages([])
    assert result == ["en"]
    assert cfg.entity_languages == ["en"]


# ── boundary_chars for combining-mark scripts ─────────────────────────

# Devanagari vowel signs (matras) are Unicode Mc — not matched by \w.
# Without boundary_chars, \b truncates names like अनीता → अनीत and
# person_verb patterns never fire.  With boundary_chars, the i18n loader
# replaces \b with a script-aware lookaround, fixing both.

_DEVANAGARI_ENTITY = {
    "boundary_chars": "\\w\\u0900-\\u097F",
    "candidate_pattern": "[\\u0900-\\u097F]{2,20}",
    "multi_word_pattern": "[\\u0900-\\u097F]+(?:\\s+[\\u0900-\\u097F]+)+",
    "person_verb_patterns": [
        "\\b{name}\\s+ने\\s+कहा\\b",
        "\\b{name}\\s+हँसा\\b",
    ],
    "pronoun_patterns": ["\\bवह\\b", "\\bउसने\\b"],
    "dialogue_patterns": ["^{name}:\\s"],
    "direct_address_pattern": "\\bनमस्ते\\s+{name}\\b",
    "project_verb_patterns": [],
    "stopwords": ["यह", "वह", "और", "का", "के", "की"],
}


def test_devanagari_candidate_extraction_with_boundary_chars():
    """Names ending in matras are extracted in full with boundary_chars."""
    with _temp_locale("zz-test-hindi", _DEVANAGARI_ENTITY):
        text = "अनीता ने कहा। अनीता हँसा। अनीता सोचा। अनीता बोला।"
        result = extract_candidates(text, languages=("en", "zz-test-hindi"))
        assert "अनीता" in result, f"expected अनीता in {result}"
        assert result["अनीता"] >= 3


def test_devanagari_candidate_without_boundary_chars_truncates():
    """Without boundary_chars, a matra-ending name gets truncated."""
    locale_no_boundary = dict(_DEVANAGARI_ENTITY)
    del locale_no_boundary["boundary_chars"]
    with _temp_locale("zz-test-hindi-no-b", locale_no_boundary):
        text = "अनीता ने कहा। अनीता हँसा। अनीता सोचा।"
        result = extract_candidates(text, languages=("en", "zz-test-hindi-no-b"))
        # Without boundary_chars, \b splits on the matra — full name won't appear
        assert "अनीता" not in result


def test_devanagari_person_verb_fires_with_boundary_chars():
    """Hindi person-verb patterns fire when boundary_chars extends \\b."""
    with _temp_locale("zz-test-hindi", _DEVANAGARI_ENTITY):
        text = "राज ने कहा कुछ। राज हँसा।"
        lines = text.splitlines()
        scores = score_entity("राज", text, lines, languages=("en", "zz-test-hindi"))
        assert scores["person_score"] > 0, f"expected person_score > 0, got {scores}"
        assert any("action" in s for s in scores["person_signals"])


def test_devanagari_person_verb_silent_without_boundary_chars():
    """Without boundary_chars, Hindi person verbs don't fire."""
    locale_no_boundary = dict(_DEVANAGARI_ENTITY)
    del locale_no_boundary["boundary_chars"]
    with _temp_locale("zz-test-hindi-no-b", locale_no_boundary):
        text = "राज ने कहा कुछ। राज हँसा।"
        lines = text.splitlines()
        scores = score_entity("राज", text, lines, languages=("en", "zz-test-hindi-no-b"))
        assert scores["person_score"] == 0


def test_boundary_chars_english_regression():
    """English patterns (no boundary_chars) still work identically."""
    text = "Riley said hello. Riley laughed. Riley smiled. Riley waved."
    result = extract_candidates(text, languages=("en",))
    assert "Riley" in result
    assert result["Riley"] >= 3


# ── Chinese (zh-TW / zh-CN) entity detection ──────────────────────────

# CJK scripts have no word delimiters — a regex-based extractor can only
# catch names when they have a non-CJK neighbour (whitespace, punctuation,
# newline, or mixed English). Real-world technical notes in zh-TW / zh-CN
# routinely satisfy this: names appear at the start of bullet lines, next
# to English terms, or before full-width punctuation 「」：，。. The patterns
# below target that realistic regime.


def test_zh_tw_candidate_extraction_at_boundaries():
    """A 3-char Traditional Chinese name is extracted when neighboured by
    whitespace, English, full-width punctuation, or line-start."""
    text = (
        "# 會議紀錄\n"
        "- 朱宜振 主持\n"
        "朱宜振 跟 Jeffrey 討論。\n"
        "朱宜振: 方向正確。\n"
        "朱宜振, 明天 pitch。\n"
    )
    result = extract_candidates(text, languages=("zh-TW",))
    assert "朱宜振" in result, f"expected 朱宜振 in {result}"
    assert result["朱宜振"] >= 3


def test_zh_tw_person_classification():
    """A Traditional Chinese name with dialogue + verb context classifies
    as a person."""
    text = (
        "朱宜振: 「我們要 6 月 launch。」\n"
        "朱宜振 同意 Arnold 的方案。\n"
        "朱宜振 覺得 Hermes 方向對。\n"
        "朱宜振 決定 ship pitch。\n"
    )
    lines = text.splitlines()
    scores = score_entity("朱宜振", text, lines, languages=("zh-TW",))
    # Dialogue + action signals fire — person score dominates
    assert scores["person_score"] > 0, f"expected person signals, got {scores}"


def test_zh_tw_stopwords_filter_common_particles():
    """Common Chinese particles / pronouns should be stopword-filtered
    even if they happen to share a surname prefix like 甘 or 習."""
    from mempalace.i18n import get_entity_patterns

    patterns = get_entity_patterns(("zh-TW",))
    stopwords = set(patterns["stopwords"])
    # Sanity: stopwords are lower-cased from the source list
    assert "這個" in stopwords
    assert "我們" in stopwords
    assert "他們" in stopwords
    assert "完成" in stopwords


def test_zh_tw_falls_back_to_english_for_non_cjk_names():
    """English names embedded in Chinese text are still captured via the
    English pattern — Lman's Chinese notes mix in names like 'Jeffrey Lai'."""
    text = (
        "朱宜振 跟 Jeffrey Lai 討論 pitch。\n"
        "Jeffrey Lai 報告進度。\n"
        "朱宜振 同意 Jeffrey Lai 的方案。\n"
        "朱宜振: 確認。\n"
    )
    result = extract_candidates(text, languages=("zh-TW", "en"))
    assert "Jeffrey Lai" in result or "Jeffrey" in result
    assert "朱宜振" in result


def test_zh_cn_candidate_extraction():
    """Simplified-Chinese name extraction mirrors zh-TW behaviour."""
    text = "张三 今天主持。\n- 张三 跟 Bob 谈。\n张三: 已经搞定了。\n张三, 明天继续。\n"
    result = extract_candidates(text, languages=("zh-CN",))
    assert "张三" in result, f"expected 张三 in {result}"
    assert result["张三"] >= 3


def test_zh_cn_and_zh_tw_union_covers_both_variants():
    """Passing both zh-CN and zh-TW unions the surname sets — a document
    mixing simplified 张三 and traditional 張三 extracts both."""
    text = "张三 说 hello。张三 笑了。张三 同意。\n張三 也參加。張三 寫 code。張三 決定。\n"
    result = extract_candidates(text, languages=("zh-TW", "zh-CN"))
    # At least one variant meets freq>=3
    assert "张三" in result or "張三" in result


def test_zh_tw_known_limitation_inline_name_no_boundary():
    """Documented limitation: a name sandwiched between CJK chars with no
    whitespace or punctuation break is not extracted. This is a fundamental
    limit of regex-based CJK entity detection — words have no delimiters.
    Realistic Chinese writing has enough non-CJK boundaries (punctuation,
    newlines, mixed English) that 3+ occurrences normally produce matches
    elsewhere in the document, so this rarely degrades real-world recall."""
    # 朱宜振 appears 4x but every instance is flanked by CJK on both sides.
    text = "他是朱宜振今天來。說朱宜振決定。又朱宜振負責。問朱宜振意見。"
    result = extract_candidates(text, languages=("zh-TW",))
    # Extraction is expected to miss this adversarial case.
    assert "朱宜振" not in result


# ── ReDoS guard: long ASCII blobs (#2063) ──────────────────────────────


def test_collapse_long_ascii_runs_scope_and_threshold():
    # A long unbroken ASCII run collapses to a single space...
    assert _collapse_long_ascii_runs("A" * 24) == " "
    assert _collapse_long_ascii_runs("z" * 100) == " "
    # ...but a run just below the threshold is kept verbatim (boundary 23/24)
    assert _collapse_long_ascii_runs("Q" * 23) == "Q" * 23
    # whitespace-delimited natural text is untouched
    assert _collapse_long_ascii_runs("Alice met Bob today") == "Alice met Bob today"
    # spaces and newlines bound ASCII runs
    assert _collapse_long_ascii_runs("ok\n" + "B" * 40 + " end") == "ok\n  end"
    # non-ASCII scripts are NEVER collapsed, even as one long unbroken run — a
    # CJK/Cyrillic paragraph has no ASCII whitespace (guards the zh regression).
    assert _collapse_long_ascii_runs("朱" * 40) == "朱" * 40
    assert _collapse_long_ascii_runs("Ы" * 40) == "Ы" * 40


@given(st.text(max_size=200))
def test_collapse_long_ascii_runs_leaves_no_collapsible_run(s):
    """Property (any input): the output never contains a collapsible ASCII run,
    so the class of inputs that can drive candidate matching into catastrophic
    backtracking is eliminated — not just the reported sample (#2063)."""
    out = _collapse_long_ascii_runs(s)
    assert re.search(rf"[!-~]{{{_MAX_CANDIDATE_TOKEN_LEN},}}", out) is None


def test_extract_candidates_drops_overlong_ascii_blob_and_keeps_names():
    """A long unbroken ASCII run (base64/minified/hash) is out-of-domain: it must
    not surface as an entity candidate, nor trigger the catastrophic backtracking
    that pinned mines for hours (#2063). Normal names around it are still
    detected."""
    longtok = "Aa" + "Bb" * 30  # 62-char unbroken ASCII run
    text = (longtok + " ") * 3 + "Lantern ships Lantern plus Lantern here."
    result = extract_candidates(text)
    assert longtok not in result
    assert "Lantern" in result


def test_extract_candidates_preserves_cjk_without_ascii_whitespace():
    """CJK text has no ASCII whitespace, so a whole Chinese paragraph is one
    unbroken run. The mitigation collapses only long ASCII runs, so CJK entity
    detection keeps working (#2063 regression guard for zh-CN/zh-TW, whose
    candidate path has no multi-word fallback)."""
    # 朱宜振 appears 3x, each flanked by full-width (non-ASCII) punctuation.
    text = "朱宜振：這個方案沒問題。朱宜振，你負責前端。朱宜振，好，我來處理。今天大家都同意。"
    result = extract_candidates(text, languages=("zh-TW",))
    assert "朱宜振" in result


def test_entity_extraction_no_redos_on_adversarial_ascii_run():
    """The real catastrophic trigger — a Cap+lower prefix, a long pure-uppercase
    ASCII run, then a word char blocking the trailing word boundary — must
    complete fast, not hang (#2063). Run in a subprocess with a hard timeout so
    a regression fails fast instead of pinning CI (no pytest-timeout available)."""
    code = (
        "from mempalace.entity_detector import extract_candidates\n"
        "from mempalace.palace import _candidate_entity_words\n"
        "payload = 'Aa' + 'B' * 400 + '0'\n"
        "extract_candidates(payload)\n"
        "_candidate_entity_words(payload)\n"
        "print('OK')\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise AssertionError(
            "entity extraction hung on an adversarial ASCII run — ReDoS regression (#2063)"
        ) from None
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


def test_al_and_ps1_are_sampled_when_prose_is_scarce(tmp_path):
    """An AL-only Business Central repo still yields files to sample (#278).
    The miner's own list gains the same two extensions in #2702."""
    from mempalace import entity_detector

    assert {".al", ".ps1"} <= entity_detector.READABLE_EXTENSIONS
    (tmp_path / "Customer.Codeunit.al").write_text('codeunit 50100 "Greeting" { }\n')
    (tmp_path / "Build.AL").write_text("table 50100 Thing { }\n")
    (tmp_path / "build.ps1").write_text('Write-Host "build"\n')

    found = sorted(p.name for p in entity_detector.scan_for_detection(str(tmp_path)))

    assert found == ["Build.AL", "Customer.Codeunit.al", "build.ps1"]


# ── issue #2811: entity_languages-aware filters ─────────────────────────


def test_extract_candidates_uses_pt_br_stopwords():
    """Portuguese function words must not become entities under pt-br."""
    text = "Os Os Os Ele Ele Ele Se Se Se Markdown Markdown Markdown"
    result = extract_candidates(text, languages=("pt-br",))
    assert "Os" not in result
    assert "Ele" not in result
    assert "Se" not in result
    assert "Markdown" in result


def test_extract_candidates_coca_only_for_english():
    """The COCA English content-word filter is skipped without 'en'.

    'Data' is a COCA word but also a legitimate pt-br token that may head
    a name; under pt-br-only configuration it must not be filtered.
    """
    text = "Data Data Data Markdown Markdown Markdown"
    result = extract_candidates(text, languages=("pt-br",))
    assert "Data" in result
    assert "Markdown" in result


def test_entity_metadata_respects_entity_languages(tmp_path, monkeypatch):
    """miner._extract_entities_for_metadata filters pt-br function words."""
    import mempalace.palace as palace
    from mempalace.miner import _extract_entities_for_metadata

    monkeypatch.setenv("MEMPALACE_ENTITY_LANGUAGES", "pt-br")
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(palace, "_CANDIDATE_RX_CACHE", None)

    content = (
        "Ele revisou Markdown. Ele atualizou Markdown. "
        "Aquilo documenta Markdown. Os registros citam Markdown."
    )
    meta = _extract_entities_for_metadata(content)
    entities = set(meta.split(";")) if meta else set()
    assert "Markdown" in entities
    assert "Ele" not in entities
    assert "Aquilo" not in entities


def test_entity_metadata_user_stopwords_file(tmp_path, monkeypatch):
    """A global entity_stopwords.json in the config dir merges into the filters."""
    import mempalace.palace as palace
    from mempalace.miner import _extract_entities_for_metadata

    tmp_path.joinpath("entity_stopwords.json").write_text(
        json.dumps({"words": ["Fonte", "Tabela"]}), encoding="utf-8"
    )
    monkeypatch.setenv("MEMPALACE_ENTITY_LANGUAGES", "pt-br")
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(palace, "_CANDIDATE_RX_CACHE", None)

    content = (
        "Fonte descreve Markdown. Tabela registra Markdown. "
        "Fonte e Tabela citam Markdown outra vez."
    )
    meta = _extract_entities_for_metadata(content)
    entities = set(meta.split(";")) if meta else set()
    assert "Markdown" in entities
    assert "Fonte" not in entities
    assert "Tabela" not in entities


def test_closet_lines_respect_entity_languages(tmp_path, monkeypatch):
    """build_closet_lines filters with the configured language's stopwords."""
    import mempalace.palace as palace

    monkeypatch.setenv("MEMPALACE_ENTITY_LANGUAGES", "pt-br")
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(palace, "_CANDIDATE_RX_CACHE", None)

    content = "Ele revisou Markdown. Ele atualizou Markdown. Aquilo documenta Markdown novamente."
    lines = palace.build_closet_lines("src.md", ["d1"], content, "w", "r")
    entities_seg = lines[0].split("|")[1]
    entities = set(entities_seg.split(";")) if entities_seg else set()
    assert "Markdown" in entities
    assert "Ele" not in entities
    assert "Aquilo" not in entities


def test_entity_metadata_english_filters_unchanged(tmp_path, monkeypatch):
    """Default en config still applies the English stoplist and COCA filter."""
    import mempalace.palace as palace
    from mempalace.miner import _extract_entities_for_metadata

    monkeypatch.setenv("MEMPALACE_ENTITY_LANGUAGES", "en")
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(palace, "_CANDIDATE_RX_CACHE", None)

    content = (
        "The Code changes updated Markdown. After the Code review, Markdown improved. "
        "The Code base cites Markdown once more."
    )
    meta = _extract_entities_for_metadata(content)
    entities = set(meta.split(";")) if meta else set()
    assert "Markdown" in entities
    assert "The" not in entities
    assert "Code" not in entities


# ── issue #348: programming words ───────────────────────────────────────


@pytest.mark.parametrize(
    ("filename", "content", "kept"),
    [
        ("a.py", "from x import Panel, Widget\nWidget()\nWidget()\n", False),
        ("a.py", "class Widget:\n    pass\nWidget()\nWidget()\n", True),
        ("a.py", "# Widget ships today. Widget is ours.\nNAME = 'Widget'\n", True),
        ("a.py", '"""Widget ships. Widget is ours. Widget wins."""\n', True),
        ("a.py", "# A Widget.\nWidget()\nWidget()\n", False),
        ("a.rs", "fn f<'a>(x: &'a Widget, y: &'a Widget, z: &'a Widget) {}\n", False),
        ("a.rs", "#[derive(Widget)]\n#[derive(Widget)]\n#[derive(Widget)]\n", False),
        ("a.ts", "import type Widget from 'w';\nlet a: Widget, b: Widget;\n", False),
        ("a.js", "const Widget = require('w');\nWidget();\nWidget();\n", False),
        ("a.ts", "export const Widget = () => 1;\nWidget();\nWidget();\n", True),
        ("a.py", "Widget = namedtuple('W', 'a')\nWidget(1)\nWidget(2)\n", True),
        ("a.go", "type (\n\tWidget struct{}\n)\nvar a, b Widget\nvar c Widget\n", True),
        ("a.go", "var a, b x.Widget\nvar c x.Widget\nvar d x.Widget\n", False),
        # Imported from the folder, whose files are not all sampled.
        ("a.py", "from .x import (\n    Panel,\n    Widget,\n)\nWidget()\nWidget()\n", True),
        ("a.py", "from fleet.x import Panel, Widget\nWidget()\nWidget()\n", True),
        ("a.rs", "use crate::x::{Panel, Widget};\nfn f(a: Widget, b: Widget) {}\n", True),
        ("a.rs", "use other::x::{Panel, Widget};\nfn f(a: Widget, b: Widget) {}\n", False),
        ("a.js", "import {\n  Widget,\n} from './x';\nWidget();\nWidget();\n", True),
        ("a.ts", "import { Widget } from '@/x';\nWidget();\nWidget();\n", True),
        ("a.ts", "import { Widget } from '@x/y'\nimport a from './a'\nWidget(Widget)\n", False),
        ("a.js", "const { Widget } = require('./x');\nWidget();\nWidget();\n", True),
        # JSX text is shown to people; tags and arrow functions are code.
        ("a.jsx", "<p>Widget is fast</p>\n<p>Try Widget</p>\n<p>One Widget</p>\n", True),
        ("a.jsx", "<b> <Widget /> </b>\n<i> <Widget /> </i>\n{() => <Widget /> }\n", False),
        ("a.md", "Widget one. Widget two. Widget three.\n", True),
        ("a.yaml", "- Widget\n- Widget\n- Widget\n", True),
    ],
)
def test_detect_entities_tells_types_from_names(tmp_path, filename, content, kept):
    """A word that only code uses, and that the code does not define, is a type."""
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")

    def found(**kwargs):
        detected = detect_entities([path], **kwargs)
        return {e["name"] for entries in detected.values() for e in entries}

    paths = frozenset({"fleet"})
    assert found() == {"Widget"}
    assert found(dependencies=frozenset(), paths=paths) == ({"Widget"} if kept else set())
    assert found(dependencies=frozenset(), paths=paths | {"widget"}) == {"Widget"}
    assert found(dependencies=frozenset({"widget"})) == set()
    assert found(dependencies=frozenset({"widget"}), own_names=frozenset({"widget"})) == {"Widget"}


def test_detect_entities_keeps_a_project_that_only_code_names(tmp_path):
    """A definition outside the sample does not overrule the signals of a project."""
    path = tmp_path / "a.py"
    path.write_text("from x import Widget\nWidget()\nWidget()\n", encoding="utf-8")

    detected = detect_entities([path], dependencies=frozenset())

    assert [e["name"] for e in detected["projects"]] == ["Widget"]
