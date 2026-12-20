"""Expand ref.skills with missing high-demand Tech, AI/ML, Data, Cloud, DevOps,
Certification, and Business/ERP skills.

Usage:
    uv run --no-sync python scripts/expand_skills_vocab.py --dry-run
    uv run --no-sync python scripts/expand_skills_vocab.py
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from loguru import logger

load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def _local_dsn() -> str:
    """Resolve the local database DSN from the environment (or repo .env)."""
    dsn = os.environ.get("LOCAL_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("Set LOCAL_DATABASE_URL or DATABASE_URL (or provide .env) before running this script")
    return dsn.replace("postgresql+psycopg://", "postgresql://", 1)


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().lower())


# (skill_name, skill_category_id, aliases, is_technology)
NEW_SKILLS: list[tuple[str, int, list[str], bool]] = [
    # 1: Programming Language
    ("HTML", 1, ["HTML5"], True),
    ("CSS", 1, ["CSS3"], True),
    ("PowerShell", 1, [], True),
    ("Shell Scripting", 1, ["Shell Script"], True),
    ("GraphQL", 1, [], True),
    ("Solidity", 1, [], True),
    ("MATLAB", 1, [], True),
    ("VBA", 1, [], True),
    ("ABAP", 1, [], True),
    ("PL/SQL", 1, [], True),
    ("T-SQL", 1, ["TSQL"], True),
    ("SAS", 1, [], True),
    # 2: Framework
    ("Tailwind CSS", 2, ["TailwindCSS", "Tailwind"], True),
    ("Bootstrap", 2, [], True),
    ("NestJS", 2, [], True),
    (".NET", 2, [".NET Core", "DotNet"], True),
    ("Symfony", 2, [], True),
    ("Nuxt.js", 2, ["NuxtJS", "Nuxt"], True),
    ("Streamlit", 2, [], True),
    ("LangChain", 2, [], True),
    # 3: Library
    ("Hugging Face", 3, ["HuggingFace"], True),
    ("SciPy", 3, [], True),
    ("Matplotlib", 3, [], True),
    ("Seaborn", 3, [], True),
    ("Plotly", 3, [], True),
    ("XGBoost", 3, [], True),
    ("LightGBM", 3, [], True),
    ("OpenCV", 3, [], True),
    ("spaCy", 3, [], True),
    ("NLTK", 3, [], True),
    ("PySpark", 3, [], True),
    ("Polars", 3, [], True),
    ("DuckDB", 3, [], True),
    ("Pydantic", 3, [], True),
    ("SQLAlchemy", 3, [], True),
    ("Celery", 3, [], True),
    # 4: Database
    ("ClickHouse", 4, [], True),
    ("Databricks", 4, [], True),
    ("Amazon Redshift", 4, ["Redshift"], True),
    ("MariaDB", 4, [], True),
    ("Neo4j", 4, [], True),
    ("Pinecone", 4, [], True),
    ("Milvus", 4, [], True),
    ("Qdrant", 4, [], True),
    ("CockroachDB", 4, [], True),
    ("Supabase", 4, [], True),
    ("Firebase", 4, [], True),
    # 5: Cloud Platform
    ("Cloudflare", 5, [], True),
    ("Vercel", 5, [], True),
    ("OpenStack", 5, [], True),
    ("Oracle Cloud", 5, ["OCI"], True),
    # 6: DevOps / Infrastructure Tool
    ("Helm", 6, [], True),
    ("ArgoCD", 6, ["Argo CD"], True),
    ("Datadog", 6, [], True),
    ("Sentry", 6, [], True),
    ("Splunk", 6, [], True),
    ("ELK Stack", 6, ["Logstash", "Kibana"], True),
    ("HashiCorp Vault", 6, [], True),
    ("Pulumi", 6, [], True),
    ("Istio", 6, [], True),
    ("CI/CD", 6, ["CICD"], True),
    ("REST API", 6, ["RESTful API", "REST APIs"], True),
    ("Microservices", 6, ["Microservice"], True),
    ("gRPC", 6, [], True),
    # 7: Operating System
    ("Linux", 7, ["Ubuntu", "RHEL", "CentOS", "Debian"], True),
    # 8: AI / ML
    ("Generative AI", 8, ["GenAI", "Gen AI"], True),
    ("Retrieval-Augmented Generation", 8, ["RAG"], True),
    ("Prompt Engineering", 8, [], True),
    ("Fine-Tuning", 8, ["Model Fine-Tuning"], True),
    ("Feature Engineering", 8, [], True),
    ("Predictive Modeling", 8, [], True),
    ("Time Series Forecasting", 8, ["Time Series Analysis"], True),
    ("Anomaly Detection", 8, [], True),
    ("Recommendation Systems", 8, ["Recommender Systems"], True),
    # 9: Data & Analytics
    ("Data Engineering", 9, [], True),
    ("Data Warehousing", 9, ["Data Warehouse"], True),
    ("Data Modeling", 9, [], True),
    ("Apache Flink", 9, ["Flink"], True),
    ("Apache Iceberg", 9, ["Iceberg"], True),
    ("Delta Lake", 9, [], True),
    ("Apache Superset", 9, ["Superset"], True),
    ("Metabase", 9, [], True),
    ("Microsoft Excel", 9, ["Excel"], True),
    ("Google Analytics", 9, ["GA4"], True),
    # 12: Certification
    ("PMP", 12, [], False),
    ("CISSP", 12, [], False),
    ("CISA", 12, [], False),
    ("CPA", 12, [], False),
    ("CFA", 12, [], False),
    ("ITIL", 12, [], False),
    ("Scrum Master", 12, ["CSM"], False),
    # 14: Business Skill
    ("SAP", 14, ["SAP S/4HANA", "SAP ERP"], True),
    ("Salesforce", 14, ["SFDC"], True),
    ("HubSpot", 14, [], True),
    ("ServiceNow", 14, [], True),
    ("Workday", 14, [], True),
    ("ERP", 14, [], True),
    ("CRM", 14, [], True),
    ("Financial Modeling", 14, [], False),
    ("Budgeting", 14, [], False),
    ("Procurement", 14, [], False),
    ("Risk Management", 14, [], False),
    ("SEO", 14, ["Search Engine Optimization"], False),
    ("SEM", 14, ["Search Engine Marketing"], False),
    # 192: Business & Management Skill
    ("Supply Chain Management", 192, ["Supply Chain"], False),
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    with psycopg.connect(_local_dsn()) as conn:
        existing = {
            r[0].strip().lower() for r in conn.execute("SELECT normalized_skill_name FROM ref.skills").fetchall()
        }
        existing_names = {r[0].strip().lower() for r in conn.execute("SELECT skill_name FROM ref.skills").fetchall()}
        to_insert: list[tuple[str, str, int, list[str], bool]] = []
        for name, cat_id, aliases, is_tech in NEW_SKILLS:
            norm = _norm(name)
            if norm in existing or name.strip().lower() in existing_names:
                continue
            to_insert.append((name, norm, cat_id, aliases, is_tech))

        logger.info("Existing ref.skills: {:,}; new skills to insert: {}", len(existing), len(to_insert))
        if args.dry_run:
            for name, _, cat_id, aliases, _ in to_insert:
                logger.info("  + {} (cat={}) aliases={}", name, cat_id, aliases)
            return 0

        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO ref.skills (
                    skill_name, normalized_skill_name, skill_category_id, aliases, is_technology
                )
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (normalized_skill_name) DO NOTHING
                """,
                to_insert,
            )
        conn.commit()
        total_after = conn.execute("SELECT count(*) FROM ref.skills").fetchone()[0]
        logger.info("ref.skills total now: {:,}", total_after)
    return 0


if __name__ == "__main__":
    sys.exit(main())
