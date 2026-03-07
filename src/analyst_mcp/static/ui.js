const state = {
  apiKey: window.localStorage.getItem("analyst_mcp_ui_api_key") || "",
  selectedPaperId: null,
  activeReaderTab: "pdf",
  providers: [],
};

function qs(selector) {
  return document.querySelector(selector);
}

function setStatus(id, value) {
  qs(id).textContent = value;
}

function getApiKey() {
  return state.apiKey || qs("#api-key").value.trim();
}

async function apiFetch(url, options = {}) {
  const headers = new Headers(options.headers || {});
  const apiKey = getApiKey();
  if (apiKey) {
    headers.set("x-api-key", apiKey);
  }
  if (options.body && !headers.has("content-type")) {
    headers.set("content-type", "application/json");
  }
  const response = await fetch(url, { ...options, headers });
  if (response.status === 401) {
    throw new Error("API key rejected");
  }
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new Error(payload.detail || `Request failed (${response.status})`);
  }
  return response;
}

function persistApiKey(value) {
  state.apiKey = value.trim();
  window.localStorage.setItem("analyst_mcp_ui_api_key", state.apiKey);
  qs("#api-key").value = state.apiKey;
}

function currentArtifactUrl(baseUrl) {
  const apiKey = getApiKey();
  if (!apiKey) {
    return baseUrl;
  }
  const separator = baseUrl.includes("?") ? "&" : "?";
  return `${baseUrl}${separator}api_key=${encodeURIComponent(apiKey)}`;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function selectedSources() {
  return [...document.querySelectorAll(".source-option input:checked")].map((input) => input.value);
}

function excerpt(text, length = 220) {
  if (!text) {
    return "No abstract available.";
  }
  return text.length <= length ? text : `${text.slice(0, length).trim()}...`;
}

function formatDate(value) {
  if (!value) {
    return "undated";
  }
  return new Date(value).toISOString().slice(0, 10);
}

function renderPaperList(container, papers, emptyMessage, allowDownload = false) {
  if (!papers.length) {
    container.innerHTML = `<div class="empty-state">${emptyMessage}</div>`;
    return;
  }
  container.innerHTML = "";
  for (const paper of papers) {
    const item = document.createElement("article");
    item.className = "list-item";
    item.innerHTML = `
      <div class="list-item-header">
        <h3>${escapeHtml(paper.title)}</h3>
        <span class="meta-chip">${escapeHtml(paper.provider)}</span>
      </div>
      <div class="meta-row">
        <span class="meta-chip">${escapeHtml(formatDate(paper.published_at))}</span>
        <span class="meta-chip">${escapeHtml(paper.source_id)}</span>
        ${(paper.topics || []).slice(0, 2).map((topic) => `<span class="meta-chip">${escapeHtml(topic)}</span>`).join("")}
      </div>
      <p>${escapeHtml(excerpt(paper.abstract))}</p>
      <div class="actions">
        <button type="button" data-paper-id="${paper.canonical_id}" data-action="open">Open</button>
        ${allowDownload ? `<button type="button" class="accent" data-paper-id="${paper.canonical_id}" data-action="download">Download and index</button>` : ""}
      </div>
    `;
    item.addEventListener("click", (event) => {
      const action = event.target.closest("button")?.dataset.action;
      const paperId = event.target.closest("button")?.dataset.paperId;
      if (!action || !paperId) {
        return;
      }
      if (action === "open") {
        loadPaper(paperId);
      }
      if (action === "download") {
        downloadPaper(paperId);
      }
    });
    container.appendChild(item);
  }
}

function appendMessage(role, title, body, sourcePapers = []) {
  const entry = document.createElement("article");
  entry.className = `message ${role}`;
  const sourceButtons = sourcePapers.length
    ? `<div class="sources">${sourcePapers.map((paper) => `<button type="button" data-paper-id="${paper.canonical_id}">${escapeHtml(paper.title)}</button>`).join("")}</div>`
    : "";
  entry.innerHTML = `
    <header>${escapeHtml(title)}</header>
    <div>${escapeHtml(body).replace(/\n/g, "<br>")}</div>
    ${sourceButtons}
  `;
  entry.querySelectorAll("button[data-paper-id]").forEach((button) => {
    button.addEventListener("click", () => loadPaper(button.dataset.paperId));
  });
  qs("#chat-log").appendChild(entry);
  qs("#chat-log").scrollTop = qs("#chat-log").scrollHeight;
}

function renderSources(providers) {
  const container = qs("#source-options");
  const providerSelect = qs("#library-provider");
  container.innerHTML = "";
  providerSelect.innerHTML = '<option value="">All providers</option>';
  for (const provider of providers) {
    const label = document.createElement("label");
    label.className = "source-option";
    label.innerHTML = `<input type="checkbox" value="${provider}" checked> <span>${provider}</span>`;
    container.appendChild(label);

    const option = document.createElement("option");
    option.value = provider;
    option.textContent = provider;
    providerSelect.appendChild(option);
  }
}

function renderGraph(graph) {
  const svg = qs("#graph-canvas");
  svg.innerHTML = "";
  if (!graph || !graph.nodes || !graph.nodes.length) {
    qs("#graph-caption").textContent = "No graph neighborhood available.";
    return;
  }
  qs("#graph-caption").textContent = `${graph.nodes.length} nodes, ${graph.edges.length} edges`;

  const width = 900;
  const height = 560;
  const seedIds = new Set(graph.seed_ids || []);
  const rings = {
    paper: 150,
    author: 225,
    topic: 300,
  };
  const groups = {
    paper: graph.nodes.filter((node) => node.kind === "paper" && !seedIds.has(node.node_id)),
    author: graph.nodes.filter((node) => node.kind === "author"),
    topic: graph.nodes.filter((node) => node.kind === "topic"),
  };
  const positions = new Map();
  const centerX = width / 2;
  const centerY = height / 2;

  const seeds = graph.nodes.filter((node) => seedIds.has(node.node_id));
  seeds.forEach((node, index) => {
    const offset = seeds.length > 1 ? (index - (seeds.length - 1) / 2) * 110 : 0;
    positions.set(node.node_id, { x: centerX + offset, y: centerY });
  });

  for (const [kind, nodes] of Object.entries(groups)) {
    nodes.forEach((node, index) => {
      const angle = (Math.PI * 2 * index) / Math.max(nodes.length, 1);
      positions.set(node.node_id, {
        x: centerX + Math.cos(angle) * rings[kind],
        y: centerY + Math.sin(angle) * rings[kind],
      });
    });
  }

  const colorFor = (node) => {
    if (seedIds.has(node.node_id)) {
      return "var(--seed)";
    }
    if (node.kind === "author") {
      return "var(--author)";
    }
    if (node.kind === "topic") {
      return "var(--topic)";
    }
    return "var(--paper)";
  };

  for (const edge of graph.edges) {
    const source = positions.get(edge.source);
    const target = positions.get(edge.target);
    if (!source || !target) {
      continue;
    }
    const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("x1", source.x);
    line.setAttribute("y1", source.y);
    line.setAttribute("x2", target.x);
    line.setAttribute("y2", target.y);
    line.setAttribute("stroke", "rgba(24, 33, 38, 0.16)");
    line.setAttribute("stroke-width", "1.5");
    svg.appendChild(line);
  }

  for (const node of graph.nodes) {
    const point = positions.get(node.node_id);
    if (!point) {
      continue;
    }
    const group = document.createElementNS("http://www.w3.org/2000/svg", "g");
    group.classList.add("graph-node");
    group.setAttribute("transform", `translate(${point.x}, ${point.y})`);

    const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    circle.setAttribute("r", seedIds.has(node.node_id) ? "16" : node.kind === "paper" ? "12" : "10");
    circle.setAttribute("fill", colorFor(node));
    circle.setAttribute("stroke", "rgba(255,255,255,0.86)");
    circle.setAttribute("stroke-width", "2.5");
    group.appendChild(circle);

    const label = document.createElementNS("http://www.w3.org/2000/svg", "text");
    label.setAttribute("class", "graph-label");
    label.setAttribute("text-anchor", "middle");
    label.setAttribute("y", seedIds.has(node.node_id) ? "36" : "28");
    label.textContent = node.label.length > 28 ? `${node.label.slice(0, 28)}...` : node.label;
    group.appendChild(label);

    if (node.kind === "paper") {
      group.addEventListener("click", () => loadPaper(node.node_id));
    }
    svg.appendChild(group);
  }
}

function setReader(detail) {
  const empty = qs("#reader-empty");
  const pdfFrame = qs("#pdf-frame");
  const textViewer = qs("#text-viewer");
  const artifacts = detail.artifacts || [];
  const pdfArtifact = artifacts.find((artifact) => artifact.kind === "pdf");
  const textArtifact = artifacts.find((artifact) => artifact.kind === "text");

  const showPdf = state.activeReaderTab === "pdf" && pdfArtifact;
  const showText = state.activeReaderTab === "text" && textArtifact;

  pdfFrame.style.display = showPdf ? "block" : "none";
  textViewer.style.display = showText ? "block" : "none";
  empty.style.display = showPdf || showText ? "none" : "block";

  qs("#tab-pdf").classList.toggle("active", state.activeReaderTab === "pdf");
  qs("#tab-text").classList.toggle("active", state.activeReaderTab === "text");

  if (pdfArtifact) {
    pdfFrame.src = currentArtifactUrl(pdfArtifact.view_url);
  } else {
    pdfFrame.removeAttribute("src");
  }

  if (showText) {
    fetch(currentArtifactUrl(textArtifact.view_url))
      .then((response) => response.text())
      .then((text) => {
        textViewer.textContent = text;
      })
      .catch((error) => {
        textViewer.textContent = `Unable to load extracted text: ${error.message}`;
      });
  } else {
    textViewer.textContent = "";
  }
}

function renderDetail(detail) {
  const container = qs("#paper-detail");
  const paper = detail.paper;
  state.selectedPaperId = paper.canonical_id;
  qs("#download-paper").disabled = false;

  const authors = (paper.authors || []).slice(0, 8).map((author) => author.name).join(", ");
  const artifacts = detail.artifacts || [];
  const externalLinks = detail.external_links || {};

  container.innerHTML = `
    <div>
      <p class="eyebrow">${escapeHtml(paper.provider)}</p>
      <h3 class="detail-title">${escapeHtml(paper.title)}</h3>
    </div>
    <div class="meta-row">
      <span class="meta-chip">${escapeHtml(paper.source_id)}</span>
      <span class="meta-chip">${escapeHtml(formatDate(paper.published_at))}</span>
      ${paper.doi ? `<span class="meta-chip">${escapeHtml(paper.doi)}</span>` : ""}
      ${(paper.topics || []).slice(0, 5).map((topic) => `<span class="meta-chip">${escapeHtml(topic)}</span>`).join("")}
    </div>
    <p class="detail-abstract">${escapeHtml(paper.abstract || "No abstract available.")}</p>
    ${authors ? `<p><strong>Authors:</strong> ${escapeHtml(authors)}</p>` : ""}
    <div class="artifact-list">
      ${artifacts.length
        ? artifacts.map((artifact) => `
          <div class="artifact-row">
            <div>
              <strong>${escapeHtml(artifact.label)}</strong>
              <div class="muted">${escapeHtml(artifact.mime_type)}</div>
            </div>
            <button type="button" data-view-artifact="${artifact.view_url}" data-kind="${artifact.kind}">Open</button>
          </div>
        `).join("")
        : '<div class="empty-state">No stored artifacts yet for this paper.</div>'}
    </div>
    <div class="actions">
      ${externalLinks.paper_url ? `<a href="${escapeHtml(externalLinks.paper_url)}" target="_blank" rel="noreferrer">Open source page</a>` : ""}
      ${externalLinks.pdf_url ? `<a href="${escapeHtml(externalLinks.pdf_url)}" target="_blank" rel="noreferrer">Open external PDF</a>` : ""}
    </div>
  `;

  container.querySelectorAll("button[data-view-artifact]").forEach((button) => {
    button.addEventListener("click", () => {
      state.activeReaderTab = button.dataset.kind === "text" ? "text" : "pdf";
      setReader(detail);
      if (button.dataset.kind === "text") {
        qs("#text-viewer").scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
  });

  setReader(detail);
  renderGraph(detail.graph);
}

async function loadPaper(identifier) {
  try {
    const response = await apiFetch(`/ui/api/papers/${encodeURIComponent(identifier)}`);
    const detail = await response.json();
    renderDetail(detail);
  } catch (error) {
    qs("#paper-detail").innerHTML = `<div class="empty-state">${error.message}</div>`;
  }
}

async function refreshLibrary() {
  const query = qs("#library-query").value.trim();
  const provider = qs("#library-provider").value;
  const params = new URLSearchParams({ limit: "24" });
  if (query) {
    params.set("query", query);
  }
  if (provider) {
    params.set("provider", provider);
  }
  try {
    const response = await apiFetch(`/ui/api/papers?${params.toString()}`);
    const payload = await response.json();
    renderPaperList(qs("#library-list"), payload.papers, "No stored papers match this filter.", true);
  } catch (error) {
    qs("#library-list").innerHTML = `<div class="empty-state">${error.message}</div>`;
  }
}

async function runSearch(mode) {
  const query = qs("#search-query").value.trim();
  if (!query) {
    setStatus("#search-status", "Enter a query");
    return;
  }
  setStatus("#search-status", mode === "collect" ? "Collecting" : "Searching");
  const payload = {
    query,
    sources: selectedSources(),
    limit: Number(qs("#search-limit").value || 8),
  };
  const url = mode === "collect" ? "/ui/api/collect" : "/ui/api/search";
  if (mode === "collect") {
    payload.preferred_formats = ["pdf", "source"];
  }
  try {
    const response = await apiFetch(url, { method: "POST", body: JSON.stringify(payload) });
    const result = await response.json();
    if (mode === "search") {
      renderPaperList(qs("#search-results"), result.results, "No provider results.", true);
    } else {
      const papers = await Promise.all(
        (result.downloaded || []).map(async (item) => {
          const detailResponse = await apiFetch(`/ui/api/papers/${encodeURIComponent(item.canonical_id)}?include_graph=false`);
          const detail = await detailResponse.json();
          return detail.paper;
        })
      );
      appendMessage("assistant", "Collection run", `Searched ${result.searched} papers. Indexed ${result.downloaded.length}. Skipped ${result.skipped_ids.length}.`);
      await refreshLibrary();
      if (result.downloaded.length) {
        await loadPaper(result.downloaded[0].canonical_id);
      }
      renderPaperList(qs("#search-results"), papers, "No collected papers.", true);
    }
    setStatus("#search-status", mode === "collect" ? "Indexed" : "Done");
  } catch (error) {
    setStatus("#search-status", error.message);
  }
}

async function askQuestion(event) {
  event.preventDefault();
  const question = qs("#chat-question").value.trim();
  if (!question) {
    return;
  }
  appendMessage("user", "You", question);
  qs("#chat-question").value = "";
  setStatus("#chat-status", "Thinking");
  try {
    const response = await apiFetch("/ui/api/chat", {
      method: "POST",
      body: JSON.stringify({ question, limit: 6 }),
    });
    const result = await response.json();
    appendMessage("assistant", "RAG answer", result.answer, result.source_papers || []);
    if (result.source_papers?.length) {
      await loadPaper(result.source_papers[0].canonical_id);
    }
    setStatus("#chat-status", "Ready");
  } catch (error) {
    appendMessage("assistant", "Error", error.message);
    setStatus("#chat-status", "Error");
  }
}

async function downloadPaper(identifier) {
  try {
    await apiFetch(`/ui/api/papers/${encodeURIComponent(identifier)}/download`, {
      method: "POST",
      body: JSON.stringify({ preferred_formats: ["pdf", "source"] }),
    });
    appendMessage("assistant", "Indexer", `Downloaded and indexed ${identifier}.`);
    await refreshLibrary();
    await loadPaper(identifier);
  } catch (error) {
    appendMessage("assistant", "Indexer error", error.message);
  }
}

async function initialize() {
  qs("#api-key").value = state.apiKey;

  qs("#auth-form").addEventListener("submit", (event) => {
    event.preventDefault();
    persistApiKey(qs("#api-key").value);
    refreshLibrary();
  });

  qs("#search-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const mode = event.submitter?.dataset.mode || "search";
    runSearch(mode);
  });

  qs("#library-form").addEventListener("input", () => refreshLibrary());
  qs("#refresh-library").addEventListener("click", () => refreshLibrary());
  qs("#chat-form").addEventListener("submit", askQuestion);
  qs("#download-paper").addEventListener("click", () => {
    if (state.selectedPaperId) {
      downloadPaper(state.selectedPaperId);
    }
  });
  qs("#tab-pdf").addEventListener("click", () => {
    state.activeReaderTab = "pdf";
    if (state.selectedPaperId) {
      loadPaper(state.selectedPaperId);
    }
  });
  qs("#tab-text").addEventListener("click", () => {
    state.activeReaderTab = "text";
    if (state.selectedPaperId) {
      loadPaper(state.selectedPaperId);
    }
  });

  try {
    const response = await fetch("/ui/api/config", {
      headers: state.apiKey ? { "x-api-key": state.apiKey } : {},
    });
    if (!response.ok) {
      throw new Error("Save the API key to unlock the workbench.");
    }
    const config = await response.json();
    state.providers = config.providers || [];
    renderSources(state.providers);
    await refreshLibrary();
    appendMessage("assistant", "Workbench", "Use provider search to collect papers, then ask questions over the indexed corpus.");
  } catch (error) {
    renderSources(["arxiv", "openalex", "semantic_scholar"]);
    qs("#library-list").innerHTML = `<div class="empty-state">${error.message}</div>`;
    qs("#search-results").innerHTML = `<div class="empty-state">${error.message}</div>`;
  }
}

initialize();
