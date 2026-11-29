"""Long texts, in windows that a 512-token encoder reads whole.

multilingual-e5 reads at most 512 tokens and ignores the rest, so most of a
three-minute transcript, or a caption at its 2,200-character limit in some
scripts, would never be read. Every text is cut into overlapping windows
instead; each window is embedded on its own, and the scorer combines them
(the mean, and each topic's best window).

No model code here, so the fakes and CI use the same windows.
"""

WINDOW = 400  # tokens of text per window; e5's prefix and special tokens fit in the rest of 512
OVERLAP = 50  # so a phrase cut at one window's end is read whole by the next


def windows(ids: list, size: int = WINDOW, overlap: int = OVERLAP) -> list[list]:
    """Consecutive windows of at most `size` items, each overlapping the last by `overlap`.

    Every item is in at least one window. A text that fits in one window is
    one window; an empty one is none.
    """
    if not 0 <= overlap < size:
        raise ValueError("overlap must be at least 0 and less than size")
    if len(ids) <= size:
        return [list(ids)] if ids else []
    step = size - overlap
    out = [list(ids[start : start + size]) for start in range(0, len(ids) - overlap, step)]
    return out
