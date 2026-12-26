"""CJK + English hybrid tokenization & BM25 query planning for native SQLite FTS5."""

from __future__ import annotations

import re
import unicodedata

# Matches contiguous CJK Unified Ideographs (and common CJK extensions)
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
# Matches Latin/numeric/identifier tokens (keeps kebab-case/snake_case pieces searchable)
_WORD_RUN = re.compile(r"[a-z0-9][a-z0-9_.-]*")

# High-frequency English conversational/interrogative stopwords stripped during query planning
# (NEVER stripped from index_tokens so exact phrase/code lookups remain intact).
_EN_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "above",
        "after",
        "again",
        "ago",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "currently",
        "d",
        "did",
        "do",
        "does",
        "doing",
        "done",
        "during",
        "each",
        "either",
        "else",
        "even",
        "ever",
        "every",
        "few",
        "first",
        "for",
        "from",
        "get",
        "give",
        "go",
        "going",
        "got",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "kind",
        "last",
        "like",
        "likely",
        "ll",
        "long",
        "m",
        "made",
        "make",
        "many",
        "may",
        "me",
        "might",
        "more",
        "most",
        "much",
        "must",
        "my",
        "name",
        "need",
        "never",
        "new",
        "no",
        "not",
        "now",
        "of",
        "off",
        "on",
        "one",
        "only",
        "or",
        "other",
        "our",
        "out",
        "over",
        "own",
        "please",
        "re",
        "recent",
        "recently",
        "s",
        "said",
        "same",
        "say",
        "see",
        "she",
        "should",
        "since",
        "so",
        "some",
        "still",
        "such",
        "t",
        "take",
        "tell",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "thing",
        "things",
        "this",
        "those",
        "through",
        "time",
        "to",
        "told",
        "too",
        "two",
        "under",
        "up",
        "us",
        "use",
        "used",
        "using",
        "ve",
        "very",
        "want",
        "was",
        "way",
        "we",
        "well",
        "went",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "whose",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
    }
)

_ZH_STOPWORDS = frozenset(
    {
        "我们",
        "你们",
        "他们",
        "什么",
        "怎么",
        "如何",
        "为什么",
        "哪个",
        "哪些",
        "一下",
        "这个",
        "那个",
        "可以",
        "请问",
        "帮我",
        "之前",
        "上次",
        "现在",
        "目前",
        "还是",
        "以及",
        "因为",
        "所以",
        "如果",
        "但是",
        "然后",
        "已经",
        "就是",
        "一个",
        "没有",
        "不是",
        "打算",
        "准备",
        "有没有",
        "是不是",
    }
)

_ZH_SINGLE_CHAR_STOPWORDS = frozenset(
    {
        "我",
        "你",
        "他",
        "她",
        "它",
        "的",
        "了",
        "着",
        "过",
        "是",
        "在",
        "有",
        "和",
        "与",
        "或",
        "及",
        "从",
        "到",
        "对",
        "为",
        "把",
        "被",
        "给",
        "向",
        "往",
        "将",
        "就",
        "都",
        "也",
        "还",
        "又",
        "很",
        "更",
        "最",
        "这",
        "那",
        "哪",
        "吗",
        "呢",
        "啊",
        "吧",
        "呀",
        "么",
        "时",
        "中",
        "上",
        "下",
        "里",
        "内",
        "外",
        "个",
        "些",
        "于",
        "之",
        "而",
        "以",
        "按",
    }
)

_ZH_SINGLE_STOPWORDS = frozenset(
    "的了吗呢吧啊呀哦哇嘛在把被给让向从到和与或及而但早就也都还又很太更最里中上下之这那哪谁啥么些个为过着一用我有你是他她它"
)

_ZH_STOP_PHRASES: tuple[str, ...] = (
    "是不是",
    "有没有",
    "为什么",
    "怎么样",
    "怎么",
    "如何",
    "什么",
    "哪些",
    "哪个",
    "我们",
    "你们",
    "他们",
    "之前",
    "上次",
    "现在",
    "目前",
    "还是",
    "以及",
    "因为",
    "所以",
    "如果",
    "但是",
    "然后",
    "已经",
    "就是",
    "一个",
    "一篇",
    "没有",
    "不是",
    "打算",
    "准备",
    "请问",
    "帮我",
    "一下",
    "这个",
    "那个",
    "可以",
    "还能",
    "继续",
    "当时",
    "分别",
    "各自",
    "主要",
    "必须",
    "应该",
    "其实",
    "到底",
    "究竟",
    "里面",
)
_ZH_GRAMMAR_SPLIT_RE = re.compile("[" + "".join(sorted(_ZH_SINGLE_STOPWORDS)) + r"\s]+")

_ZH_PARTICLE_CHARS = frozenset(
    {
        "的",
        "了",
        "着",
        "过",
        "是",
        "吗",
        "呢",
        "啊",
        "吧",
        "呀",
        "么",
        "们",
        "它",
        "她",
        "他",
        "我",
        "你",
        "这",
        "那",
        "什",
        "里",
    }
)

def normalize_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


_EN_DERIVATION = re.compile(r"^([a-z]{3,}i[zs])(?:e|ers?|ations?)$")


def _en_stem(word: str) -> str:
    """Lightweight deterministic English morphological stemmer for FTS5 query/index alignment."""
    if len(word) < 5 or not word.isalpha():
        return word
    # Keep the distinctive -iz/-is stem shared by a verb, its agent and its
    # process (e.g. normalize, normalizer, normalization). Prefix queries
    # still find full words in existing indexes; don't strip arbitrary -er.
    if derived := _EN_DERIVATION.fullmatch(word):
        return derived[1]
    if word.endswith("ies") and len(word) >= 5:
        return word[:-3] + "y"
    if word.endswith("ied") and len(word) >= 5:
        return word[:-3] + "y"
    if word.endswith("ing") and len(word) >= 6:
        stem = word[:-3]
        if len(stem) >= 4 and stem[-1] == stem[-2]:
            stem = stem[:-1]
        return stem
    if word.endswith("ed") and len(word) >= 5:
        stem = word[:-2]
        if len(stem) >= 4 and stem[-1] == stem[-2]:
            stem = stem[:-1]
        return stem
    if word.endswith("es") and len(word) >= 5 and word[-3] in {"s", "x", "z", "h"}:
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) >= 5:
        return word[:-1]
    return word


def index_tokens(text: str) -> str:
    """Produce FTS5-indexable text supporting 1-char, 2-char, and multi-char CJK + English."""
    if not text:
        return ""
    norm = normalize_text(text)
    tokens: list[str] = []

    for match in _WORD_RUN.finditer(norm):
        word = match.group(0).strip(".-_")
        if not word:
            continue
        tokens.append(word)
        stem = _en_stem(word)
        if stem != word and len(stem) >= 3:
            tokens.append(stem)
        if any(sep in word for sep in (".", "-", "_")):
            for sub in re.split(r"[._-]+", word):
                if sub and sub != word:
                    tokens.append(sub)

    for match in _CJK_RUN.finditer(norm):
        run = match.group(0)
        # Emit all bigrams for crisp 2+ char matching and individual chars for 1-char queries.
        for ch in run:
            tokens.append(ch)
        for i in range(len(run) - 1):
            tokens.append(run[i : i + 2])

    return " ".join(tokens)


def _extract_query_clauses(raw_query: str) -> tuple[list[str], int]:
    """Extract salient FTS5 clauses plus the count of distinct conceptual units."""
    norm = normalize_text(raw_query).strip()
    if not norm:
        return [], 0

    latin_all: list[str] = []
    latin_salient: list[str] = []
    seen_words: set[str] = set()

    for match in _WORD_RUN.finditer(norm):
        word = match.group(0).strip(".-_")
        if not word:
            continue
        safe = word.replace('"', "")
        if not safe or safe in seen_words:
            continue
        seen_words.add(safe)
        latin_all.append(safe)
        # Skip single-letter contraction debris and conversational stopwords
        if len(safe) == 1 and not safe.isdigit():
            continue
        if safe in _EN_STOPWORDS:
            continue
        latin_salient.append(safe)

    # Fall back to non-empty Latin words if every word was a stopword (e.g. query="go")
    chosen_latin = latin_salient if latin_salient else [w for w in latin_all if len(w) >= 2]

    clauses: list[str] = []
    seen_expr: set[str] = set()
    concept_count = 0

    for safe in chosen_latin:
        concept_count += 1
        stem = _en_stem(safe)
        if "." in safe:
            expr = f'"{safe}"'
        elif stem != safe and len(stem) >= 4:
            # Prefix on stem covers both inflected and base forms; include exact if stem diverges (e.g. stories -> story)
            expr = f'"{stem}"*' if safe.startswith(stem) else f'("{safe}" OR "{stem}"*)'
        elif len(safe) >= 3:
            expr = f'"{safe}"*'
        else:
            expr = f'"{safe}"'
        if expr not in seen_expr:
            seen_expr.add(expr)
            clauses.append(expr)

    cjk_runs = [m.group(0) for m in _CJK_RUN.finditer(norm)]
    for run in cjk_runs:
        if (
            run in _ZH_STOPWORDS
            or (len(run) == 1 and run in _ZH_SINGLE_CHAR_STOPWORDS)
        ) and (chosen_latin or len(cjk_runs) > 1):
            continue
        if len(run) == 1 and run in _ZH_SINGLE_STOPWORDS and (chosen_latin or len(cjk_runs) > 1):
            continue
        # Treat long Chinese natural-language sentences as multi-concept queries
        if len(run) >= 7:
            concept_count += max(2, len(run) // 4)
        else:
            concept_count += 1
        if len(run) == 1:
            expr = f'"{run}"'
            if expr not in seen_expr:
                seen_expr.add(expr)
                clauses.append(expr)
        else:
            run_bigrams: list[str] = []
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if len(run) >= 4 and (
                    bg in _ZH_STOPWORDS
                    or bg[0] in _ZH_PARTICLE_CHARS
                    or bg[1] in _ZH_PARTICLE_CHARS
                ):
                    continue
                run_bigrams.append(bg)
            if not run_bigrams:
                run_bigrams = [run[i : i + 2] for i in range(len(run) - 1)]
            for bg in run_bigrams:
                expr = f'"{bg}"'
                if expr not in seen_expr:
                    seen_expr.add(expr)
                    clauses.append(expr)

    return clauses[:36], concept_count


def fts_match_query(raw_query: str) -> str:
    """Convert a free-form Chinese/English query into a stopword-aware precision FTS5 `AND` query."""
    clauses, _ = _extract_query_clauses(raw_query)
    if not clauses:
        return ""
    return " AND ".join(clauses)


def fts_match_query_or(raw_query: str) -> str:
    """Build a BM25-ranked `OR` recall query for multi-concept natural-language queries.

    Returns `""` when the query contains only a single crisp concept (e.g., an exact CJK
    codeword like `"松针蓝七号"` or single identifier) so single-concept precision queries
    never fall back to noisy partial-bigram matches.
    """
    clauses, concept_count = _extract_query_clauses(raw_query)
    if len(clauses) < 2 or concept_count < 2:
        return ""
    return " OR ".join(clauses)


def extract_salient_query_units(
    raw_query: str,
    *,
    project: str | None = None,
) -> list[tuple[str, str, str | tuple[str, ...]]]:
    """Extract content-bearing EN/ZH query units for relevance and coverage scoring.

    Strips conversational stopwords, CJK grammatical particles, and (when non-project units exist)
    explicit project-slug tokens so project tags alone cannot satisfy content matching.
    """
    norm = normalize_text(raw_query).strip()
    if not norm:
        return []

    proj_tokens: set[str] = set()
    if project:
        for m in _WORD_RUN.finditer(normalize_text(project)):
            for part in re.split(r"[._-]+", m.group(0)):
                if len(part) >= 2:
                    proj_tokens.add(part)
                    proj_tokens.add(_en_stem(part))

    content_units: list[tuple[str, str, str | tuple[str, ...]]] = []
    project_units: list[tuple[str, str, str | tuple[str, ...]]] = []
    seen: set[str] = set()

    for match in _WORD_RUN.finditer(norm):
        word = match.group(0).strip(".-_")
        if not word or (len(word) == 1 and not word.isdigit()) or word in _EN_STOPWORDS:
            continue
        if word in seen:
            continue
        seen.add(word)
        stem = _en_stem(word)
        item: tuple[str, str, str] = ("en", word, stem)
        if word in proj_tokens or stem in proj_tokens:
            project_units.append(item)
        else:
            content_units.append(item)

    for match in _CJK_RUN.finditer(norm):
        seg = match.group(0)
        for sp in _ZH_STOP_PHRASES:
            seg = seg.replace(sp, " ")
        for chunk in _ZH_GRAMMAR_SPLIT_RE.split(seg):
            chunk = chunk.strip()
            if not chunk or chunk in seen:
                continue
            seen.add(chunk)
            if len(chunk) == 1:
                content_units.append(("zh1", chunk, (chunk,)))
            else:
                bgs = tuple(chunk[i : i + 2] for i in range(len(chunk) - 1))
                content_units.append(("zh", chunk, bgs))

    if content_units:
        return content_units
    if project_units:
        return project_units
    # Last resort if query consisted solely of stopwords
    fallback: list[tuple[str, str, str | tuple[str, ...]]] = []
    for match in _WORD_RUN.finditer(norm):
        w = match.group(0).strip(".-_")
        if len(w) >= 2:
            fallback.append(("en", w, _en_stem(w)))
    for match in _CJK_RUN.finditer(norm):
        run = match.group(0)
        if len(run) == 1:
            fallback.append(("zh1", run, (run,)))
        else:
            fallback.append(("zh", run, tuple(run[i : i + 2] for i in range(len(run) - 1))))
    return fallback


def score_query_salience(
    units: list[tuple[str, str, str | tuple[str, ...]]],
    *,
    title: str = "",
    body: str = "",
) -> tuple[float, float, float, int]:
    """Score `(matched_weight, total_weight, coverage, exact_unit_hits)` of a doc against query units."""
    if not units:
        return 0.0, 0.0, 0.0, 0
    doc = normalize_text(f"{title}\n{body}")
    if not doc.strip():
        total_w = sum(0.5 if kind == "zh1" else 1.0 for kind, _, _ in units)
        return 0.0, total_w, 0.0, 0

    doc_en: set[str] = set()
    for match in _WORD_RUN.finditer(doc):
        word = match.group(0).strip(".-_")
        if not word:
            continue
        doc_en.add(word)
        stem = _en_stem(word)
        if len(stem) >= 3:
            doc_en.add(stem)
        if any(sep in word for sep in (".", "-", "_")):
            for sub in re.split(r"[._-]+", word):
                if sub:
                    doc_en.add(sub)
                    sub_stem = _en_stem(sub)
                    if len(sub_stem) >= 3:
                        doc_en.add(sub_stem)

    matched = 0.0
    total = 0.0
    exact_hits = 0
    for kind, val, aux in units:
        weight = 0.5 if kind == "zh1" else 1.0
        total += weight
        if kind == "en":
            assert isinstance(aux, str)
            hit = (val in doc_en) or (aux in doc_en)
            if not hit and len(aux) >= 4:
                hit = any(
                    (t.startswith(aux) and len(t) - len(aux) <= 4)
                    or (aux.startswith(t) and len(t) >= 4 and len(aux) - len(t) <= 4)
                    for t in doc_en
                )
            if not hit and ("-" in val or "_" in val):
                sub_parts = [s for s in re.split(r"[-_]", val) if len(s) >= 2]
                hit = bool(sub_parts) and all(s in doc_en or _en_stem(s) in doc_en for s in sub_parts)
            if hit:
                matched += 1.0
                exact_hits += 1
        elif kind == "zh1":
            if val in doc:
                matched += 0.5
                exact_hits += 1
        else:
            if val in doc:
                matched += 1.0
                exact_hits += 1
            else:
                bgs = aux
                bg_hits = sum(1 for bg in bgs if bg in doc)
                if bg_hits:
                    matched += bg_hits / len(bgs)
                    if bg_hits >= 2 or len(bgs) == 1:
                        exact_hits += 1
    coverage = matched / max(1e-6, total)
    return matched, total, coverage, exact_hits
