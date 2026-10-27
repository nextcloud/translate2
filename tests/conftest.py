#
# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: MIT
#
"""Shared test fixtures"""

import glob
import os

import pytest

os.environ.setdefault("APP_ID", "translate2")


@pytest.fixture(scope="session")
def tokenizer():
    from sentencepiece import SentencePieceProcessor

    paths = glob.glob(os.path.join(os.path.dirname(__file__), "..", "models", "**", "spiece.model"), recursive=True)
    path = os.environ.get("TRANSLATE2_TOKENIZER") or (paths[0] if paths else None)
    if path is None:
        pytest.skip("tokenizer not found, set TRANSLATE2_TOKENIZER to the model's spiece.model")
    tok = SentencePieceProcessor()
    tok.Load(path)
    return tok
