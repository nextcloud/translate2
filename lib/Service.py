#
# SPDX-FileCopyrightText: 2024 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: MIT
#
"""Translation service"""

import json
import logging
import os
import re
import unicodedata
from collections.abc import Sequence
from copy import deepcopy
from time import perf_counter
from typing import NamedTuple, TypedDict

import ctranslate2
from nc_py_api.ex_app import setup_nextcloud_logging
from sentencepiece import SentencePieceProcessor
from util import clean_text

logger = logging.getLogger(os.environ["APP_ID"] + __name__)

# Languages that do not use spaces between words
_NO_SPACE_LANGUAGES = {"zh", "yue", "ja", "th", "my", "km", "lo", "bo", "dz", "shn"}

# Max. sequence length of the MADLAD-400 MT models (arXiv:2309.04662, Table 13)
_DEFAULT_MAX_INPUT_LENGTH = 256

# A sentence ends at a terminator (plus closing quotes/brackets) followed by whitespace, so that decimals
# and URLs are not split, or at a terminator of a script that does not need whitespace after it:
# CJK, Devanagari danda, Myanmar, Khmer, Tibetan, Ethiopic, Armenian and Arabic/Urdu full stops and question marks
_SENTENCE_END = re.compile(
    r"[.!?][\"'\u201d\u2019)\]]*(?=\s)"
    r"|[\u3002\uff01\uff1f\uff61\u0964\u0965\u104b\u17d4\u17d5\u0f0d\u0f0e\u1362\u0589\u061f\u06d4]"
)
_BYTE_PIECE = re.compile(r"<0x[0-9A-F]{2}>")
_WORD_START = "\u2581"


class _Piece(NamedTuple):
    piece: str
    surface: str
    begin: int


def _tokenize(tokenizer: SentencePieceProcessor, text: str) -> list[_Piece]:
    # copy the fields out: the proto pieces are invalid once the proto is garbage collected
    return [_Piece(p.piece, p.surface, p.begin) for p in tokenizer.EncodeAsImmutableProto(text).pieces]


def _continues_grapheme(prev: str, cur: str) -> bool:
    """Return True if `cur` starts inside the grapheme cluster that `prev` ends in.

    Covers combining marks (e.g. Thai, Indic and Khmer vowel signs), zero-width joiners,
    variation selectors, emoji skin tone modifiers and regional indicator (flag) pairs.
    """
    if not prev or not cur:
        return False
    first, last = cur[0], prev[-1]
    return (
        unicodedata.category(first) in ("Mn", "Mc", "Me")
        or first in "\u200d\ufe0e\ufe0f"
        or "\U0001f3fb" <= first <= "\U0001f3ff"
        or last == "\u200d"
        or ("\U0001f1e6" <= last <= "\U0001f1ff" and "\U0001f1e6" <= first <= "\U0001f1ff")
    )


def _can_cut_before(pieces: Sequence[_Piece], i: int) -> bool:
    """Return False if a cut before pieces[i] would split a character or a grapheme cluster.

    Characters missing from the vocabulary are encoded as a run of byte pieces,
    and only the last piece of the run carries the character as its surface.
    """
    prev = pieces[i - 1]
    if _BYTE_PIECE.fullmatch(prev.piece) and not prev.surface:
        return False
    return not _continues_grapheme(prev.surface, pieces[i].surface)


def _chunk_pieces(text: str, pieces: Sequence[_Piece], max_tokens: int) -> list[list[str]]:
    """Split the SentencePiece pieces of `text` into chunks of at most `max_tokens` tokens.

    Each cut is placed at the last sentence boundary that fits, else at the last word
    boundary, else at the last token boundary that does not split a character.
    """
    sentence_ends = {m.end() for m in _SENTENCE_END.finditer(text)}

    def at_sentence(i: int) -> bool:
        return pieces[i].begin in sentence_ends

    def at_word(i: int) -> bool:
        return pieces[i].piece.startswith(_WORD_START)

    chunks: list[list[str]] = []
    start = 0
    while len(pieces) - start > max_tokens:
        candidates = range(start + max_tokens, start, -1)
        cut = (
            next((i for i in candidates if at_sentence(i) and _can_cut_before(pieces, i)), None)
            or next((i for i in candidates if at_word(i) and _can_cut_before(pieces, i)), None)
            or next((i for i in candidates if _can_cut_before(pieces, i)), None)
            or start + max_tokens
        )
        chunks.append([p.piece for p in pieces[start:cut]])
        start = cut
    chunks.append([p.piece for p in pieces[start:]])
    return chunks


class ServiceException(Exception):
    pass


class TranslateRequest(TypedDict):
    origin_language: str
    input: str
    target_language: str


if os.getenv("CI") is not None:
    ctranslate2.set_random_seed(420)


class Service:
    def __init__(self, config: dict):
        global logger
        try:
            self.load_config(config)
            ctranslate2.set_log_level(config["log_level"])
            logger.setLevel(config["log_level"])
            setup_nextcloud_logging(os.environ["APP_ID"] + "_" + __name__, config["log_level"])

            with open("languages.json") as f:
                self.languages = json.loads(f.read())
        except Exception as e:
            raise ServiceException(
                "Error reading languages list, ensure languages.json is present in the project root"
            ) from e

    def get_languages(self) -> dict[str, str]:
        return self.languages

    def load_config(self, config: dict):
        config_copy = deepcopy(config)
        config_copy["loader"].pop("model_name", None)

        if "hf_model_path" in config_copy["loader"]:
            config_copy["loader"]["model_path"] = config_copy["loader"].pop("hf_model_path")

        self.config = config_copy

    def load_model(self):
        try:
            self.tokenizer = SentencePieceProcessor()
            self.tokenizer.Load(os.path.join(self.config["loader"]["model_path"], self.config["tokenizer_file"]))

            self.translator = ctranslate2.Translator(
                **{
                    "device": "cuda" if os.getenv("COMPUTE_DEVICE") == "CUDA" else "cpu",
                    **self.config["loader"],
                }
            )
        except KeyError as e:
            raise ServiceException(
                "Incorrect config file, ensure all required keys are present from the default config"
            ) from e
        except Exception as e:
            raise ServiceException("Error loading the translation model") from e

    def _join_chunks(self, chunks: list[str], target_language: str) -> str:
        """Join translated chunks respecting language-specific rules.

        No-space languages are joined without a separator, while other languages
        use a space. The translated chunks are already in the correct reading
        order, so their order should not be reversed.
        """
        chunks = [c.strip() for c in chunks if c.strip()]
        if not chunks:
            return ""

        separator = "" if target_language in _NO_SPACE_LANGUAGES else " "
        return separator.join(chunks)

    def translate(self, data: TranslateRequest) -> str:
        logger.debug(f"translating text to: {data['target_language']}")

        try:
            start = perf_counter()
            cleaned = clean_text(data["input"])
            max_input_length = self.config["inference"].get("max_input_length", _DEFAULT_MAX_INPUT_LENGTH)
            prefix = self.tokenizer.Encode(f"<2{data['target_language']}>", out_type=str)
            chunks = _chunk_pieces(cleaned, _tokenize(self.tokenizer, cleaned), max_input_length - len(prefix))

            # a generator lets translate_iterable stream and prefetch batches instead of materialising every chunk
            all_input_tokens = (prefix + chunk for chunk in chunks)

            results = list(self.translator.translate_iterable(
                all_input_tokens,
                batch_type="tokens",
                **self.config["inference"],
            ))

            if len(results) != len(chunks) or any(len(r.hypotheses) == 0 for r in results):
                raise ServiceException("Empty result returned from translator")

            # todo: handle multiple hypotheses
            translated_chunks = [self.tokenizer.Decode(r.hypotheses[0]) for r in results]

            translation = self._join_chunks(translated_chunks, data["target_language"])
            elapsed = perf_counter() - start
            logger.info(f"time taken: {elapsed:.2f}s")
        except Exception as e:
            raise ServiceException("Error translating the input text") from e

        logger.debug(f"Translated string: {translation}")
        return translation
