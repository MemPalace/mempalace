"""The tokenizer adapter gives the same ids and masks under tokenizers 0.x and 1.x.

tokenizers 1.0 moved encoding to ``Tokenizer.compile()`` and replaced
``enable_padding`` / ``enable_truncation`` with properties. These tests run
against whichever version is installed; CI covers 0.x on Python 3.10 and 1.x
on 3.11+, and the expected values are the same for both.
"""

import os

from tokenizers import Tokenizer, models, pre_tokenizers

import mempalace.embedding as embedding

_VOCAB = {"[PAD]": 0, "[UNK]": 1, "a": 2, "b": 3, "c": 4}


def _word_tokenizer():
    tokenizer = Tokenizer(models.WordLevel(_VOCAB, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    return tokenizer


def _ids_and_masks(encodings):
    return [(list(e.ids), list(e.attention_mask)) for e in encodings]


def test_batch_padding_and_truncation_match_across_versions():
    tokenizer = embedding._prepare_tokenizer(_word_tokenizer(), max_length=3)

    encodings = tokenizer.encode_batch(["a b c a", "b", "zz c"])

    assert _ids_and_masks(encodings) == [
        ([2, 3, 4], [1, 1, 1]),  # truncated to max_length
        ([3, 0, 0], [1, 0, 0]),  # padded to the longest row with [PAD]=0
        ([1, 4, 0], [1, 1, 0]),  # unknown word -> [UNK]
    ]


def test_fixed_length_padding_and_vocab_lookups():
    tokenizer = embedding._prepare_tokenizer(
        _word_tokenizer(),
        max_length=4,
        padding={"pad_id": 0, "pad_token": "[PAD]", "length": 4},
    )

    assert _ids_and_masks([tokenizer.encode("a"), tokenizer.encode("a b c a b")]) == [
        ([2, 0, 0, 0], [1, 0, 0, 0]),
        ([2, 3, 4, 2], [1, 1, 1, 1]),
    ]
    assert tokenizer.get_vocab_size(with_added_tokens=False) == len(_VOCAB)
    assert tokenizer.token_to_id("[UNK]") == 1


def test_minilm_tokenizer_keeps_upstream_settings(tmp_path):
    """The MiniLM override pads and truncates to 256 with [PAD]=0, as chromadb does."""
    ef = embedding._build_ef_class()()
    ef.DOWNLOAD_PATH = str(tmp_path)
    os.makedirs(tmp_path / ef.EXTRACTED_FOLDER_NAME)
    _word_tokenizer().save(str(tmp_path / ef.EXTRACTED_FOLDER_NAME / "tokenizer.json"))

    short = ef.tokenizer.encode("a b")
    long = ef.tokenizer.encode(" ".join(["c"] * 300))

    assert list(short.ids) == [2, 3] + [0] * 254
    assert list(short.attention_mask) == [1, 1] + [0] * 254
    assert list(long.ids) == [4] * 256
    assert list(long.attention_mask) == [1] * 256
