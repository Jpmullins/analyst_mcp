import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import App from "./App";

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

const BASE_CONFIG: UIConfig = {
  mcp: {
    base_url: "http://localhost:8000",
    mcp_path: "/mcp",
    api_key: "secret",
    timeout_seconds: 60,
  },
  llm: {
    base_url: "http://localhost:4000",
    model: "gpt-4o-mini",
    api_key: null,
    temperature: 0.2,
  },
  ui: {
    max_tool_steps: 6,
    default_sources: ["arxiv", "openalex"],
    default_lookback_days: 1,
  },
};

const BASE_CAPABILITIES = {
  service_name: "analyst-mcp",
  current_date: "2026-03-09",
  providers: ["arxiv", "openalex", "semantic_scholar"],
  mcp_tools: ["search_literature", "list_collections", "rag_query"],
  workflows: ["Search providers", "Create named collections"],
  artifact_storage_backend: "local",
  artifact_storage_detail: "Local storage root is /tmp/articles.",
};

const BASE_COLLECTIONS = {
  collections: [
    {
      name: "mission-logistics",
      description: "Named set",
      default_sources: ["openalex"],
      paper_count: 2,
      chunk_count: 5,
      artifact_count: 1,
      has_local_artifacts: true,
    },
  ],
};

type MockResponseShape = {
  ok: boolean;
  status: number;
  json: () => Promise<unknown>;
};

function jsonResponse(payload: unknown, status = 200): MockResponseShape {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  };
}

function installFetchMock(handler: (path: string, init?: RequestInit) => MockResponseShape | Promise<MockResponseShape>) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const path = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      return handler(path, init);
    }),
  );
}

async function renderApp() {
  render(<App />);
  await screen.findByText("Analyst UI");
}

function chatBox() {
  return screen.getByPlaceholderText("Ask for top papers, collection counts, literature reviews, recommendations, or collection-grounded RAG.");
}

beforeEach(() => {
  vi.restoreAllMocks();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("App", () => {
  it("loads config, saves settings, and reports connection test results", async () => {
    const fetchCalls: Array<{ path: string; init?: RequestInit }> = [];
    installFetchMock((path, init) => {
      fetchCalls.push({ path, init });
      if (path === "/api/config" && !init?.method) {
        return jsonResponse({ config: BASE_CONFIG });
      }
      if (path === "/api/capabilities") {
        return jsonResponse(BASE_CAPABILITIES);
      }
      if (path === "/api/collections") {
        return jsonResponse(BASE_COLLECTIONS);
      }
      if (path === "/api/config" && init?.method === "PUT") {
        return jsonResponse({ config: JSON.parse(init.body as string) });
      }
      if (path === "/api/config/test/mcp") {
        return jsonResponse({ detail: "Connected to MCP server." });
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await renderApp();
    await userEvent.click(screen.getByRole("button", { name: "Settings" }));
    const mcpInput = screen.getByLabelText("MCP base URL");
    await userEvent.clear(mcpInput);
    await userEvent.type(mcpInput, "http://localhost:9000");
    await userEvent.click(screen.getByRole("button", { name: "Test MCP" }));
    expect(await screen.findByText("Connected to MCP server.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.getByText("Settings saved")).toBeInTheDocument());
    const saveRequest = fetchCalls.find((call) => call.path === "/api/config" && call.init?.method === "PUT");
    expect(saveRequest).toBeDefined();
    expect(saveRequest?.init?.body).toContain("http://localhost:9000");
  });

  it("submits chat requests, renders tool traces, and preserves visible errors", async () => {
    installFetchMock((path, init) => {
      if (path === "/api/config" && !init?.method) {
        return jsonResponse({ config: BASE_CONFIG });
      }
      if (path === "/api/capabilities") {
        return jsonResponse(BASE_CAPABILITIES);
      }
      if (path === "/api/collections") {
        return jsonResponse(BASE_COLLECTIONS);
      }
      if (path === "/api/chat") {
        return jsonResponse(
          {
            assistant: { role: "assistant", content: "I found a recent paper and attached it below." },
            tool_traces: [
              {
                name: "search_literature",
                arguments: { query: "embodied ai logistics" },
                result: {
                  papers: [
                    {
                      canonical_id: "paper:embodied-ai-2026",
                      title: "Embodied AI for Contested Logistics Planning",
                    },
                  ],
                },
              },
            ],
            attachments: [
              {
                canonical_id: "paper:embodied-ai-2026",
                title: "Embodied AI for Contested Logistics Planning",
                provider: "openalex",
                source_id: "W428571",
              },
            ],
          },
          200,
        );
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await renderApp();
    await userEvent.type(chatBox(), "Find recent embodied AI logistics work.");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(await screen.findByText("I found a recent paper and attached it below.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Embodied AI for Contested Logistics Planning" })).toBeInTheDocument();
    expect(screen.getByText("search_literature")).toBeInTheDocument();

    installFetchMock((path, init) => {
      if (path === "/api/config" && !init?.method) {
        return jsonResponse({ config: BASE_CONFIG });
      }
      if (path === "/api/capabilities") {
        return jsonResponse(BASE_CAPABILITIES);
      }
      if (path === "/api/collections") {
        return jsonResponse(BASE_COLLECTIONS);
      }
      if (path === "/api/chat") {
        return jsonResponse({ detail: "tool routing failed" }, 502);
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await userEvent.type(chatBox(), "Run the same search again.");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    expect((await screen.findAllByText("tool routing failed")).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole("button", { name: "Embodied AI for Contested Logistics Planning" })).toBeInTheDocument();
  });

  it("submits on Enter and preserves newlines on Shift+Enter", async () => {
    installFetchMock((path, init) => {
      if (path === "/api/config" && !init?.method) {
        return jsonResponse({ config: BASE_CONFIG });
      }
      if (path === "/api/capabilities") {
        return jsonResponse(BASE_CAPABILITIES);
      }
      if (path === "/api/collections") {
        return jsonResponse(BASE_COLLECTIONS);
      }
      if (path === "/api/chat") {
        return jsonResponse({
          assistant: { role: "assistant", content: "Submitted from keyboard." },
          tool_traces: [],
          attachments: [],
        });
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await renderApp();
    const textbox = chatBox();

    await userEvent.type(textbox, "First line");
    await userEvent.keyboard("{Shift>}{Enter}{/Shift}Second line");
    expect(textbox).toHaveValue("First line\nSecond line");

    await userEvent.keyboard("{Enter}");
    expect(await screen.findByText("Submitted from keyboard.")).toBeInTheDocument();
  });

  it("opens document attachments, switches between pdf and text readers, and closes the panel", async () => {
    installFetchMock((path, init) => {
      if (path === "/api/config" && !init?.method) {
        return jsonResponse({ config: BASE_CONFIG });
      }
      if (path === "/api/capabilities") {
        return jsonResponse(BASE_CAPABILITIES);
      }
      if (path === "/api/collections") {
        return jsonResponse(BASE_COLLECTIONS);
      }
      if (path === "/api/chat") {
        return jsonResponse({
          assistant: { role: "assistant", content: "Open the attached paper for details." },
          tool_traces: [],
          attachments: [
            {
              canonical_id: "paper:embodied-ai-2026",
              title: "Embodied AI for Contested Logistics Planning",
              provider: "openalex",
              source_id: "W428571",
            },
          ],
        });
      }
      if (path === "/api/papers/paper%3Aembodied-ai-2026") {
        return jsonResponse({
          paper: {
            canonical_id: "paper:embodied-ai-2026",
            title: "Embodied AI for Contested Logistics Planning",
            provider: "openalex",
            source_id: "W428571",
            abstract: "Embodied agents improved route replanning under disruption.",
            published_at: "2026-03-07T00:00:00Z",
          },
          artifacts: [
            { kind: "pdf", label: "PDF", suffix: ".pdf", mime_type: "application/pdf" },
            { kind: "text", label: "Extracted text", suffix: ".txt", mime_type: "text/plain" },
          ],
          external_links: { pdf_url: "https://example.org/paper.pdf", paper_url: "https://example.org/paper" },
          has_local_artifacts: true,
          artifact_status: "stored",
        });
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await renderApp();
    await userEvent.type(chatBox(), "Show me the paper.");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    await userEvent.click(await screen.findByRole("button", { name: "Embodied AI for Contested Logistics Planning" }));

    expect(await screen.findByRole("heading", { level: 2, name: "Embodied AI for Contested Logistics Planning" })).toBeInTheDocument();
    expect(screen.getByTitle("PDF viewer")).toHaveAttribute(
      "src",
      "/api/papers/paper%3Aembodied-ai-2026/artifact?kind=pdf&suffix=.pdf",
    );

    await userEvent.click(screen.getByRole("button", { name: "Text" }));
    expect(screen.getByTitle("Text viewer")).toHaveAttribute(
      "src",
      "/api/papers/paper%3Aembodied-ai-2026/artifact?kind=text&suffix=.txt",
    );

    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByTitle("Text viewer")).not.toBeInTheDocument();
  });

  it("shows an empty reader state and graceful status when opening a paper without artifacts fails", async () => {
    installFetchMock((path, init) => {
      if (path === "/api/config" && !init?.method) {
        return jsonResponse({ config: BASE_CONFIG });
      }
      if (path === "/api/capabilities") {
        return jsonResponse(BASE_CAPABILITIES);
      }
      if (path === "/api/collections") {
        return jsonResponse(BASE_COLLECTIONS);
      }
      if (path === "/api/chat") {
        return jsonResponse({
          assistant: { role: "assistant", content: "Two papers are relevant." },
          tool_traces: [],
          attachments: [
            {
              canonical_id: "paper:no-artifacts",
              title: "Mission Assurance Without Stored Artifacts",
              provider: "openalex",
              source_id: "W555000",
            },
            {
              canonical_id: "paper:missing-paper",
              title: "Unavailable Record",
              provider: "openalex",
              source_id: "W555001",
            },
          ],
        });
      }
      if (path === "/api/papers/paper%3Ano-artifacts") {
        return jsonResponse({
          paper: {
            canonical_id: "paper:no-artifacts",
            title: "Mission Assurance Without Stored Artifacts",
            provider: "openalex",
            source_id: "W555000",
            abstract: null,
          },
          artifacts: [],
          external_links: { pdf_url: "https://example.org/no-artifacts.pdf", paper_url: "https://example.org/no-artifacts" },
          has_local_artifacts: false,
          artifact_status: "external_only",
        });
      }
      if (path === "/api/papers/paper%3Amissing-paper") {
        return jsonResponse({ detail: "paper_not_found" }, 502);
      }
      throw new Error(`Unexpected request: ${path}`);
    });

    await renderApp();
    await userEvent.type(chatBox(), "Show related documents.");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));

    await userEvent.click(await screen.findByRole("button", { name: "Mission Assurance Without Stored Artifacts" }));
    expect(await screen.findByText("This paper has external links, but it has not been collected into local storage yet.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collect Artifacts" })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Unavailable Record" }));
    expect((await screen.findAllByText("paper_not_found")).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole("heading", { level: 2, name: "Mission Assurance Without Stored Artifacts" })).toBeInTheDocument();
  });
});
