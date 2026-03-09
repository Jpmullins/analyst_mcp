import { FormEvent, KeyboardEvent, useEffect, useState } from "react";

type Role = "user" | "assistant" | "system";

type ChatMessage = {
  role: Role;
  content: string;
};

type ToolTrace = {
  name: string;
  arguments: Record<string, unknown>;
  result: Record<string, unknown>;
};

type PaperAttachment = {
  canonical_id: string;
  title: string;
  provider?: string | null;
  source_id?: string | null;
};

type ChatTurn = {
  assistant: ChatMessage;
  tool_traces: ToolTrace[];
  attachments: PaperAttachment[];
};

type UIConfig = {
  mcp: {
    base_url: string;
    mcp_path: string;
    api_key: string;
    timeout_seconds: number;
  };
  llm: {
    base_url: string;
    model: string;
    api_key: string | null;
    temperature: number;
  };
  ui: {
    max_tool_steps: number;
    default_sources: string[];
    default_lookback_days: number;
  };
};

type CapabilityResponse = {
  service_name: string;
  current_date: string;
  providers: string[];
  mcp_tools: string[];
  workflows: string[];
  artifact_storage_backend: string;
  artifact_storage_detail: string;
};

type CollectionSummary = {
  name: string;
  description?: string | null;
  default_sources: string[];
  paper_count: number;
  chunk_count: number;
  artifact_count: number;
  has_local_artifacts: boolean;
};

type PaperDetail = {
  paper: {
    canonical_id: string;
    title: string;
    provider: string;
    source_id: string;
    abstract?: string | null;
    published_at?: string | null;
    topics?: string[];
  };
  artifacts: {
    kind: string;
    label: string;
    suffix: string;
    mime_type: string;
  }[];
  external_links?: {
    paper_url?: string | null;
    pdf_url?: string | null;
    source_urls?: string[];
  };
  has_local_artifacts?: boolean;
  artifact_status?: "stored" | "external_only" | "none";
};

const INITIAL_ASSISTANT: ChatMessage = {
  role: "assistant",
  content:
    "Ask for top papers, reviews, recommendations, collection stats, or grounded RAG. If you do not specify sources, I will ask whether to use arxiv, openalex, semantic_scholar, or one of your collections.",
};

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: {
      "content-type": "application/json",
      ...(init?.headers || {}),
    },
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new Error(payload.detail || `Request failed (${response.status})`);
  }
  return response.json() as Promise<T>;
}

export default function App() {
  const [config, setConfig] = useState<UIConfig | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([INITIAL_ASSISTANT]);
  const [turns, setTurns] = useState<ChatTurn[]>([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [status, setStatus] = useState("Ready");
  const [activePaper, setActivePaper] = useState<PaperDetail | null>(null);
  const [activeArtifact, setActiveArtifact] = useState<{ kind: string; suffix: string } | null>(null);
  const [readerTab, setReaderTab] = useState<"pdf" | "text">("pdf");
  const [capabilities, setCapabilities] = useState<CapabilityResponse | null>(null);
  const [collections, setCollections] = useState<CollectionSummary[]>([]);
  const [collectionName, setCollectionName] = useState("");
  const [collectionDescription, setCollectionDescription] = useState("");

  function selectArtifact(detail: PaperDetail, kind: "pdf" | "text") {
    const match = detail.artifacts.find((artifact) => artifact.kind === kind);
    setReaderTab(kind);
    setActiveArtifact(match ? { kind, suffix: match.suffix } : null);
  }

  async function loadConfig() {
    const payload = await api<{ config: UIConfig }>("/api/config");
    setConfig(payload.config);
  }

  async function refreshSidebar() {
    const [capabilityPayload, collectionPayload] = await Promise.all([
      api<CapabilityResponse>("/api/capabilities"),
      api<{ collections: CollectionSummary[] }>("/api/collections"),
    ]);
    setCapabilities(capabilityPayload);
    setCollections(collectionPayload.collections);
  }

  useEffect(() => {
    Promise.all([loadConfig(), refreshSidebar()]).catch((error: Error) => setStatus(error.message));
  }, []);

  async function saveConfig(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!config) {
      return;
    }
    setStatus("Saving settings");
    try {
      const payload = await api<{ config: UIConfig }>("/api/config", {
        method: "PUT",
        body: JSON.stringify(config),
      });
      setConfig(payload.config);
      setSettingsOpen(false);
      setStatus("Settings saved");
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "Failed to save settings");
    }
  }

  async function testConnection(path: "/api/config/test/mcp" | "/api/config/test/llm") {
    setStatus("Testing connection");
    try {
      const payload = await api<{ detail: string }>(path, { method: "POST" });
      setStatus(payload.detail);
      await refreshSidebar();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "Connection test failed");
    }
  }

  async function submitDraft() {
    const content = draft.trim();
    if (!content || busy) {
      return;
    }
    const nextMessages = [...messages, { role: "user" as const, content }];
    setMessages(nextMessages);
    setDraft("");
    setBusy(true);
    setStatus("Working");
    try {
      const payload = await api<ChatTurn>("/api/chat", {
        method: "POST",
        body: JSON.stringify({ messages: nextMessages }),
      });
      setTurns((current) => [...current, payload]);
      setMessages((current) => [...current, payload.assistant]);
      await refreshSidebar();
      setStatus("Ready");
    } catch (error) {
      const message = error instanceof Error ? error.message : "Unknown error";
      setMessages((current) => [...current, { role: "assistant", content: message }]);
      setStatus(message);
    } finally {
      setBusy(false);
    }
  }

  async function sendMessage(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await submitDraft();
  }

  async function openPaper(attachment: PaperAttachment) {
    setStatus(`Opening ${attachment.title}`);
    try {
      const detail = await api<PaperDetail>(`/api/papers/${encodeURIComponent(attachment.canonical_id)}`);
      setActivePaper(detail);
      if (detail.artifacts.some((artifact) => artifact.kind === "pdf")) {
        selectArtifact(detail, "pdf");
      } else if (detail.artifacts.some((artifact) => artifact.kind === "text")) {
        selectArtifact(detail, "text");
      } else {
        setActiveArtifact(null);
      }
      setStatus("Ready");
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "Failed to open paper");
    }
  }

  async function downloadActivePaper() {
    if (!activePaper) {
      return;
    }
    setStatus(`Collecting artifacts for ${activePaper.paper.title}`);
    try {
      await api(`/api/papers/${encodeURIComponent(activePaper.paper.canonical_id)}/download`, { method: "POST" });
      await openPaper({
        canonical_id: activePaper.paper.canonical_id,
        title: activePaper.paper.title,
        provider: activePaper.paper.provider,
        source_id: activePaper.paper.source_id,
      });
      await refreshSidebar();
      setStatus("Artifacts collected");
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "Failed to collect artifacts");
    }
  }

  async function createCollection(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const name = collectionName.trim();
    if (!name) {
      return;
    }
    setStatus(`Creating collection ${name}`);
    try {
      const query = collectionDescription.trim() ? `?description=${encodeURIComponent(collectionDescription.trim())}` : "";
      await api(`/api/collections/${encodeURIComponent(name)}${query}`, { method: "POST" });
      setCollectionName("");
      setCollectionDescription("");
      await refreshSidebar();
      setStatus("Collection saved");
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "Failed to create collection");
    }
  }

  function handleComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== "Enter" || event.shiftKey) {
      return;
    }
    event.preventDefault();
    void submitDraft();
  }

  function appendScopeHint(hint: string) {
    setDraft((current) => (current ? `${current} ${hint}` : hint));
  }

  function openExternal(url: string | null | undefined) {
    if (!url) {
      return;
    }
    window.open(url, "_blank", "noopener,noreferrer");
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div>
          <p className="eyebrow">Standalone MCP Test Platform</p>
          <h1>Analyst UI</h1>
        </div>
        <div className="topbar-actions">
          <span className="status-pill">{status}</span>
          <button type="button" className="ghost" onClick={() => setSettingsOpen((current) => !current)}>
            Settings
          </button>
        </div>
      </header>

      <main className={`layout ${activePaper ? "with-panel" : ""}`}>
        <section className="chat-column">
          {settingsOpen && config ? (
            <form className="settings-panel" onSubmit={saveConfig}>
              <div className="settings-grid">
                <label>
                  MCP base URL
                  <input value={config.mcp.base_url} onChange={(event) => setConfig({ ...config, mcp: { ...config.mcp, base_url: event.target.value } })} />
                </label>
                <label>
                  MCP path
                  <input value={config.mcp.mcp_path} onChange={(event) => setConfig({ ...config, mcp: { ...config.mcp, mcp_path: event.target.value } })} />
                </label>
                <label>
                  MCP API key
                  <input value={config.mcp.api_key} onChange={(event) => setConfig({ ...config, mcp: { ...config.mcp, api_key: event.target.value } })} />
                </label>
                <label>
                  LiteLLM base URL
                  <input value={config.llm.base_url} onChange={(event) => setConfig({ ...config, llm: { ...config.llm, base_url: event.target.value } })} />
                </label>
                <label>
                  LiteLLM model
                  <input value={config.llm.model} onChange={(event) => setConfig({ ...config, llm: { ...config.llm, model: event.target.value } })} />
                </label>
                <label>
                  LiteLLM API key
                  <input value={config.llm.api_key || ""} onChange={(event) => setConfig({ ...config, llm: { ...config.llm, api_key: event.target.value || null } })} />
                </label>
              </div>
              <div className="button-row">
                <button type="button" className="ghost" onClick={() => testConnection("/api/config/test/mcp")}>Test MCP</button>
                <button type="button" className="ghost" onClick={() => testConnection("/api/config/test/llm")}>Test LiteLLM</button>
                <button type="submit">Save</button>
              </div>
            </form>
          ) : null}

          <section className="insight-grid">
            <article className="insight-card">
              <header>
                <p className="eyebrow">Capabilities</p>
                <h2>{capabilities?.service_name || "Server overview"}</h2>
              </header>
              <p className="insight-text">
                {capabilities
                  ? `Providers: ${capabilities.providers.join(", ")}. Storage: ${capabilities.artifact_storage_backend}.`
                  : "Load the MCP connection to inspect providers, tools, and storage health."}
              </p>
              {capabilities ? <p className="subtle">{capabilities.artifact_storage_detail}</p> : null}
              {capabilities?.workflows.length ? (
                <div className="chip-row">
                  {capabilities.workflows.slice(0, 4).map((workflow) => (
                    <span key={workflow} className="info-chip">{workflow}</span>
                  ))}
                </div>
              ) : null}
            </article>

            <article className="insight-card">
              <header>
                <p className="eyebrow">Collections</p>
                <h2>{collections.length} available</h2>
              </header>
              <form className="collection-form" onSubmit={createCollection}>
                <input placeholder="New collection name" value={collectionName} onChange={(event) => setCollectionName(event.target.value)} />
                <input placeholder="Description (optional)" value={collectionDescription} onChange={(event) => setCollectionDescription(event.target.value)} />
                <button type="submit">Create</button>
              </form>
              <div className="collection-list">
                {collections.length ? collections.map((collection) => (
                  <button key={collection.name} type="button" className="collection-item ghost" onClick={() => appendScopeHint(`Use collection "${collection.name}".`)}>
                    <strong>{collection.name}</strong>
                    <span>{collection.paper_count} papers, {collection.chunk_count} chunks, {collection.artifact_count} artifacts</span>
                  </button>
                )) : <p className="subtle">No collections yet.</p>}
              </div>
            </article>
          </section>

          <div className="scope-row">
            <button type="button" className="ghost" onClick={() => appendScopeHint("Use sources: arxiv.")}>arXiv</button>
            <button type="button" className="ghost" onClick={() => appendScopeHint("Use sources: openalex.")}>OpenAlex</button>
            <button type="button" className="ghost" onClick={() => appendScopeHint("Use sources: semantic_scholar.")}>Semantic Scholar</button>
            {collections[0] ? (
              <button type="button" className="ghost" onClick={() => appendScopeHint(`Use collection "${collections[0].name}".`)}>
                Collection
              </button>
            ) : null}
          </div>

          <section className="chat-log">
            {messages.map((message, index) => {
              const assistantMessageIndex = messages.slice(0, index + 1).filter((candidate) => candidate.role === "assistant").length - 1;
              const turn = message.role === "assistant" && assistantMessageIndex > 0 ? turns[assistantMessageIndex - 1] : undefined;
              return (
                <article key={`${message.role}-${index}`} className={`message ${message.role}`}>
                  <header>{message.role === "assistant" ? "Assistant" : "You"}</header>
                  <p>{message.content}</p>
                  {turn?.attachments.length ? (
                    <div className="attachment-row">
                      {turn.attachments.map((attachment) => (
                        <button type="button" key={attachment.canonical_id} className="attachment-chip" onClick={() => openPaper(attachment)}>
                          {attachment.title}
                        </button>
                      ))}
                    </div>
                  ) : null}
                  {turn?.tool_traces.length ? (
                    <div className="tool-trace-list">
                      {turn.tool_traces.map((trace, traceIndex) => (
                        <details key={`${trace.name}-${traceIndex}`}>
                          <summary>{trace.name}</summary>
                          <pre>{JSON.stringify(trace.arguments, null, 2)}</pre>
                          <pre>{JSON.stringify(trace.result, null, 2)}</pre>
                        </details>
                      ))}
                    </div>
                  ) : null}
                </article>
              );
            })}
          </section>

          <form className="composer" onSubmit={sendMessage}>
            <textarea
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={handleComposerKeyDown}
              placeholder="Ask for top papers, collection counts, literature reviews, recommendations, or collection-grounded RAG."
              rows={4}
            />
            <div className="button-row">
              <button type="submit" disabled={busy}>{busy ? "Working..." : "Send"}</button>
            </div>
          </form>
        </section>

        {activePaper ? (
          <aside className="document-panel">
            <div className="panel-header">
              <div>
                <p className="eyebrow">{activePaper.paper.provider}</p>
                <h2>{activePaper.paper.title}</h2>
              </div>
              <button
                type="button"
                className="ghost"
                onClick={() => {
                  setActivePaper(null);
                  setActiveArtifact(null);
                }}
              >
                Close
              </button>
            </div>
            <div className="document-panel-body">
              <div className="meta-block">
                <span>{activePaper.paper.source_id}</span>
                {activePaper.paper.published_at ? <span>{activePaper.paper.published_at.slice(0, 10)}</span> : null}
                <span>{activePaper.artifact_status === "stored" ? "Stored locally" : activePaper.artifact_status === "external_only" ? "External-only" : "No artifact links"}</span>
              </div>
              <p className="abstract">{activePaper.paper.abstract || "No abstract available."}</p>
              <div className="button-row">
                <button
                  type="button"
                  className={readerTab === "pdf" ? "" : "ghost"}
                  onClick={() => activePaper && selectArtifact(activePaper, "pdf")}
                >
                  PDF
                </button>
                <button
                  type="button"
                  className={readerTab === "text" ? "" : "ghost"}
                  onClick={() => activePaper && selectArtifact(activePaper, "text")}
                >
                  Text
                </button>
                {!activePaper.has_local_artifacts ? (
                  <button type="button" onClick={downloadActivePaper}>
                    Collect Artifacts
                  </button>
                ) : null}
                {activePaper.external_links?.pdf_url ? (
                  <button type="button" className="ghost" onClick={() => openExternal(activePaper.external_links?.pdf_url)}>
                    External PDF
                  </button>
                ) : null}
                {activePaper.external_links?.paper_url ? (
                  <button type="button" className="ghost" onClick={() => openExternal(activePaper.external_links?.paper_url)}>
                    Paper Page
                  </button>
                ) : null}
              </div>
              <div className="reader">
                {readerTab === "pdf" && activeArtifact?.kind === "pdf" ? (
                  <iframe
                    title="PDF viewer"
                    src={`/api/papers/${encodeURIComponent(activePaper.paper.canonical_id)}/artifact?kind=pdf&suffix=${encodeURIComponent(activeArtifact.suffix)}`}
                  />
                ) : null}
                {readerTab === "text" && activeArtifact?.kind === "text" ? (
                  <iframe
                    title="Text viewer"
                    src={`/api/papers/${encodeURIComponent(activePaper.paper.canonical_id)}/artifact?kind=text&suffix=${encodeURIComponent(activeArtifact.suffix)}`}
                  />
                ) : null}
                {!activePaper.artifacts.length || activeArtifact === null ? (
                  <div className="empty-reader">
                    {activePaper.artifact_status === "external_only"
                      ? "This paper has external links, but it has not been collected into local storage yet."
                      : "No stored artifacts are available for this paper yet."}
                  </div>
                ) : null}
              </div>
            </div>
          </aside>
        ) : null}
      </main>
    </div>
  );
}
