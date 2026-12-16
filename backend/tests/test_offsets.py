"""Python counts code points, the browser's editor counts UTF-16 units. A highlight lands on the
wrong characters if the two are mixed up (SPEC.md §5.2, TextRange)."""

import pytest

from app.offsets import utf16_offset


@pytest.mark.parametrize(
    ("text", "index", "expected"),
    [
        pytest.param("SELECT 1", 7, 7, id="ascii-is-unchanged"),
        pytest.param("'Привіт' x", 9, 9, id="cyrillic-is-one-unit-per-letter"),
        pytest.param("'😀' x", 4, 5, id="emoji-counts-as-two-units"),
        pytest.param("😀😀x", 2, 4, id="every-earlier-emoji-adds-one"),
        pytest.param("x😀", 1, 1, id="emoji-after-the-index-does-not-count"),
        pytest.param("éx", 2, 2, id="combining-accent-is-its-own-unit"),
        pytest.param("a😀", 2, 3, id="end-of-text"),
        pytest.param("", 0, 0, id="empty-text"),
    ],
)
def test_converts_code_point_index_to_utf16_offset(text: str, index: int, expected: int) -> None:
    assert utf16_offset(text, index) == expected
