from __future__ import annotations

import asyncio
import io
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import urlparse
from uuid import uuid4

import aioboto3
import httpx
from botocore.exceptions import ClientError
from litellm import acompletion, aembedding
from neo4j import AsyncGraphDatabase
from pypdf import PdfReader
from pypdf.errors import PdfReadError, PdfStreamError

from .bulk_ingest import ArxivBulkIngester, OpenAlexBulkIngester
from .collection_store import LocalCollectionStore, PostgresCollectionStore
from .config import Settings
from .models import ArtifactRecord, CapacityEstimate, CapabilityResponse, ChunkRecord, CollectionDetailResponse, CollectionMutationResponse, CollectionRecord, CollectionResponse, CollectionSummary, DailyScanResponse, DownloadResult, GraphEdge, GraphLookupResponse, GraphNode, IngestStatus, JobRecord, LiteratureReviewResponse, PaperDetailResponse, PaperRecord, RagResponse, Recommendation, RecommendationResponse, SearchResponse, StorageHealthResponse
from .paper_store import LocalPaperStore, PostgresPaperStore
from .providers import ArxivProvider, OpenAlexProvider, ProviderRegistry, SemanticScholarProvider
from .vector_index import EmbeddingService, LocalChunkIndex, PostgresVectorIndex

ARTIFACT_SUFFIXES = {
    ".pdf",
    ".txt",
    ".text",
    ".md",
    ".tex",
    ".xml",
    ".json",
    ".csv",
    ".tsv",
    ".zip",
    ".gz",
    ".tgz",
    ".tar",
    ".docx",
    ".doc",
}

TEXT_ARTIFACT_SUFFIXES = {
    ".txt",
    ".text",
    ".md",
    ".tex",
    ".xml",
    ".json",
    ".csv",
    ".tsv",
}

DISCOVERABLE_ARTIFACT_SUFFIXES = (
    ".pdf",
    ".txt",
    ".md",
    ".tex",
    ".xml",
    ".json",
    ".csv",
    ".tsv",
    ".zip",
    ".gz",
    ".tgz",
    ".tar",
    ".docx",
    ".doc",
    ".bin",
)


class LocalObjectStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    async def put_bytes(self, relative_path: str, content: bytes) -> Path:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    async def read_bytes(self, relative_path: str) -> bytes:
        return (self.root / relative_path).read_bytes()

    async def read_text(self, relative_path: str) -> str:
        return (self.root / relative_path).read_text()

    async def exists(self, relative_path: str) -> bool:
        return (self.root / relative_path).exists()

    def uri_for(self, relative_path: str) -> str:
        return str(self.root / relative_path)


class S3ObjectStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _session(self) -> aioboto3.Session:
        kwargs: dict[str, str] = {"region_name": self.settings.aws_region}
        if self.settings.aws_access_key_id:
            kwargs["aws_access_key_id"] = self.settings.aws_access_key_id
        if self.settings.aws_secret_access_key:
            kwargs["aws_secret_access_key"] = self.settings.aws_secret_access_key.get_secret_value()
        return aioboto3.Session(**kwargs)

    async def put_bytes(self, relative_path: str, content: bytes) -> str:
        session = self._session()
        async with session.client("s3", endpoint_url=self.settings.minio_endpoint or None) as client:
            await client.put_object(Bucket=self.settings.s3_bucket, Key=relative_path, Body=content)
        return f"s3://{self.settings.s3_bucket}/{relative_path}"

    async def read_bytes(self, relative_path: str) -> bytes:
        session = self._session()
        async with session.client("s3", endpoint_url=self.settings.minio_endpoint or None) as client:
            response = await client.get_object(Bucket=self.settings.s3_bucket, Key=relative_path)
            return await response["Body"].read()

    async def exists(self, relative_path: str) -> bool:
        session = self._session()
        async with session.client("s3", endpoint_url=self.settings.minio_endpoint or None) as client:
            try:
                await client.head_object(Bucket=self.settings.s3_bucket, Key=relative_path)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code in {"404", "NoSuchKey", "NotFound"}:
                    return False
                raise
        return True

    def uri_for(self, relative_path: str) -> str:
        return f"s3://{self.settings.s3_bucket}/{relative_path}"


class GraphStore:
    async def upsert_paper(self, paper: PaperRecord) -> None:
        raise NotImplementedError

    async def add_related(self, paper: PaperRecord) -> None:
        raise NotImplementedError

    async def neighborhood(self, seed_ids: Sequence[str], limit: int = 25) -> GraphLookupResponse:
        raise NotImplementedError

    async def recommendation_candidates(self, seed_ids: Sequence[str], limit: int = 25) -> list[Recommendation]:
        raise NotImplementedError

    async def add_citation_edges(self, paper: PaperRecord, target_source_ids: Sequence[str], provider: str = "openalex") -> None:
        raise NotImplementedError


class InMemoryGraphStore(GraphStore):
    def __init__(self) -> None:
        self.nodes: dict[str, PaperRecord] = {}
        self.edges: dict[str, set[tuple[str, str]]] = defaultdict(set)
        self.source_to_canonical: dict[tuple[str, str], str] = {}

    async def upsert_paper(self, paper: PaperRecord) -> None:
        placeholder = self._placeholder_node_id(paper.provider, paper.source_id)
        if placeholder in self.edges and placeholder != paper.canonical_id:
            self._move_node_edges(placeholder, paper.canonical_id)
        self.nodes[paper.canonical_id] = paper
        self.source_to_canonical[(paper.provider, paper.source_id)] = paper.canonical_id

    async def add_related(self, paper: PaperRecord) -> None:
        for topic in paper.topics[:10]:
            topic_id = f"topic:{topic.lower().replace(' ', '_')}"
            self.edges[paper.canonical_id].add((topic_id, "HAS_TOPIC"))
            self.edges[topic_id].add((paper.canonical_id, "TOPIC_OF"))

    async def neighborhood(self, seed_ids: Sequence[str], limit: int = 25) -> GraphLookupResponse:
        nodes: dict[str, GraphNode] = {}
        edges: list[GraphEdge] = []
        for seed in seed_ids:
            paper = self.nodes.get(seed)
            if paper:
                nodes[paper.canonical_id] = GraphNode(node_id=paper.canonical_id, label=paper.title, kind="paper", properties={"provider": paper.provider})
            for target, relation in list(self.edges.get(seed, set()))[:limit]:
                if target.startswith("topic:"):
                    nodes[target] = GraphNode(node_id=target, label=target.split(":", 1)[1].replace("_", " "), kind="topic")
                elif target in self.nodes:
                    neighbor = self.nodes[target]
                    nodes[target] = GraphNode(node_id=neighbor.canonical_id, label=neighbor.title, kind="paper")
                elif ":" in target:
                    nodes[target] = GraphNode(node_id=target, label=target.split(":", 1)[1], kind="paper")
                edges.append(GraphEdge(source=seed, target=target, relation=relation))
        return GraphLookupResponse(seed_ids=list(seed_ids), nodes=list(nodes.values()), edges=edges)

    async def recommendation_candidates(self, seed_ids: Sequence[str], limit: int = 25) -> list[Recommendation]:
        scores: Counter[str] = Counter()
        reasons: dict[str, set[str]] = defaultdict(set)
        seed_topics: set[str] = set()
        for seed in seed_ids:
            paper = self.nodes.get(seed)
            if paper:
                seed_topics.update(topic.lower() for topic in paper.topics)
        for paper in self.nodes.values():
            if paper.canonical_id in seed_ids:
                continue
            overlap = seed_topics.intersection(topic.lower() for topic in paper.topics)
            if overlap:
                scores[paper.canonical_id] += len(overlap)
                reasons[paper.canonical_id].add(f"topic overlap: {', '.join(sorted(overlap)[:3])}")
            if paper.citation_count:
                scores[paper.canonical_id] += min(5, math.log10(max(1, paper.citation_count)))
                reasons[paper.canonical_id].add("citation signal")
        recommendations = [
            Recommendation(
                canonical_id=paper_id,
                title=self.nodes[paper_id].title,
                score=float(score),
                reasons=sorted(reasons[paper_id]),
                provider=self.nodes[paper_id].provider,
            )
            for paper_id, score in scores.most_common(limit)
        ]
        return recommendations

    async def add_citation_edges(self, paper: PaperRecord, target_source_ids: Sequence[str], provider: str = "openalex") -> None:
        for target_source_id in target_source_ids:
            target = self.source_to_canonical.get((provider, target_source_id)) or self._placeholder_node_id(provider, target_source_id)
            self.edges[paper.canonical_id].add((target, "CITES"))
            self.edges[target].add((paper.canonical_id, "CITED_BY"))

    def _placeholder_node_id(self, provider: str, source_id: str) -> str:
        return f"{provider}:{source_id}"

    def _move_node_edges(self, old_node_id: str, new_node_id: str) -> None:
        self.edges[new_node_id].update(self.edges.pop(old_node_id))
        for source, relationships in list(self.edges.items()):
            updated: set[tuple[str, str]] = set()
            changed = False
            for target, relation in relationships:
                if target == old_node_id:
                    updated.add((new_node_id, relation))
                    changed = True
                else:
                    updated.add((target, relation))
            if changed:
                self.edges[source] = updated


class Neo4jGraphStore(GraphStore):
    def __init__(self, settings: Settings) -> None:
        self.driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_user, settings.neo4j_password.get_secret_value() if settings.neo4j_password else ""),
        )

    async def upsert_paper(self, paper: PaperRecord) -> None:
        query = """
        MERGE (p:Paper {provider: $provider, source_id: $source_id})
        SET p.title = $title,
            p.canonical_id = $canonical_id,
            p.provider = $provider,
            p.source_id = $source_id,
            p.abstract = $abstract,
            p.doi = $doi,
            p.url = $url,
            p.pdf_url = $pdf_url,
            p.venue = $venue,
            p.citation_count = $citation_count,
            p.reference_count = $reference_count,
            p.published_at = $published_at,
            p.updated_at = $updated_at,
            p.topics = $topics
        """
        async with self.driver.session() as session:
            await session.run(
                query,
                canonical_id=paper.canonical_id,
                title=paper.title,
                provider=paper.provider,
                source_id=paper.source_id,
                abstract=paper.abstract,
                doi=paper.doi,
                url=paper.url,
                pdf_url=paper.pdf_url,
                venue=paper.venue,
                citation_count=paper.citation_count,
                reference_count=paper.reference_count,
                published_at=paper.published_at.isoformat() if paper.published_at else None,
                updated_at=paper.updated_at.isoformat() if paper.updated_at else None,
                topics=paper.topics,
            )

    async def add_related(self, paper: PaperRecord) -> None:
        query = """
        MATCH (p:Paper {provider: $provider, source_id: $source_id})
        UNWIND $topics AS topic
        MERGE (t:Topic {name: topic})
        MERGE (p)-[:HAS_TOPIC]->(t)
        WITH p
        UNWIND $authors AS author
        MERGE (a:Author {name: author})
        MERGE (a)-[:AUTHORED]->(p)
        """
        async with self.driver.session() as session:
            await session.run(
                query,
                provider=paper.provider,
                source_id=paper.source_id,
                topics=paper.topics[:32],
                authors=[author.name for author in paper.authors if author.name],
            )

    async def neighborhood(self, seed_ids: Sequence[str], limit: int = 25) -> GraphLookupResponse:
        query = """
        MATCH (p:Paper)
        WHERE p.canonical_id IN $seed_ids OR p.source_id IN $seed_ids
        OPTIONAL MATCH (p)-[r]-(n)
        RETURN p, r, n
        LIMIT $limit
        """
        nodes: dict[str, GraphNode] = {}
        edges: list[GraphEdge] = []
        async with self.driver.session() as session:
            result = await session.run(query, seed_ids=list(seed_ids), limit=limit)
            async for record in result:
                source = record["p"]
                neighbor = record["n"]
                relation = record["r"]
                source_id = source["canonical_id"]
                nodes[source_id] = GraphNode(node_id=source_id, label=source.get("title", source_id), kind="paper")
                if neighbor is not None:
                    labels = {label.lower() for label in neighbor.labels}
                    if "paper" in labels:
                        target_id = neighbor.get("canonical_id") or f"{neighbor.get('provider', 'paper')}:{neighbor.get('source_id', 'unknown')}"
                        nodes[target_id] = GraphNode(node_id=target_id, label=neighbor.get("title", target_id), kind="paper")
                    elif "author" in labels:
                        target_id = f"author:{neighbor['name']}"
                        nodes[target_id] = GraphNode(node_id=target_id, label=neighbor["name"], kind="author")
                    else:
                        target_id = f"topic:{neighbor['name']}"
                        nodes[target_id] = GraphNode(node_id=target_id, label=neighbor["name"], kind="topic")
                    edges.append(GraphEdge(source=source_id, target=target_id, relation=relation.type))
        return GraphLookupResponse(seed_ids=list(seed_ids), nodes=list(nodes.values()), edges=edges)

    async def recommendation_candidates(self, seed_ids: Sequence[str], limit: int = 25) -> list[Recommendation]:
        query = """
        MATCH (seed:Paper)-[:HAS_TOPIC]->(t:Topic)<-[:HAS_TOPIC]-(candidate:Paper)
        WHERE seed.canonical_id IN $seed_ids AND NOT candidate.canonical_id IN $seed_ids
        RETURN candidate.canonical_id AS id,
               candidate.title AS title,
               candidate.provider AS provider,
               count(t) AS overlap,
               coalesce(candidate.citation_count, 0) AS citation_count
        ORDER BY overlap DESC, citation_count DESC
        LIMIT $limit
        """
        recommendations: list[Recommendation] = []
        async with self.driver.session() as session:
            result = await session.run(query, seed_ids=list(seed_ids), limit=limit)
            async for record in result:
                recommendations.append(
                    Recommendation(
                        canonical_id=record["id"],
                        title=record["title"],
                        score=float(record["overlap"] + min(5, math.log10(max(1, record["citation_count"] or 1)))),
                        reasons=["topic overlap", "citation signal"],
                        provider=record["provider"],
                    )
                )
        return recommendations

    async def add_citation_edges(self, paper: PaperRecord, target_source_ids: Sequence[str], provider: str = "openalex") -> None:
        query = """
        MATCH (source:Paper {provider: $source_provider, source_id: $source_id})
        UNWIND $targets AS target_id
        MERGE (target:Paper {provider: $target_provider, source_id: target_id})
        ON CREATE SET target.title = target_id, target.canonical_id = $target_provider + ':' + target_id
        MERGE (source)-[:CITES]->(target)
        """
        async with self.driver.session() as session:
            await session.run(
                query,
                source_provider=paper.provider,
                source_id=paper.source_id,
                target_provider=provider,
                targets=list(target_source_ids),
            )


class LiteLLMService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]] | None:
        if not self.settings.litellm_embedding_model or not self.settings.litellm_base_url:
            return None
        response = await aembedding(
            model=self.settings.litellm_embedding_model,
            input=list(texts),
            base_url=self.settings.litellm_base_url,
            api_key=self.settings.litellm_api_key.get_secret_value() if self.settings.litellm_api_key else None,
        )
        return [item["embedding"] for item in response["data"]]

    async def answer(self, question: str, chunks: Sequence[ChunkRecord], current_date: str) -> str:
        if not self.settings.litellm_chat_model or not self.settings.litellm_base_url:
            return self._fallback_answer(question, chunks, current_date)
        content = "\n\n".join(f"Chunk {idx + 1}: {chunk.text}" for idx, chunk in enumerate(chunks[:8]))
        response = await acompletion(
            model=self.settings.litellm_chat_model,
            base_url=self.settings.litellm_base_url,
            api_key=self.settings.litellm_api_key.get_secret_value() if self.settings.litellm_api_key else None,
            messages=[
                {"role": "system", "content": f"You are a research analyst. Ground answers in the supplied corpus. Current date: {current_date}."},
                {"role": "user", "content": f"Question: {question}\n\nContext:\n{content}"},
            ],
        )
        return response["choices"][0]["message"]["content"]

    async def summarize_papers(self, prompt: str, papers: Sequence[PaperRecord], current_date: str) -> str:
        if not papers:
            return "No papers matched the request."
        if not self.settings.litellm_chat_model or not self.settings.litellm_base_url:
            return self._fallback_paper_summary(prompt, papers, current_date)
        paper_context = "\n\n".join(
            f"Paper {idx + 1}: {paper.title}\n"
            f"Provider: {paper.provider}\n"
            f"Published: {paper.published_at.date().isoformat() if paper.published_at else 'unknown'}\n"
            f"Topics: {', '.join(paper.topics[:6]) or 'none'}\n"
            f"Abstract: {(paper.abstract or 'No abstract available.')[:1200]}"
            for idx, paper in enumerate(papers[:10])
        )
        response = await acompletion(
            model=self.settings.litellm_chat_model,
            base_url=self.settings.litellm_base_url,
            api_key=self.settings.litellm_api_key.get_secret_value() if self.settings.litellm_api_key else None,
            messages=[
                {"role": "system", "content": f"You are a research analyst. Current date: {current_date}."},
                {"role": "user", "content": f"{prompt}\n\nCorpus:\n{paper_context}"},
            ],
        )
        return response["choices"][0]["message"]["content"]

    def _fallback_answer(self, question: str, chunks: Sequence[ChunkRecord], current_date: str) -> str:
        if not chunks:
            return f"No indexed evidence was found for this question as of {current_date}."
        excerpts = " ".join(chunk.text for chunk in chunks[:3])[:1200].strip()
        return f"As of {current_date}, the indexed corpus suggests: {excerpts}"

    def _fallback_paper_summary(self, prompt: str, papers: Sequence[PaperRecord], current_date: str) -> str:
        topic_counts: Counter[str] = Counter()
        for paper in papers:
            topic_counts.update(topic for topic in paper.topics[:5] if topic)
        top_topics = ", ".join(topic for topic, _ in topic_counts.most_common(5)) or "no dominant topics detected"
        lead_titles = "; ".join(paper.title for paper in papers[:5])
        return (
            f"As of {current_date}, {len(papers)} papers were identified for '{prompt}'. "
            f"Top themes: {top_topics}. Representative papers: {lead_titles}."
        )


class ArticleRepository:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.settings.ensure_directories()
        self.manifest_path = self.settings.index_root / "papers.json"
        if not self.manifest_path.exists():
            self.manifest_path.write_text("{}")

    def save_paper(self, paper: PaperRecord) -> None:
        manifest = self._load_manifest()
        manifest[paper.canonical_id] = paper.model_dump(mode="json")
        self.manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))

    def get_paper(self, canonical_id: str) -> PaperRecord | None:
        manifest = self._load_manifest()
        payload = manifest.get(canonical_id)
        return PaperRecord.model_validate(payload) if payload else None

    def all_papers(self) -> list[PaperRecord]:
        return [PaperRecord.model_validate(payload) for payload in self._load_manifest().values()]

    def _load_manifest(self) -> dict[str, Any]:
        return json.loads(self.manifest_path.read_text() or "{}")


class CollectionService:
    def __init__(
        self,
        store: LocalCollectionStore | PostgresCollectionStore,
        repository: LocalPaperStore | PostgresPaperStore,
        chunk_index: LocalChunkIndex | PostgresVectorIndex,
        downloads: "DownloadService",
    ) -> None:
        self.store = store
        self.repository = repository
        self.chunk_index = chunk_index
        self.downloads = downloads

    async def initialize(self) -> None:
        await self.store.initialize()

    async def list_collections(self) -> list[CollectionSummary]:
        return [await self._summary(record) for record in await self.store.list_collections()]

    async def create_collection(
        self,
        name: str,
        description: str | None = None,
        default_sources: Sequence[str] | None = None,
    ) -> CollectionSummary:
        record = await self.store.create_collection(name, description=description, default_sources=default_sources)
        return await self._summary(record)

    async def get_collection_detail(self, name: str) -> CollectionDetailResponse | None:
        record = await self.store.get_collection(name)
        if record is None:
            return None
        summary = await self._summary(record)
        papers = await self._papers_for_ids(record.paper_ids)
        return CollectionDetailResponse(collection=summary, papers=papers)

    async def list_collection_paper_ids(self, names: Sequence[str]) -> set[str]:
        paper_ids: set[str] = set()
        for name in names:
            record = await self.store.get_collection(name)
            if record is not None:
                paper_ids.update(record.paper_ids)
        return paper_ids

    async def add_papers(self, name: str, canonical_ids: Sequence[str]) -> CollectionMutationResponse:
        record = await self.store.add_papers(name, canonical_ids)
        return CollectionMutationResponse(collection=await self._summary(record), detail=f"Added {len(canonical_ids)} paper(s) to {name}.")

    async def remove_papers(self, name: str, canonical_ids: Sequence[str]) -> CollectionMutationResponse:
        record = await self.store.remove_papers(name, canonical_ids)
        return CollectionMutationResponse(collection=await self._summary(record), detail=f"Removed {len(canonical_ids)} paper(s) from {name}.")

    async def search_collection(self, name: str, query: str, limit: int = 10) -> CollectionDetailResponse | None:
        record = await self.store.get_collection(name)
        if record is None:
            return None
        papers = await self._papers_for_ids(record.paper_ids)
        needle = query.lower().strip()
        if needle:
            papers = [
                paper
                for paper in papers
                if needle in paper.title.lower()
                or needle in (paper.abstract or "").lower()
                or needle in (paper.doi or "").lower()
                or needle in " ".join(topic.lower() for topic in paper.topics)
            ]
        summary = await self._summary(record)
        return CollectionDetailResponse(collection=summary, papers=papers[:limit])

    async def _summary(self, record: CollectionRecord) -> CollectionSummary:
        papers = await self._papers_for_ids(record.paper_ids)
        chunks = await self.chunk_index.read_chunks(record.paper_ids)
        artifact_count = 0
        for paper in papers:
            artifact_count += len(await self.downloads.available_artifacts(paper))
        return CollectionSummary(
            name=record.name,
            description=record.description,
            default_sources=record.default_sources,
            paper_count=len(record.paper_ids),
            chunk_count=len(chunks),
            artifact_count=artifact_count,
            has_local_artifacts=artifact_count > 0,
            created_at=record.created_at,
            updated_at=record.updated_at,
            sample_papers=papers[:5],
        )

    async def _papers_for_ids(self, paper_ids: Sequence[str]) -> list[PaperRecord]:
        papers: list[PaperRecord] = []
        for paper_id in paper_ids:
            paper = await self.repository.get_paper(paper_id)
            if paper is not None:
                papers.append(paper)
        papers.sort(
            key=lambda paper: paper.published_at or paper.updated_at or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
        return papers


class DownloadService:
    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self.client = client
        backend = settings.storage_backend.lower()
        self.object_store = LocalObjectStore(settings.storage_root) if backend == "local" else S3ObjectStore(settings)

    async def storage_health(self) -> StorageHealthResponse:
        backend = self.settings.storage_backend.lower()
        if backend == "local":
            return StorageHealthResponse(
                ok=True,
                backend="local",
                detail=f"Local storage root is {self.settings.storage_root}.",
                sample_uri=str(self.settings.storage_root),
            )
        probe_name = f"healthchecks/{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.txt"
        payload = f"analyst-mcp storage probe {datetime.now(UTC).isoformat()}".encode("utf-8")
        stored = await self.object_store.put_bytes(probe_name, payload)
        exists = await self.object_store.exists(probe_name)
        detail = f"S3 bucket {self.settings.s3_bucket} write/read probe {'passed' if exists else 'failed'}."
        return StorageHealthResponse(
            ok=exists,
            backend="s3",
            detail=detail,
            bucket=self.settings.s3_bucket,
            sample_uri=str(stored),
        )

    async def download_paper(self, paper: PaperRecord, preferred_formats: Sequence[str]) -> DownloadResult:
        urls = self._candidate_urls(paper, preferred_formats)
        if not urls:
            raise ValueError(f"No downloadable artifacts for {paper.canonical_id}")
        last_error: Exception | None = None
        for target_url in urls:
            try:
                response = await self.client.get(target_url, headers={"User-Agent": self.settings.user_agent()})
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                if not self._is_artifact_response(target_url, content_type):
                    last_error = ValueError(f"Rejected non-artifact response from {target_url} ({content_type or 'unknown'})")
                    continue
                suffix = self._artifact_suffix(target_url, content_type)
                relative_path = f"{paper.provider}/{paper.source_id}/{paper.source_id}{suffix}"
                stored = await self.object_store.put_bytes(relative_path, response.content)
                return DownloadResult(
                    canonical_id=paper.canonical_id,
                    provider=paper.provider,
                    path=str(stored),
                    mime_type=response.headers.get("content-type"),
                    bytes_written=len(response.content),
                )
            except Exception as exc:
                last_error = exc
        raise ValueError(f"No downloadable artifacts for {paper.canonical_id}") from last_error

    def _candidate_urls(self, paper: PaperRecord, preferred_formats: Sequence[str]) -> list[str]:
        urls: list[str] = []
        preferred = {value.lower() for value in preferred_formats}
        if "pdf" in preferred and paper.pdf_url:
            urls.append(paper.pdf_url)
        if preferred.intersection({"source", "text", "html"}):
            urls.extend(url for url in paper.source_urls if url and url not in urls and self._looks_like_artifact_url(url))
        return urls

    def _artifact_suffix(self, target_url: str, content_type: str) -> str:
        if content_type.startswith("application/pdf"):
            return ".pdf"
        suffix = Path(urlparse(target_url).path).suffix.lower()
        if suffix in ARTIFACT_SUFFIXES:
            return suffix
        if content_type.startswith("text/plain"):
            return ".txt"
        if content_type.startswith("application/json"):
            return ".json"
        if content_type.startswith("application/xml") or content_type.startswith("text/xml"):
            return ".xml"
        return ".bin"

    def _looks_like_artifact_url(self, url: str) -> bool:
        parsed = urlparse(url)
        suffix = Path(parsed.path).suffix.lower()
        if suffix in ARTIFACT_SUFFIXES:
            return True
        return any(token in parsed.path.lower() for token in ("/pdf", "/e-print", "/download", "/source"))

    def _is_artifact_response(self, target_url: str, content_type: str) -> bool:
        lowered = content_type.lower()
        if lowered.startswith("text/html"):
            return False
        if lowered.startswith(("application/pdf", "text/plain", "application/json", "application/xml", "text/xml")):
            return True
        if lowered.startswith("application/octet-stream"):
            return self._looks_like_artifact_url(target_url)
        suffix = Path(urlparse(target_url).path).suffix.lower()
        return suffix in ARTIFACT_SUFFIXES

    async def available_artifacts(self, paper: PaperRecord) -> list[dict[str, str]]:
        artifacts: list[dict[str, str]] = []
        for suffix in DISCOVERABLE_ARTIFACT_SUFFIXES:
            relative_path = self._artifact_relative_path(paper, suffix)
            if not await self.object_store.exists(relative_path):
                continue
            artifacts.append(
                {
                    "kind": self._artifact_kind(suffix),
                    "suffix": suffix,
                    "relative_path": relative_path,
                    "path": self.object_store.uri_for(relative_path),
                    "mime_type": self._artifact_mime_type(suffix),
                    "label": self._artifact_label(suffix),
                }
            )
        return artifacts

    async def read_artifact(self, paper: PaperRecord, kind: str = "any", suffix: str | None = None) -> tuple[dict[str, str], bytes]:
        artifacts = await self.available_artifacts(paper)
        if suffix:
            selected = next((artifact for artifact in artifacts if artifact["suffix"] == suffix), None)
        elif kind == "any":
            selected = artifacts[0] if artifacts else None
        else:
            selected = next((artifact for artifact in artifacts if artifact["kind"] == kind), None)
        if selected is None:
            raise FileNotFoundError(f"No stored artifact for {paper.canonical_id}")
        return selected, await self.object_store.read_bytes(selected["relative_path"])

    def _artifact_relative_path(self, paper: PaperRecord, suffix: str) -> str:
        return f"{paper.provider}/{paper.source_id}/{paper.source_id}{suffix}"

    def _artifact_kind(self, suffix: str) -> str:
        if suffix == ".pdf":
            return "pdf"
        if suffix in TEXT_ARTIFACT_SUFFIXES:
            return "text"
        return "binary"

    def _artifact_label(self, suffix: str) -> str:
        if suffix == ".pdf":
            return "PDF"
        if suffix == ".txt":
            return "Extracted text"
        if suffix in TEXT_ARTIFACT_SUFFIXES:
            return suffix[1:].upper()
        return suffix[1:].upper() or "BIN"

    def _artifact_mime_type(self, suffix: str) -> str:
        mime_type, _ = mimetypes.guess_type(f"artifact{suffix}")
        if mime_type:
            return mime_type
        if suffix in TEXT_ARTIFACT_SUFFIXES:
            return "text/plain; charset=utf-8"
        return "application/octet-stream"


class RagIndexService:
    def __init__(
        self,
        settings: Settings,
        repository: ArticleRepository | LocalPaperStore | PostgresPaperStore | None,
        llm: LiteLLMService,
        embedder: EmbeddingService,
        chunk_index: LocalChunkIndex | PostgresVectorIndex,
        object_store: LocalObjectStore | S3ObjectStore,
        collection_store: LocalCollectionStore | PostgresCollectionStore | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.llm = llm
        self.embedder = embedder
        self.chunk_index = chunk_index
        self.object_store = object_store
        self.collection_store = collection_store

    async def initialize(self) -> None:
        await self.chunk_index.initialize()

    def extract_text_from_bytes(self, content: bytes, suffix: str) -> str:
        if suffix.lower() != ".pdf":
            return self._sanitize_text(content.decode("utf-8", errors="ignore"))
        try:
            reader = PdfReader(io.BytesIO(content))
            return self._sanitize_text("\n".join(page.extract_text() or "" for page in reader.pages))
        except (PdfReadError, PdfStreamError):
            return self._sanitize_text(content.decode("utf-8", errors="ignore"))

    def _sanitize_text(self, text: str) -> str:
        return text.replace("\x00", "")

    def chunk_text(self, canonical_id: str, text: str) -> list[ChunkRecord]:
        tokens = text.split()
        chunks: list[ChunkRecord] = []
        step = max(1, self.settings.chunk_size - self.settings.chunk_overlap)
        for idx in range(0, len(tokens), step):
            piece = tokens[idx: idx + self.settings.chunk_size]
            if not piece:
                continue
            chunk_text = " ".join(piece)
            chunks.append(
                ChunkRecord(
                    chunk_id=f"{canonical_id}:{len(chunks)}",
                    canonical_id=canonical_id,
                    text=chunk_text,
                    score=0.0,
                    metadata={"start_token": idx},
                )
            )
        return chunks

    async def index_download(self, result: DownloadResult) -> DownloadResult:
        paper = None if self.repository is None else await self.repository.get_paper(result.canonical_id, provider=result.provider)
        if str(result.path).startswith("s3://"):
            relative_path = self._relative_storage_path(result.path)
            suffix = Path(relative_path).suffix
            content = await self.object_store.read_bytes(relative_path)
            text = self.extract_text_from_bytes(content, suffix)
            extracted_relative_path = str(Path(relative_path).with_suffix(".txt"))
            extracted_path = await self.object_store.put_bytes(extracted_relative_path, text.encode("utf-8"))
        else:
            file_path = Path(result.path)
            text = self.extract_text_from_bytes(file_path.read_bytes(), file_path.suffix)
            extracted_path = file_path.with_suffix(".txt")
            extracted_path.write_text(text)
        chunks = self.chunk_text(result.canonical_id, text)
        for chunk in chunks:
            chunk.metadata.update(
                {
                    "provider": result.provider,
                    "collections": sorted(
                        {
                            result.provider,
                            result.canonical_id,
                            *(result.collections or []),
                        }
                    ),
                }
            )
            if paper is not None:
                chunk.metadata.update(
                    {
                        "source_id": paper.source_id,
                        "title": paper.title,
                    }
                )
        embeddings = await self.embedder.embed_texts([chunk.text for chunk in chunks])
        await self.chunk_index.replace_chunks(result.canonical_id, chunks, embeddings)
        result.extracted_text_path = str(extracted_path)
        return result

    def _relative_storage_path(self, path: str) -> str:
        prefix = f"s3://{self.settings.s3_bucket}/"
        if path.startswith(prefix):
            return path[len(prefix):]
        return path.split("/", 3)[-1]

    async def query(self, question: str, collections: Sequence[str] | None = None, limit: int = 6) -> RagResponse:
        query_embedding = (await self.embedder.embed_texts([question]))[0]
        matches = await self.chunk_index.search(query_embedding, max(limit * 5, limit))
        collection_names = [value.strip() for value in collections or [] if value.strip()]
        if collections:
            requested = set(collection_names)
            requested_paper_ids: set[str] = set()
            if self.collection_store is not None:
                for name in requested:
                    record = await self.collection_store.get_collection(name)
                    if record is not None:
                        requested_paper_ids.update(record.paper_ids)
            if requested_paper_ids:
                matches = [chunk for chunk in matches if chunk.canonical_id in requested_paper_ids]
            else:
                matches = [
                    chunk
                    for chunk in matches
                    if requested.intersection(set(chunk.metadata.get("collections") or []))
                ]
        current_date = datetime.now(self.settings.tzinfo).date().isoformat()
        answer = await self.llm.answer(question, matches[:limit], current_date)
        return RagResponse(
            answer=answer,
            supporting_chunks=matches[:limit],
            current_date=current_date,
            collections_used=collection_names,
        )


class RecommendationService:
    def __init__(self, graph_store: GraphStore, repository: ArticleRepository) -> None:
        self.graph_store = graph_store
        self.repository = repository

    async def recommend(self, query_or_ids: Sequence[str], limit: int = 10) -> RecommendationResponse:
        seed_ids = [value for value in query_or_ids if value.startswith("paper:")]
        if not seed_ids:
            for paper in await self.repository.all_papers():
                if any(term.lower() in paper.title.lower() for term in query_or_ids):
                    seed_ids.append(paper.canonical_id)
        recommendations = await self.graph_store.recommendation_candidates(seed_ids, limit=limit)
        return RecommendationResponse(recommendations=recommendations, strategy="graph-plus-citation")


class IngestionService:
    def __init__(
        self,
        settings: Settings,
        providers: ProviderRegistry,
        graph_store: GraphStore,
        repository: ArticleRepository,
        arxiv_bulk: ArxivBulkIngester | None = None,
    ) -> None:
        self.settings = settings
        self.providers = providers
        self.graph_store = graph_store
        self.repository = repository
        self.arxiv_bulk = arxiv_bulk
        self._jobs: dict[str, JobRecord] = {}
        self._status: dict[str, IngestStatus] = {provider: IngestStatus(provider=provider, status="idle") for provider in providers.provider_names()}

    def capacity_estimate(self, projected_bytes: int, projected_memory_gb: int) -> CapacityEstimate:
        usage = shutil.disk_usage(self.settings.data_dir)
        required_bytes = math.ceil(projected_bytes * self.settings.bootstrap_disk_multiplier)
        page_size = os.sysconf("SC_PAGE_SIZE")
        page_count = os.sysconf("SC_PHYS_PAGES")
        host_memory_gb = math.floor((page_size * page_count) / (1024**3))
        memory_required_gb = max(projected_memory_gb, self.settings.bootstrap_memory_floor_gb)
        allowed = usage.free >= required_bytes and host_memory_gb >= memory_required_gb
        detail = (
            f"free={usage.free} required={required_bytes} projected_memory_gb={projected_memory_gb} "
            f"floor={self.settings.bootstrap_memory_floor_gb} host_memory_gb={host_memory_gb}"
        )
        return CapacityEstimate(
            projected_bytes=projected_bytes,
            free_bytes=usage.free,
            required_bytes=required_bytes,
            projected_memory_gb=projected_memory_gb,
            allowed=allowed,
            detail=detail,
        )

    async def sync_provider(self, provider_name: str, mode: str = "daily") -> JobRecord:
        job = JobRecord(job_id=str(uuid4()), provider=provider_name, mode=mode)
        self._jobs[job.job_id] = job
        self._status[provider_name] = IngestStatus(provider=provider_name, status="running", last_run_at=datetime.now(UTC))
        try:
            if provider_name == "arxiv":
                count, detail = await self._sync_arxiv_daily()
            elif provider_name == "openalex":
                count, detail = await self._sync_openalex_daily()
            elif provider_name == "semantic_scholar":
                if not self.settings.semantic_scholar_api_key:
                    count, detail = 0, "skipped: semantic scholar api key not configured"
                else:
                    count, detail = 0, "skipped: daily semantic scholar sync is not implemented"
            else:
                raise ValueError(f"unknown provider: {provider_name}")
            job.status = "completed"
            job.detail = detail
            self._status[provider_name] = IngestStatus(
                provider=provider_name,
                status="completed",
                last_run_at=datetime.now(UTC),
                items_processed=count,
                detail=detail,
            )
        except Exception as exc:
            job.status = "failed"
            job.detail = str(exc)
            self._status[provider_name] = IngestStatus(provider=provider_name, status="failed", last_run_at=datetime.now(UTC), detail=str(exc))
            raise
        return job

    async def sync_many(self, sources: Sequence[str]) -> list[JobRecord]:
        results = await asyncio.gather(*(self.sync_provider(source) for source in sources), return_exceptions=True)
        jobs: list[JobRecord] = []
        for source, result in zip(sources, results, strict=True):
            if isinstance(result, Exception):
                job = JobRecord(
                    job_id=str(uuid4()),
                    provider=source,
                    mode="daily",
                    status="failed",
                    detail=str(result),
                )
                self._jobs[job.job_id] = job
                jobs.append(job)
            else:
                jobs.append(result)
        return jobs

    def status(self, provider_name: str) -> IngestStatus:
        return self._status.get(provider_name, IngestStatus(provider=provider_name, status="idle"))

    def job(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    async def _sync_arxiv_daily(self) -> tuple[int, str]:
        provider = self.providers.providers["arxiv"]
        date_to = datetime.now(self.settings.tzinfo).date()
        date_from = date_to - timedelta(days=self.settings.daily_sync_lookback_days)
        manifest_results: list[str] = []
        if self.arxiv_bulk and self.settings.aws_access_key_id and self.settings.aws_secret_access_key:
            for kind in ("src", "pdf"):
                result = await self.arxiv_bulk.bootstrap_inventory(kind=kind)
                manifest_results.append(f"{kind}:{result['archives_indexed']}")
        else:
            manifest_results.append("manifests skipped: aws creds not configured")
        papers = await provider.list_recent(
            limit=self.settings.daily_sync_result_limit,
            date_from=date_from.isoformat(),
            date_to=date_to.isoformat(),
        )
        await self._persist_papers(papers, add_citations=False)
        detail = f"arxiv api records={len(papers)}; " + ", ".join(manifest_results)
        return len(papers), detail

    async def _sync_openalex_daily(self) -> tuple[int, str]:
        provider = self.providers.providers["openalex"]
        date_to = datetime.now(self.settings.tzinfo).date()
        date_from = date_to - timedelta(days=self.settings.daily_sync_lookback_days)
        papers = await provider.list_recent(
            limit=self.settings.daily_sync_result_limit,
            date_from=date_from.isoformat(),
            date_to=date_to.isoformat(),
        )
        await self._persist_papers(papers, add_citations=True)
        detail = f"openalex recent records={len(papers)} window={date_from.isoformat()}..{date_to.isoformat()}"
        return len(papers), detail

    async def _persist_papers(self, papers: Sequence[PaperRecord], add_citations: bool) -> None:
        if not papers:
            return
        await self.repository.save_papers(papers)
        for paper in papers:
            await self.graph_store.upsert_paper(paper)
            await self.graph_store.add_related(paper)
            if add_citations:
                references = [ref.rsplit("/", 1)[-1] for ref in (paper.raw.get("referenced_works") or []) if ref]
                await self.graph_store.add_citation_edges(paper, references, provider="openalex")


class AnalystService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.settings.ensure_directories()
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(settings.request_timeout_seconds), follow_redirects=True)
        self.repository = PostgresPaperStore(settings) if settings.postgres_dsn else LocalPaperStore(settings)
        self.collection_store = PostgresCollectionStore(settings) if settings.postgres_dsn else LocalCollectionStore(settings)
        self.graph_store: GraphStore
        if settings.neo4j_uri and settings.neo4j_password:
            self.graph_store = Neo4jGraphStore(settings)
        else:
            self.graph_store = InMemoryGraphStore()
        providers = [ArxivProvider(settings, self.client), OpenAlexProvider(settings, self.client), SemanticScholarProvider(settings, self.client)]
        self.providers = ProviderRegistry(providers)
        self.downloads = DownloadService(settings, self.client)
        self.llm = LiteLLMService(settings)
        self.embedder = EmbeddingService(settings)
        self.chunk_index = PostgresVectorIndex(settings) if settings.postgres_dsn else LocalChunkIndex(settings)
        self.collections = CollectionService(self.collection_store, self.repository, self.chunk_index, self.downloads)
        self.rag = RagIndexService(settings, self.repository, self.llm, self.embedder, self.chunk_index, self.downloads.object_store, collection_store=self.collection_store)
        self.recommendations = RecommendationService(self.graph_store, self.repository)
        self.openalex_bulk = OpenAlexBulkIngester(settings, self.client, providers[1], self.repository, self.graph_store)
        self.arxiv_bulk = ArxivBulkIngester(settings, self.downloads.object_store)
        self.ingestion = IngestionService(settings, self.providers, self.graph_store, self.repository, arxiv_bulk=self.arxiv_bulk)

    async def initialize(self) -> None:
        await self.repository.initialize()
        await self.collections.initialize()
        await self.rag.initialize()

    async def close(self) -> None:
        await self.client.aclose()
        driver = getattr(self.graph_store, "driver", None)
        if driver is not None:
            await driver.close()

    async def search_literature(self, query: str, sources: list[str] | None, date_from: str | None, date_to: str | None, limit: int) -> SearchResponse:
        papers = await self.providers.search_all(query=query, limit=limit, sources=sources, date_from=date_from, date_to=date_to)
        await self.repository.save_papers(papers)
        for paper in papers:
            await self.graph_store.upsert_paper(paper)
            await self.graph_store.add_related(paper)
        current_date = datetime.now(self.settings.tzinfo).date().isoformat()
        return SearchResponse(query=query, current_date=current_date, results=papers, sources_used=sources or self.providers.provider_names())

    async def get_paper(self, identifier: str, provider: str | None = None) -> PaperRecord | None:
        cached = await self.repository.get_paper(identifier, provider=provider)
        if cached:
            return cached
        paper = await self.providers.get_paper(identifier, provider_name=provider)
        if paper:
            await self.repository.save_paper(paper)
            await self.graph_store.upsert_paper(paper)
            await self.graph_store.add_related(paper)
        return paper

    async def download_articles(self, identifiers: Sequence[str], preferred_formats: Sequence[str]) -> list[DownloadResult]:
        results: list[DownloadResult] = []
        for identifier in identifiers:
            paper = await self.get_paper(identifier)
            if paper is None:
                continue
            download = await self.downloads.download_paper(paper, preferred_formats)
            results.append(await self.rag.index_download(download))
        return results

    async def collect_articles(
        self,
        query: str,
        sources: list[str] | None,
        date_from: str | None,
        date_to: str | None,
        limit: int,
        preferred_formats: Sequence[str],
        collection_name: str | None = None,
    ) -> CollectionResponse:
        search = await self.search_literature(query=query, sources=sources, date_from=date_from, date_to=date_to, limit=limit)
        downloaded: list[DownloadResult] = []
        skipped_ids: list[str] = []
        collection_name = collection_name or self._query_collection_name(query)
        await self.collections.create_collection(collection_name, description=f"Collected from query: {query}", default_sources=sources or [])
        await self.collections.add_papers(collection_name, [paper.canonical_id for paper in search.results])
        for paper in search.results:
            try:
                download = await self.downloads.download_paper(paper, preferred_formats)
                download.collections = [collection_name]
            except Exception:
                skipped_ids.append(paper.canonical_id)
                continue
            downloaded.append(await self.rag.index_download(download))
        return CollectionResponse(
            query=query,
            current_date=search.current_date,
            searched=len(search.results),
            downloaded=downloaded,
            skipped_ids=skipped_ids,
        )

    async def graph_lookup(self, seed_ids: Sequence[str], limit: int = 25) -> GraphLookupResponse:
        return await self.graph_store.neighborhood(seed_ids, limit=limit)

    async def recommend(self, query_or_ids: Sequence[str], limit: int = 10) -> RecommendationResponse:
        return await self.recommendations.recommend(query_or_ids, limit=limit)

    async def rag_query(self, question: str, collections: Sequence[str] | None = None, limit: int = 6) -> RagResponse:
        return await self.rag.query(question, collections=collections, limit=limit)

    async def list_collections(self) -> list[CollectionSummary]:
        return await self.collections.list_collections()

    async def create_collection(
        self,
        name: str,
        description: str | None = None,
        default_sources: Sequence[str] | None = None,
    ) -> CollectionSummary:
        return await self.collections.create_collection(name, description=description, default_sources=default_sources)

    async def collection_detail(self, name: str) -> CollectionDetailResponse | None:
        return await self.collections.get_collection_detail(name)

    async def add_papers_to_collection(self, name: str, identifiers: Sequence[str], provider: str | None = None) -> CollectionMutationResponse:
        canonical_ids: list[str] = []
        for identifier in identifiers:
            paper = await self.get_paper(identifier, provider=provider)
            if paper is not None:
                canonical_ids.append(paper.canonical_id)
        if not canonical_ids:
            raise ValueError("No papers could be resolved for collection membership.")
        return await self.collections.add_papers(name, canonical_ids)

    async def remove_papers_from_collection(self, name: str, identifiers: Sequence[str], provider: str | None = None) -> CollectionMutationResponse:
        canonical_ids: list[str] = []
        for identifier in identifiers:
            paper = await self.get_paper(identifier, provider=provider)
            canonical_ids.append(paper.canonical_id if paper is not None else identifier)
        return await self.collections.remove_papers(name, canonical_ids)

    async def list_collection_papers(self, name: str, limit: int = 50) -> CollectionDetailResponse | None:
        detail = await self.collections.get_collection_detail(name)
        if detail is None:
            return None
        detail.papers = detail.papers[:limit]
        return detail

    async def collection_search(self, name: str, query: str, limit: int = 10) -> CollectionDetailResponse | None:
        return await self.collections.search_collection(name, query=query, limit=limit)

    async def collect_collection_artifacts(self, name: str, preferred_formats: Sequence[str]) -> CollectionResponse:
        detail = await self.collections.get_collection_detail(name)
        if detail is None:
            raise ValueError(f"Unknown collection: {name}")
        downloaded: list[DownloadResult] = []
        skipped_ids: list[str] = []
        for paper in detail.papers:
            try:
                download = await self.downloads.download_paper(paper, preferred_formats)
                download.collections = [name]
            except Exception:
                skipped_ids.append(paper.canonical_id)
                continue
            downloaded.append(await self.rag.index_download(download))
        return CollectionResponse(
            query=f"collection:{name}",
            current_date=datetime.now(self.settings.tzinfo).date().isoformat(),
            searched=len(detail.papers),
            downloaded=downloaded,
            skipped_ids=skipped_ids,
        )

    async def list_papers(self, query: str | None = None, provider: str | None = None, limit: int = 20) -> list[PaperRecord]:
        return await self.repository.list_papers(query=query, provider=provider, limit=limit)

    async def list_artifacts(self, identifier: str, provider: str | None = None) -> list[ArtifactRecord]:
        paper = await self.get_paper(identifier, provider=provider)
        if paper is None:
            return []
        artifacts = await self.downloads.available_artifacts(paper)
        return [
            ArtifactRecord(
                kind=artifact["kind"],
                label=artifact["label"],
                suffix=artifact["suffix"],
                path=artifact["path"],
                mime_type=artifact["mime_type"],
            )
            for artifact in artifacts
        ]

    async def paper_detail(
        self,
        identifier: str,
        provider: str | None = None,
        include_graph: bool = True,
        graph_limit: int = 40,
    ) -> PaperDetailResponse | None:
        paper = await self.get_paper(identifier, provider=provider)
        if paper is None:
            return None
        detail = PaperDetailResponse(
            paper=paper,
            artifacts=await self.list_artifacts(paper.canonical_id),
            external_links={
                "paper_url": paper.url,
                "pdf_url": paper.pdf_url,
                "source_urls": paper.source_urls,
            },
        )
        detail.has_local_artifacts = bool(detail.artifacts)
        if detail.artifacts:
            detail.artifact_status = "stored"
        elif paper.pdf_url or paper.source_urls:
            detail.artifact_status = "external_only"
        else:
            detail.artifact_status = "none"
        if include_graph:
            detail.graph = await self.graph_lookup([paper.canonical_id], limit=graph_limit)
        return detail

    async def daily_scan_summary(
        self,
        query: str,
        sources: list[str] | None,
        lookback_days: int = 1,
        limit: int = 10,
    ) -> DailyScanResponse:
        current_date = datetime.now(self.settings.tzinfo).date()
        date_from = (current_date - timedelta(days=max(1, lookback_days))).isoformat()
        search = await self.search_literature(
            query=query,
            sources=sources,
            date_from=date_from,
            date_to=current_date.isoformat(),
            limit=limit,
        )
        summary = await self.llm.summarize_papers(f"Summarize the daily scan for: {query}", search.results, search.current_date)
        return DailyScanResponse(
            query=query,
            current_date=search.current_date,
            lookback_days=lookback_days,
            sources_used=search.sources_used,
            summary=summary,
            papers=search.results,
        )

    async def literature_review(
        self,
        query: str,
        sources: list[str] | None,
        date_from: str | None,
        date_to: str | None,
        limit: int,
        include_recommendations: bool = True,
        collect: bool = False,
        preferred_formats: Sequence[str] = ("pdf",),
        rag_limit: int = 6,
    ) -> LiteratureReviewResponse:
        search = await self.search_literature(query=query, sources=sources, date_from=date_from, date_to=date_to, limit=limit)
        downloaded: list[DownloadResult] = []
        if collect:
            collection_name = self._query_collection_name(query)
            await self.collections.create_collection(collection_name, description=f"Collected from review: {query}", default_sources=sources or [])
            await self.collections.add_papers(collection_name, [paper.canonical_id for paper in search.results])
            for paper in search.results:
                try:
                    download = await self.downloads.download_paper(paper, preferred_formats)
                    download.collections = [collection_name]
                except Exception:
                    continue
                downloaded.append(await self.rag.index_download(download))
        recommendations = await self.recommend(
            [paper.canonical_id for paper in search.results[: min(5, len(search.results))]],
            limit=min(10, limit),
        ) if include_recommendations and search.results else RecommendationResponse(recommendations=[], strategy="graph-plus-citation")
        supporting_chunks: list[ChunkRecord] = []
        if collect:
            rag = await self.rag_query(
                f"Summarize the current literature relevant to: {query}",
                collections=[self._query_collection_name(query)],
                limit=rag_limit,
            )
            supporting_chunks = rag.supporting_chunks
        summary = await self.llm.summarize_papers(
            f"Write a concise literature review for: {query}",
            search.results,
            search.current_date,
        )
        return LiteratureReviewResponse(
            query=query,
            current_date=search.current_date,
            summary=summary,
            key_points=self._key_points_from_papers(search.results, recommendations.recommendations),
            papers=search.results,
            recommendations=recommendations.recommendations,
            supporting_chunks=supporting_chunks,
        )

    async def bootstrap_openalex(self, max_files: int | None = None, updated_since: str | None = None) -> dict[str, Any]:
        return await self.openalex_bulk.bootstrap(max_files=max_files, updated_since=updated_since)

    async def bootstrap_arxiv_inventory(self, kind: str, max_archives: int | None = None) -> dict[str, Any]:
        return await self.arxiv_bulk.bootstrap_inventory(kind=kind, max_archives=max_archives)

    async def fetch_arxiv_members(self, identifiers: Sequence[str], kind: str) -> list[str]:
        return await self.arxiv_bulk.fetch_members(identifiers=identifiers, kind=kind)

    async def describe_capabilities(self) -> CapabilityResponse:
        return CapabilityResponse(
            service_name=self.settings.service_name,
            current_date=datetime.now(self.settings.tzinfo).date().isoformat(),
            providers=self.providers.provider_names(),
            mcp_tools=[
                "search_literature",
                "collect_articles",
                "get_paper",
                "download_articles",
                "list_paper_artifacts",
                "list_collections",
                "create_collection",
                "get_collection",
                "add_papers_to_collection",
                "remove_papers_from_collection",
                "list_collection_papers",
                "collection_search",
                "collect_collection_artifacts",
                "graph_lookup",
                "recommend_papers",
                "rag_query",
                "daily_scan_summary",
                "literature_review",
                "storage_health",
            ],
            workflows=[
                "Search providers or a collection for top papers",
                "Create named collections and reuse them for RAG",
                "Explicitly collect/download PDFs and extracted text before grounded analysis",
                "Open stored artifacts or fall back to external paper/source links",
            ],
            artifact_storage_backend=self.settings.storage_backend.lower(),
            artifact_storage_detail=(await self.downloads.storage_health()).detail,
        )

    async def storage_health(self) -> StorageHealthResponse:
        return await self.downloads.storage_health()

    def _query_collection_name(self, query: str) -> str:
        normalized = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
        return f"query:{normalized or hashlib.sha1(query.encode('utf-8')).hexdigest()[:8]}"

    def _key_points_from_papers(self, papers: Sequence[PaperRecord], recommendations: Sequence[Recommendation]) -> list[str]:
        topic_counts: Counter[str] = Counter()
        for paper in papers:
            topic_counts.update(topic for topic in paper.topics[:5] if topic)
        points: list[str] = []
        if papers:
            points.append(f"Review covers {len(papers)} papers across {', '.join(sorted({paper.provider for paper in papers}))}.")
        if topic_counts:
            points.append(f"Dominant topics: {', '.join(topic for topic, _ in topic_counts.most_common(5))}.")
        if recommendations:
            points.append(f"Recommendation expansion identified {len(recommendations)} related papers.")
        return points
