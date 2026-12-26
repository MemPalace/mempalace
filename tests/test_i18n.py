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
        "uk": "Вирішили мігрувати з SQLite на PostgreSQL для кращого паралельного запису. Бен схвалив PR вчора.",
        "ko": "더 나은 동시 쓰기를 위해 SQLite에서 PostgreSQL로 마이그레이션하기로 했습니다. 벤이 어제 PR을 승인했습니다.",
        "ja": "同時書き込みの改善のため、SQLiteからPostgreSQLに移行することを決定しました。ベンが昨日PRを承認しました。",
        "es": "Decidimos migrar de SQLite a PostgreSQL para mejor escritura concurrente. Ben aprobó el PR ayer.",
        "de": "Wir haben beschlossen, von SQLite auf PostgreSQL zu migrieren für bessere gleichzeitige Schreibvorgänge. Ben hat den PR gestern genehmigt.",
        "zh-CN": "我们决定从SQLite迁移到PostgreSQL以获得更好的并发写入。Ben昨天批准了PR。",
        "id": "Kami memutuskan untuk migrasi dari SQLite ke PostgreSQL untuk penulisan bersamaan yang lebih baik. Ben telah menyetujui PR kemarin.",
        "be": "Мы вырашылі перайсці з SQLite на PostgreSQL для паляпшэння паралельнага запісу. Зміцер ухваліў PR ўчора.",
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


def test_uk_entity_section_and_detection_patterns():
    """Ukrainian locale patterns cover apostrophes, hyphens, morphology, bilingual parity, and stopword hygiene."""
    import re

    from mempalace.entity_detector import classify_entity, extract_candidates, score_entity
    from mempalace.i18n import _load_entity_section, get_entity_patterns, get_regex, get_stopwords

    raw_entity = _load_entity_section("uk")
    p = get_entity_patterns(("uk",))
    assert p["candidate_patterns"], "uk: empty candidate_patterns"
    assert p["multi_word_patterns"], "uk: empty multi_word_patterns"
    assert len(p["person_verb_patterns"]) == len(raw_entity["person_verb_patterns"])
    assert len(p["project_verb_patterns"]) == len(raw_entity["project_verb_patterns"])
    assert p["pronoun_patterns"], "uk: empty pronoun_patterns"
    assert p["dialogue_patterns"], "uk: empty dialogue_patterns"
    assert p["direct_address_patterns"], "uk: empty direct_address_patterns"
    assert all(" " not in w for w in p["stopwords"]), "uk: multi-word stopword found"
    for raw_key in ("candidate_pattern", "multi_word_pattern"):
        assert re.compile(raw_entity[raw_key]).groups == 0, f"uk: capturing group in {raw_key}"

    # All three Ukrainian apostrophes, hyphens, and multi-word names stay intact;
    # short sentence-openers and greeting words are filtered out.
    sample = (
        "На сервері закінчилося місце. Не працює пошук. За планом реліз завтра. До речі, це важливо. "
        "Від користувача прийшов звіт. Із бази даних витягли логи. Зі сцени оголосили запуск.\n"
        "На диску є логи. Не видно помилок. За хвилину перевіримо. До вечора зробимо. "
        "Від ранку тихо. Із кешу зник ключ. Зі списку прибрали дубль.\n"
        "На тесті все ок. Не падає. За даними моніторингу стабільно. До завтра готово. "
        "Від колег надійшли правки. Із репо стягнули гілку. Зі стенду зібрали метрики.\n"
        "Вітаю, Мар'яна Коваль! Доброго ранку, Мар'яна Коваль! Добрий день, Мар'яна Коваль!\n"
        "Вітаю, колеги. Доброго дня, друзі. Добрий вечір, командо.\n"
        "Вітаю ще раз. Доброго здоров'я. Добрий настрій.\n"
        "Мар'яна сказала про реліз. Мар'яна засміялася і написала звіт. Дякую, Мар'яна!\n"
        "Мар’яна посміхнулася. Мар’яна вирішила задачу. Привіт, Мар’яна!\n"
        "Марʼяна відповіла вчасно. Марʼяна схвалила PR. Вітаю, Марʼяна!\n"
        "Д'Артаньян і О'Коннор поїхали в Івано-Франківськ. "
        "Д'Артаньян і О'Коннор відвідали Івано-Франківськ. "
        "Д'Артаньян і О'Коннор повернулися з Івано-Франківськ.\n"
        "Проєкт «Дія» оновили. Ми запускаємо «Дія» сьогодні. Працюємо над проєктом Дія.\n"
        "Ми розгорнули MemPalace у проді. Задеплоїли MemPalace вчора. Архітектура MemPalace проста.\n"
    )
    candidates = extract_candidates(sample, languages=("uk",))
    for expected in (
        "Мар'яна",
        "Мар’яна",
        "Марʼяна",
        "Мар'яна Коваль",
        "Д'Артаньян",
        "О'Коннор",
        "Івано-Франківськ",
        "Дія",
    ):
        assert expected in candidates, f"missing candidate: {expected}"
    for fragment in (
        "Д'",
        "О'",
        "На",
        "Не",
        "За",
        "До",
        "Від",
        "Із",
        "Зі",
        "Вітаю",
        "Доброго",
        "Добрий",
    ):
        assert fragment not in candidates, f"unexpected candidate: {fragment}"

    # Bilingual ("en", "uk") must not double-count Latin words or leak English contractions/mixed-script junk.
    bilingual_sample = (
        "Kubernetes впав. Kubernetes піднявся.\n"
        "It's fine. Don't worry. That's Alice's Docker'а.\n"
        "It's ok. Don't panic. That's Alice's Docker'а.\n"
        "It's done. Don't stop. That's Alice's Docker'а.\n"
    )
    bilingual_candidates = extract_candidates(bilingual_sample, languages=("en", "uk"))
    assert "Kubernetes" not in bilingual_candidates
    for junk in ("It's", "Don't", "That's", "Alice's", "Docker'а"):
        assert junk not in bilingual_candidates

    lines = sample.splitlines()
    for variant in ("Мар'яна", "Мар’яна", "Марʼяна"):
        scores = score_entity(variant, sample, lines, languages=("uk",))
        classified = classify_entity(variant, candidates[variant], scores)
        assert classified["type"] == "person", f"{variant} classified as {classified}"
        assert scores["person_score"] >= 6

    # Isolated person cues: masc/fem/plur reflexives, present tense, verb-first/dash dialogue,
    # prepositional н- pronouns, and consonant-stem masculine vocatives.
    for entity_name, cue_line in (
        ("Іван", "Іван засміявся у чаті."),
        ("Оксана", "Оксана посміхнулася після релізу."),
        ("Колеги", "Колеги погодилися із планом."),
        ("Оксана", "Оксана каже про реліз."),
        ("Оксана", "«Готово», — сказала Оксана."),
        ("Оксана", "Оксана на мітингу, у неї є оновлення."),
        ("Тарас", "Привіт, Тарасе!"),
        ("Іван", "Дякую, Іване!"),
    ):
        cue_scores = score_entity(entity_name, cue_line, [cue_line], languages=("uk",))
        assert cue_scores["person_score"] > 0, f"missed person signal for {entity_name}: {cue_line}"

    # Direct-address pattern must not bleed across sentence boundaries or newlines.
    for bleed_text in (
        "Я сказав дякую. MemPalace працює стабільно.",
        "Дякую!\nMemPalace готовий.",
        "Сказав привіт! MemPalace вже розгорнули.",
    ):
        bleed_scores = score_entity(
            "MemPalace", bleed_text, bleed_text.splitlines(), languages=("uk",)
        )
        assert bleed_scores["person_score"] == 0, f"direct-address bled in: {bleed_text!r}"

    # Ukrainian quoted/inflected project signals and bilingual ("en", "uk") Latin project classification.
    diia_scores = score_entity("Дія", sample, lines, languages=("uk",))
    diia_classified = classify_entity("Дія", candidates["Дія"], diia_scores)
    assert diia_classified["type"] == "project"
    assert diia_scores["project_score"] >= 6

    bilingual_full = extract_candidates(sample, languages=("en", "uk"))
    assert bilingual_full.get("MemPalace") == 3
    mp_scores = score_entity("MemPalace", sample, lines, languages=("en", "uk"))
    mp_classified = classify_entity("MemPalace", bilingual_full["MemPalace"], mp_scores)
    assert mp_classified["type"] == "project"
    assert mp_scores["project_score"] >= 6

    # Regex/dialect and BM25 stopword seams.
    load_lang("uk")
    try:
        regex_cfg = get_regex()
        topic_rx = re.compile(regex_cfg["topic_pattern"])
        action_rx = re.compile(regex_cfg["action_pattern"], re.IGNORECASE)
        quote_rx = re.compile(regex_cfg["quote_pattern"])
        assert topic_rx.groups == 0
        assert action_rx.groups == 0
        assert quote_rx.groups == 2
        assert "Мар'яна" in topic_rx.findall("Мар'яна оновила MemPalace в Івано-Франківськ")
        assert "Івано-Франківськ" in topic_rx.findall(
            "Мар'яна оновила MemPalace в Івано-Франківськ"
        )
        assert "MemPalace" in topic_rx.findall("Мар'яна оновила MemPalace в Івано-Франківськ")
        assert action_rx.search("Оксана оновила пам'ять сервера") is not None
        assert quote_rx.search("«Це важлива цитата українською мовою»") is not None
        uk_sw = get_stopwords("uk")
        for short_word in ("не", "на", "за", "до", "від", "із", "зі", "так", "тут", "там"):
            assert short_word in uk_sw
        for content_word in ("брати", "речі"):
            assert content_word not in uk_sw
    finally:
        load_lang("en")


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
