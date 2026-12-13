"""Pure-Python Sentiment + TF-IDF + BM25F Local & Global Ranking Engine (1-10 scale)."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

STOPWORDS = frozenset(
    {
        "yang", "dan", "di", "ke", "dari", "pada", "untuk", "dengan", "atau",
        "ini", "itu", "juga", "adalah", "sebagai", "dalam", "oleh", "serta",
        "agar", "karena", "saat", "bisa", "dapat", "sangat", "sekali", "lebih",
        "kurang", "sudah", "telah", "akan", "masih", "belum", "tidak", "bukan",
        "ada", "para", "bagi", "secara", "antara", "terhadap", "melalui",
        "tentang", "seperti", "hanya", "namun", "tetapi", "tapi", "jika",
        "bila", "kalau", "ketika", "setelah", "sebelum", "seluruh", "semua",
        "banyak", "sedikit", "cukup", "nya", "pun", "lah", "kah", "stand",
        "stan", "booth", "pameran", "produk", "karya", "aplikasi", "kelompok",
        "presentasi", "persentasi", "kelas", "sesi", "the", "and",
        "for", "with", "this", "that", "are", "was", "were", "from", "into",
    }
)

POSITIVE_WORDS = frozenset(
    {
        "bagus", "keren", "inovatif", "bermanfaat", "membantu", "mudah", "cepat",
        "rapi", "akurat", "stabil", "kreatif", "solutif", "hebat", "mantap",
        "efisien", "canggih", "jelas", "menarik", "responsif", "lengkap",
        "berguna", "praktis", "rekomendasi", "memukau", "unggul", "lancar",
        "nyaman", "intuitif", "baik", "luar", "terbaik", "profesional", "solid",
        "komunikatif", "informatif", "terstruktur", "runtut", "lantang",
        "interaktif", "menguasai", "antusias", "tepat", "memahami",
        "good", "great", "awesome", "helpful", "fast", "clean", "innovative",
        "useful", "accurate", "smart", "amazing", "best", "smooth", "friendly",
        "engaging", "clear", "structured", "confident",
    }
)

NEGATIVE_WORDS = frozenset(
    {
        "buruk", "jelek", "lambat", "lemot", "error", "bug", "susah", "sulit",
        "bingung", "membingungkan", "ribet", "mahal", "crash", "lag", "kecil",
        "buram", "gagal", "berantakan", "terbatas", "kasar", "monoton", "macet",
        "telat", "delay", "kurang", "minim", "bocor", "rusak", "panas", "berat",
        "pelan", "gugup", "terbata", "berbelit", "kaku", "putus", "bising",
        "mendengung", "membosankan", "pasif",
        "bad", "slow", "hard", "confusing", "broken", "fail", "laggy", "noisy",
        "unstable", "weak", "poor", "ugly", "incomplete", "unclear", "rushed", "boring",
    }
)

NEGATIONS = frozenset({"tidak", "tak", "kurang", "belum", "bukan", "jangan", "no", "not"})

TOKEN_RE = re.compile(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)?")
WORD_RE = re.compile(r"[a-zA-Z0-9\u00C0-\u024F]+(?:-[a-zA-Z0-9\u00C0-\u024F]+)*")


def extract_words(text: str) -> list[str]:
    """Return lowercased word tokens for word-count and duplicate-review checks."""
    if not text:
        return []
    return [m.group(0).lower() for m in WORD_RE.finditer(text)]


def count_words(text: str) -> int:
    """Count words in a review comment."""
    return len(extract_words(text))


def count_unique_deep_reviews(comments: list[str], min_words: int = 12) -> int:
    """Count deep reviews (>= min_words) that are not copy-paste duplicates."""
    accepted_texts: list[str] = []
    accepted_word_sets: list[set[str]] = []
    accepted_shingles: list[set[tuple[str, ...]]] = []

    for raw in comments:
        words = extract_words(raw)
        if len(words) < min_words:
            continue
        norm_text = " ".join(words)
        if norm_text in accepted_texts:
            continue

        word_set = set(words)
        shingles = (
            {tuple(words[i : i + 3]) for i in range(len(words) - 2)}
            if len(words) >= 3
            else set()
        )

        is_duplicate = False
        for prev_words, prev_shingles in zip(accepted_word_sets, accepted_shingles):
            if shingles and prev_shingles:
                union_s = len(shingles | prev_shingles)
                if union_s > 0 and (len(shingles & prev_shingles) / union_s) >= 0.50:
                    is_duplicate = True
                    break
            union_w = len(word_set | prev_words)
            if union_w > 0 and (len(word_set & prev_words) / union_w) >= 0.78:
                is_duplicate = True
                break

        if not is_duplicate:
            accepted_texts.append(norm_text)
            accepted_word_sets.append(word_set)
            accepted_shingles.append(shingles)

    return len(accepted_texts)


def tokenize(text: str, remove_stopwords: bool = True) -> list[str]:
    """Normalize and tokenize text into lowercase alphanumeric/hyphenated terms."""
    if not text:
        return []
    tokens = [m.group(0).lower() for m in TOKEN_RE.finditer(text)]
    if remove_stopwords:
        return [t for t in tokens if len(t) > 1 and t not in STOPWORDS]
    return [t for t in tokens if len(t) > 1]


def analyze_sentiment_keywords(text: str) -> dict[str, Any]:
    """Extract positive & negative keywords (with basic negation handling) from review text."""
    raw_tokens = tokenize(text, remove_stopwords=False)
    pos_found: list[str] = []
    neg_found: list[str] = []

    for idx, tok in enumerate(raw_tokens):
        prev_tok = raw_tokens[idx - 1] if idx > 0 else ""
        is_negated = prev_tok in NEGATIONS

        if tok in POSITIVE_WORDS:
            if is_negated:
                neg_found.append(f"{prev_tok} {tok}")
            else:
                pos_found.append(tok)
        elif tok in NEGATIVE_WORDS:
            if is_negated:
                pos_found.append(f"{prev_tok} {tok}")
            else:
                neg_found.append(tok)

    # Deduplicate while preserving order
    pos_unique = list(dict.fromkeys(pos_found))
    neg_unique = list(dict.fromkeys(neg_found))
    pos_count = len(pos_found)
    neg_count = len(neg_found)
    sentiment_ratio = (pos_count + 1.0) / (pos_count + neg_count + 2.0)

    return {
        "pos_keywords": pos_unique,
        "neg_keywords": neg_unique,
        "pos_count": pos_count,
        "neg_count": neg_count,
        "sentiment_score": round(sentiment_ratio, 4),
    }


@dataclass(frozen=True)
class FieldConfig:
    """BM25F field hyper-parameters: weight w_f and length normalization b_f."""

    weight: float
    b: float


DEFAULT_FIELD_CONFIG: dict[str, FieldConfig] = {
    "comments": FieldConfig(weight=3.0, b=0.75),
    "name": FieldConfig(weight=2.5, b=0.50),
    "features": FieldConfig(weight=2.0, b=0.50),
    "tags": FieldConfig(weight=1.8, b=0.40),
    "description": FieldConfig(weight=1.2, b=0.75),
}


@dataclass
class StandDocument:
    """Structured multi-field representation of a presentation group (Kelas A / B / C)."""

    product_id: int
    stand_code: str
    product_name: str
    category: str
    description: str
    features: str
    badge_icon: str
    comments: list[str]
    ratings: list[int]
    session_number: int = 1
    url_slug: str = ""
    owner_name: str = ""
    pos_count: int = 0
    neg_count: int = 0
    pos_keywords_top: list[str] | None = None
    neg_keywords_top: list[str] | None = None

    @property
    def visit_count(self) -> int:
        return len(self.ratings)

    def field_tokens(self) -> dict[str, list[str]]:
        joined_comments = " ".join(self.comments)
        return {
            "name": tokenize(self.product_name),
            "tags": tokenize(self.category.replace("-", " ")),
            "features": tokenize(self.features),
            "description": tokenize(self.description),
            "comments": tokenize(joined_comments),
        }

    def combined_comment_tokens(self) -> list[str]:
        return tokenize(" ".join(self.comments))


def compute_tfidf_corpus_stats(
    docs: list[StandDocument], top_k: int = 12
) -> tuple[dict[str, float], list[tuple[str, float]], dict[int, float]]:
    """Compute corpus-level TF-IDF statistics and per-stand comment informativeness."""
    n_docs = len(docs)
    if n_docs == 0:
        return {}, [], {}

    doc_term_counts: dict[int, Counter[str]] = {}
    df_counts: Counter[str] = Counter()

    for doc in docs:
        ft = doc.field_tokens()
        merged = ft["name"] + ft["tags"] + ft["features"] + ft["description"] + ft["comments"]
        counts = Counter(merged)
        doc_term_counts[doc.product_id] = counts
        for term in counts.keys():
            df_counts[term] += 1

    idf_map: dict[str, float] = {
        term: math.log((1.0 + n_docs) / (1.0 + df)) + 1.0
        for term, df in df_counts.items()
    }

    corpus_tfidf: Counter[str] = Counter()
    for counts in doc_term_counts.values():
        doc_len = sum(counts.values()) or 1
        for term, tf in counts.items():
            sublinear_tf = 1.0 + math.log(tf) if tf > 0 else 0.0
            norm_tf = sublinear_tf / math.sqrt(doc_len)
            corpus_tfidf[term] += norm_tf * idf_map[term]

    top_terms = corpus_tfidf.most_common(top_k)
    max_term_score = top_terms[0][1] if top_terms else 1.0
    global_query_terms = [
        (term, round(score / max_term_score, 4)) for term, score in top_terms
    ]

    raw_info: dict[int, float] = {}
    for doc in docs:
        c_tokens = doc.combined_comment_tokens()
        if not c_tokens:
            raw_info[doc.product_id] = 0.0
            continue
        c_counts = Counter(c_tokens)
        total_c = len(c_tokens)
        tfidf_sum = sum(
            (1.0 + math.log(tf)) * idf_map.get(term, 1.0)
            for term, tf in c_counts.items()
        )
        diversity_factor = math.log1p(len(c_counts)) / math.log1p(total_c) if total_c > 0 else 0.0
        raw_info[doc.product_id] = (tfidf_sum / max(1.0, math.sqrt(total_c))) * (
            0.5 + 0.5 * diversity_factor
        )

    max_info = max(raw_info.values()) if raw_info else 0.0
    comment_informativeness = {
        pid: (val / max_info if max_info > 0 else 0.0)
        for pid, val in raw_info.items()
    }

    return idf_map, global_query_terms, comment_informativeness


def compute_bm25f_scores(
    docs: list[StandDocument],
    weighted_query: list[tuple[str, float]],
    k1: float = 1.2,
    field_config: dict[str, FieldConfig] | None = None,
) -> tuple[dict[int, float], dict[int, dict[str, float]]]:
    """Compute BM25F scores across weighted stand fields (Robertson et al., 2004)."""
    cfg = field_config or DEFAULT_FIELD_CONFIG
    n_docs = len(docs)
    if n_docs == 0 or not weighted_query:
        return {d.product_id: 0.0 for d in docs}, {d.product_id: {} for d in docs}

    tokenized_docs: dict[int, dict[str, list[str]]] = {
        d.product_id: d.field_tokens() for d in docs
    }
    term_freqs: dict[int, dict[str, Counter[str]]] = {
        pid: {fname: Counter(tokens) for fname, tokens in fields.items()}
        for pid, fields in tokenized_docs.items()
    }

    avgdl: dict[str, float] = {}
    for fname in cfg:
        total_len = sum(len(tokenized_docs[d.product_id][fname]) for d in docs)
        avgdl[fname] = (total_len / n_docs) if total_len > 0 else 1.0

    doc_freq: Counter[str] = Counter()
    for fields in term_freqs.values():
        unique_terms: set[str] = set()
        for counts in fields.values():
            unique_terms.update(counts.keys())
        for t in unique_terms:
            doc_freq[t] += 1

    scores: dict[int, float] = {}
    field_contributions: dict[int, dict[str, float]] = {}

    for d in docs:
        pid = d.product_id
        total_score = 0.0
        per_field_contrib: dict[str, float] = {fname: 0.0 for fname in cfg}

        for q_term, q_weight in weighted_query:
            df = doc_freq.get(q_term, 0)
            idf = math.log(((n_docs - df + 0.5) / (df + 0.5)) + 1.0)

            pseudo_tf = 0.0
            field_pseudo: dict[str, float] = {}
            for fname, fcfg in cfg.items():
                tf_f = term_freqs[pid][fname].get(q_term, 0)
                if tf_f == 0:
                    field_pseudo[fname] = 0.0
                    continue
                len_f = len(tokenized_docs[pid][fname])
                norm = (1.0 - fcfg.b) + fcfg.b * (len_f / avgdl[fname])
                contrib_f = (fcfg.weight * tf_f) / max(norm, 1e-6)
                field_pseudo[fname] = contrib_f
                pseudo_tf += contrib_f

            if pseudo_tf > 0:
                saturated = pseudo_tf / (k1 + pseudo_tf)
                term_score = q_weight * idf * saturated
                total_score += term_score
                for fname, fp in field_pseudo.items():
                    if fp > 0:
                        per_field_contrib[fname] += term_score * (fp / pseudo_tf)

        scores[pid] = total_score
        field_contributions[pid] = {
            fname: round(val, 4) for fname, val in per_field_contrib.items()
        }

    return scores, field_contributions


def compute_bayesian_rating(
    ratings: list[int], global_mean: float, confidence_c: float = 3.0
) -> float:
    """Compute Bayesian-smoothed average rating (1-10 scale) to prevent cold-start bias."""
    if not ratings:
        return 0.0
    return (confidence_c * global_mean + sum(ratings)) / (confidence_c + len(ratings))


def compute_local_ranking(
    docs: list[StandDocument],
    visitor_reviews: list[dict[str, Any]],
    min_stands: int = 8,
    idf_map: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute personalized BM25F local ranking for a student after reviewing >= 8 groups."""
    visited_count = len(visitor_reviews)
    if visited_count < min_stands or not docs:
        return {
            "unlocked": False,
            "visited_count": visited_count,
            "required": min_stands,
            "local_query_terms": [],
            "rankings": [],
        }

    if idf_map is None:
        idf_map, _, _ = compute_tfidf_corpus_stats(docs, top_k=12)

    docs_by_id = {d.product_id: d for d in docs}
    personal_term_weights: Counter[str] = Counter()
    personal_ratings_by_pid: dict[int, int] = {}

    for vr in visitor_reviews:
        pid = int(vr["product_id"])
        rating = int(vr["rating"])
        personal_ratings_by_pid[pid] = rating
        preference_weight = max(0.2, rating / 10.0)

        # Weight terms from student's own comment and the stand's profile they rated
        comment_tokens = tokenize(str(vr.get("comment") or ""))
        for term in comment_tokens:
            personal_term_weights[term] += preference_weight * idf_map.get(term, 1.0)

        stand_doc = docs_by_id.get(pid)
        if stand_doc and rating >= 7:
            ft = stand_doc.field_tokens()
            for term in (ft["name"] + ft["tags"] + ft["features"]):
                personal_term_weights[term] += 0.5 * preference_weight * idf_map.get(term, 1.0)

    top_local = personal_term_weights.most_common(12)
    max_local_w = top_local[0][1] if top_local else 1.0
    local_query = [(t, round(w / max_local_w, 4)) for t, w in top_local]

    bm25f_local_raw, _ = compute_bm25f_scores(docs, local_query, k1=1.2)
    max_bm25f = max(bm25f_local_raw.values()) if bm25f_local_raw else 0.0

    all_ratings = [r for d in docs for r in d.ratings]
    global_mean = (sum(all_ratings) / len(all_ratings)) if all_ratings else 6.5

    local_items: list[dict[str, Any]] = []
    for d in docs:
        pid = d.product_id
        bm25f_norm = (bm25f_local_raw[pid] / max_bm25f) if max_bm25f > 0 else 0.0
        bayes = compute_bayesian_rating(d.ratings, global_mean, confidence_c=3.0)
        bayes_norm = max(0.0, min(1.0, (bayes - 1.0) / 9.0))

        my_rating = personal_ratings_by_pid.get(pid)
        my_rating_norm = ((my_rating - 1.0) / 9.0) if my_rating is not None else bayes_norm

        local_score = 100.0 * (0.55 * bm25f_norm + 0.25 * my_rating_norm + 0.20 * bayes_norm)
        local_items.append(
            {
                "product_id": pid,
                "stand_code": d.stand_code,
                "owner_name": d.owner_name,
                "product_name": d.product_name,
                "category": d.category,
                "session_number": d.session_number,
                "url_slug": d.url_slug,
                "badge_icon": d.badge_icon,
                "my_rating": my_rating,
                "avg_rating": round((sum(d.ratings) / len(d.ratings)) if d.ratings else 0.0, 2),
                "review_count": len(d.ratings),
                "personal_bm25_norm": round(bm25f_norm, 4),
                "local_score": round(local_score, 2),
            }
        )

    local_items.sort(key=lambda x: (-x["local_score"], -x["personal_bm25_norm"], x["product_id"]))
    for idx, item in enumerate(local_items, start=1):
        item["rank_pos"] = idx

    return {
        "unlocked": True,
        "visited_count": visited_count,
        "required": min_stands,
        "local_query_terms": [{"term": t, "weight": w} for t, w in local_query],
        "rankings": local_items,
    }


def _rank_subset(items: list[dict[str, Any]], category_filter: str | None = None) -> list[dict[str, Any]]:
    subset = [
        dict(item)
        for item in items
        if category_filter is None or item["category"].strip().lower() == category_filter.strip().lower()
    ]
    subset.sort(
        key=lambda item: (
            -(1 if item["review_count"] > 0 else 0),
            -item["global_score"],
            -item["bm25f_score"],
            -item["review_count"],
            item["product_id"],
        )
    )
    for idx, item in enumerate(subset, start=1):
        item["rank_pos"] = idx
    return subset


def compute_global_ranking(
    docs: list[StandDocument],
    visitor_reviews_map: dict[int, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Compute Global Ranking (Combined, Kelas A, Kelas B, Kelas C) incorporating personal BM25 feeds."""
    if not docs:
        return {
            "algorithm": "Sentiment + TF-IDF + BM25F (Local -> Global Hybrid, 1-10 Scale)",
            "global_query_terms": [],
            "eligible_personal_voters": 0,
            "rankings": [],
            "kelas_a_rankings": [],
            "kelas_b_rankings": [],
            "kelas_c_rankings": [],
        }

    idf_map, global_query_terms, comment_info = compute_tfidf_corpus_stats(docs, top_k=12)
    bm25f_raw, field_contribs = compute_bm25f_scores(docs, global_query_terms, k1=1.2)

    # Aggregate personal BM25 signals from visitors who completed >= 8 groups
    personal_accum: dict[int, list[float]] = {d.product_id: [] for d in docs}
    eligible_personal_voters = 0
    if visitor_reviews_map:
        for _, v_reviews in visitor_reviews_map.items():
            if len(v_reviews) >= 8:
                local_res = compute_local_ranking(docs, v_reviews, min_stands=8, idf_map=idf_map)
                if local_res["unlocked"]:
                    eligible_personal_voters += 1
                    for lr in local_res["rankings"]:
                        personal_accum[lr["product_id"]].append(float(lr["personal_bm25_norm"]))

    max_bm25f = max(bm25f_raw.values()) if bm25f_raw else 0.0
    max_visits = max((d.visit_count for d in docs), default=0)

    all_ratings = [r for d in docs for r in d.ratings]
    global_mean_rating = (sum(all_ratings) / len(all_ratings)) if all_ratings else 6.5

    ranked_items: list[dict[str, Any]] = []
    for d in docs:
        pid = d.product_id
        has_reviews = d.visit_count > 0

        if not has_reviews:
            bm25f_norm = 0.0
            sentiment_info_norm = 0.0
            raw_avg_rating = 0.0
            bayes_rating = 0.0
            bayes_rating_norm = 0.0
            visit_norm = 0.0
            personal_bm25_norm = 0.0
            bm25f_score_val = 0.0
            final_score = 0.0
            field_contrib = {fname: 0.0 for fname in DEFAULT_FIELD_CONFIG}
        else:
            bm25f_norm = (bm25f_raw[pid] / max_bm25f) if max_bm25f > 0 else 0.0
            tfidf_info_norm = comment_info.get(pid, 0.0)
            sentiment_ratio = (d.pos_count + 1.0) / (d.pos_count + d.neg_count + 2.0)
            sentiment_info_norm = 0.55 * tfidf_info_norm + 0.45 * sentiment_ratio

            raw_avg_rating = sum(d.ratings) / len(d.ratings)
            bayes_rating = compute_bayesian_rating(d.ratings, global_mean_rating, confidence_c=3.0)
            bayes_rating_norm = max(0.0, min(1.0, (bayes_rating - 1.0) / 9.0))

            visit_norm = (
                math.log1p(d.visit_count) / math.log1p(max_visits)
                if max_visits > 0
                else 0.0
            )

            p_scores = personal_accum.get(pid, [])
            personal_bm25_norm = (
                (sum(p_scores) / len(p_scores))
                if p_scores
                else (0.5 * bayes_rating_norm + 0.5 * sentiment_info_norm)
            )
            bm25f_score_val = bm25f_raw[pid]

            final_score = 100.0 * (
                0.35 * bayes_rating_norm
                + 0.35 * sentiment_info_norm
                + 0.15 * visit_norm
                + 0.05 * bm25f_norm
                + 0.10 * personal_bm25_norm
            )
            field_contrib = field_contribs[pid]

        ranked_items.append(
            {
                "product_id": pid,
                "stand_code": d.stand_code,
                "owner_name": d.owner_name,
                "product_name": d.product_name,
                "category": d.category,
                "session_number": d.session_number,
                "url_slug": d.url_slug,
                "badge_icon": d.badge_icon,
                "avg_rating": round(raw_avg_rating, 2),
                "bayesian_rating": round(bayes_rating, 2),
                "review_count": len(d.ratings),
                "pos_count": d.pos_count,
                "neg_count": d.neg_count,
                "pos_keywords_top": (d.pos_keywords_top or [])[:5],
                "neg_keywords_top": (d.neg_keywords_top or [])[:5],
                "bm25f_score": round(bm25f_score_val, 4),
                "personal_bm25_score": round(personal_bm25_norm * 100, 1),
                "global_score": round(final_score, 2),
                "breakdown": {
                    "bm25f_norm": round(bm25f_norm * 100, 1),
                    "sentiment_info_norm": round(sentiment_info_norm * 100, 1),
                    "bayesian_rating_norm": round(bayes_rating_norm * 100, 1),
                    "visit_norm": round(visit_norm * 100, 1),
                    "personal_bm25_norm": round(personal_bm25_norm * 100, 1),
                    "bm25f_field_contributions": field_contrib,
                },
            }
        )

    combined = _rank_subset(ranked_items, None)
    kelas_a = _rank_subset(ranked_items, "Kelas A")
    kelas_b = _rank_subset(ranked_items, "Kelas B")
    kelas_c = _rank_subset(ranked_items, "Kelas C")

    return {
        "algorithm": "Sentiment + TF-IDF + BM25F (Local -> Global Hybrid, 1-10 Scale)",
        "eligible_personal_voters": eligible_personal_voters,
        "global_query_terms": [
            {"term": term, "tfidf_weight": weight} for term, weight in global_query_terms
        ],
        "rankings": combined,
        "kelas_a_rankings": kelas_a,
        "kelas_b_rankings": kelas_b,
        "kelas_c_rankings": kelas_c,
    }
