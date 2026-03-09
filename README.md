# analyst_mcp

Python MCP server for academic and intelligence analyst research workflows.

Additional usage docs:

- [Graph Usage Guide](docs/graph_usage.md)
- [Operations Guide](docs/operations.md)
- [AWS EC2 Manifest Runbook](docs/aws_ec2_manifest_runbook.md)

## What is implemented
- Streamable HTTP MCP endpoint mounted at `/mcp`, suitable for MCP-aware clients and gateways.
- API-key protection for MCP traffic with `Authorization: Bearer` or `x-api-key`.
- Separate UI platform composed of a standalone Python UI backend and a standalone React web app.
- Multi-source provider adapters for arXiv, OpenAlex, and Semantic Scholar.
- Date-aware search responses that include the current local research date.
- A `collect_articles` workflow that searches first, then selectively stores only matched article files.
- Download pipeline that stores papers by provider/source id and indexes extracted text for RAG.
- Knowledge-graph abstraction with Neo4j support and an in-memory fallback for development/tests.
- Recommendation flow based on graph topics and citation-weighted candidate scoring.
- First-class MCP workflows for daily scan summaries and structured literature reviews.
- Daily sync that refreshes arXiv `src`/`pdf` manifests and recent arXiv/OpenAlex metadata windows.
- Tar selective extraction helper for arXiv bulk archives.
- Server-neutral paper and artifact APIs under `/api/papers/*` for external clients and UI backends.

## Quick start
1. Copy `.env.example` to `.env` and set at least `ANALYST_MCP_API_KEY` and `ANALYST_MCP_CONTACT_EMAIL`.
2. Start the stack:

```bash
docker compose up --build
```

3. Check the MCP/API server:

```bash
curl http://localhost:8000/health
curl http://localhost:8000/providers
```

4. Start the separate UI backend:

```bash
analyst-ui-backend serve
```

5. Start the separate web UI:

```bash
cd apps/ui-web
npm install
npm run dev
```

6. Connect an MCP client to `http://localhost:8000/mcp` and send the API key, or open the UI and configure the MCP and LiteLLM connections there.

## Recommended Operating Mode

This repo is now optimized for:

- selective article and PDF storage
- full arXiv manifest awareness
- daily recent metadata sync from arXiv and OpenAlex
- on-demand arXiv bulk extraction for specific identifiers

If that is your target, use:

- [Operations Guide](docs/operations.md)
- [AWS EC2 Manifest Runbook](docs/aws_ec2_manifest_runbook.md)

## Local commands
Install locally:

```bash
python3 -m pip install -e '.[dev]'
```

Run the server:

```bash
analyst-mcp serve
```

Run the standalone UI backend:

```bash
analyst-ui-backend serve
```

Run the standalone web UI:

```bash
cd apps/ui-web
npm install
npm run dev
```

Run one sync pass:

```bash
analyst-mcp sync --sources arxiv,openalex
```

Search and selectively collect matching articles:

```bash
analyst-mcp collect-articles "autonomous UAS OR embodied AI" --sources arxiv,openalex --date-from 2025-03-07 --limit 25
```

Run a daily scan summary:

```bash
analyst-mcp daily-scan "autonomous UAS" --sources arxiv,openalex --lookback-days 2 --limit 10
```

Run a literature review:

```bash
analyst-mcp literature-review "embodied AI for UAS" --sources arxiv,openalex --limit 10 --collect
```

Estimate bootstrap capacity:

```bash
analyst-mcp capacity-estimate 500000000000 64
```

Bootstrap OpenAlex works from the public snapshot:

```bash
analyst-mcp bootstrap-openalex --max-files 2
```

Index arXiv archive manifests and fetch specific source members:

```bash
analyst-mcp bootstrap-arxiv --kind src --max-archives 10
analyst-mcp fetch-arxiv-members 2401.01234 2401.05678 --kind src
```

Selective collection workflow:

```bash
analyst-mcp collect-articles "autonomous UAS OR embodied AI" --sources arxiv,openalex --date-from 2025-03-07 --limit 25
```

Run tests:

```bash
pytest
```

## MCP tools
- `search_literature(query, sources, date_from, date_to, limit)`
- `collect_articles(query, sources, date_from, date_to, limit, preferred_formats)`
- `get_paper(identifier, provider, include_graph)`
- `list_paper_artifacts(identifier, provider)`
- `download_articles(identifiers, preferred_formats)`
- `graph_lookup(seed_ids, limit)`
- `recommend_papers(query_or_ids, limit)`
- `rag_query(question, collections, limit)`
- `daily_scan_summary(query, sources, lookback_days, limit)`
- `literature_review(query, sources, date_from, date_to, limit, include_recommendations, collect, preferred_formats, rag_limit)`
- `ingest_status(provider)`
- `bootstrap_preflight(projected_bytes, projected_memory_gb)`
- `bootstrap_openalex_snapshot(max_files, updated_since)`
- `bootstrap_arxiv_inventory(kind, max_archives)`
- `fetch_arxiv_archive_members(identifiers, kind)`

## Server APIs
- `GET /api/papers`
- `GET /api/papers/{canonical_id}`
- `GET /api/papers/{canonical_id}/artifacts`
- `GET /api/papers/{canonical_id}/artifact`
- `POST /api/papers/{canonical_id}/download`

## MCP resources
- `time://today`
- `paper://{canonical_id}`
- `graph://paper/{canonical_id}`

## Provider notes
- arXiv: the implementation enforces a conservative `1 request / 3 seconds` limiter and is designed to prefer bulk/OAI-style workflows for large syncs.
- OpenAlex: requests include the contact email and stay inside common-pool assumptions.
- Semantic Scholar: requests use an API key when provided and keep a conservative per-second default until the deployment tier is known.

## Selective Storage Workflow
1. Use `search_literature` or `collect_articles` with a date window.
2. Let the service persist only normalized metadata for search hits.
3. Download PDFs/source files only for the selected hits.
4. Use `rag_query` over the stored local corpus.

Example:

```text
Give me all articles related to autonomous UAS or embodied AI in the last year.
```

For MCP clients, the corresponding tool call is:

```json
{
  "query": "autonomous UAS OR embodied AI",
  "sources": ["arxiv", "openalex"],
  "date_from": "2025-03-07",
  "limit": 25,
  "preferred_formats": ["pdf"]
}
```

## Current limitations
- The vector retrieval path uses Postgres/pgvector when `ANALYST_MCP_POSTGRES_DSN` is configured and falls back to local JSONL in no-database test/dev mode.
- The OpenAlex bulk ingester currently targets `works`, which is enough to build paper, author, topic, and citation edges but does not yet import the separate author/source/institution snapshots as first-class entities.
- arXiv bulk support currently indexes the official archive manifests and extracts targeted members from tar files; it does not yet maintain a fully normalized historical metadata mirror.
- OCR is intentionally deferred; born-digital PDFs and text artifacts are the supported inputs in this version.
- The standalone UI backend currently keeps chat history in the browser session; persistent multi-session chat storage is not implemented.

## AWS Notes

For AWS EC2 deployment inside your VPC:

- keep `5432`, `6379`, `9000`, and `9001` private
- expose `8000` only to trusted clients
- expose `7474` and `7687` only to your admin IP if needed
- configure AWS credentials so arXiv requester-pays S3 manifest access works

Use the full runbook here:

- [AWS EC2 Manifest Runbook](docs/aws_ec2_manifest_runbook.md)
