import os

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from opensearchpy import OpenSearch
from psycopg2 import sql

load_dotenv()

CANDIDATE_INDEX = os.getenv("CANDIDATE_INDEX", "candidate_index")
JOB_INDEX = os.getenv("JOB_INDEX", "job_index")

# Postgres master tables (change in .env if yours are named differently)
CANDIDATE_TABLE = os.getenv("CANDIDATE_TABLE", "candidates")
JOB_TABLE = os.getenv("JOB_TABLE", "jobs")
ID_COLUMN = os.getenv("ID_COLUMN", "id")

os_client = OpenSearch(
    hosts=[os.getenv("OPENSEARCH_URL", "https://localhost:9200")],
    http_auth=(os.getenv("OPENSEARCH_USER", ""), os.getenv("OPENSEARCH_PASSWORD", "")),
    use_ssl=os.getenv("OPENSEARCH_URL", "").startswith("https"),
    verify_certs=os.getenv("OPENSEARCH_VERIFY_CERTS", "true").lower() == "true",
    ssl_show_warn=False,
)


def pg_conn():
    return psycopg2.connect(
        host=os.getenv("PGHOST", "localhost"),
        port=os.getenv("PGPORT", "5432"),
        dbname=os.getenv("PGDATABASE"),
        user=os.getenv("PGUSER"),
        password=os.getenv("PGPASSWORD"),
    )


app = FastAPI(title="ATS Quick Search")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:4200"],
    allow_methods=["GET"],
    allow_headers=["*"],
)


@app.get("/api/quick-search")
def quick_search(q: str = Query("", max_length=200), size: int = Query(20, ge=1, le=100), page: int = Query(0, ge=0)):
    q = q.strip()
    query = (
        {"simple_query_string": {"query": q, "fields": ["*"], "default_operator": "or", "lenient": True}}
        if q
        else {"match_all": {}}
    )
    body = {
        "query": query,
        "size": size,
        "from": page * size,
        "track_total_hits": True,
        "highlight": {
            "require_field_match": False,
            "fields": {"*": {}},
            "pre_tags": ["<mark>"],
            "post_tags": ["</mark>"],
        },
    }
    try:
        r = os_client.search(index=f"{CANDIDATE_INDEX},{JOB_INDEX}", body=body)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"OpenSearch error: {e}")
    hits = r["hits"]
    return {
        "total": hits["total"]["value"],
        "took_ms": r["took"],
        "results": [
            {
                "type": "candidate" if h["_index"] == CANDIDATE_INDEX else "job",
                "index": h["_index"],
                "id": h["_id"],
                "score": h.get("_score"),
                "source": h["_source"],
                "highlight": h.get("highlight", {}),
            }
            for h in hits["hits"]
        ],
    }


def _fetch_row(table: str, record_id: str):
    query = sql.SQL("SELECT * FROM {} WHERE {}::text = %s LIMIT 1").format(
        sql.Identifier(table), sql.Identifier(ID_COLUMN)
    )
    try:
        with pg_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query, (record_id,))
            row = cur.fetchone()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Postgres error: {e}")
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    return {k: (v if isinstance(v, (str, int, float, bool, type(None))) else str(v)) for k, v in row.items()}


@app.get("/api/candidates/{record_id}")
def get_candidate(record_id: str):
    return _fetch_row(CANDIDATE_TABLE, record_id)


@app.get("/api/jobs/{record_id}")
def get_job(record_id: str):
    return _fetch_row(JOB_TABLE, record_id)


@app.get("/api/health")
def health():
    out = {}
    try:
        out["opensearch"] = os_client.cluster.health()["status"]
    except Exception as e:
        out["opensearch"] = f"error: {e}"
    try:
        with pg_conn() as conn, conn.cursor() as cur:
            cur.execute("select 1")
        out["postgres"] = "ok"
    except Exception as e:
        out["postgres"] = f"error: {e}"
    return out
