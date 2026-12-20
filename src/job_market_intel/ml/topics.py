"""Topic clustering and skill co-occurrence analysis (Step 4.2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd
from sklearn.cluster import MiniBatchKMeans
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics import silhouette_score
from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class TopicClusterSummary:
    topic_id: int
    size: int
    top_terms: list[str]
    sample_titles: list[str]


def extract_skill_cooccurrence(
    session: Session,
    *,
    min_date: date = date(2024, 1, 1),
    min_pair_count: int = 20,
    top_n: int = 50,
) -> pd.DataFrame:
    """Compute top co-occurring skill pairs and Pointwise Mutual Information (PMI)."""
    rows = (
        session.execute(
            text(
                """
            WITH skill_totals AS (
                SELECT bs.skill_id, COUNT(DISTINCT bs.job_id) AS doc_count
                FROM bridge.job_skills bs
                JOIN core.jobs j ON j.job_id = bs.job_id AND j.posting_date = bs.posting_date
                WHERE j.is_duplicate_of IS NULL AND j.posting_date >= :min_date
                GROUP BY bs.skill_id
            ),
            total_docs AS (
                SELECT COUNT(DISTINCT bs.job_id)::float8 AS n_docs
                FROM bridge.job_skills bs
                JOIN core.jobs j ON j.job_id = bs.job_id AND j.posting_date = bs.posting_date
                WHERE j.is_duplicate_of IS NULL AND j.posting_date >= :min_date
            ),
            pairs AS (
                SELECT
                    a.skill_id AS skill_a,
                    b.skill_id AS skill_b,
                    COUNT(DISTINCT a.job_id) AS pair_count
                FROM bridge.job_skills a
                JOIN bridge.job_skills b
                  ON a.job_id = b.job_id
                 AND a.posting_date = b.posting_date
                 AND a.skill_id < b.skill_id
                JOIN core.jobs j ON j.job_id = a.job_id AND j.posting_date = a.posting_date
                WHERE j.is_duplicate_of IS NULL AND j.posting_date >= :min_date
                GROUP BY a.skill_id, b.skill_id
                HAVING COUNT(DISTINCT a.job_id) >= :min_pair_count
            )
            SELECT
                sa.skill_name AS skill_a,
                sb.skill_name AS skill_b,
                p.pair_count,
                sta.doc_count AS count_a,
                stb.doc_count AS count_b,
                ROUND(
                    LN(
                        (p.pair_count::numeric * td.n_docs::numeric)
                        / NULLIF(sta.doc_count::numeric * stb.doc_count::numeric, 0)
                    ),
                    4
                )::float8 AS pmi
            FROM pairs p
            CROSS JOIN total_docs td
            JOIN ref.skills sa ON sa.skill_id = p.skill_a
            JOIN ref.skills sb ON sb.skill_id = p.skill_b
            JOIN skill_totals sta ON sta.skill_id = p.skill_a
            JOIN skill_totals stb ON stb.skill_id = p.skill_b
            ORDER BY p.pair_count DESC
            LIMIT :top_n
            """
            ),
            {"min_date": min_date, "min_pair_count": min_pair_count, "top_n": top_n},
        )
        .mappings()
        .all()
    )
    return pd.DataFrame([dict(r) for r in rows])


def fit_occupation_topics(
    titles: list[str],
    *,
    n_topics: int = 12,
    n_components: int = 32,
    random_state: int = 42,
) -> tuple[list[TopicClusterSummary], float | None]:
    """Cluster job titles using TF-IDF + TruncatedSVD + MiniBatchKMeans."""
    clean_titles = [t.strip() for t in titles if t and t.strip()]
    if len(clean_titles) < max(n_topics * 2, 10):
        raise ValueError(f"Need at least {max(n_topics * 2, 10)} non-empty titles, got {len(clean_titles)}")

    vec = TfidfVectorizer(max_features=2000, ngram_range=(1, 2), stop_words="english")
    tfidf = vec.fit_transform(clean_titles)
    n_comp = min(n_components, max(2, tfidf.shape[1] - 1), len(clean_titles) - 1)
    svd = TruncatedSVD(n_components=n_comp, random_state=random_state)
    reduced = svd.fit_transform(tfidf)

    k = min(n_topics, len(clean_titles) - 1)
    km = MiniBatchKMeans(n_clusters=k, random_state=random_state, n_init=5)
    labels = km.fit_predict(reduced)

    sil: float | None = None
    if len(set(labels)) > 1 and len(clean_titles) >= 20:
        sample_n = min(len(clean_titles), 2000)
        sil = float(silhouette_score(reduced[:sample_n], labels[:sample_n]))

    terms = np.array(vec.get_feature_names_out())
    summaries: list[TopicClusterSummary] = []
    for cid in range(k):
        mask = labels == cid
        count = int(mask.sum())
        if count == 0:
            continue
        mean_tfidf = np.asarray(tfidf[mask].mean(axis=0)).ravel()
        top_idx = mean_tfidf.argsort()[::-1][:6]
        top_terms = [str(terms[i]) for i in top_idx if mean_tfidf[i] > 0]
        sample_titles = [clean_titles[i] for i in np.where(mask)[0][:5]]
        summaries.append(
            TopicClusterSummary(
                topic_id=cid,
                size=count,
                top_terms=top_terms,
                sample_titles=sample_titles,
            )
        )
    summaries.sort(key=lambda s: s.size, reverse=True)
    return summaries, sil
