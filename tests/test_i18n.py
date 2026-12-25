"""Smoke tests for i18n dictionaries + Dialect integration."""

from mempalace.dialect import Dialect
from mempalace.i18n import available_languages, load_lang, t


def test_all_languages_load():
    """Every JSON file loads without error and has required keys."""
    required_sections = ["terms", "cli", "aaak"]
    required_terms = ["palace", "wing", "closet", "drawer"]

    langs = available_languages()
    assert len(langs) >= 7, f"Expected 7+ languages, got {len(langs)}"

    for lang in langs:
        strings = load_lang(lang)
        for section in required_sections:
            assert section in strings, f"{lang}: missing section '{section}'"
        for term in required_terms:
            assert term in strings["terms"], f"{lang}: missing term '{term}'"
            assert len(strings["terms"][term]) > 0, f"{lang}: empty term '{term}'"
        assert "instruction" in strings["aaak"], f"{lang}: missing aaak.instruction"

    print(f"  PASS: {len(langs)} languages load correctly")


def test_interpolation():
    """String interpolation works for all languages."""
    for lang in available_languages():
        load_lang(lang)
        result = t("cli.mine_complete", closets=5, drawers=100)
        assert "5" in result, f"{lang}: closets count missing from mine_complete"
        assert "100" in result, f"{lang}: drawers count missing from mine_complete"

    print("  PASS: interpolation works for all languages")


def test_dialect_loads_lang():
    """Dialect class picks up the language instruction."""
    for lang in available_languages():
        d = Dialect(lang=lang)
        assert d.lang == lang, f"Expected lang={lang}, got {d.lang}"
        assert len(d.aaak_instruction) > 10, f"{lang}: AAAK instruction too short"

    print("  PASS: Dialect loads language instruction for all languages")


def test_dialect_compress_samples():
    """Compress sample text in different languages, verify output isn't empty."""
    samples = {
        "en": "We decided to migrate from SQLite to PostgreSQL for better concurrent writes. Ben approved the PR yesterday.",
        "fr": "Nous avons décidé de migrer de SQLite vers PostgreSQL pour une meilleure écriture concurrente. Ben a approuvé le PR hier.",
        "ko": "더 나은 동시 쓰기를 위해 SQLite에서 PostgreSQL로 마이그레이션하기로 했습니다. 벤이 어제 PR을 승인했습니다.",
        "ja": "同時書き込みの改善のため、SQLiteからPostgreSQLに移行することを決定しました。ベンが昨日PRを承認しました。",
        "es": "Decidimos migrar de SQLite a PostgreSQL para mejor escritura concurrente. Ben aprobó el PR ayer.",
        "de": "Wir haben beschlossen, von SQLite auf PostgreSQL zu migrieren für bessere gleichzeitige Schreibvorgänge. Ben hat den PR gestern genehmigt.",
        "zh-CN": "我们决定从SQLite迁移到PostgreSQL以获得更好的并发写入。Ben昨天批准了PR。",
        "id": "Kami memutuskan untuk migrasi dari SQLite ke PostgreSQL untuk penulisan bersamaan yang lebih baik. Ben telah menyetujui PR kemarin.",
        "be": "Мы вырашылі перайсці з SQLite на PostgreSQL для паляпшэння паралельнага запісу. Зміцер ухваліў PR ўчора.",
        "ro": "Am decis să migrăm de la SQLite la PostgreSQL pentru scrieri concurente mai bune. Ben a aprobat PR-ul ieri.",
    }

    for lang, text in samples.items():
        d = Dialect(lang=lang)
        compressed = d.compress(text)
        assert len(compressed) > 0, f"{lang}: compression returned empty"
        assert len(compressed) < len(text) * 2, f"{lang}: compression expanded text"
        print(f"    {lang}: {len(text)} chars → {len(compressed)} chars")
        print(f"         {compressed[:80]}")

    print("  PASS: compression works for all sample languages")


def test_korean_status_drawers_uses_count():
    """ko.json status_drawers must use {count}, not {drawers}."""
    load_lang("ko")
    result = t("cli.status_drawers", count=42)
    assert "42" in result, f"Expected '42' in '{result}' -- count variable not interpolated"


def test_from_config_defaults_to_english(tmp_path):
    """Dialect.from_config without a lang key must not inherit module-level state."""
    load_lang("ko")  # pollute module-level _current_lang

    config_path = tmp_path / "config.json"
    config_path.write_text('{"entities": {}}')

    d = Dialect.from_config(str(config_path))
    assert d.lang == "en", f"Expected 'en', got '{d.lang}' -- state leak from prior load_lang"


def test_de_entity_section_loads():
    """German entity section loads all pattern lists non-empty."""
    from mempalace.i18n import get_entity_patterns

    p = get_entity_patterns(("de",))
    assert p["candidate_patterns"], "de: empty candidate_patterns"
    assert p["multi_word_patterns"], "de: empty multi_word_patterns"
    assert p["person_verb_patterns"], "de: empty person_verb_patterns"
    assert p["pronoun_patterns"], "de: empty pronoun_patterns"
    assert p["dialogue_patterns"], "de: empty dialogue_patterns"
    assert p["direct_address_patterns"], "de: empty direct_address_patterns"
    assert p["project_verb_patterns"], "de: empty project_verb_patterns"
    assert len(p["stopwords"]) > 50, f"de: stopwords too short ({len(p['stopwords'])})"


def test_es_entity_section_loads():
    """Spanish entity section loads all pattern lists non-empty."""
    from mempalace.i18n import get_entity_patterns

    p = get_entity_patterns(("es",))
    assert p["candidate_patterns"], "es: empty candidate_patterns"
    assert p["multi_word_patterns"], "es: empty multi_word_patterns"
    assert p["person_verb_patterns"], "es: empty person_verb_patterns"
    assert p["pronoun_patterns"], "es: empty pronoun_patterns"
    assert p["dialogue_patterns"], "es: empty dialogue_patterns"
    assert p["direct_address_patterns"], "es: empty direct_address_patterns"
    assert p["project_verb_patterns"], "es: empty project_verb_patterns"
    assert len(p["stopwords"]) > 50, f"es: stopwords too short ({len(p['stopwords'])})"


def test_fr_entity_section_loads():
    """French entity section loads all pattern lists non-empty."""
    from mempalace.i18n import get_entity_patterns

    p = get_entity_patterns(("fr",))
    assert p["candidate_patterns"], "fr: empty candidate_patterns"
    assert p["multi_word_patterns"], "fr: empty multi_word_patterns"
    assert p["person_verb_patterns"], "fr: empty person_verb_patterns"
    assert p["pronoun_patterns"], "fr: empty pronoun_patterns"
    assert p["dialogue_patterns"], "fr: empty dialogue_patterns"
    assert p["direct_address_patterns"], "fr: empty direct_address_patterns"
    assert p["project_verb_patterns"], "fr: empty project_verb_patterns"
    assert len(p["stopwords"]) > 50, f"fr: stopwords too short ({len(p['stopwords'])})"


def test_ro_entity_section_loads():
    """Romanian entity section loads all pattern lists non-empty."""
    from mempalace.i18n import get_entity_patterns

    p = get_entity_patterns(("ro",))
    assert p["candidate_patterns"], "ro: empty candidate_patterns"
    assert p["multi_word_patterns"], "ro: empty multi_word_patterns"
    assert p["person_verb_patterns"], "ro: empty person_verb_patterns"
    assert p["pronoun_patterns"], "ro: empty pronoun_patterns"
    assert p["dialogue_patterns"], "ro: empty dialogue_patterns"
    assert p["direct_address_patterns"], "ro: empty direct_address_patterns"
    assert p["project_verb_patterns"], "ro: empty project_verb_patterns"
    assert len(p["stopwords"]) > 50, f"ro: stopwords too short ({len(p['stopwords'])})"


def test_direct_address_key_is_singular_string_for_all_locales():
    """Schema invariant: any locale declaring direct-address uses the singular
    ``direct_address_pattern`` (str), never the plural ``direct_address_patterns`` (list).

    The loader at ``mempalace/i18n/__init__.py:209-210`` only reads the singular key;
    the plural form is the output schema of the merged dict, not the input schema.
    Declaring the plural form in a locale file silently drops every direct-address
    pattern in that locale after load.
    """
    from mempalace.i18n import _load_entity_section, available_languages

    for lang in available_languages():
        section = _load_entity_section(lang)
        if not section:
            continue
        assert "direct_address_patterns" not in section, (
            f"{lang}: declares plural 'direct_address_patterns' (list); "
            f"loader only reads singular 'direct_address_pattern' (str). "
            f"Collapse the list into one `|`-alternation string and rename the key."
        )
        if "direct_address_pattern" in section:
            val = section["direct_address_pattern"]
            assert isinstance(val, str), (
                f"{lang}: 'direct_address_pattern' must be str, got {type(val).__name__}"
            )
            assert val, f"{lang}: 'direct_address_pattern' is empty"


# ── get_stopwords ──────────────────────────────────────────────────────


def test_get_stopwords_default_reads_current_language():
    """Without a lang argument, reads the regex.stop_words of the loaded lang."""
    from mempalace.i18n import get_stopwords

    load_lang("en")
    sw = get_stopwords()
    assert isinstance(sw, set)
    assert "the" in sw
    assert "this" in sw


def test_get_stopwords_explicit_lang_loads_without_mutating_global():
    """Passing lang loads that locale directly and does not touch _current_lang."""
    from mempalace.i18n import current_lang, get_stopwords

    load_lang("en")
    before = current_lang()
    ja = get_stopwords("ja")
    assert current_lang() == before, "get_stopwords(lang=...) must not mutate global state"
    assert "した" in ja
    assert "ます" in ja


def test_get_stopwords_lowercases_entries():
    """Regex stop_words are returned lowercased so callers can cheaply match."""
    from mempalace.i18n import get_stopwords

    en = get_stopwords("en")
    assert all(w == w.lower() for w in en)


def test_get_stopwords_unknown_lang_returns_empty_set():
    """Unknown locale codes must not crash — return empty set so search degrades cleanly."""
    from mempalace.i18n import get_stopwords

    assert get_stopwords("xx-YY") == set()


def test_get_stopwords_every_locale_has_nonempty_set():
    """Every shipped locale declares regex.stop_words as a non-empty string."""
    from mempalace.i18n import available_languages, get_stopwords

    for lang in available_languages():
        sw = get_stopwords(lang)
        assert isinstance(sw, set)
        assert len(sw) > 0, f"{lang}: regex.stop_words missing or empty"


def test_get_stopwords_ro_covers_diacritic_spellings():
    """Romanian stop words match comma-below, cedilla and diacritic-less spellings."""
    from mempalace.i18n import get_stopwords

    ro = get_stopwords("RO")
    assert all(w == w.lower() for w in ro)
    for word in ("și", "şi", "si", "în", "in", "până", "pana", "pentru", "care", "este"):
        assert word in ro, f"ro: missing stop word {word!r}"
    # "într-un" tokenizes to "într" + "un": the fragment must be filtered too.
    assert {"într", "intr", "dintr", "printr"} <= ro
    for content_word in ("contract", "lege", "proiect", "factură"):
        assert content_word not in ro, f"ro: content word {content_word!r} is a stop word"


def test_ro_entity_patterns_cover_diacritic_spellings():
    """Romanian entity patterns match comma-below, cedilla and diacritic-less spellings.

    Older Romanian text stores s/t-comma as the cedilla code points
    (U+015F, U+0163): the comma-below letters only reached Unicode in 3.0.
    """
    import re

    from mempalace.i18n import get_entity_patterns

    p = get_entity_patterns(("ro",))
    person_verbs = [
        re.compile(raw.format(name="Ana"), re.IGNORECASE) for raw in p["person_verb_patterns"]
    ]
    direct = [
        re.compile(raw.format(name="Ana"), re.IGNORECASE) for raw in p["direct_address_patterns"]
    ]
    for text in (
        "Ana știe", "Ana ştie", "Ana stie",
        "Ana iubește", "Ana iubeşte", "Ana iubeste",
        "Ana urăște", "Ana urăşte", "Ana uraste",
        "Ana a simțit", "Ana a simţit", "Ana a simtit",
    ):  # fmt: skip
        assert any(rx.search(text) for rx in person_verbs), f"ro: no person-verb match: {text!r}"
    for text in ("mulțumesc Ana", "mulţumesc Ana", "multumesc Ana", "MULŢUMESC Ana"):
        assert any(rx.search(text) for rx in direct), f"ro: no direct-address match: {text!r}"
    try:
        action = re.compile(load_lang("ro")["regex"]["action_pattern"])
    finally:
        load_lang("en")
    for text in ("am șters fișierul vechi", "am şters fişierul vechi"):
        assert action.search(text), f"ro: no action match: {text!r}"


def test_ro_stop_words_filter_bm25_tokens():
    """With the ro list, Romanian function words drop out of BM25 tokens."""
    from mempalace.i18n import get_stopwords
    from mempalace.lexical import tokenize

    ro = frozenset(get_stopwords("ro"))
    tokens = tokenize("Contractul de mentenanță și într-un final plata pentru facturi", ro)
    assert tokens == ["contractul", "mentenanță", "final", "plata", "facturi"]
