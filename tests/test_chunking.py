#
# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: MIT
#
"""Tests for splitting input text into model-sized chunks"""

from types import SimpleNamespace

import pytest
from Service import Service, _chunk_pieces, _Piece, _tokenize


def make_pieces(*surfaces: str) -> tuple[str, list[_Piece]]:
    """Build pieces like SentencePiece does: a leading space becomes the word start marker."""
    pieces, begin = [], 0
    for s in surfaces:
        piece = "\u2581" + s[1:] if s.startswith(" ") else s
        pieces.append(_Piece(piece, s, begin))
        begin += len(s)
    return "".join(surfaces), pieces


def test_short_input_is_one_chunk():
    text, pieces = make_pieces("Hello", " world", ".")
    assert _chunk_pieces(text, pieces, 3) == [["Hello", "\u2581world", "."]]


def test_prefers_sentence_boundary_over_later_word_boundary():
    text, pieces = make_pieces("Aa", " bb", ".", " Cc", " dd", " ee")
    assert _chunk_pieces(text, pieces, 5) == [["Aa", "\u2581bb", "."], ["\u2581Cc", "\u2581dd", "\u2581ee"]]


def test_falls_back_to_word_boundary_instead_of_splitting_a_word():
    text, pieces = make_pieces("Aa", " bb", "cc", "dd")
    assert _chunk_pieces(text, pieces, 3) == [["Aa"], ["\u2581bb", "cc", "dd"]]


def test_decimal_point_is_not_a_sentence_boundary():
    text, pieces = make_pieces("v", " 3", ".", "5", " ok")
    chunks = _chunk_pieces(text, pieces, 3)
    assert chunks[0] == ["v"]
    assert not any(chunk[0] == "5" for chunk in chunks)


@pytest.mark.parametrize("terminator", ["\u3002", "\u104b", "\u17d4", "\u0f0d", "\u0964"])
def test_cuts_after_terminators_of_scripts_without_spaces(terminator):
    text, pieces = make_pieces("a", terminator, "b", "c")
    assert _chunk_pieces(text, pieces, 3) == [["a", terminator], ["b", "c"]]


def test_never_cuts_inside_byte_fallback_run():
    pieces = [
        _Piece("a", "a", 0),
        _Piece("b", "b", 1),
        _Piece("<0xF0>", "", 2),
        _Piece("<0x93>", "", 2),
        _Piece("<0x80>", "", 2),
        _Piece("<0x80>", "\U00013000", 2),
        _Piece("c", "c", 3),
    ]
    chunks = _chunk_pieces("ab\U00013000c", pieces, 4)
    assert chunks == [["a", "b"], ["<0xF0>", "<0x93>", "<0x80>", "<0x80>"], ["c"]]


@pytest.mark.parametrize(
    "surfaces",
    [
        ("\u0e01", "\u0e17", "\u0e35", "\u0e48", "\u0e02"),  # Thai consonant + vowel + tone mark
        ("x", "\U0001f468", "\u200d", "\U0001f469", "y"),  # ZWJ emoji sequence
        ("x", "\U0001f1e9", "\U0001f1ea", "y"),  # flag
        ("x", "\u1100", "\u1161", "\u11a8", "y"),  # Hangul syllable written as conjoining jamo
    ],
)
def test_never_cuts_inside_grapheme_cluster(surfaces):
    text, pieces = make_pieces(*surfaces)
    chunks = _chunk_pieces(text, pieces, len(surfaces) - 2)
    assert chunks[0] == [surfaces[0]]
    assert chunks[1] == list(surfaces[1:-1])


@pytest.mark.parametrize(
    "text",
    [
        "The council met on Tuesday to discuss version 3.5 of the budget. " * 60,
        "\u4eca\u5929\u5929\u6c14\u5f88\u597d\u3002\u6211\u4eec\u51b3\u5b9a\u53bb\u516c\u56ed\u3002" * 120,
        (
            "\u0e1b\u0e23\u0e30\u0e40\u0e17\u0e28\u0e44\u0e17\u0e22\u0e21\u0e35"
            "\u0e1b\u0e23\u0e30\u0e0a\u0e32\u0e01\u0e23"
        ) * 150,
        "\U00013000\U00013001\U00013002" * 200,
    ],
    ids=["en", "zh", "th", "byte-fallback"],
)
def test_real_tokenizer_chunks_fit_and_lose_nothing(tokenizer, text):
    pieces = _tokenize(tokenizer, text)
    chunks = _chunk_pieces(text, pieces, 254)
    assert len(chunks) > 1
    assert all(len(chunk) <= 254 for chunk in chunks)
    assert [p for chunk in chunks for p in chunk] == [p.piece for p in pieces]


class EchoTranslator:
    """Returns every source unchanged, without the target language prefix."""

    def __init__(self):
        self.sources: list[list[str]] = []

    def translate_iterable(self, source, **_):
        for tokens in source:
            self.sources.append(tokens)
            yield SimpleNamespace(hypotheses=[tokens[tokens.index("<2de>") + 1:]])


def test_translate_keeps_every_model_input_within_max_input_length(tokenizer):
    service = Service.__new__(Service)
    service.config = {"inference": {"max_input_length": 64}}
    service.tokenizer = tokenizer
    service.translator = EchoTranslator()
    text = " ".join(f"Sentence number {i} is about the regional transport budget." for i in range(40))

    translation = service.translate({"origin_language": "detect_language", "input": text, "target_language": "de"})

    assert len(service.translator.sources) > 1
    assert all(len(tokens) <= 64 for tokens in service.translator.sources)
    assert translation == text


@pytest.mark.parametrize(
    ("target", "expected"),
    [("de", "Eins. Zwei."), ("zh", "\u4e00\u3002\u4e8c\u3002")],
)
def test_join_chunks_uses_no_separator_for_languages_without_spaces(target, expected):
    chunks = ["Eins.", " Zwei. "] if target == "de" else ["\u4e00\u3002", "", "\u4e8c\u3002"]
    assert Service.__new__(Service)._join_chunks(chunks, target) == expected
