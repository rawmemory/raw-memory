"""Resolve a recorder highlight against a nearby, time-aligned L0 speech turn."""

from __future__ import annotations

import math
import re
from typing import Any

MAX_INTERVENING_UNSLOTTED_SPANS = 3
MAX_INTERVENING_GAP_ALNUM = 48
MAX_INTERVENING_GAP_SECONDS = 12.0

_BENIGN_PUNCT_TABLE = str.maketrans(
    {
        "，": ",",
        "？": "?",
        "！": "!",
        "：": ":",
    }
)
_BENIGN_PUNCT_CHARS = frozenset(",。?!:")
_BENIGN_CJK_SPACE_AFTER = frozenset(",?!:")
_TRAILING_ELLIPSIS_RE = re.compile(r"(?:…|\.{3,}|。{3,})+$")


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _is_ascii_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def dialogue_pair_lengths_ok(first_text: str, reply_text: str) -> bool:
    """Allow a 2-char CJK turn (e.g. 好的/可以/收到) when paired with a >=4-alnum partner turn."""
    a = sum(ch.isalnum() for ch in first_text)
    b = sum(ch.isalnum() for ch in reply_text)
    if a >= 3 and b >= 3:
        return True
    if a >= 4 and sum(1 for ch in reply_text if _is_cjk(ch)) >= 2:
        return True
    return b >= 4 and sum(1 for ch in first_text if _is_cjk(ch)) >= 2


def _benign_normalize_with_spans(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Normalize whitespace runs and full/half-width `, . ? ! :`, tracking original spans.

    Preserves case, numeric signs (`-`), decimal dots (`\\d\\.\\d` never conflated with `。`),
    and punctuation identity (`?` vs `!`).
    """
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            start = i
            while i < n and text[i].isspace():
                i += 1
            chars.append(" ")
            spans.append((start, i))
        else:
            if ch == ".":
                is_decimal = (
                    0 < i < n - 1
                    and _is_ascii_digit(text[i - 1])
                    and _is_ascii_digit(text[i + 1])
                )
                chars.append("." if is_decimal else "。")
            else:
                chars.append(ch.translate(_BENIGN_PUNCT_TABLE))
            spans.append((i, i + 1))
            i += 1
    out_chars: list[str] = []
    out_spans: list[tuple[int, int]] = []
    m = len(chars)
    for idx, ch in enumerate(chars):
        if ch == " ":
            prev_ch = chars[idx - 1] if idx > 0 else ""
            next_ch = chars[idx + 1] if idx + 1 < m else ""
            prev2_ch = chars[idx - 2] if idx > 1 else ""
            if (
                (prev_ch in _BENIGN_PUNCT_CHARS and _is_cjk(next_ch))
                or (_is_cjk(prev_ch) and next_ch in _BENIGN_PUNCT_CHARS)
                or (prev_ch in _BENIGN_CJK_SPACE_AFTER and _is_cjk(prev2_ch))
            ):
                continue
        out_chars.append(ch)
        out_spans.append(spans[idx])
    while out_chars and out_chars[0] == " ":
        out_chars.pop(0)
        out_spans.pop(0)
    while out_chars and out_chars[-1] == " ":
        out_chars.pop()
        out_spans.pop()
    return "".join(out_chars), out_spans


def find_benign_substring(quote: str, target: str) -> str | None:
    """Return the exact literal substring of `target` matching `quote` under benign normalization."""
    if not quote or not target:
        return None
    clean_q = quote.strip()
    clean_q = _TRAILING_ELLIPSIS_RE.sub("", clean_q).strip().strip("“”\"'「」『』").strip()
    clean_q = _TRAILING_ELLIPSIS_RE.sub("", clean_q).strip()
    if not clean_q:
        return None
    if clean_q in target:
        return clean_q
    norm_q, _ = _benign_normalize_with_spans(clean_q)
    if not norm_q:
        return None
    norm_target, spans = _benign_normalize_with_spans(target)
    pos = norm_target.find(norm_q)
    if pos < 0:
        return None
    orig_start = spans[pos][0]
    orig_end = spans[pos + len(norm_q) - 1][1]
    return target[orig_start:orig_end]


def _seconds(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 86_400 and math.isfinite(value)


def pair_gap_ok(
    spans: list[Any],
    left_idx: int,
    right_idx: int,
    original: str,
    left_end: int,
    right_start: int,
    *,
    max_unslotted: int = MAX_INTERVENING_UNSLOTTED_SPANS,
    max_gap_alnum: int = MAX_INTERVENING_GAP_ALNUM,
    max_gap_seconds: float = MAX_INTERVENING_GAP_SECONDS,
) -> bool:
    """Validate the gap between two attributed spans in `spans`.

    Adjacent spans allow only non-alphanumeric separator characters.
    Bounded intervening spans (`1..max_unslotted`) are allowed ONLY when every
    intervening span has `speaker_slot is None`, total gap alnum <= `max_gap_alnum`,
    every alphanumeric char in the gap is accounted for sequentially by those
    intervening spans, and numeric timestamps (when present) satisfy
    `0 <= right.start - left.end <= max_gap_seconds`.
    """
    if (
        not isinstance(spans, list)
        or not (0 <= left_idx < right_idx < len(spans))
        or not (0 <= left_end <= right_start <= len(original))
    ):
        return False
    gap = original[left_end:right_start]
    intervening = right_idx - left_idx - 1
    if intervening == 0:
        return not any(ch.isalnum() for ch in gap)
    if intervening > max_unslotted:
        return False
    if sum(ch.isalnum() for ch in gap) > max_gap_alnum:
        return False
    left_span = spans[left_idx]
    right_span = spans[right_idx]
    if not isinstance(left_span, dict) or not isinstance(right_span, dict):
        return False
    left_end_t = left_span.get("end")
    right_start_t = right_span.get("start")
    if left_end_t is not None or right_start_t is not None:
        if not (_seconds(left_end_t) and _seconds(right_start_t)):
            return False
        delta = float(right_start_t) - float(left_end_t)
        if not (0.0 <= delta <= max_gap_seconds):
            return False
    gap_cursor = 0
    for k in range(left_idx + 1, right_idx):
        mid = spans[k]
        if not isinstance(mid, dict) or mid.get("speaker_slot") is not None:
            return False
        mid_text = mid.get("text")
        if not isinstance(mid_text, str):
            return False
        mid_clean = mid_text.strip()
        if not mid_clean:
            continue
        pos = gap.find(mid_clean, gap_cursor)
        if pos < 0:
            return False
        if any(ch.isalnum() for ch in gap[gap_cursor:pos]):
            return False
        gap_cursor = pos + len(mid_clean)
    return not any(ch.isalnum() for ch in gap[gap_cursor:])


def offsets(context: dict[str, Any]) -> list[float]:
    markers = context.get("markers")
    if not isinstance(markers, list):
        return []
    duration = context.get("duration_seconds")
    out = []
    for m in markers[-64:]:
        if not isinstance(m, dict):
            continue
        value = m.get("offsetSeconds", m.get("offset_seconds", m.get("offset")))
        if _seconds(value) and (
            duration is None or (_seconds(duration) and value <= duration + 0.05)
        ):
            out.append(float(value))
    return sorted(set(out), reverse=True)


def marked_turns(context: dict[str, Any], spans: Any, original: str) -> list[dict[str, Any]]:
    """Prefer the utterance just heard. Silence cannot highlight a distant sentence.

    The app stores segment-relative seconds. Never derive text from a marker,
    a free-form label, or an ASR span not actually found in the raw transcript.
    """
    marks = offsets(context)
    if not marks or not isinstance(spans, list):
        return []
    timed = []
    for s in spans:
        if not isinstance(s, dict) or not isinstance(s.get("text"), str) or not s["text"].strip():
            continue
        start, end = s.get("start"), s.get("end")
        if not _seconds(start) or not _seconds(end) or start >= end:
            continue
        timed.append(s)
    found = []
    for mark in marks:
        nearby = (s for s in timed if s["start"] <= mark + 0.05 and mark - s["end"] <= 15)
        best = min(
            nearby, key=lambda s: (max(0, mark - s["end"]), abs(mark - s["start"])), default=None
        )
        if best and best not in found and original.count(best["text"]) == 1:
            found.append(best)
    return found


def reviewed_words(context: dict[str, Any], original: str) -> tuple[str, ...] | None:
    """Rehydrate only the reviewed words. Invalid positions cannot unlock an entire segment.

    Missing positions distinguish legacy reviews. Never look for a nearest
    substitute sentence after the transcript has changed.
    """
    if "speaker_evidence" not in context:
        return None
    spans = context["speaker_evidence"]
    expected = {"personal_note": 1, "dialogue": 2}.get(str(context.get("speaker_assessment")))
    if not isinstance(spans, list) or len(spans) != expected:
        return ()
    words = []
    cursor = 0
    for pair in spans:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(type(i) is int for i in pair)
            or not cursor <= pair[0] < pair[1] <= len(original)
        ):
            return ()
        quote = original[pair[0] : pair[1]]
        if not quote.strip() or len(quote) > 420 or original.count(quote) != 1:
            return ()
        cursor = pair[1]
        words.append(quote)
    return tuple(words)


def _late_exchange_excerpt(spans: Any, body: str, limit: int) -> str | None:
    if len(body) <= limit or limit <= 0 or not isinstance(spans, list):
        return None
    has_usable_prefix_pair = False
    first_pair: tuple[int, int] | None = None
    first_usable_pair: tuple[int, int] | None = None
    first_usable_pair_any: tuple[int, int] | None = None
    last_idx: int | None = None
    last_slot: int | None = None
    last_start = 0
    last_end = 0
    last_text = ""
    cursor = 0
    for idx, span in enumerate(spans):
        if not isinstance(span, dict):
            last_idx = None
            last_slot = None
            continue
        slot = span.get("speaker_slot")
        text = span.get("text")
        if slot is None:
            if not isinstance(text, str):
                last_idx = None
                last_slot = None
                continue
            clean = text.strip()
            if clean:
                pos = body.find(clean, cursor)
                if pos < 0 or any(ch.isalnum() for ch in body[cursor:pos]):
                    last_idx = None
                    last_slot = None
                    continue
                cursor = pos + len(clean)
            continue
        if (
            type(slot) is not int
            or not 1 <= slot <= 16
            or not isinstance(text, str)
            or not text.strip()
        ):
            last_idx = None
            last_slot = None
            continue
        start = body.find(text, cursor)
        if start < 0:
            last_idx = None
            last_slot = None
            continue
        end = start + len(text)
        if (
            last_idx is not None
            and last_slot is not None
            and slot != last_slot
            and pair_gap_ok(spans, last_idx, idx, body, last_end, start)
        ):
            is_usable = (
                dialogue_pair_lengths_ok(last_text.strip(), text.strip())
                and body.count(last_text.strip()) == 1
                and body.count(text.strip()) == 1
            )
            if end <= limit and is_usable:
                has_usable_prefix_pair = True
            if first_pair is None:
                first_pair = (last_start, end)
            if first_usable_pair_any is None and is_usable:
                first_usable_pair_any = (last_start, end)
            if first_usable_pair is None and is_usable and end - last_start <= limit:
                first_usable_pair = (last_start, end)
        last_idx = idx
        last_slot = slot
        last_start = start
        last_end = end
        last_text = text
        cursor = end
    if has_usable_prefix_pair:
        return None
    chosen = first_usable_pair or first_usable_pair_any or first_pair
    if chosen is None:
        return None
    left_start, right_end = chosen
    if right_end - left_start <= limit:
        pad = (limit - (right_end - left_start)) // 2
        win_start = max(0, left_start - pad)
    else:
        mid = (left_start + right_end) // 2
        win_start = max(0, mid - limit // 2)
    win_end = min(len(body), win_start + limit)
    win_start = max(0, win_end - limit)
    return body[win_start:win_end]


def highlighted_excerpt(payload: dict[str, Any], body: str, limit: int) -> str | None:
    """Keep adjacent speakers for dialogue, but never truncate away the highlighted turn."""
    context = payload.get("context")
    content = payload.get("content")
    if not isinstance(context, dict) or not isinstance(content, dict):
        return None
    reviewed = reviewed_words(context, body)
    if reviewed:
        return " ".join(reviewed)[:limit]
    spans = content.get("spans")
    matches = marked_turns(context, spans, body)
    if not matches:
        return _late_exchange_excerpt(spans, body, limit)
    hit = matches[0]
    index = spans.index(hit)
    pos = body.index(hit["text"])
    left = pos
    right = pos + len(hit["text"])
    for side in (-1, 1):
        other = index + side
        if other < 0 or other >= len(spans):
            continue
        turn = spans[other]
        if not isinstance(turn, dict) or not isinstance(turn.get("text"), str) or not turn["text"]:
            continue
        if not _seconds(turn.get("start")) or not _seconds(turn.get("end")):
            continue
        gap = hit["start"] - turn["end"] if side < 0 else turn["start"] - hit["end"]
        if not 0 <= gap <= 8:
            continue
        text = turn["text"]
        start = body.rfind(text, 0, pos) if side < 0 else body.find(text, right)
        if start < 0:
            continue
        lo, hi = min(start, left), max(start + len(text), right)
        if hi - lo <= limit:
            left, right = lo, hi
    return body[left:right]


def matches_reviewed_turn(event: dict[str, Any], quote: str) -> bool:
    """A true sentence from a different minute cannot replace a marked personal note."""
    context = event["context"]
    reviewed = reviewed_words(context, event["body_text"])
    if reviewed is not None:
        return bool(quote) and any(
            find_benign_substring(quote, words) is not None for words in reviewed
        )
    if context.get("speaker_assessment") != "personal_note":
        return True
    if context.get("transcript_status") == "human_verified" and context.get("verified_at_ms"):
        return True
    turns = marked_turns(context, event.get("spans"), event["body_text"])
    return bool(quote) and any(
        find_benign_substring(quote, hit["text"]) is not None for hit in turns
    )
