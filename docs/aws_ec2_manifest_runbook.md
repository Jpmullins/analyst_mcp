# AWS EC2 Manifest Runbook

This runbook is for the operating mode you described:

- do not mirror all OpenAlex or arXiv article files locally
- do keep full arXiv `src` and `pdf` manifest awareness
- do sync recent metadata daily from arXiv and OpenAlex
- do selectively download PDFs or source files only when a search or collection request asks for them

In this project, "full manifest" means:

- full arXiv `src/arXiv_src_manifest.xml`
- full arXiv `pdf/arXiv_pdf_manifest.xml`

It does not mean:

- mirroring all arXiv tar archives
- mirroring all arXiv PDFs
- mirroring the full OpenAlex snapshot

## What Runs Where

The default Docker Compose stack runs on one EC2 instance:

- `api`: MCP HTTP endpoint on port `8000`
- `scheduler`: daily metadata and manifest refresh worker
- `postgres`: metadata and pgvector storage
- `neo4j`: knowledge graph
- `redis`: queue and limiter support
- `minio`: local S3-compatible object store

## Recommended EC2 Shape

For this selective-storage plus full-manifest mode:

- `8 vCPU`
- `32 GiB RAM`
- `500 GiB gp3` minimum
- `1 TiB gp3` if you expect to collect many PDFs or source packages

This mode is much smaller than a full corpus mirror because manifests are tiny compared to the raw arXiv archive corpus.

## VPC and Security Group

Put the instance in the VPC where you want the service to live.

Recommended inbound rules:

- `22/tcp` from your admin IP only
- `8000/tcp` from your trusted client hosts or internal CIDR only
- `7474/tcp` from your admin IP only if you want Neo4j Browser remotely
- `7687/tcp` from your admin IP only if you want direct Neo4j access remotely
- do not expose `5432`, `6379`, `9000`, or `9001` publicly unless you have a specific reason

Recommended outbound rules:

- allow HTTPS egress to provider APIs and AWS services

## IAM and AWS Credentials

You need AWS credentials that can do two things:

- read arXiv requester-pays S3 objects
- pay requester-pays access charges for those reads

Minimum practical permissions:

- `s3:GetObject` on the arXiv bucket paths you access

If you use an instance profile, attach it to the EC2 instance. If you prefer environment credentials, set them in `.env`.

## Step 1: Launch the EC2 Instance

Example assumptions:

- Ubuntu 24.04 LTS
- enough EBS attached for `docker` volumes and the local `data/` bind mount

SSH in:

```bash
ssh -i /path/to/key.pem ubuntu@YOUR_EC2_PUBLIC_DNS
```

## Step 2: Install Docker and Compose

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
newgrp docker
docker --version
docker compose version
```

## Step 3: Clone the Repo

```bash
git clone <YOUR_REPO_URL> analyst_mcp
cd analyst_mcp
```

## Step 4: Create the Environment File

Start from the example:

```bash
cp .env.example .env
```

Set at least these values:

```bash
ANALYST_MCP_API_KEY=Password1!
ANALYST_MCP_CONTACT_EMAIL=jpmullins2621@gmail.com
ANALYST_MCP_TIMEZONE=America/New_York

ANALYST_MCP_POSTGRES_DSN=postgresql://analyst:Password1!@postgres:5432/analyst
ANALYST_MCP_NEO4J_URI=bolt://neo4j:7687
ANALYST_MCP_NEO4J_USER=neo4j
ANALYST_MCP_NEO4J_PASSWORD=Password1!
ANALYST_MCP_REDIS_URL=redis://redis:6379/0

ANALYST_MCP_STORAGE_BACKEND=local
ANALYST_MCP_STORAGE_ROOT=/data/articles
ANALYST_MCP_INDEX_ROOT=/data/indexes
ANALYST_MCP_RAW_ROOT=/data/raw

ANALYST_MCP_OPENALEX_API_KEY=YOUR_OPENALEX_KEY

ANALYST_MCP_AWS_ACCESS_KEY_ID=YOUR_AWS_KEY
ANALYST_MCP_AWS_SECRET_ACCESS_KEY=YOUR_AWS_SECRET
ANALYST_MCP_AWS_REGION=us-east-1
ANALYST_MCP_ARXIV_BUCKET=arxiv

ANALYST_MCP_DAILY_SYNC_LOOKBACK_DAYS=2
ANALYST_MCP_DAILY_SYNC_RESULT_LIMIT=1000

SYNC_INTERVAL_SECONDS=86400
SYNC_SOURCES=arxiv,openalex
```

If you are relying on an EC2 instance profile instead of static keys, leave the explicit AWS key variables blank.

## Step 5: Start the Stack

```bash
docker compose up -d --build
```

Check status:

```bash
docker compose ps
```

Check health:

```bash
curl http://localhost:8000/health
curl http://localhost:8000/providers
```

Expected:

- `/health` returns `{"status":"ok"}`
- `/providers` returns provider details and rate-limit notes

## Step 6: Bootstrap the Full arXiv Manifests

Run both manifest loads:

```bash
docker compose exec api analyst-mcp bootstrap-arxiv --kind src
docker compose exec api analyst-mcp bootstrap-arxiv --kind pdf
```

What this does:

- reads the official arXiv manifest XML from requester-pays S3
- stores the manifest locally in the checkpoint file
- does not download the full tar archives

Where it is stored:

- `data/raw/bulk_checkpoints.json`

Inspect it:

```bash
cat data/raw/bulk_checkpoints.json
```

You should see keys like:

- `arxiv_src`
- `arxiv_pdf`

## Step 7: Verify Daily Sync Behavior

The scheduler container runs:

- daily arXiv manifest refresh for `src` and `pdf` when AWS creds are configured
- daily recent-window arXiv API metadata sync
- daily recent-window OpenAlex metadata sync

Run one manual pass:

```bash
docker compose exec api analyst-mcp sync --sources arxiv,openalex
```

Check scheduler logs:

```bash
docker compose logs --tail=200 scheduler
```

Check imported paper count:

```bash
docker compose exec postgres psql -U analyst -d analyst -c "select count(*) as papers from papers;"
```

Check latest statuses from the MCP service side:

```bash
curl -H 'Authorization: Bearer Password1!' http://localhost:8000/health
```

## Step 8: Use Selective Collection

Search and selectively store matching papers:

```bash
docker compose exec api analyst-mcp collect-articles "autonomous UAS OR embodied AI" --sources arxiv,openalex --date-from 2025-03-07 --limit 25
```

This does:

1. searches arXiv and OpenAlex
2. stores normalized metadata in Postgres
3. updates the graph in Neo4j
4. downloads available PDFs or source-linked files for matched results
5. extracts text and indexes it for RAG

Check downloaded files:

```bash
find data/articles -maxdepth 4 -type f | head -50
```

Check indexed chunks:

```bash
docker compose exec postgres psql -U analyst -d analyst -c "select count(*) as chunks from article_chunks;"
```

## Step 9: Fetch Specific arXiv Files from the Bulk Archive

After the manifests are present, you can selectively pull a paper from the tar archives without keeping the entire tar file.

Source package:

```bash
docker compose exec api analyst-mcp fetch-arxiv-members 2401.01234 --kind src
```

PDF package:

```bash
docker compose exec api analyst-mcp fetch-arxiv-members 2401.01234 --kind pdf
```

This flow:

1. locates the correct archive from the manifest
2. downloads that tar archive
3. extracts only the requested member(s)
4. deletes the tar archive

## Step 10: Connect an MCP Client

MCP endpoint:

- `http://YOUR_EC2_HOSTNAME:8000/mcp`

Auth:

- `Authorization: Bearer Password1!`

Example prompt:

```text
Use collect_articles to find papers related to autonomous UAS or embodied AI from the last year.
Download the available PDFs and return the titles and IDs of what was collected.
```

## Neo4j Browser on EC2

If you expose port `7474` to your admin IP:

- URL: `http://YOUR_EC2_HOSTNAME:7474`
- Username: `neo4j`
- Password: `Password1!`

Simple verification query:

```cypher
MATCH (p:Paper)-[r]-(n)
RETURN p, r, n
LIMIT 50
```

## Updating the Service

Pull latest code and rebuild:

```bash
git pull
docker compose up -d --build
```

## Troubleshooting

Check stack state:

```bash
docker compose ps
```

Check API logs:

```bash
docker compose logs --tail=200 api
```

Check scheduler logs:

```bash
docker compose logs --tail=200 scheduler
```

Check Postgres:

```bash
docker compose exec postgres psql -U analyst -d analyst
```

Check Neo4j:

```bash
docker compose logs --tail=200 neo4j
```

## What You Do Not Need

For this mode, you do not need:

- a full OpenAlex snapshot import
- a full local arXiv tar archive mirror
- multi-terabyte local storage

You only need:

- full arXiv manifest awareness
- recent metadata syncs
- selective article download and indexing
