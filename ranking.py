"""Pure-Python TF-IDF + BM25F hybrid multi-field ranking engine for Game-Pameran."""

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
        "stan", "booth", "pameran", "produk", "karya", "the", "and", "for",
        "with", "this", "that", "are", "was", "were", "from", "into",
    }
)

TOKEN_RE = re.compile(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)?")


def tokenize(text: str, remove_stopwords: bool = True) -> list[str]:
    """Normalize and tokenize text into lowercase alphanumeric/hyphenated terms."""
    if not text:
        return []
    tokens = [m.group(0).lower() for m in TOKEN_RE.finditer(text)]
    if remove_stopwords:
        return [t for t in tokens if len(t) > 1 and t not in STOPWORDS]
    return [t for t in tokens if len(t) > 1]


@dataclass(frozen=True)
class FieldConfig:
    """BM25F field hyper-parameters: weight w_f and length normalization b_f."""

    weight: float
    b: float


DEFAULT_FIELD_CONFIG: dict[str, FieldConfig] = {
    "name": FieldConfig(weight=2.5, b=0.50),
    "tags": FieldConfig(weight=2.0, b=0.40),
    "description": FieldConfig(weight=1.2, b=0.75),
    "comments": FieldConfig(weight=3.0, b=0.75),
}


@dataclass
class StandDocument:
    """Structured multi-field representation of a student exhibition product stand."""

    product_id: int
    stand_code: str
    product_name: str
    category: str
    description: str
    badge_icon: str
    comments: list[str]
    ratings: list[int]

    @property
    def visit_count(self) -> int:
        return len(self.ratings)

    def field_tokens(self) -> dict[str, list[str]]:
        joined_comments = " ".join(self.comments)
        return {
            "name": tokenize(self.product_name),
            "tags": tokenize(self.category.replace("-", " ")),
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
        merged = ft["name"] + ft["tags"] + ft["description"] + ft["comments"]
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
    """Compute Bayesian-smoothed average rating to prevent cold-start sample bias."""
    if not ratings:
        return global_mean
    return (confidence_c * global_mean + sum(ratings)) / (confidence_c + len(ratings))


def compute_global_ranking(docs: list[StandDocument]) -> dict[str, Any]:
    """Compute TF-IDF + BM25F hybrid global ranking:
      - 40% BM25F multi-field score
      - 20% TF-IDF comment lexical informativeness
      - 25% Bayesian-smoothed star rating
      - 15% Log-saturated verified review/visit count
    """
    if not docs:
        return {
            "algorithm": "TF-IDF + BM25F Hybrid Multi-Field Global Ranking",
            "global_query_terms": [],
            "rankings": [],
        }

    _, global_query_terms, comment_info = compute_tfidf_corpus_stats(docs, top_k=12)
    bm25f_raw, field_contribs = compute_bm25f_scores(docs, global_query_terms, k1=1.2)

    max_bm25f = max(bm25f_raw.values()) if bm25f_raw else 0.0
    max_visits = max((d.visit_count for d in docs), default=0)

    all_ratings = [r for d in docs for r in d.ratings]
    global_mean_rating = (sum(all_ratings) / len(all_ratings)) if all_ratings else 3.5

    ranked_items: list[dict[str, Any]] = []
    for d in docs:
        pid = d.product_id
        bm25f_norm = (bm25f_raw[pid] / max_bm25f) if max_bm25f > 0 else 0.0
        tfidf_info_norm = comment_info.get(pid, 0.0)

        raw_avg_rating = (sum(d.ratings) / len(d.ratings)) if d.ratings else 0.0
        bayes_rating = compute_bayesian_rating(d.ratings, global_mean_rating, confidence_c=3.0)
        bayes_rating_norm = max(0.0, min(1.0, (bayes_rating - 1.0) / 4.0))

        visit_norm = (
            math.log1p(d.visit_count) / math.log1p(max_visits)
            if max_visits > 0
            else 0.0
        )

        final_score = 100.0 * (
            0.40 * bm25f_norm
            + 0.20 * tfidf_info_norm
            + 0.25 * bayes_rating_norm
            + 0.15 * visit_norm
        )

        ranked_items.append(
            {
                "product_id": pid,
                "stand_code": d.stand_code,
                "product_name": d.product_name,
                "category": d.category,
                "badge_icon": d.badge_icon,
                "avg_rating": round(raw_avg_rating, 2),
                "bayesian_rating": round(bayes_rating, 2),
                "review_count": len(d.ratings),
                "bm25f_score": round(bm25f_raw[pid], 4),
                "global_score": round(final_score, 2),
                "breakdown": {
                    "bm25f_norm": round(bm25f_norm * 100, 1),
                    "tfidf_info_norm": round(tfidf_info_norm * 100, 1),
                    "bayesian_rating_norm": round(bayes_rating_norm * 100, 1),
                    "visit_norm": round(visit_norm * 100, 1),
                    "bm25f_field_contributions": field_contribs[pid],
                },
            }
        )

    ranked_items.sort(
        key=lambda item: (
            -item["global_score"],
            -item["bm25f_score"],
            -item["review_count"],
            item["product_id"],
        )
    )
    for idx, item in enumerate(ranked_items, start=1):
        item["rank_pos"] = idx

    return {
        "algorithm": "TF-IDF + BM25F Hybrid Multi-Field Global Ranking",
        "global_query_terms": [
            {"term": term, "tfidf_weight": weight} for term, weight in global_query_terms
        ],
        "rankings": ranked_items,
    }
