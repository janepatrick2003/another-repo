import { Flex, Input, Modal, Popover, Radio, Select, Spin, message as antdMessage } from "antd";
import { LoadingOutlined, UserOutlined } from "@ant-design/icons";
import { useState, useEffect, useCallback, useRef, memo } from "react";
import MarkdownRenderer from "../../components/markdownRenderer/MarkdownRenderer";
import ThinkingStatus from "./ThinkStatus";
import { toCamelCase } from "../../utils/stringUtils";
import useAuth from "../../hooks/useAuth";
import ChatImages from "../../config/ChatImages";
import { baseUrl } from "../../services/apiClient";
import { sendChatMessageMail, searchDirectoryUsers } from "../../services/apiCall";
import McpAppIframe from "../McpApps/components/McpAppIframe";
import { formatModelDisplayName } from "../Models/models";
import RcaMcqCard, { parseRcaResponse, cleanRcaText } from "./RcaMcqCard";


// ✅ Images are now backend-normalized (SAS URLs). No base64 handling needed.

// ── SVG icon helpers ─────────────────────────────────────────────────────────
const IconEdit = () => (
  <svg
    width="15"
    height="15"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round" ṇ
    strokeLinejoin="round"
  >
    <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7" />
    <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z" />
  </svg>
);
const IconCopy = () => (
  <svg
    width="15"
    height="15"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </svg>
);
const IconDownload = () => (
  <svg
    width="15"
    height="15"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
    <polyline points="7 10 12 15 17 10" />
    <line x1="12" y1="15" x2="12" y2="3" />
  </svg>
);
const IconMail = () => (
  <svg
    width="15"
    height="15"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="1.8"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <path d="M22 2L11 13" />
    <path d="M22 2L15 22L11 13L2 9L22 2Z" />
  </svg>
);
const IconExpand = () => (
  <svg
    width="15"
    height="15"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" />
  </svg>
);
const IconCollapse = () => (
  <svg
    width="15"
    height="15"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <path d="M4 14h6v6M14 4h6v6M4 14l7-7M14 10l7-7" />
  </svg>
);
const IconCheck = () => (
  <svg
    width="15"
    height="15"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2.5"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <polyline points="20 6 9 17 4 12" />
  </svg>
);

const IconRegenerate = () => (
  <svg
    width="15"
    height="15"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <polyline points="23 4 23 10 17 10" />
    <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10" />
  </svg>
);

const IconChevronRight = () => (
  <svg
    width="14"
    height="14"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2.2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <polyline points="9 18 15 12 9 6" />
  </svg>
);

const IconChevronDown = () => (
  <svg
    width="14"
    height="14"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2.2"
    strokeLinecap="round"
    strokeLinejoin="round"
  >
    <polyline points="6 9 12 15 18 9" />
  </svg>
);

const IconBrainLight = () => (
  <svg
    width="14"
    height="14"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
    style={{ opacity: 0.8 }}
  >
    <path d="M12 2a5 5 0 0 0-4.9 6 3.5 3.5 0 0 0-1.1 6.8 4 4 0 0 0 4 3.2h8a4 4 0 0 0 4-3.2 3.5 3.5 0 0 0-1.1-6.8A5 5 0 0 0 12 2z" />
    <path d="M12 18v4" />
    <path d="M8 22h8" />
  </svg>
);

const formatThoughtDuration = (totalSeconds) => {
  if (totalSeconds === undefined || totalSeconds === null || totalSeconds <= 0) return null;
  const secs = Math.max(1, Math.round(totalSeconds));
  if (secs < 60) {
    return `Thought for ${secs} second${secs === 1 ? "" : "s"}`;
  }
  const mins = Math.floor(secs / 60);
  const remainingSecs = secs % 60;
  if (remainingSecs === 0) {
    return `Thought for ${mins} minute${mins === 1 ? "" : "s"}`;
  }
  return `Thought for ${mins} min ${remainingSecs} sec`;
};

const getThoughtDurationLabel = (msg, msgIndex, allMessages) => {
  if (!msg || msg.error) return null;

  // Must be an assistant message (or ui, document, chart, image message)
  const isAssistantType =
    msg.role === "assistant" ||
    msg.type === "ui" ||
    msg.type === "document" ||
    msg.type === "chart" ||
    msg.type === "image";

  if (!isAssistantType) return null;

  // Don't show duplicate thought label if the immediately preceding message in allMessages is ALREADY an assistant message with content in the same turn
  if (msgIndex > 0) {
    const prev = allMessages[msgIndex - 1];
    const isPrevAssistant =
      prev &&
      (prev.role === "assistant" ||
        prev.type === "ui" ||
        prev.type === "document" ||
        prev.type === "chart" ||
        prev.type === "image");
    const prevHasContent =
      prev &&
      ((prev.text && prev.text.trim().length > 0) ||
        prev.type === "ui" ||
        prev.type === "document" ||
        prev.type === "chart" ||
        prev.type === "image" ||
        prev.image);
    if (isPrevAssistant && prevHasContent) return null;
  }

  const explicitDuration =
    msg.thoughtDuration ??
    msg.thought_duration ??
    msg.thinkingTime ??
    msg.thinking_time ??
    msg.duration;

  if (explicitDuration !== undefined && explicitDuration !== null && !isNaN(Number(explicitDuration))) {
    return formatThoughtDuration(Math.max(1, Number(explicitDuration)));
  }

  // Find preceding user message to compute duration
  let userTime = null;
  for (let i = msgIndex - 1; i >= 0; i--) {
    const p = allMessages[i];
    if (p && p.role === "user") {
      userTime = p.modified_at || p.created_at || p.timestamp || p.time;
      break;
    }
  }

  const assistantTime = msg?.modified_at || msg?.created_at || msg?.timestamp || msg?.time || new Date().toISOString();

  if (userTime && assistantTime) {
    const userDate = new Date(userTime);
    const assistantDate = new Date(assistantTime);
    if (!isNaN(userDate.getTime()) && !isNaN(assistantDate.getTime())) {
      const diffMs = assistantDate.getTime() - userDate.getTime();
      const diffSec = Math.round(diffMs / 1000);
      if (diffSec > 0 && diffSec < 3600) {
        return formatThoughtDuration(diffSec);
      }
    }
  }

  return "Thought for 1 second";
};

// Map internal tool names to a human-friendly activity label.
const friendlyToolLabel = (name) => {
  const n = (name || "").toLowerCase();
  if (!n) return "Used a tool";
  if (n.includes("mermaid")) return "Generated a Mermaid diagram";
  if (n.includes("firecrawl")) return "Scraped a web page";
  if (
    n.includes("bing") || n.includes("web_search") || n === "search" ||
    n.includes("websearchtool") || n.includes("exa")
  ) return "Searched the web";
  if (n.includes("conversationfilesearch") || n.includes("file")) return "Searched your files";
  if (n.includes("agentknowledgesearch") || n.includes("knowledge")) return "Searched knowledge files";
  if (n.includes("code_interpreter") || n.includes("codeinterpreter")) return "Ran code";
  if (n.includes("excalidraw")) return "Created diagram in Excalidraw";
  if (n.includes("chart")) return "Generated a chart";
  if (n.includes("presentation") || n.includes("pptx") || n.includes("ppt")) return "Generated a presentation (PPT)";
  if (n.includes("spreadsheet") || n.includes("excel") || n.includes("xlsx")) return "Generated a spreadsheet (Excel)";
  if (n.includes("document") || n.includes("generate_document")) return "Generated a document";
  if (n.includes("image")) return "Generated an image";
  if (n.includes("report") || n.includes("generate_report")) return "Generated a report";
  // Fallback: prettify raw tool name into CamelCase with spaces
  return toCamelCase(name, true, true) || name;
};

const extractDynamicSearchData = (msg) => {
  const searchCountFromMsg =
    msg.search_count ??
    msg.searchCount ??
    msg.toolCallCount ??
    msg.tool_call_count ??
    (Array.isArray(msg.toolCalls) ? msg.toolCalls.length : undefined) ??
    (Array.isArray(msg.tool_calls) ? msg.tool_calls.length : undefined);

  // Helper to extract markdown link items from message text (e.g. "[Trading Economics — Gold](url)")
  const parseSourcesFromText = (text) => {
    if (!text || typeof text !== "string") return [];
    const linkRegex = /\[([^\]]+)\]\(([^)]+)\)/g;
    const matches = [];
    let match;
    while ((match = linkRegex.exec(text)) !== null) {
      const title = match[1]?.trim();
      const url = match[2]?.trim();
      if (title && url && !url.startsWith("#")) {
        matches.push(title);
      }
    }
    return matches;
  };

  const textSources = parseSourcesFromText(msg.content || msg.text || "");

  if (msg.searchSteps?.length || msg.search_steps?.length) {
    const steps = msg.searchSteps || msg.search_steps;
    const searchCount = searchCountFromMsg ?? steps.length;
    let stepSources = steps
      .flatMap((s) => s.sources || s.citations || [])
      .map((src) => src?.domain || src?.title || src?.url || src)
      .filter(Boolean);

    if (stepSources.length === 0 && textSources.length > 0) {
      stepSources = textSources;
    }

    const uniqueSources = Array.from(new Set(stepSources));

    return {
      summary: `${searchCount} Search${searchCount === 1 ? "" : "es"}. ${uniqueSources.length} Source${uniqueSources.length === 1 ? "" : "s"}`,
      steps: steps.map((s) => ({
        title: s.title || "Searched the web",
        query: s.query || s.text || "Web search query",
        sources: (s.sources && s.sources.length > 0)
          ? s.sources
          : (s.domain ? [s.domain] : uniqueSources),
      })),
    };
  }

  const rawCitations = msg.annotations || msg.citations || msg.sources || msg.search_results;
  let uniqueDomains = [];
  if (Array.isArray(rawCitations) && rawCitations.length > 0) {
    uniqueDomains = Array.from(
      new Set(
        rawCitations
          .map((c) => c.domain || c.source || c.site || c.title)
          .filter(Boolean)
      )
    );
  }

  if (uniqueDomains.length === 0 && textSources.length > 0) {
    uniqueDomains = Array.from(new Set(textSources));
  }

  if (uniqueDomains.length > 0 || (searchCountFromMsg && searchCountFromMsg > 0)) {
    const queries = Array.from(
      new Set(
        (Array.isArray(rawCitations) ? rawCitations : [])
          .map((c) => c.query || c.search_query)
          .filter(Boolean)
      )
    );

    const queryList = queries.length > 0 ? queries : ["Web search query"];
    const searchCount = searchCountFromMsg ?? queryList.length;

    return {
      summary: `${searchCount} Search${searchCount === 1 ? "" : "es"}. ${uniqueDomains.length} Source${uniqueDomains.length === 1 ? "" : "s"}`,
      steps: queryList.map((q) => ({
        title: "Searched the web",
        query: q,
        sources: uniqueDomains.slice(0, 5),
      })),
    };
  }

  // No web sources — check usedTools or infer from message type
  let toolsUsed = msg.toolsUsed || msg.tools_used;

  if (!Array.isArray(toolsUsed) || toolsUsed.length === 0) {
    const format = (msg.documentMeta?.format || "").toLowerCase();
    const messageText = (msg.content || msg.text || "").toString();
    const hasMermaidBlock = /```\s*mermaid\b/i.test(messageText);
    let inferred = null;

    if (msg.type === "document" || format) {
      if (format === "pptx" || format === "ppt" || format === "presentation") {
        inferred = "generate_presentation";
      } else if (format === "xlsx" || format === "xls" || format === "spreadsheet") {
        inferred = "generate_spreadsheet";
      } else {
        inferred = "generate_document";
      }
    } else if (msg.type === "ui" || msg._excalidrawElements) {
      inferred = "excalidraw";
    } else if (msg.type === "chart") {
      inferred = "generate_chart";
    } else if (msg.type === "image") {
      inferred = "generate_image";
    } else if (hasMermaidBlock) {
      // Mermaid diagrams are usually model-generated markdown, not MCP tool calls.
      // Surface this as an inferred activity so the Thought panel is explicit.
      inferred = "mermaid_renderer";
    }

    if (inferred) {
      const labelQuery = msg.chartTitle || msg.documentMeta?.title || msg.documentMeta?.filename || "";
      toolsUsed = [{ name: inferred, query: labelQuery }];
    }
  }

  if (Array.isArray(toolsUsed) && toolsUsed.length > 0) {
    const norm = (n) => (n || "").replace(/^_+/, "").toLowerCase();
    const dedupedTools = [];
    const seen = new Set();
    for (const t of toolsUsed) {
      const rawName = typeof t === "string" ? t : (t?.name || "");
      const key = norm(rawName);
      if (!seen.has(key)) {
        seen.add(key);
        dedupedTools.push(t);
      } else {
        const idx = dedupedTools.findIndex((dt) => norm(typeof dt === "string" ? dt : (dt?.name || "")) === key);
        if (idx !== -1 && typeof t === "object" && t.query && (!dedupedTools[idx].query || dedupedTools[idx].query === rawName)) {
          dedupedTools[idx] = t;
        }
      }
    }

    const steps = dedupedTools.map((t) => {
      const name = typeof t === "string" ? t : (t?.name || "");
      const query = typeof t === "string" ? "" : (t?.query || "");
      const label = friendlyToolLabel(name);
      return {
        title: label,
        query: query || label,
        sources: [],
      };
    });
    return {
      summary: `${steps.length} Tool${steps.length === 1 ? "" : "s"} Used`,
      steps,
    };
  }

  return {
    summary: "Reasoning & Context Analyzed",
    steps: [
      {
        title: "Analyzed request & context",
        query: msg.thinkingContent || msg.thought_process || "Evaluated request intent and generated response.",
      },
    ],
  };
};

function ThoughtPanel({
  message,
  index,
  messages,
  isDarkTheme,
  isMobile,
  expandedThoughts,
  setExpandedThoughts,
}) {
  const thoughtLabel = getThoughtDurationLabel(message, index, messages);
  if (!thoughtLabel) return null;
  const isExpanded = !!expandedThoughts[index];

  const { summary: searchSummary, steps: searchSteps } = extractDynamicSearchData(message);

  return (
    <div style={{ marginBottom: "1.25rem" }}>
      {/* ── 1. Clean Title Button (No box outline/bg) ── */}
      <button
        type="button"
        onClick={() =>
          setExpandedThoughts((prev) => ({
            ...prev,
            [index]: !prev[index],
          }))
        }
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: "0.5rem",
          background: "none",
          border: "none",
          padding: 0,
          color: isDarkTheme ? "#f3f4f6" : "#1f2937",
          fontSize: isMobile ? "0.875rem" : "0.9375rem",
          fontWeight: 500,
          cursor: "pointer",
          transition: "color 0.2s ease",
        }}
      >
        <span>{thoughtLabel}</span>
        {isExpanded ? <IconChevronDown /> : <IconChevronRight />}
      </button>

      {/* ── 2. Expanded Content ── */}
      {isExpanded && (
        <div style={{ marginTop: "0.875rem", paddingLeft: "0.25rem" }}>
          {/* Summary Badge */}
          <div
            style={{
              backgroundColor: "#27272a",
              color: "#ffffff",
              borderRadius: "0.375rem",
              padding: "0.375rem 0.75rem",
              fontSize: "0.75rem",
              fontWeight: 600,
              display: "inline-block",
              marginBottom: "1.25rem",
              boxShadow: "0 1px 2px rgba(0,0,0,0.1)",
            }}
          >
            {searchSummary}
          </div>

          {/* Search Steps Tree */}
          <div
            style={{
              display: "flex",
              flexDirection: "column",
              gap: "1rem",
            }}
          >
            {searchSteps.map((step, sIdx) => (
              <div
                key={sIdx}
                style={{
                  display: "flex",
                  flexDirection: "column",
                }}
              >
                <span
                  style={{
                    fontSize: "0.8125rem",
                    fontWeight: 600,
                    color: isDarkTheme ? "#e5e7eb" : "#374151",
                    marginBottom: "0.375rem",
                  }}
                >
                  {step.title}
                </span>

                <div
                  style={{
                    borderLeft: `2px solid ${isDarkTheme ? "#3f3f46" : "#d1d5db"
                      }`,
                    paddingLeft: "0.875rem",
                    marginLeft: "0.25rem",
                    display: "flex",
                    flexDirection: "column",
                    gap: "0.5rem",
                  }}
                >
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      gap: "0.5rem",
                      flexWrap: "wrap",
                    }}
                  >
                    <span
                      style={{
                        fontSize: "0.8125rem",
                        color: isDarkTheme ? "#9ca3af" : "#4b5563",
                      }}
                    >
                      {step.query}
                    </span>

                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: "0.375rem",
                        flexWrap: "wrap",
                      }}
                    >
                      {step.sources?.map((src, srcIdx) => (
                        <span
                          key={srcIdx}
                          style={{
                            backgroundColor: isDarkTheme
                              ? "#27272a"
                              : "#e5e7eb",
                            color: isDarkTheme
                              ? "#d4d4d8"
                              : "#374151",
                            borderRadius: "1rem",
                            padding: "0.1875rem 0.625rem",
                            fontSize: "0.75rem",
                            fontWeight: 500,
                          }}
                        >
                          {src}
                        </span>
                      ))}
                    </div>
                  </div>
                </div>
              </div>
            ))}
          </div>

          {/* Divider line before answer */}
          <div
            style={{
              height: "1px",
              backgroundColor: isDarkTheme
                ? "rgba(255, 255, 255, 0.08)"
                : "rgba(0, 0, 0, 0.08)",
              marginTop: "1.25rem",
              marginBottom: "0.75rem",
            }}
          />
        </div>
      )}
    </div>
  );
}

// ── Fullscreen overlay ────────────────────────────────────────────────────────
// ── Excel grid renderer ───────────────────────────────────────────────────────
function ExcelGrid({ sheets, isDarkTheme, extraCols, extraRows }) {
  const [activeSheet, setActiveSheet] = useState(0);
  const [selectedCell, setSelectedCell] = useState(null);

  const sheet = sheets[activeSheet] || { name: "", rows: [] };
  const dataRows = sheet.rows || [];

  // Show only data columns + 2 empty ones (no fixed padding)
  const dataCols = Math.max(...dataRows.map((r) => r.length), 1);
  const totalCols = extraCols != null ? Math.max(dataCols + 2, extraCols) : dataCols + 2;
  const totalRows = extraRows != null ? Math.max(dataRows.length + 3, extraRows) : dataRows.length + 3;
  const colLetters = Array.from({ length: Math.min(totalCols, 26) }, (_, i) =>
    String.fromCharCode(65 + i),
  );

  const border = isDarkTheme ? "#2a2a2a" : "#d0d7de";
  const headerBg = isDarkTheme ? "#1a1a1a" : "#f6f8fa";
  const cellBg = isDarkTheme ? "#0f0f0f" : "#ffffff";
  const textColor = isDarkTheme ? "#e5e7eb" : "#111827";
  const subColor = isDarkTheme ? "#6b7280" : "#9ca3af";
  const selBorder = "#0078d4";

  const cellRef = selectedCell
    ? `${colLetters[selectedCell.col] || ""}${selectedCell.row + 1}`
    : "";
  const cellVal = selectedCell
    ? dataRows[selectedCell.row]?.[selectedCell.col] || ""
    : "";

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%" }}>
      {/* Formula bar */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: "0.5rem",
          padding: "0.25rem 0.5rem",
          borderBottom: `1px solid ${border}`,
          backgroundColor: headerBg,
          flexShrink: 0,
        }}
      >
        <div
          style={{
            width: "52px",
            textAlign: "center",
            fontSize: "0.75rem",
            fontWeight: 600,
            color: textColor,
            borderRight: `1px solid ${border}`,
            paddingRight: "0.5rem",
          }}
        >
          {cellRef}
        </div>
        <div style={{ fontSize: "0.78rem", color: textColor, flex: 1 }}>
          {cellVal}
        </div>
      </div>

      {/* Grid */}
      <div style={{ flex: 1, overflow: "auto" }}>
        <table
          style={{
            borderCollapse: "collapse",
            fontSize: "0.78rem",
            tableLayout: "fixed",
            width: "auto", // shrink to content, not full container width
          }}
        >
          <colgroup>
            <col style={{ width: "36px" }} />
            {colLetters.map((_, i) => (
              <col key={i} style={{ width: "90px" }} />
            ))}
          </colgroup>
          <thead style={{ position: "sticky", top: 0, zIndex: 1 }}>
            <tr>
              <th
                style={{
                  ...cs(border, headerBg, subColor, true),
                  width: "36px",
                }}
              />
              {colLetters.map((l) => (
                <th
                  key={l}
                  style={{
                    ...cs(border, headerBg, subColor, true),
                    textAlign: "center",
                  }}
                >
                  {l}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {Array.from({ length: totalRows }, (_, ri) => (
              <tr key={ri}>
                <td
                  style={{
                    ...cs(border, headerBg, subColor, true),
                    textAlign: "center",
                    userSelect: "none",
                  }}
                >
                  {ri + 1}
                </td>
                {colLetters.map((_, ci) => {
                  const isSelected =
                    selectedCell?.row === ri && selectedCell?.col === ci;
                  const val = dataRows[ri]?.[ci] || "";
                  return (
                    <td
                      key={ci}
                      onClick={() => setSelectedCell({ row: ri, col: ci })}
                      style={{
                        ...cs(
                          border,
                          isSelected
                            ? isDarkTheme
                              ? "#1e3a5f"
                              : "#e8f0fe"
                            : cellBg,
                          textColor,
                        ),
                        outline: isSelected ? `2px solid ${selBorder}` : "none",
                        outlineOffset: "-1px",
                        cursor: "cell",
                        paddingLeft: "0.375rem",
                      }}
                    >
                      {val}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Sheet tabs — wrap so all are visible without scrolling */}
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          borderTop: `1px solid ${border}`,
          backgroundColor: headerBg,
          flexShrink: 0,
        }}
      >
        {sheets.map((s, i) => (
          <button
            key={i}
            onClick={() => {
              setActiveSheet(i);
              setSelectedCell(null);
            }}
            style={{
              padding: "0.3rem 0.875rem",
              border: "none",
              cursor: "pointer",
              fontSize: "0.75rem",
              fontWeight: activeSheet === i ? 600 : 400,
              backgroundColor:
                activeSheet === i
                  ? isDarkTheme
                    ? "#262626"
                    : "#ffffff"
                  : "transparent",
              color:
                activeSheet === i
                  ? isDarkTheme
                    ? "#60a5fa"
                    : "#0078d4"
                  : subColor,
              borderTop:
                activeSheet === i
                  ? `2px solid ${isDarkTheme ? "#60a5fa" : "#0078d4"}`
                  : "2px solid transparent",
              borderRight: `1px solid ${border}`,
              whiteSpace: "nowrap",
            }}
          >
            {s.name}
          </button>
        ))}
      </div>
    </div>
  );
}

function cs(border, bg, color, isHeader = false) {
  return {
    border: `1px solid ${border}`,
    padding: isHeader ? "0.2rem 0.375rem" : "0.15rem 0.375rem",
    backgroundColor: bg,
    color: color,
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
    maxWidth: "90px",
    height: "22px",
    fontSize: "0.78rem",
    fontWeight: isHeader ? 600 : 400,
  };
}

function ExcelPreview({ data, isDarkTheme }) {
  return (
    // Same fixed width as PPT inline block (580px), scroll inside for wide data
    <div style={{ width: "580px", maxWidth: "100%", overflowX: "auto", maxHeight: "340px" }}>
      <ExcelGrid sheets={data.sheets || []} isDarkTheme={isDarkTheme} />
    </div>
  );
}

// ── PowerPoint slide renderer ─────────────────────────────────────────────────
function SlideCanvas({ slide, slideIndex, total, isDarkTheme }) {
  const textColor = "#111827";
  const subColor = "#4b5563";

  return (
    // Outer wrapper: zero height, padding-top creates the 16:9 ratio reliably
    <div style={{ width: "100%", paddingTop: "56.25%", position: "relative" }}>
      {/* Inner: absolutely fills the 16:9 space */}
      <div
        style={{
          position: "absolute",
          inset: 0,
          backgroundColor: "#ffffff",
          border: "1px solid #d1d5db",
          borderRadius: "4px",
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          alignItems: "flex-start",
          padding: "6% 8%",
          overflow: "hidden",
          boxShadow: "0 2px 8px rgba(0,0,0,0.08)",
          boxSizing: "border-box",
        }}
      >
        {/* Slide number badge */}
        <div style={{
          position: "absolute", bottom: "0.5rem", right: "0.75rem",
          fontSize: "0.65rem", color: "#9ca3af",
        }}>
          {slideIndex + 1} / {total}
        </div>

        {/* Title */}
        <div style={{
          fontWeight: 700,
          fontSize: "clamp(0.85rem, 2.2vw, 1.25rem)",
          color: textColor,
          marginBottom: slide.bullets?.length ? "0.75rem" : 0,
          lineHeight: 1.3,
          width: "100%",
        }}>
          {slide.title}
        </div>

        {/* Bullets */}
        {slide.bullets?.length > 0 && (
          <ul style={{ margin: 0, padding: 0, listStyle: "none", width: "100%", overflow: "hidden" }}>
            {slide.bullets.map((b, i) => (
              <li key={i} style={{
                display: "flex", gap: "0.5rem", alignItems: "flex-start",
                marginBottom: "0.25rem",
                paddingLeft: `${(b.level || 0) * 1}rem`,
              }}>
                <span style={{ color: subColor, flexShrink: 0, fontSize: "0.45rem", marginTop: "0.35rem" }}>●</span>
                <span style={{
                  fontSize: "clamp(0.68rem, 1.6vw, 0.82rem)",
                  color: subColor, lineHeight: 1.45,
                }}>
                  {b.text}
                </span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

function SlideThumbnail({ slide, index, isActive, onClick, isDarkTheme }) {
  const border = isActive ? "#0078d4" : isDarkTheme ? "#333" : "#d1d5db";
  return (
    <button
      onClick={onClick}
      style={{
        display: "flex",
        alignItems: "flex-start",
        gap: "0.5rem",
        width: "100%",
        padding: "0.5rem 0.75rem",
        border: "none",
        cursor: "pointer",
        textAlign: "left",
        backgroundColor: isActive
          ? isDarkTheme
            ? "#1e3a5f"
            : "#eff6ff"
          : "transparent",
        borderLeft: `3px solid ${isActive ? "#0078d4" : "transparent"}`,
      }}
    >
      <span
        style={{
          fontSize: "0.72rem",
          color: isDarkTheme ? "#9ca3af" : "#6b7280",
          minWidth: "16px",
        }}
      >
        {index + 1}
      </span>
      <div
        style={{
          flex: 1,
          backgroundColor: "#ffffff",
          border: `1px solid ${border}`,
          borderRadius: "3px",
          padding: "4px 6px",
          minHeight: "44px",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            fontSize: "0.55rem",
            fontWeight: 700,
            color: "#111827",
            lineHeight: 1.3,
            marginBottom: "2px",
          }}
        >
          {slide.title.slice(0, 50)}
          {slide.title.length > 50 ? "…" : ""}
        </div>
        {slide.bullets.slice(0, 3).map((b, i) => (
          <div
            key={i}
            style={{
              fontSize: "0.5rem",
              color: "#4b5563",
              lineHeight: 1.3,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            • {b.text}
          </div>
        ))}
      </div>
    </button>
  );
}

function PptPreview({ data, isDarkTheme }) {
  const [activeSlide, setActiveSlide] = useState(0);
  const slides = data.slides || [];
  const slide = slides[activeSlide] || { title: "", bullets: [] };

  const border = isDarkTheme ? "#2a2a2a" : "#e5e7eb";
  const subColor = isDarkTheme ? "#9ca3af" : "#6b7280";

  return (
    // Cap PPT inline preview to a sensible width so 16:9 height stays reasonable
    <div style={{ maxWidth: "560px", width: "100%" }}>
      {/* Slide canvas — 16:9 */}
      <SlideCanvas
        slide={slide}
        slideIndex={activeSlide}
        total={slides.length}
        isDarkTheme={isDarkTheme}
      />

      {/* Nav bar */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          gap: "0.75rem",
          marginTop: "0.625rem",
          padding: "0.375rem 1rem",
          backgroundColor: isDarkTheme ? "#141414" : "#f9fafb",
          border: `1px solid ${border}`,
          borderRadius: "2rem",
          width: "fit-content",
          margin: "0.625rem auto 0",
        }}
      >
        <button
          onClick={() => setActiveSlide((s) => Math.max(0, s - 1))}
          disabled={activeSlide === 0}
          style={{ ...nb(isDarkTheme), opacity: activeSlide === 0 ? 0.35 : 1 }}
        >
          ‹
        </button>
        <span
          style={{
            fontSize: "0.75rem",
            color: subColor,
            minWidth: "60px",
            textAlign: "center",
          }}
        >
          {activeSlide + 1} / {slides.length}
        </span>
        <button
          onClick={() =>
            setActiveSlide((s) => Math.min(slides.length - 1, s + 1))
          }
          disabled={activeSlide === slides.length - 1}
          style={{
            ...nb(isDarkTheme),
            opacity: activeSlide === slides.length - 1 ? 0.35 : 1,
          }}
        >
          ›
        </button>
      </div>
    </div>
  );
}

function nb(isDarkTheme) {
  return {
    background: "none",
    border: "none",
    cursor: "pointer",
    fontSize: "1.2rem",
    color: isDarkTheme ? "#e5e7eb" : "#374151",
    width: "24px",
    height: "24px",
    display: "flex",
    alignItems: "center",
    justifyContent: "center",
    padding: 0,
  };
}

// ── Fullscreen overlay for all formats ───────────────────────────────────────
function FullscreenViewer({
  meta,
  content,
  editContent,
  isEditing,
  isDarkTheme,
  onClose,
  onEditChange,
  onToggleEdit,
  onSendMail,
  onRegenerate,
}) {
  const { filename, format, blob_filename } = meta || {};
  const [downloading, setDownloading] = useState(false);
  const [copied, setCopied] = useState(false);
  const [activeSlide, setActiveSlide] = useState(0);
  const [playing, setPlaying] = useState(false);
  const textareaRef = useRef(null);
  const playRef = useRef(null);

  const isXlsx =
    content && typeof content === "object" && content.__type__ === "xlsx";
  const isPptx =
    content && typeof content === "object" && content.__type__ === "pptx";
  const slides = isPptx ? content.slides || [] : [];

  useEffect(() => {
    if (isEditing) setTimeout(() => textareaRef.current?.focus(), 50);
  }, [isEditing]);

  // Auto-play slideshow
  useEffect(() => {
    if (playing && isPptx) {
      playRef.current = setInterval(() => {
        setActiveSlide((s) => {
          if (s >= slides.length - 1) {
            setPlaying(false);
            return s;
          }
          return s + 1;
        });
      }, 3000);
    } else {
      clearInterval(playRef.current);
    }
    return () => clearInterval(playRef.current);
  }, [playing, isPptx, slides.length]);

  const bg = isDarkTheme ? "#111111" : "#f3f4f6";
  const panelBg = isDarkTheme ? "#1a1a1a" : "#ffffff";
  const border = isDarkTheme ? "#2a2a2a" : "#e5e7eb";
  const textColor = isDarkTheme ? "#e5e7eb" : "#111827";
  const subColor = isDarkTheme ? "#9ca3af" : "#6b7280";

  const handleDownload = async () => {
    if (!blob_filename) return;
    setDownloading(true);
    try {
      const res = await fetch(
        `${baseUrl}/chat/documents/${encodeURIComponent(blob_filename)}/stream`,
        { credentials: "include" },
      );
      if (!res.ok) throw new Error();
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename || blob_filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } finally {
      setDownloading(false);
    }
  };

  const handleCopy = async () => {
    const txt =
      typeof content === "string" ? content : JSON.stringify(content, null, 2);
    await navigator.clipboard.writeText(editContent || txt || "");
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 1200,
        display: "flex",
        flexDirection: "column",
        backgroundColor: bg,
      }}
    >
      {/* ── Top bar ── */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: "0.75rem",
          padding: "0.5rem 1rem",
          borderBottom: `1px solid ${border}`,
          backgroundColor: panelBg,
          flexShrink: 0,
          height: "48px",
        }}
      >
        {/* Close */}
        <button onClick={onClose} title="Close" style={fsb(isDarkTheme)}>
          ✕
        </button>

        {/* File name */}
        <span
          style={{
            fontWeight: 600,
            fontSize: "0.875rem",
            color: textColor,
            flex: 1,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {filename || meta?.title || "Document"}
        </span>

        {/* PPT: play slideshow */}
        {isPptx && (
          <button
            onClick={() => {
              setPlaying((p) => !p);
              setActiveSlide(0);
            }}
            style={{
              ...fsb(isDarkTheme),
              backgroundColor: playing ? "#dc2626" : "#111827",
              color: "#ffffff",
              gap: "0.375rem",
              padding: "0.3rem 0.75rem",
              fontWeight: 600,
              fontSize: "0.8rem",
            }}
          >
            {playing ? "⏹ Stop" : "▶ Play Slideshow"}
          </button>
        )}

        {/* Copy (docx only) */}
        {!isPptx && !isXlsx && (
          <button
            onClick={handleCopy}
            title="Copy"
            style={fsb(isDarkTheme, copied)}
          >
            {copied ? <IconCheck /> : <IconCopy />}
          </button>
        )}

        {/* Regenerate */}
        {onRegenerate && (
          <button
            onClick={onRegenerate}
            title="Regenerate"
            style={fsb(isDarkTheme)}
          >
            <IconRegenerate />
          </button>
        )}

        {/* Send Mail */}
        {onSendMail && (
          <button
            onClick={onSendMail}
            title="Send Mail"
            style={fsb(isDarkTheme)}
          >
            <IconMail />
          </button>
        )}

        {/* Download */}
        <button
          onClick={handleDownload}
          disabled={downloading}
          title="Download"
          style={fsb(isDarkTheme)}
        >
          <IconDownload />
        </button>
      </div>

      {/* ── Body ── */}
      <div style={{ flex: 1, display: "flex", overflow: "hidden" }}>
        {/* PPT: slide thumbnail sidebar */}
        {isPptx && (
          <div
            style={{
              width: "200px",
              flexShrink: 0,
              overflowY: "auto",
              borderRight: `1px solid ${border}`,
              backgroundColor: panelBg,
            }}
          >
            {slides.map((s, i) => (
              <SlideThumbnail
                key={i}
                slide={s}
                index={i}
                isActive={activeSlide === i}
                onClick={() => setActiveSlide(i)}
                isDarkTheme={isDarkTheme}
              />
            ))}
          </div>
        )}

        {/* Main content */}
        <div
          style={{
            flex: 1,
            overflow: isPptx ? "hidden" : "auto",
            padding: isPptx ? "1.5rem" : isXlsx ? "0" : "2rem 4rem",
            display: "flex",
            flexDirection: "column",
            alignItems: isPptx ? "center" : "stretch",
            justifyContent: isPptx ? "center" : "flex-start",
          }}
        >
          {isPptx ? (
            /* Slide fills available space — no scroll */
            <div style={{ width: "100%", maxWidth: "min(900px, calc((100vh - 220px) * 16 / 9))" }}>
              <SlideCanvas
                slide={slides[activeSlide] || { title: "", bullets: [] }}
                slideIndex={activeSlide}
                total={slides.length}
                isDarkTheme={isDarkTheme}
              />
              <div
                style={{
                  marginTop: "1rem",
                  padding: "0.75rem 1rem",
                  backgroundColor: panelBg,
                  border: `1px solid ${border}`,
                  borderRadius: "0.375rem",
                }}
              >
                <span
                  style={{
                    fontSize: "0.78rem",
                    color: subColor,
                    fontStyle: "italic",
                  }}
                >
                  There are no speaker notes for this slide.
                </span>
              </div>
            </div>
          ) : isXlsx ? (
            <div style={{ height: "100%" }}>
              <ExcelGrid
                sheets={content.sheets || []}
                isDarkTheme={isDarkTheme}
                extraCols={18}
                extraRows={30}
              />
            </div>
          ) : isEditing ? (
            <>
              <div
                style={{
                  fontSize: "0.72rem",
                  color: subColor,
                  marginBottom: "0.5rem",
                }}
              >
                Editing markdown — # = Heading 1, ## = Heading 2, **bold**, -
                list item
              </div>
              <textarea
                ref={textareaRef}
                value={editContent}
                onChange={(e) => onEditChange(e.target.value)}
                style={{
                  flex: 1,
                  background: "transparent",
                  border: "none",
                  outline: "none",
                  color: textColor,
                  fontSize: "0.9rem",
                  lineHeight: 1.8,
                  fontFamily: "ui-monospace, monospace",
                  resize: "none",
                }}
              />
            </>
          ) : editContent || content ? (
            <MarkdownRenderer isDark={isDarkTheme} isStreaming={false}>
              {editContent || content}
            </MarkdownRenderer>
          ) : (
            <span style={{ color: subColor, fontStyle: "italic" }}>
              No preview available.
            </span>
          )}
        </div>
      </div>

      {/* PPT: bottom nav bar */}
      {isPptx && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: "1rem",
            padding: "0.5rem",
            borderTop: `1px solid ${border}`,
            backgroundColor: panelBg,
            flexShrink: 0,
          }}
        >
          <button
            onClick={() => setActiveSlide((s) => Math.max(0, s - 1))}
            disabled={activeSlide === 0}
            style={{
              ...nb(isDarkTheme),
              opacity: activeSlide === 0 ? 0.35 : 1,
              fontSize: "1.4rem",
            }}
          >
            ‹
          </button>
          <span
            style={{
              fontSize: "0.8rem",
              color: subColor,
              minWidth: "80px",
              textAlign: "center",
            }}
          >
            {activeSlide + 1} / {slides.length}
          </span>
          <button
            onClick={() =>
              setActiveSlide((s) => Math.min(slides.length - 1, s + 1))
            }
            disabled={activeSlide === slides.length - 1}
            style={{
              ...nb(isDarkTheme),
              opacity: activeSlide === slides.length - 1 ? 0.35 : 1,
              fontSize: "1.4rem",
            }}
          >
            ›
          </button>
        </div>
      )}
    </div>
  );
}

function fsb(isDarkTheme, active = false) {
  return {
    display: "inline-flex",
    alignItems: "center",
    gap: "0.25rem",
    padding: "0.3rem 0.5rem",
    borderRadius: "0.375rem",
    border: `1px solid ${isDarkTheme ? "#333" : "#e5e7eb"}`,
    background: active ? (isDarkTheme ? "#374151" : "#e5e7eb") : "transparent",
    color: active
      ? isDarkTheme
        ? "#60a5fa"
        : "#2563eb"
      : isDarkTheme
        ? "#e5e7eb"
        : "#374151",
    cursor: "pointer",
    fontSize: "0.8rem",
  };
}
function DocumentInlineBlock({ meta, isDarkTheme, isMobile, onSendMail, onRegenerate }) {
  const { filename, format, blob_filename, title } = meta || {};
  const [content, setContent] = useState(null); // null=loading, string=markdown, object=structured
  const [editContent, setEditContent] = useState("");
  const [isEditing, setIsEditing] = useState(false);
  const [fullscreen, setFullscreen] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [copied, setCopied] = useState(false);
  const [saveMsg, setSaveMsg] = useState(null); // "Saved" feedback
  const textareaRef = useRef(null);

  const lsKey = blob_filename ? `doc_edit_${blob_filename}` : null;

  // Load preview — check localStorage for saved edits first
  useEffect(() => {
    if (!blob_filename) { setContent(""); return; }

    // Check if user has a saved edit for this document
    const savedEdit = lsKey ? localStorage.getItem(lsKey) : null;

    fetch(
      `${baseUrl}/chat/documents/${encodeURIComponent(blob_filename)}/preview`,
      { credentials: "include" },
    )
      .then((r) => (r.ok ? r.text() : Promise.reject()))
      .then((text) => {
        try {
          const parsed = JSON.parse(text);
          if (parsed.__type__) {
            setContent(parsed);
            // xlsx/pptx: no text edit saved, use raw JSON
            setEditContent(savedEdit || text);
            return;
          }
        } catch { /* not JSON */ }
        setContent(text);
        // Restore saved edit if available, otherwise use fetched content
        setEditContent(savedEdit || text);
      })
      .catch(() => { setContent(""); setEditContent(""); });
  }, [blob_filename]);

  // Save editContent to localStorage whenever it changes (debounced)
  useEffect(() => {
    if (!lsKey || !editContent || editContent === "") return;
    const timer = setTimeout(() => {
      localStorage.setItem(lsKey, editContent);
    }, 500);
    return () => clearTimeout(timer);
  }, [editContent, lsKey]);

  // ✅ True in-browser download via backend proxy — avoids Azure Blob CORS
  const handleDownload = async () => {
    if (!blob_filename || downloading) return;
    setDownloading(true);
    try {
      const streamUrl = `${baseUrl}/chat/documents/${encodeURIComponent(blob_filename)}/stream`;
      const res = await fetch(streamUrl, { credentials: "include" });
      if (!res.ok) throw new Error();
      const blob = await res.blob();
      const objectUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objectUrl;
      a.download = filename || blob_filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(objectUrl);
    } catch {
      /* silently fail */
    } finally {
      setDownloading(false);
    }
  };

  const handleCopy = async () => {
    await navigator.clipboard.writeText(editContent || content || "");
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  const toggleEdit = () => {
    setIsEditing((e) => !e);
    if (!isEditing) setTimeout(() => textareaRef.current?.focus(), 40);
  };

  const border = isDarkTheme ? "#2a2a2a" : "#e5e7eb";
  const textColor = isDarkTheme ? "#e5e7eb" : "#111827";
  const subColor = isDarkTheme ? "#6b7280" : "#9ca3af";
  const toolbarBg = isDarkTheme ? "#141414" : "#f9fafb";
  const blockBg = isDarkTheme ? "#0f0f0f" : "#ffffff";

  // Download-only documents (the backend preview says so, e.g. a macro-enabled Smart Base workbook): the file name
  // and the usual action buttons, no preview grid.
  if (content && typeof content === "object" && content.__type__ === "download_only") {
    const name = filename || title || blob_filename || "Download";
    return (
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: "0.75rem",
          border: `1px solid ${border}`,
          borderRadius: "0.75rem",
          marginTop: "0.75rem",
          padding: "0.625rem 0.875rem",
          backgroundColor: toolbarBg,
          maxWidth: "100%",
        }}
      >
        <FileTypeIcon name={name} size={32} />
        <div style={{ display: "flex", flexDirection: "column", minWidth: 0, flex: 1 }}>
          <span
            title={name}
            style={{
              fontSize: "0.875rem",
              fontWeight: 600,
              color: textColor,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            {name}
          </span>
          <span style={{ fontSize: "0.75rem", color: subColor }}>{describeFile(name)}</span>
        </div>
        {onRegenerate && (
          <button onClick={onRegenerate} title="Regenerate" style={iconBtn(isDarkTheme)}>
            <IconRegenerate />
          </button>
        )}
        {onSendMail && (
          <button onClick={onSendMail} title="Send Mail" style={iconBtn(isDarkTheme)}>
            <IconMail />
          </button>
        )}
        <button
          onClick={handleDownload}
          disabled={downloading}
          title="Download"
          style={iconBtn(isDarkTheme, false, downloading)}
        >
          <IconDownload />
        </button>
      </div>
    );
  }

  return (
    <>
      {fullscreen && (
        <FullscreenViewer
          meta={meta}
          content={content}
          editContent={editContent}
          isEditing={isEditing}
          isDarkTheme={isDarkTheme}
          onClose={() => {
            setFullscreen(false);
            window.dispatchEvent(new CustomEvent("restoreSidebars"));
          }}
          onEditChange={setEditContent}
          onToggleEdit={toggleEdit}
          onSendMail={onSendMail}
          onRegenerate={onRegenerate}
        />
      )}

      <div
        style={{
          border: `1px solid ${border}`,
          borderRadius: "0.75rem",
          overflow: (format === "pptx" || format === "xlsx") ? "visible" : "hidden",
          marginTop: "0.75rem",
          backgroundColor: blockBg,
          maxWidth: "100%",
        }}
      >
        {/* ── Toolbar (matches ChatGPT layout) ── */}
        <div
          style={{
            display: "flex",
            alignItems: "center",
            padding: "0.5rem 0.875rem",
            borderBottom: `1px solid ${border}`,
            backgroundColor: toolbarBg,
            gap: "0.25rem",
          }}
        >
          {/* Edit button — only for docx, not xlsx/pptx */}
          {format !== "xlsx" && format !== "pptx" && (
            <button
              onClick={toggleEdit}
              title="Edit document"
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: "0.35rem",
                padding: "0.3rem 0.6rem",
                borderRadius: "0.375rem",
                border: "none",
                background: isEditing
                  ? isDarkTheme
                    ? "#374151"
                    : "#e5e7eb"
                  : "transparent",
                color: isEditing
                  ? isDarkTheme
                    ? "#60a5fa"
                    : "#2563eb"
                  : isDarkTheme
                    ? "#9ca3af"
                    : "#6b7280",
                cursor: "pointer",
                fontSize: "0.8rem",
                fontWeight: 500,
                transition: "all 0.12s",
              }}
            >
              <IconEdit />
              <span>Edit</span>
            </button>
          )}

          <div style={{ flex: 1 }} />

          {/* Saved indicator — shows when edit is persisted */}
          {isEditing && lsKey && localStorage.getItem(lsKey) && (
            <span style={{
              fontSize: "0.7rem",
              color: isDarkTheme ? "#4ade80" : "#16a34a",
              marginRight: "0.25rem",
            }}>
              ✓ Draft saved
            </span>
          )}

          {/* Reset to original — only visible in edit mode */}
          {isEditing && lsKey && (
            <button
              onClick={() => {
                localStorage.removeItem(lsKey);
                // Re-fetch original from blob
                fetch(`${baseUrl}/chat/documents/${encodeURIComponent(blob_filename)}/preview`, { credentials: "include" })
                  .then(r => r.ok ? r.text() : Promise.reject())
                  .then(text => { setEditContent(text); setContent(typeof JSON.parse(text) === "object" ? JSON.parse(text) : text); })
                  .catch(() => { });
              }}
              title="Reset to original"
              style={{
                ...iconBtn(isDarkTheme),
                fontSize: "0.7rem",
                width: "auto",
                padding: "0.2rem 0.45rem",
                color: isDarkTheme ? "#f87171" : "#dc2626",
              }}
            >
              Reset
            </button>
          )}

          <button
            onClick={handleCopy}
            title={copied ? "Copied!" : "Copy content"}
            style={iconBtn(isDarkTheme, copied)}
          >
            {copied ? <IconCheck /> : <IconCopy />}
          </button>

          {onRegenerate && (
            <button
              onClick={onRegenerate}
              title="Regenerate"
              style={iconBtn(isDarkTheme)}
            >
              <IconRegenerate />
            </button>
          )}

          {onSendMail && (
            <button
              onClick={onSendMail}
              title="Send Mail"
              style={iconBtn(isDarkTheme)}
            >
              <IconMail />
            </button>
          )}

          <button
            onClick={handleDownload}
            disabled={downloading}
            title="Download"
            style={iconBtn(isDarkTheme, false, downloading)}
          >
            <IconDownload />
          </button>

          <button
            onClick={() => {
              setFullscreen(true);
              // Collapse sidebars so fullscreen takes the whole screen
              window.dispatchEvent(new CustomEvent("collapseSidebars"));
            }}
            title="Open fullscreen"
            style={iconBtn(isDarkTheme)}
          >
            <IconExpand />
          </button>
        </div>

        {/* ── Content area ── */}
        <div
          style={{
            padding: isMobile ? "0.875rem" : "1rem 1.5rem",
            // PPT/XLSX manage their own height via 16:9 ratio — no scroll cap needed
            maxHeight: (format === "pptx" || format === "xlsx") ? "none" : "420px",
            overflowY: (format === "pptx" || format === "xlsx") ? "visible" : "auto",
          }}
        >
          {content === null ? (
            <div
              style={{
                color: subColor,
                fontSize: "0.82rem",
                padding: "1rem 0",
              }}
            >
              Loading preview…
            </div>
          ) : isEditing ? (
            <>
              <div
                style={{
                  fontSize: "0.7rem",
                  color: subColor,
                  marginBottom: "0.375rem",
                }}
              >
                Editing raw content
              </div>
              <textarea
                ref={textareaRef}
                value={editContent}
                onChange={(e) => setEditContent(e.target.value)}
                style={{
                  width: "100%",
                  minHeight: "280px",
                  background: "transparent",
                  border: "none",
                  outline: "none",
                  resize: "vertical",
                  color: textColor,
                  fontSize: isMobile ? "0.82rem" : "0.875rem",
                  lineHeight: 1.75,
                  fontFamily: "ui-monospace, 'Courier New', monospace",
                  boxSizing: "border-box",
                }}
              />
            </>
          ) : content &&
            typeof content === "object" &&
            content.__type__ === "xlsx" ? (
            <ExcelPreview data={content} isDarkTheme={isDarkTheme} />
          ) : content &&
            typeof content === "object" &&
            content.__type__ === "pptx" ? (
            <PptPreview data={content} isDarkTheme={isDarkTheme} />
          ) : (editContent || content) && (editContent || content).trim() ? (
            <MarkdownRenderer isDark={isDarkTheme} isStreaming={false}>
              {editContent || content}
            </MarkdownRenderer>
          ) : (
            <span
              style={{
                color: subColor,
                fontStyle: "italic",
                fontSize: "0.875rem",
              }}
            >
              Preview not available — use Download to open the file.
            </span>
          )}
        </div>
      </div>
    </>
  );
}

function iconBtn(isDarkTheme, active = false, disabled = false) {
  return {
    display: "inline-flex",
    alignItems: "center",
    justifyContent: "center",
    width: "28px",
    height: "28px",
    borderRadius: "0.375rem",
    border: "none",
    background: active ? (isDarkTheme ? "#374151" : "#e5e7eb") : "transparent",
    color: active
      ? isDarkTheme
        ? "#60a5fa"
        : "#2563eb"
      : isDarkTheme
        ? "#9ca3af"
        : "#6b7280",
    cursor: disabled ? "not-allowed" : "pointer",
    opacity: disabled ? 0.5 : 1,
    transition: "background 0.12s, color 0.12s",
  };
}

// Kind-badge label for attachment chips — mirrors backend/utils/pdf_export.py.
const FILE_KIND_BY_EXT = {
  pdf: "PDF",
  doc: "Word", docx: "Word",
  xls: "Excel", xlsx: "Excel", xlsm: "Excel", csv: "CSV",
  ppt: "PowerPoint", pptx: "PowerPoint",
  txt: "Text", md: "Markdown",
  png: "Image", jpg: "Image", jpeg: "Image", gif: "Image", webp: "Image", svg: "Image",
  zip: "Archive", json: "JSON", xml: "XML", html: "HTML",
};

// Per-extension icon config — brand color + short label baked onto a document
// silhouette. Grouped so DOC/DOCX share one icon, PPT/PPTX share one, etc.
const FILE_ICON_BY_EXT = {
  pdf: { color: "#dc2626", label: "PDF" },
  doc: { color: "#2563eb", label: "DOC" },
  docx: { color: "#2563eb", label: "DOC" },
  ppt: { color: "#ea580c", label: "PPT" },
  pptx: { color: "#ea580c", label: "PPT" },
  xls: { color: "#16a34a", label: "XLS" },
  xlsx: { color: "#16a34a", label: "XLS" },
  xlsm: { color: "#16a34a", label: "XLS" },
  csv: { color: "#16a34a", label: "CSV" },
  txt: { color: "#6b7280", label: "TXT" },
  md: { color: "#6b7280", label: "MD" },
};

const DEFAULT_ICON = { color: "#94a3b8", label: "FILE" };

function extOf(name) {
  if (!name || typeof name !== "string" || !name.includes(".")) return "";
  return name.slice(name.lastIndexOf(".") + 1).toLowerCase();
}

function describeFile(name) {
  const ext = extOf(name);
  if (!ext) return "File";
  return FILE_KIND_BY_EXT[ext] || ext.toUpperCase();
}

// Compact document-shape icon with a colored band and the extension label.
// Rendered inline as SVG so no assets are needed and it stays CSP-safe.
function FileTypeIcon({ name, size = 28 }) {
  const ext = extOf(name);
  const cfg = FILE_ICON_BY_EXT[ext] || DEFAULT_ICON;
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      xmlns="http://www.w3.org/2000/svg"
      role="img"
      aria-label={cfg.label}
      style={{ flexShrink: 0 }}
    >
      {/* Page body */}
      <path
        d="M8 3 h12 l6 6 v18 a2 2 0 0 1 -2 2 h-16 a2 2 0 0 1 -2 -2 v-22 a2 2 0 0 1 2 -2 z"
        fill="#ffffff"
        stroke="#d1d5db"
        strokeWidth="0.75"
      />
      {/* Folded corner */}
      <path
        d="M20 3 v6 h6"
        fill="#f3f4f6"
        stroke="#d1d5db"
        strokeWidth="0.75"
      />
      {/* Colored band with the extension label */}
      <rect x="4" y="18" width="24" height="9" rx="1.5" fill={cfg.color} />
      <text
        x="16"
        y="24.75"
        textAnchor="middle"
        fill="#ffffff"
        fontSize="6"
        fontWeight="700"
        fontFamily="system-ui, -apple-system, Segoe UI, Roboto, sans-serif"
        letterSpacing="0.3"
      >
        {cfg.label}
      </text>
    </svg>
  );
}

function AttachedFilesRow({ files, isDarkTheme }) {
  if (!files || files.length === 0) return null;
  return (
    <div
      style={{
        display: "flex",
        flexWrap: "wrap",
        justifyContent: "flex-end",
        gap: "0.5rem",
        marginBottom: "0.5rem",
      }}
    >
      {files.map((f, i) => {
        const name = f?.file_name || f?.name || "unnamed";
        const kind = describeFile(name);
        return (
          <div
            key={f?.file_id || `${name}-${i}`}
            title={name}
            style={{
              display: "flex",
              alignItems: "center",
              gap: "0.5rem",
              maxWidth: "16rem",
              padding: "0.4rem 0.6rem",
              borderRadius: "0.5rem",
              border: `1px solid ${isDarkTheme ? "#404040" : "#e5e7eb"}`,
              backgroundColor: isDarkTheme ? "#262626" : "#f9fafb",
            }}
          >
            <FileTypeIcon name={name} />
            <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
              <span
                style={{
                  fontSize: "0.8125rem",
                  fontWeight: 600,
                  color: isDarkTheme ? "#ffffff" : "#111827",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {name}
              </span>
              <span
                style={{
                  fontSize: "0.6875rem",
                  color: isDarkTheme ? "#9ca3af" : "#6b7280",
                }}
              >
                {kind}
              </span>
            </div>
          </div>
        );
      })}
    </div>
  );
}

const ChatMessages = memo(
  ({
    messages,
    thinkingSteps,
    messagesContainerRef,
    messagesEndRef,
    handleRegenerate,
    regenerateModelOptions = [],
    currentModelName = null,
    isModelSwitching = false,
    editingMessageIndex,
    handleEdit,
    cancelEdit,
    handleEditSave,
    isStreaming,
    onChatActivity,
    handleUserScroll,
    isMobile = false,
    isTablet = false,
    conversationId = null,
    conversationStatus = { isContinuable: true, reason: null },
    agentDeleted = false,
    isQualityRcaAgent = false,
    handleSend = null,
  }) => {
    const { user } = useAuth();
    const isDarkTheme = user?.themePreference === "DARK";
    const [editText, setEditText] = useState("");
    const [copiedMessageIndex, setCopiedMessageIndex] = useState(null);
    const [expandedThoughts, setExpandedThoughts] = useState({});
    const [mailDialogOpen, setMailDialogOpen] = useState(false);
    const [mailRecipient, setMailRecipient] = useState("");
    const [mailTarget, setMailTarget] = useState({
      messageId: null,
      messageText: "",
    });
    const [mailSubmitting, setMailSubmitting] = useState(false);
    const mailInFlight = useRef(false); // synchronous guard against double-submit
    const [adSuggestions, setAdSuggestions] = useState([]);
    const [isSearchingAD, setIsSearchingAD] = useState(false);
    const [showAdSuggestions, setShowAdSuggestions] = useState(false);
    const adSearchRef = useRef(null);
    const mailInputRef = useRef(null);
    const [regenPopoverIndex, setRegenPopoverIndex] = useState(null);
    const [regenMode, setRegenMode] = useState("same");
    const [regenModelKey, setRegenModelKey] = useState("");
    const [regenBusy, setRegenBusy] = useState(false);


    // ✅ Image system
    const [loadedImages, setLoadedImages] = useState(new Set());
    const imageRefs = useRef({});

    const messagePadding = isMobile ? "0.75rem" : isTablet ? "1rem" : "1.5rem";
    const messageMargin = isMobile ? "1rem" : "1.5rem";
    const messageBubblePadding = isMobile ? "0.75rem 1rem" : "1rem 1.25rem";
    const maxMessageWidth = isMobile ? "90%" : isTablet ? "90%" : "90%";
    const fontSize = isMobile ? "0.875rem" : "0.9375rem";
    const iconSize = isMobile ? "1rem" : "1rem";
    const buttonSize = isMobile ? "1.5rem" : "1.75rem";
    const editMinHeight = isMobile ? "6rem" : "7.5rem";
    const editMaxHeight = isMobile ? "12rem" : "18.75rem";

    // ✅ Action icon styles
    const actionIconStyle = {
      width: "20px",
      height: "20px",
      display: "block",
      filter: isDarkTheme ? "invert(1) brightness(0.95)" : "brightness(0.5)",
      opacity: 1,
    };

    const actionIconWrapper = {
      minWidth: isMobile ? "2.75rem" : "auto",
      minHeight: isMobile ? "2.75rem" : "auto",
      padding: isMobile ? "0.625rem" : "0.25rem",
      display: "flex",
      alignItems: "center",
      justifyContent: "center",
    };

    const getModelKey = (model) => {
      const key = model?.model_id ?? model?.id;
      return key == null ? "" : String(key);
    };

    const closeRegeneratePopover = useCallback(() => {
      if (regenBusy) return;
      setRegenPopoverIndex(null);
      setRegenMode("same");
      setRegenModelKey("");
    }, [regenBusy]);

    const submitRegenerate = useCallback(async (messageIndex) => {
      if (!handleRegenerate || regenBusy) return;
      setRegenBusy(true);
      try {
        const ok = await handleRegenerate(messageIndex, {
          mode: regenMode,
          modelKey: regenModelKey,
        });
        if (ok !== false) {
          closeRegeneratePopover();
        }
      } finally {
        setRegenBusy(false);
      }
    }, [handleRegenerate, regenBusy, regenMode, regenModelKey, closeRegeneratePopover]);

    // ✅ Helper: extract image_id
    const getImageId = (message) => {
      return (
        message?.image_id ||
        message?.imageMetadata?.image_id ||
        message?.image_metadata?.image_id ||
        null
      );
    };

    const formatMessageTimestamp = (value) => {
      if (!value) return null;
      const ts = new Date(value);
      if (Number.isNaN(ts.getTime())) return null;

      return ts.toLocaleTimeString("en-US", {
        hour: "2-digit",
        minute: "2-digit",
        hour12: true,
      });
    };

    const formatDateSeparator = (value) => {
      if (!value) return null;
      const ts = new Date(value);
      if (Number.isNaN(ts.getTime())) return null;

      const now = new Date();
      const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      const yesterday = new Date(today.getTime() - 86400000);
      const msgDay = new Date(ts.getFullYear(), ts.getMonth(), ts.getDate());

      if (msgDay.getTime() === today.getTime()) return "Today";
      if (msgDay.getTime() === yesterday.getTime()) return "Yesterday";
      return ts.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", year: ts.getFullYear() !== now.getFullYear() ? "numeric" : undefined });
    };

    const msgDateKey = (value) => {
      if (!value) return null;
      const ts = new Date(value);
      if (Number.isNaN(ts.getTime())) return null;
      return `${ts.getFullYear()}-${ts.getMonth()}-${ts.getDate()}`;
    };

    // ✅ Helper: fetch image via proxy
    const fetchImageAsBlob = async (imageUrl, message) => {
      const fullUrl = imageUrl.startsWith("/")
        ? `${baseUrl}${imageUrl}`
        : imageUrl;
      let res = await fetch(fullUrl, {
        cache: "no-store",
        credentials: "include",
      });

      if (!res.ok) {
        throw new Error(`Fetch failed: ${res.status}`);
      }

      const blob = await res.blob();
      const mimeType = blob.type?.startsWith("image/")
        ? blob.type
        : "image/png";
      const imageBlob =
        blob.type === mimeType
          ? blob
          : new Blob([await blob.arrayBuffer()], { type: mimeType });

      return imageBlob;
    };

    // ✅ Helper: Extract blob from rendered <img>
    const getBlobFromImage = (imgElement) => {
      return new Promise((resolve, reject) => {
        if (!imgElement) return reject(new Error("No image element"));

        try {
          const canvas = document.createElement("canvas");
          canvas.width = imgElement.naturalWidth;
          canvas.height = imgElement.naturalHeight;
          const ctx = canvas.getContext("2d");
          ctx.drawImage(imgElement, 0, 0);
          canvas.toBlob((blob) => {
            if (blob) resolve(blob);
            else reject(new Error("Canvas toBlob failed"));
          }, "image/png");
        } catch (err) {
          reject(err);
        }
      });
    };

    // ✅ Advanced handleCopy (supports both text and images)
    const handleCopy = async (text, index, image, message) => {
      try {
        if (image) {
          const imageKey = getImageId(message) || index;
          const imgEl = imageRefs.current[imageKey];
          let blob;

          if (
            imgEl &&
            imgEl.complete &&
            imgEl.naturalWidth > 0 &&
            loadedImages.has(imageKey)
          ) {
            try {
              blob = await getBlobFromImage(imgEl);
            } catch (err) {
              console.warn(
                "Canvas extraction failed, falling back to fetch:",
                err,
              );
              blob = await fetchImageAsBlob(image, message);
            }
          } else {
            blob = await fetchImageAsBlob(image, message);
          }

          try {
            await navigator.clipboard.write([
              new ClipboardItem({ [blob.type]: blob }),
            ]);
          } catch (clipboardErr) {
            console.error("Clipboard write failed:", clipboardErr);
          }
        } else if (text) {
          await navigator.clipboard.writeText(text);
        }

        setCopiedMessageIndex(index);
        setTimeout(() => setCopiedMessageIndex(null), 2000);
        onChatActivity?.();
      } catch (err) {
        console.error("Copy failed:", err);
      }
    };

    const openSendMailDialog = useCallback((selectedMessage) => {
      setMailTarget({
        messageId: selectedMessage?.messageId || null,
        messageText: selectedMessage?.messageText || "",
        hasDiagram: Boolean(selectedMessage?.hasDiagram),
      });
      setMailRecipient("");
      setAdSuggestions([]);
      setShowAdSuggestions(false);
      setMailDialogOpen(true);
    }, []);

    const closeSendMailDialog = useCallback(() => {
      if (mailSubmitting) return;
      setMailDialogOpen(false);
      setMailRecipient("");
      setAdSuggestions([]);
      setShowAdSuggestions(false);
      if (adSearchRef.current) clearTimeout(adSearchRef.current);
      setMailTarget({ messageId: null, messageText: "", hasDiagram: false });
    }, [mailSubmitting]);

    const handleMailInputChange = useCallback((e) => {
      const val = e.target.value;
      setMailRecipient(val);

      if (adSearchRef.current) clearTimeout(adSearchRef.current);

      const trimmed = val.trim();
      // Always search the complete term. Searching only the part after "@"
      // makes `name@he` match unrelated Hexaware addresses.
      const query = trimmed.length >= 2 && !trimmed.includes(" ") ? trimmed : "";

      if (query.length >= 2) {
        setShowAdSuggestions(true);
        setIsSearchingAD(true);
        adSearchRef.current = setTimeout(async () => {
          try {
            const results = await searchDirectoryUsers(query);
            setAdSuggestions(results || []);
          } catch (err) {
            console.error("AD search error:", err);
            setAdSuggestions([]);
          } finally {
            setIsSearchingAD(false);
          }
        }, 300);
      } else {
        setShowAdSuggestions(false);
        setAdSuggestions([]);
        setIsSearchingAD(false);
      }
    }, []);

    const handleSelectAdSuggestion = useCallback((userObj) => {
      setMailRecipient(userObj.email);
      setShowAdSuggestions(false);
      setAdSuggestions([]);
      if (adSearchRef.current) clearTimeout(adSearchRef.current);
      setTimeout(() => mailInputRef.current?.focus(), 0);
    }, []);

    const submitSendMail = useCallback(async () => {
      // Synchronous ref guard prevents double-submission even before React
      // re-renders with the updated mailSubmitting state.
      if (mailInFlight.current) return;
      mailInFlight.current = true;

      const recipient = mailRecipient.trim().toLowerCase();
      if (!recipient || !/^\S+@\S+\.\S+$/.test(recipient)) {
        antdMessage.error("Enter a valid organization email address.");
        mailInFlight.current = false;
        return;
      }
      if (!conversationId) {
        antdMessage.error("Missing conversation reference.");
        mailInFlight.current = false;
        return;
      }

      setMailSubmitting(true);
      try {
        await sendChatMessageMail({
          conversationId,
          messageId: mailTarget.messageId,
          recipientEmail: recipient,
          customText: mailTarget.messageText,
          messages,
        });
        antdMessage.success("Mail sent successfully.");
        setMailDialogOpen(false);
        setMailRecipient("");
        setMailTarget({ messageId: null, messageText: "" });
      } catch (error) {
        const detail = error?.response?.data?.detail || error?.message || "Failed to send mail.";
        antdMessage.error(detail);
      } finally {
        setMailSubmitting(false);
        mailInFlight.current = false;
      }
    }, [conversationId, mailRecipient, mailTarget]);

    // ✅ Download image handler
    const handleDownloadImage = async (imageSrc, index, message) => {
      if (!imageSrc) return;

      try {
        const imageKey = getImageId(message) || index;
        const imgEl = imageRefs.current[imageKey];
        let blob;

        if (
          imgEl &&
          imgEl.complete &&
          imgEl.naturalWidth > 0 &&
          loadedImages.has(imageKey)
        ) {
          try {
            blob = await getBlobFromImage(imgEl);
          } catch (err) {
            console.warn(
              "Canvas extraction failed, falling back to fetch:",
              err,
            );
            blob = await fetchImageAsBlob(imageSrc, message);
          }
        } else {
          blob = await fetchImageAsBlob(imageSrc, message);
        }

        const now = new Date();
        const dateStr = now.toLocaleDateString("en-US", {
          month: "short",
          day: "2-digit",
          year: "numeric",
        });

        const timeStr = now
          .toLocaleTimeString("en-US", {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            hour12: true,
          })
          .replace(/:/g, "_");

        const filename = `Tensai Image ${dateStr}, ${timeStr}.png`;

        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);

        onChatActivity?.();
      } catch (err) {
        console.error("Download failed:", err);
      }
    };

    const isLastAssistantMessage = (index) => {
      const lastAssistantIndex = messages
        .slice()
        .reverse()
        .findIndex((msg) => msg.role === "assistant");
      return messages.length - 1 - lastAssistantIndex === index;
    };

    const hasFollowingAssistantInTurn = (index) => {
      for (let i = index + 1; i < messages.length; i++) {
        const next = messages[i];
        if (next.role === "user") break;
        if (next.role === "assistant") {
          return true;
        }
      }
      return false;
    };

    const startEdit = useCallback(
      (index, text) => {
        setEditText(text);
        handleEdit(index);
        onChatActivity?.();
      },
      [handleEdit, onChatActivity],
    );

    const saveEdit = useCallback(() => {
      const trimmed = editText.trim();
      if (!trimmed) return;
      const originalText = (messages[editingMessageIndex]?.text || "").trim();
      if (trimmed === originalText) return;
      handleEditSave(trimmed);
      setEditText("");
    }, [editText, handleEditSave, editingMessageIndex, messages]);

    const cancelEditLocal = useCallback(() => {
      if (editingMessageIndex !== null && messages[editingMessageIndex]) {
        const originalText = messages[editingMessageIndex].text;
        setEditText(originalText);
      }
      cancelEdit();
    }, [editingMessageIndex, messages, cancelEdit]);

    // Debounced scroll handler
    const throttle = (func, delay) => {
      let lastCall = 0;
      return (...args) => {
        const now = Date.now();
        if (now - lastCall >= delay) {
          lastCall = now;
          func(...args);
        }
      };
    };

    const onScroll = useCallback(
      throttle(() => {
        if (!messagesContainerRef?.current) return;

        const container = messagesContainerRef.current;
        const { scrollTop, scrollHeight, clientHeight } = container;
        const distanceFromBottom = scrollHeight - scrollTop - clientHeight;
        const isAtBottom = distanceFromBottom < 100;
        handleUserScroll?.(isAtBottom);
      }, 50),
      [handleUserScroll, messagesContainerRef],
    );

    useEffect(() => {
      const container = messagesContainerRef?.current;
      if (!container) return;

      container.addEventListener("scroll", onScroll, { passive: true });

      return () => {
        container.removeEventListener("scroll", onScroll);
      };
    }, [onScroll, messagesContainerRef]);

    useEffect(() => {
      if (!thinkingSteps || !messagesEndRef?.current) return;

      // Only prevent auto-scroll if the CURRENT (last) message is an MCP App.
      // If we check the whole history (some), auto-scroll breaks permanently for the rest of the chat.
      const lastMessage = messages[messages.length - 1];
      if (lastMessage?.type === "ui") return;

      messagesEndRef.current.scrollIntoView({
        behavior: "smooth",
        block: "end",
      });
    }, [thinkingSteps, messagesEndRef, messages]);

    return (
      <div
        ref={messagesContainerRef}
        className="flex-1 messages-fade-in"
        style={{
          backgroundColor: isDarkTheme ? "#0a0a0a" : "#ffffff",
          overflowY: "auto",
          scrollbarWidth: "none",
          msOverflowStyle: "none",
          padding: messagePadding,
        }}
      >
        {(() => {
          let lastDateKey = null;
          return messages.map((message, index) => {
            const messageNodeId = message?.id || `local-user-${index}`;
            const messageAnchorId = `chat-message-${messageNodeId}`;
            // ✅ Handle images from either content or image field
            const finalImage =
              message.type === "image" ? message.content || message.image : null;

            const processedText =
              message.text || (message.type === "text" ? message.content : "");
            const messageTimestamp = formatMessageTimestamp(message?.modified_at);

            if (!processedText && !finalImage && message.type !== "document" && message.type !== "ui" && message.type !== "chart")
              return null;

            const thisDateKey = msgDateKey(message?.modified_at);
            const showDateSeparator = thisDateKey && thisDateKey !== lastDateKey;
            if (thisDateKey) lastDateKey = thisDateKey;
            const dateSeparatorLabel = showDateSeparator ? formatDateSeparator(message?.modified_at) : null;

            const isEditing = editingMessageIndex === index;
            const lastUserIndex = (() => {
              let idx = -1;
              for (let i = messages.length - 1; i >= 0; i--) {
                if (messages[i].role === "user") {
                  idx = i;
                  break;
                }
              }
              return idx;
            })();

            return (
              <div key={message?.id || index}>
                {dateSeparatorLabel && (
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      gap: "0.75rem",
                      margin: `${isMobile ? "1rem" : "1.25rem"} 0 ${isMobile ? "0.75rem" : "1rem"}`,
                    }}
                  >
                    <div style={{ flex: 1, height: "1px", backgroundColor: isDarkTheme ? "#2a2a2a" : "#e5e7eb" }} />
                    <span
                      style={{
                        fontSize: "0.7rem",
                        fontWeight: 500,
                        color: isDarkTheme ? "#9ca3af" : "#6b7280",
                        whiteSpace: "nowrap",
                        letterSpacing: "0.02em",
                      }}
                    >
                      {dateSeparatorLabel}
                    </span>
                    <div style={{ flex: 1, height: "1px", backgroundColor: isDarkTheme ? "#2a2a2a" : "#e5e7eb" }} />
                  </div>
                )}
                <div
                  id={messageAnchorId}
                  data-message-id={messageNodeId}
                  className="message-appear"
                  style={{
                    animationDelay: `${index * 0.05}s`,
                    marginBottom: messageMargin,
                  }}
                >
                  {/* ── Full-width render for PPT/XLSX document blocks ── */}
                  {message.type === "document" && message.documentMeta &&
                    (message.documentMeta.format === "pptx" || message.documentMeta.format === "xlsx" || message.documentMeta.format === "xls") ? (
                    <div style={{
                      display: "inline-block",
                      maxWidth: "580px",
                      width: message.documentMeta.format === "pptx" ? "100%" : "auto",
                    }}>
                      <ThoughtPanel
                        message={message}
                        index={index}
                        messages={messages}
                        isDarkTheme={isDarkTheme}
                        isMobile={isMobile}
                        expandedThoughts={expandedThoughts}
                        setExpandedThoughts={setExpandedThoughts}
                      />
                      <DocumentInlineBlock
                        meta={message.documentMeta}
                        isDarkTheme={isDarkTheme}
                        isMobile={isMobile}
                        onSendMail={() => {
                          openSendMailDialog({
                            messageId: message.id,
                            messageText: message.documentMeta?.title || message.documentMeta?.filename || "Generated Document",
                            hasDiagram: false,
                          });
                          onChatActivity?.();
                        }}
                        onRegenerate={
                          isLastAssistantMessage(index) &&
                            !isStreaming &&
                            conversationStatus.isContinuable
                            ? () => {
                              handleRegenerate(index);
                              onChatActivity?.();
                            }
                            : null
                        }
                      />
                    </div>
                  ) : (
                    <div>
                      {message.role === "user" &&
                        message.attached_files &&
                        message.attached_files.length > 0 && (
                          <AttachedFilesRow
                            files={message.attached_files}
                            isDarkTheme={isDarkTheme}
                          />
                        )}
                      <Flex
                        justify={message.role === "user" ? "flex-end" : "flex-start"}
                      >
                        {message.role === "user" &&
                          index === lastUserIndex &&
                          !isEditing &&
                          !isStreaming &&
                          conversationStatus.isContinuable && (
                            <img
                              src={ChatImages.EditIcon}
                              alt="Edit"
                              className={`cursor-pointer hover:opacity-70 transition-opacity edit-icon-${index}`}
                              style={{
                                width: isMobile ? "1.3rem" : "1.3rem",
                                height: isMobile ? "1.3rem" : "1.3rem",
                                padding: isMobile ? "0.125rem" : "0.1875rem",
                                alignSelf: "center",
                                filter: isDarkTheme
                                  ? "invert(1) brightness(0.9)"
                                  : "none",
                                opacity: isMobile || isTablet ? 0.7 : 1,
                              }}
                              title="Edit Message"
                              onClick={() => startEdit(index, processedText)}
                            />
                          )}
                        {isEditing ? (
                          <div
                            style={{
                              width: isMobile ? "100%" : "90%",
                              maxWidth: maxMessageWidth,
                              minWidth: isMobile || isTablet ? "auto" : "31.25rem",
                              display: "flex",
                              flexDirection: "column",
                              gap: isMobile ? "0.5rem" : "0.75rem",
                            }}
                          >
                            <textarea
                              value={editText}
                              onChange={(e) => setEditText(e.target.value)}
                              className="resize-none focus:outline-none"
                              style={{
                                width: "100%",
                                padding: isMobile ? "0.75rem" : "1rem",
                                borderRadius: isMobile ? "0.5rem" : "0.75rem",
                                border: `${isMobile ? "0.09375rem" : "0.125rem"} solid ${isDarkTheme ? "#ffffff" : "#000000"}`,
                                backgroundColor: isDarkTheme ? "#0a0a0a" : "#ffffff",
                                color: isDarkTheme ? "#ffffff" : "#000000",
                                minHeight: editMinHeight,
                                maxHeight: editMaxHeight,
                                fontFamily: "inherit",
                                fontSize: fontSize,
                                lineHeight: "1.6",
                                boxShadow: isDarkTheme
                                  ? "0 0.25rem 0.5rem rgba(255, 255, 255, 0.1)"
                                  : "0 0.25rem 0.5rem rgba(0, 0, 0, 0.1)",
                              }}
                              autoFocus
                              onKeyDown={(e) => {
                                if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                                  e.preventDefault();
                                  saveEdit();
                                } else if (e.key === "Escape") {
                                  e.preventDefault();
                                  cancelEditLocal();
                                }
                              }}
                            />
                            <div
                              style={{
                                display: "flex",
                                alignItems: "center",
                                justifyContent: "flex-end",
                                flexDirection: isMobile ? "column" : "row",
                                gap: isMobile ? "0.5rem" : "0",
                              }}
                            >
                              <div
                                style={{
                                  display: "flex",
                                  gap: isMobile ? "0.375rem" : "0.5rem",
                                  width: isMobile ? "100%" : "auto",
                                }}
                              >
                                <button
                                  onClick={cancelEditLocal}
                                  className="hover:opacity-80 transition-all"
                                  style={{
                                    color: isDarkTheme ? "#ffffff" : "#374151",
                                    fontSize: isMobile ? "1rem" : "1.5rem",
                                    display: "flex",
                                    alignItems: "center",
                                    gap: "0.375rem",
                                    cursor: "pointer",
                                    fontWeight: "500",
                                    flex: isMobile ? 1 : "none",
                                    justifyContent: "center",
                                    minHeight: isMobile ? "2.75rem" : "auto",
                                  }}
                                  title="Cancel (Esc)"
                                >
                                  <img
                                    src={ChatImages.Close}
                                    alt="Cancel"
                                    style={{
                                      width: buttonSize,
                                      height: buttonSize,
                                      filter: isDarkTheme
                                        ? "invert(1) brightness(0.9)"
                                        : "brightness(0.4)",
                                    }}
                                  />
                                </button>
                                <button
                                  onClick={saveEdit}
                                  disabled={
                                    !editText.trim() ||
                                    editText.trim() ===
                                    (messages[index]?.text || "").trim()
                                  }
                                  className="hover:opacity-90 transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                                  style={{
                                    color: isDarkTheme ? "#ffffff" : "#374151",
                                    fontSize: isMobile ? "1rem" : "1.5rem",
                                    display: "flex",
                                    alignItems: "center",
                                    gap: "0.375rem",
                                    cursor: "pointer",
                                    fontWeight: "500",
                                    flex: isMobile ? 1 : "none",
                                    justifyContent: "center",
                                    minHeight: isMobile ? "2.75rem" : "auto",
                                  }}
                                  title="Save (Ctrl+Enter)"
                                >
                                  <img
                                    src={ChatImages.Tick1}
                                    alt="Save"
                                    style={{
                                      width: buttonSize,
                                      height: buttonSize,
                                      filter: isDarkTheme
                                        ? "invert(1) brightness(0.9)"
                                        : "brightness(0.4)",
                                    }}
                                  />
                                </button>
                              </div>
                            </div>
                          </div>
                        ) : (
                          <div
                            style={{
                              maxWidth: maxMessageWidth,
                              // width: "fit-content",
                              // minWidth: isMobile ? "0" : "160px",
                              // ✅ REMOVED: display: "flex" and flexDirection: "column"
                              padding:
                                message.role === "assistant" || message.type === "ui"
                                  ? 0
                                  : messageBubblePadding,
                              borderRadius:
                                message.role === "assistant" || message.type === "ui"
                                  ? 0
                                  : (isMobile ? "0.5rem" : "0.75rem"),
                              backgroundColor:
                                message.role === "assistant" || message.type === "ui"
                                  ? "transparent"
                                  : isDarkTheme
                                    ? "#262626"
                                    : "#e5e7eb",
                              color: isDarkTheme ? "#ffffff" : "#000000",
                              border: "none",
                              boxShadow: "none",
                              transition: "all 0.2s ease",
                              fontSize: fontSize,
                              width: message.type === "ui" ? "100%" : undefined,
                            }}
                          >
                            <div
                              className="leading-relaxed font-normal"
                              style={{ color: isDarkTheme ? "#ffffff" : "#000000" }}
                            >
                              {message.role === "user" ? (
                                <div
                                  style={{
                                    whiteSpace: "pre-wrap",
                                    overflowWrap: "break-word",
                                    wordBreak: "break-word",
                                  }}
                                >
                                  {processedText}
                                </div>
                              ) : (
                                <>
                                  <ThoughtPanel
                                    message={message}
                                    index={index}
                                    messages={messages}
                                    isDarkTheme={isDarkTheme}
                                    isMobile={isMobile}
                                    expandedThoughts={expandedThoughts}
                                    setExpandedThoughts={setExpandedThoughts}
                                  />
                                  {processedText && (() => {
                                    const parsedRca = isQualityRcaAgent && message.role === "assistant" ? parseRcaResponse(processedText) : null;
                                    let displayText = parsedRca && !parsedRca.isConcluded
                                      ? cleanRcaText(processedText)
                                      : processedText;

                                    if (displayText && displayText.includes("<invoke")) {
                                      displayText = displayText.replace(/<invoke[\s\S]*?<\/invoke>/gi, "").replace(/<invoke[\s\S]*?$/gi, "").trim();
                                    }

                                    if (!displayText) return null;

                                    return (
                                      <MarkdownRenderer
                                        isDark={isDarkTheme}
                                        fontSize={fontSize}
                                        isStreaming={
                                          isStreaming && index === messages.length - 1
                                        }
                                      >
                                        {displayText}
                                      </MarkdownRenderer>
                                    );
                                  })()}

                                  {/* ✅ Root Cause Analysis Custom MCQ & Confidence UI */}
                                  {isQualityRcaAgent && message.role === "assistant" && processedText && (() => {
                                    const parsedRca = parseRcaResponse(processedText);
                                    if (!parsedRca) return null;
                                    const isLatestAssistant = isLastAssistantMessage(index);
                                    return (
                                      <RcaMcqCard
                                        key={`rca-${message.id || index}`}
                                        parsedRca={parsedRca}
                                        isDarkTheme={isDarkTheme}
                                        isStreaming={isStreaming && index === messages.length - 1}
                                        isLatestMessage={isLatestAssistant}
                                        onSubmitOption={(answerText) => {
                                          if (handleSend) {
                                            handleSend(answerText);
                                          }
                                        }}
                                      />
                                    );
                                  })()}

                                  {/* ✅ MCP App (Excalidraw etc.) — rendered as iframe */}
                                  {message.type === "ui" && (
                                    <McpAppIframe
                                      key={message.id || index}
                                      message={message}
                                      isDarkTheme={isDarkTheme}
                                      isStreaming={isStreaming && index === messages.length - 1}
                                      onSendMail={() => {
                                        openSendMailDialog({
                                          messageId: message.id,
                                          messageText: message.text || message.message || "Excalidraw Diagram",
                                          hasDiagram: true,
                                        });
                                        onChatActivity?.();
                                      }}
                                      onRegenerate={
                                        isLastAssistantMessage(index) &&
                                          !isStreaming &&
                                          conversationStatus.isContinuable
                                          ? () => {
                                            handleRegenerate(index);
                                            onChatActivity?.();
                                          }
                                          : null
                                      }
                                    />
                                  )}

                                  {/* ✅ Interactive Chart — fixed viewport, scrollable when zoomed */}
                                  {message.type === "chart" && message.html && (() => {
                                    const chartId = message.id || index;
                                    const BASE_W = 480;
                                    const BASE_H = 360;
                                    const STEP = 0.25;
                                    const handleChartDownload = () => {
                                      const iframe = document.querySelector(`iframe[data-chart-id="${chartId}"]`);
                                      if (iframe) iframe.contentWindow.postMessage({ method: "tensai:downloadChart" }, "*");
                                    };
                                    const handleZoom = (dir) => {
                                      const iframe = document.querySelector(`iframe[data-chart-id="${chartId}"]`);
                                      if (!iframe) return;
                                      const curScale = parseFloat(iframe.dataset.scale || "1");
                                      const next = dir === "in" ? Math.min(curScale + STEP, 3) : Math.max(curScale - STEP, 0.5);
                                      iframe.dataset.scale = String(next);
                                      iframe.style.width = `${BASE_W * next}px`;
                                      iframe.style.height = `${BASE_H * next}px`;
                                    };
                                    const btnStyle = {
                                      width: "26px",
                                      height: "26px",
                                      background: isDarkTheme ? "rgba(30,30,30,0.92)" : "rgba(255,255,255,0.92)",
                                      border: `1px solid ${isDarkTheme ? "#444" : "#ddd"}`,
                                      borderRadius: "6px",
                                      cursor: "pointer",
                                      fontSize: "1rem",
                                      lineHeight: "1",
                                      color: isDarkTheme ? "#ccc" : "#444",
                                      display: "flex",
                                      alignItems: "center",
                                      justifyContent: "center",
                                      boxShadow: "0 1px 3px rgba(0,0,0,0.15)",
                                    };
                                    return (
                                      <div style={{ position: "relative", display: "inline-block" }}>
                                        {/* Fixed-size scrollable viewport */}
                                        <div style={{
                                          width: `${BASE_W}px`,
                                          height: `${BASE_H}px`,
                                          borderRadius: "12px",
                                          border: `1px solid ${isDarkTheme ? "#333" : "#e5e7eb"}`,
                                          overflow: "auto",
                                          background: isDarkTheme ? "#1a1a1a" : "#fff",
                                          boxShadow: isDarkTheme ? "none" : "0 1px 4px rgba(0,0,0,0.08)",
                                          scrollbarWidth: "thin",
                                        }}>
                                          <iframe
                                            data-chart-id={chartId}
                                            data-scale="1"
                                            srcDoc={message.html}
                                            sandbox="allow-scripts allow-same-origin"
                                            style={{
                                              width: `${BASE_W}px`,
                                              height: `${BASE_H}px`,
                                              border: "none",
                                              display: "block",
                                              flexShrink: 0,
                                            }}
                                            title={message.chartTitle || "Chart"}
                                          />
                                        </div>
                                        {/* Controls float above top-right corner */}
                                        <div style={{
                                          position: "absolute",
                                          top: "8px",
                                          right: "8px",
                                          display: "flex",
                                          flexDirection: "column",
                                          gap: "4px",
                                          zIndex: 10,
                                        }}>
                                          <button onClick={() => handleZoom("in")} title="Zoom in" style={btnStyle}>+</button>
                                          <button onClick={() => handleZoom("out")} title="Zoom out" style={btnStyle}>−</button>
                                          <button onClick={handleChartDownload} title="Download as PNG" style={btnStyle}>
                                            <IconDownload />
                                          </button>
                                        </div>
                                      </div>
                                    );
                                  })()}

                                  {/* ✅ Document download card */}
                                  {message.type === "document" &&
                                    message.documentMeta && (
                                      <DocumentInlineBlock
                                        meta={message.documentMeta}
                                        isDarkTheme={isDarkTheme}
                                        isMobile={isMobile}
                                        onSendMail={() => {
                                          openSendMailDialog({
                                            messageId: message.id,
                                            messageText: message.documentMeta?.title || message.documentMeta?.filename || "Generated Document",
                                            hasDiagram: false,
                                          });
                                          onChatActivity?.();
                                        }}
                                        onRegenerate={
                                          isLastAssistantMessage(index) &&
                                            !isStreaming &&
                                            conversationStatus.isContinuable
                                            ? () => {
                                              handleRegenerate(index);
                                              onChatActivity?.();
                                            }
                                            : null
                                        }
                                      />
                                    )}

                                  {/* ✅ Image rendering */}
                                  {finalImage && (
                                    <div
                                      style={{
                                        position: "relative",
                                        width: isMobile ? "300px" : "420px",
                                        maxWidth: "100%",
                                        aspectRatio: "1 / 1",
                                        borderRadius: isMobile ? "0.5rem" : "0.75rem",
                                        overflow: "hidden",
                                        marginTop: processedText ? "1rem" : "0.5rem",
                                        marginBottom: "0.5rem",
                                        boxShadow: "0 4px 15px rgba(0,0,0,0.1)",
                                        border: isDarkTheme
                                          ? "1px solid #333"
                                          : "1px solid #eee",
                                      }}
                                    >
                                      {(() => {
                                        const displayUrl = finalImage.startsWith("/")
                                          ? `${baseUrl}${finalImage}`
                                          : finalImage;
                                        const imageKey = getImageId(message) || index;
                                        const isLoaded = loadedImages.has(imageKey);

                                        return (
                                          <>
                                            {!isLoaded && (
                                              <div
                                                className="history-image-skeleton"
                                                style={{
                                                  position: "absolute",
                                                  inset: 0,
                                                }}
                                              />
                                            )}
                                            <img
                                              ref={(el) =>
                                                (imageRefs.current[imageKey] = el)
                                              }
                                              src={displayUrl}
                                              crossOrigin="anonymous"
                                              alt="Generated"
                                              onLoad={() =>
                                                setLoadedImages((prev) => {
                                                  const next = new Set(prev);
                                                  next.add(imageKey);
                                                  return next;
                                                })
                                              }
                                              className={`${message._justRevealed && isLoaded
                                                ? "generated-image-reveal"
                                                : isLoaded
                                                  ? "image-fade-in"
                                                  : ""
                                                }`}
                                              style={{
                                                width: "100%",
                                                height: "100%",
                                                objectFit: "cover",
                                                opacity: isLoaded ? 1 : 0,
                                                transition: "opacity 0.3s ease",
                                                display: "block",
                                              }}
                                            />
                                          </>
                                        );
                                      })()}
                                    </div>
                                  )}
                                </>
                              )}
                            </div>

                            {message.role === "assistant" && Array.isArray(message.used_memories) && message.used_memories.length > 0 && (
                              <details
                                style={{
                                  marginTop: "0.45rem",
                                  fontSize: "0.72rem",
                                  color: isDarkTheme ? "#9ca3af" : "#6b7280",
                                }}
                              >
                                <summary style={{ cursor: "pointer", userSelect: "none" }}>
                                  Used {message.used_memories.length} memor{message.used_memories.length === 1 ? "y" : "ies"}
                                </summary>
                                <div style={{ marginTop: "0.35rem", display: "flex", flexDirection: "column", gap: "0.25rem" }}>
                                  {message.used_memories.map((memory, memoryIndex) => (
                                    <div
                                      key={memory.id || memoryIndex}
                                      style={{
                                        borderLeft: `2px solid ${isDarkTheme ? "#404040" : "#d1d5db"}`,
                                        paddingLeft: "0.5rem",
                                      }}
                                    >
                                      <span style={{ opacity: 0.8 }}>[{memory.category || "fact"}]</span> {memory.text}
                                    </div>
                                  ))}
                                </div>
                              </details>
                            )}

                            {message.type !== "ui" && message.type !== "document" && messageTimestamp && (message.role === "user" || !hasFollowingAssistantInTurn(index)) && (
                              <div
                                style={{
                                  marginTop: "0.35rem",
                                  fontSize: "0.7rem",
                                  lineHeight: 1,
                                  color: isDarkTheme ? "#9ca3af" : "#6b7280",
                                  textAlign: message.role === "user" ? "right" : "left",
                                }}
                              >
                                {message.role === "user" && message.model_name
                                  ? `${message.model_name === "model-router" ? "Auto" : formatModelDisplayName(message.model_name)} · ${messageTimestamp}`
                                  : messageTimestamp}
                              </div>
                            )}

                            {/* ✅ Assistant footer with Copy/Download/Regenerate/Send Mail (hidden while generating) */}
                            {message.role === "assistant" &&
                              message.type !== "ui" &&
                              message.type !== "document" &&
                              !hasFollowingAssistantInTurn(index) &&
                              (!isStreaming || !isLastAssistantMessage(index)) &&
                              (!finalImage ||
                                loadedImages.has(getImageId(message) || index)) && (
                                <div
                                  style={{
                                    marginTop: isMobile ? "0.375rem" : "0.5rem",
                                    display: "flex",
                                    alignItems: "center",
                                    justifyContent: "flex-start",
                                    gap: isMobile ? "0.375rem" : "0.25rem",
                                  }}
                                >
                                  <div
                                    style={{
                                      position: "relative",
                                      ...actionIconWrapper,
                                    }}
                                  >
                                    <img
                                      src={ChatImages.CopyIcon}
                                      alt="Copy"
                                      className="cursor-pointer hover:opacity-70 transition-opacity"
                                      style={actionIconStyle}
                                      title="Copy Message"
                                      onClick={() =>
                                        handleCopy(
                                          processedText || message.chartTitle || "",
                                          index,
                                          finalImage,
                                          message,
                                        )
                                      }
                                    />
                                    {copiedMessageIndex === index && (
                                      <span
                                        style={{
                                          position: "absolute",
                                          left: isMobile ? "2.5rem" : "1.75rem",
                                          top: isMobile ? "0.5rem" : "-0.25rem",
                                          backgroundColor: isDarkTheme
                                            ? "#262626"
                                            : "#e5e7eb",
                                          color: isDarkTheme ? "#ffffff" : "#000000",
                                          padding: isMobile
                                            ? "0.375rem 0.625rem"
                                            : "0.25rem 0.5rem",
                                          borderRadius: "0.375rem",
                                          fontSize: isMobile ? "0.6875rem" : "0.75rem",
                                          whiteSpace: "nowrap",
                                          boxShadow:
                                            "0 0.25rem 0.5rem rgba(0, 0, 0, 0.1)",
                                          zIndex: 10,
                                        }}
                                      >
                                        Copied!
                                      </span>
                                    )}
                                  </div>
                                  {finalImage && (
                                    <div style={actionIconWrapper}>
                                      <img
                                        src={ChatImages.DownloadIcon}
                                        alt="Download"
                                        className="cursor-pointer hover:opacity-70 transition-opacity"
                                        style={actionIconStyle}
                                        title="Download Image"
                                        onClick={() =>
                                          handleDownloadImage(
                                            finalImage,
                                            index,
                                            message,
                                          )
                                        }
                                      />
                                    </div>
                                  )}
                                  {/* Mail button — visible for assistant messages when response complete */}
                                  <div style={actionIconWrapper}>
                                    <img
                                      src={ChatImages.MailIcon}
                                      alt="Send Mail"
                                      className="cursor-pointer hover:opacity-70 transition-opacity"
                                      style={actionIconStyle}
                                      title="Send Mail"
                                      onClick={() => {
                                        let txt = processedText || message.message || "";
                                        if (!txt || message.type === "chart") {
                                          let textMsg = "";
                                          for (let i = index; i >= 0; i--) {
                                            if (messages[i]?.role === "user") break;
                                            if (
                                              messages[i]?.role === "assistant" &&
                                              (!messages[i].type || messages[i].type === "text") &&
                                              (messages[i].text || messages[i].content)
                                            ) {
                                              textMsg = messages[i].text || messages[i].content;
                                              break;
                                            }
                                          }
                                          if (textMsg) {
                                            txt = message.chartTitle ? `${textMsg}\n\n### ${message.chartTitle}` : textMsg;
                                          } else if (message.chartTitle) {
                                            txt = message.chartTitle;
                                          }
                                        }
                                        const isDiagram = Boolean(
                                          message._excalidrawElements ||
                                          message.excalidraw_elements ||
                                          message._chartCards ||
                                          message.generated_charts ||
                                          message.type === "ui" ||
                                          message.type === "chart" ||
                                          txt.includes("```mermaid") ||
                                          txt.toLowerCase().includes("excalidraw")
                                        );
                                        openSendMailDialog({
                                          messageId: message.id,
                                          messageText: txt,
                                          hasDiagram: isDiagram,
                                        });
                                        onChatActivity?.();
                                      }}
                                    />
                                  </div>
                                  {isLastAssistantMessage(index) &&
                                    !isStreaming &&
                                    conversationStatus.isContinuable && (
                                      <div style={actionIconWrapper}>
                                        <Popover
                                          trigger="click"
                                          placement="topRight"
                                          open={regenPopoverIndex === index}
                                          onOpenChange={(open) => {
                                            if (regenBusy) return;
                                            if (open) {
                                              setRegenPopoverIndex(index);
                                              setRegenMode("same");
                                              setRegenModelKey("");
                                            } else if (regenPopoverIndex === index) {
                                              closeRegeneratePopover();
                                            }
                                          }}
                                          arrow
                                          overlayStyle={{
                                            maxWidth: isMobile ? "290px" : "340px",
                                          }}
                                          content={(
                                            <div style={{ minWidth: isMobile ? "250px" : "300px" }}>
                                              <div
                                                style={{
                                                  fontSize: "0.95rem",
                                                  fontWeight: 600,
                                                  color: isDarkTheme ? "#f3f4f6" : "#111827",
                                                }}
                                              >
                                                Regenerate response?
                                              </div>
                                              <div
                                                style={{
                                                  marginTop: "0.3rem",
                                                  marginBottom: "0.7rem",
                                                  fontSize: "0.78rem",
                                                  color: isDarkTheme ? "#9ca3af" : "#6b7280",
                                                  lineHeight: 1.4,
                                                }}
                                              >
                                                Use the same model or switch to another model before regenerating.
                                              </div>

                                              <Radio.Group
                                                value={regenMode}
                                                onChange={(e) => {
                                                  const nextMode = e.target.value;
                                                  setRegenMode(nextMode);
                                                  if (nextMode === "other") {
                                                    setRegenModelKey("");
                                                  }
                                                }}
                                                disabled={regenBusy || isStreaming}
                                              >
                                                <div style={{ display: "flex", flexDirection: "column", gap: "0.4rem" }}>
                                                  <Radio value="same">
                                                    Use same model{currentModelName ? ` (${currentModelName === "model-router" ? "Auto" : formatModelDisplayName(currentModelName)})` : ""}
                                                  </Radio>
                                                  <Radio value="other">Use another model</Radio>
                                                </div>
                                              </Radio.Group>

                                              {regenMode === "other" && (
                                                <div style={{ marginTop: "0.6rem" }}>
                                                  <Select
                                                    showSearch
                                                    placeholder="Select model"
                                                    value={regenModelKey || undefined}
                                                    onChange={(value) => setRegenModelKey(value)}
                                                    disabled={regenBusy || isStreaming || isModelSwitching || regenerateModelOptions.length === 0}
                                                    optionFilterProp="label"
                                                    options={regenerateModelOptions.map((model) => {
                                                      const modelName =
                                                        model.model_name === "model-router"
                                                          ? "Auto"
                                                          : formatModelDisplayName(model.model_name || model.name);
                                                      return {
                                                        value: getModelKey(model),
                                                        label: modelName,
                                                      };
                                                    })}
                                                  />
                                                  {regenerateModelOptions.length === 0 && (
                                                    <div
                                                      style={{
                                                        marginTop: "0.4rem",
                                                        fontSize: "0.73rem",
                                                        color: isDarkTheme ? "#9ca3af" : "#6b7280",
                                                      }}
                                                    >
                                                      No other models available.
                                                    </div>
                                                  )}
                                                </div>
                                              )}

                                              <div
                                                style={{
                                                  marginTop: "0.75rem",
                                                  display: "flex",
                                                  justifyContent: "flex-end",
                                                  gap: "0.45rem",
                                                }}
                                              >
                                                <button
                                                  type="button"
                                                  onClick={closeRegeneratePopover}
                                                  disabled={regenBusy}
                                                  style={{
                                                    border: `1px solid ${isDarkTheme ? "#4b5563" : "#d1d5db"}`,
                                                    backgroundColor: "transparent",
                                                    color: isDarkTheme ? "#e5e7eb" : "#374151",
                                                    borderRadius: "6px",
                                                    padding: "0.24rem 0.62rem",
                                                    fontSize: "0.82rem",
                                                    cursor: regenBusy ? "not-allowed" : "pointer",
                                                  }}
                                                >
                                                  Cancel
                                                </button>
                                                <button
                                                  type="button"
                                                  onClick={() => submitRegenerate(index)}
                                                  disabled={
                                                    regenBusy ||
                                                    isStreaming ||
                                                    isModelSwitching ||
                                                    (regenMode === "other" && !regenModelKey)
                                                  }
                                                  style={{
                                                    border: "none",
                                                    backgroundColor: isDarkTheme ? "#f3f4f6" : "#111827",
                                                    color: isDarkTheme ? "#111827" : "#ffffff",
                                                    borderRadius: "6px",
                                                    padding: "0.24rem 0.68rem",
                                                    fontSize: "0.82rem",
                                                    fontWeight: 600,
                                                    cursor:
                                                      regenBusy || isStreaming || isModelSwitching
                                                        ? "not-allowed"
                                                        : "pointer",
                                                    opacity:
                                                      regenBusy || isStreaming || isModelSwitching
                                                        ? 0.65
                                                        : 1,
                                                  }}
                                                >
                                                  {regenBusy ? "Regenerating..." : "Regenerate"}
                                                </button>
                                              </div>
                                            </div>
                                          )}
                                        >
                                          <img
                                            src={ChatImages.RegenerateIcon}
                                            alt="Regenerate"
                                            className="cursor-pointer hover:opacity-70 transition-opacity"
                                            style={actionIconStyle}
                                            title="Regenerate Response"
                                            onClick={() => {
                                              onChatActivity?.();
                                            }}
                                          />
                                        </Popover>
                                      </div>
                                    )}
                                </div>
                              )}
                          </div>
                        )}
                      </Flex>
                    </div>
                  )}
                </div>
              </div>
            );
          });
        })()}
        {thinkingSteps && (
          <ThinkingStatus
            title={thinkingSteps.title}
            data={thinkingSteps.data}
            messageSetIndex={thinkingSteps.messageSetIndex}
            isMobile={isMobile}
            isTablet={isTablet}
          />
        )}

        <Modal
          title={
            <span style={{ color: isDarkTheme ? "#f4f4f5" : "#18181b", fontWeight: 600, fontSize: "1rem" }}>
              Send message by email
            </span>
          }
          open={mailDialogOpen}
          onCancel={closeSendMailDialog}
          confirmLoading={mailSubmitting}
          centered
          destroyOnClose
          styles={{
            content: {
              backgroundColor: isDarkTheme ? "#18181b" : "#ffffff",
              color: isDarkTheme ? "#f4f4f5" : "#18181b",
              borderRadius: "12px",
              border: isDarkTheme ? "1px solid #27272a" : "1px solid #e5e7eb",
              boxShadow: isDarkTheme ? "0 20px 25px -5px rgba(0, 0, 0, 0.5)" : "0 20px 25px -5px rgba(0, 0, 0, 0.1)",
            },
            header: {
              backgroundColor: isDarkTheme ? "#18181b" : "#ffffff",
              borderBottom: "none",
              paddingBottom: "8px",
            },
            body: {
              backgroundColor: isDarkTheme ? "#18181b" : "#ffffff",
              color: isDarkTheme ? "#f4f4f5" : "#18181b",
              paddingTop: "8px",
              overflow: "visible",
            },
            footer: {
              backgroundColor: isDarkTheme ? "#18181b" : "#ffffff",
              borderTop: "none",
              marginTop: "16px",
            },
            mask: {
              backgroundColor: isDarkTheme ? "rgba(0, 0, 0, 0.65)" : "rgba(0, 0, 0, 0.45)",
              backdropFilter: "blur(4px)",
            },
          }}
          closeIcon={
            <span style={{ color: isDarkTheme ? "#a1a1aa" : "#71717a", fontSize: "16px" }}>✕</span>
          }
          footer={
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", width: "100%" }}>
              <div>
                {mailTarget.hasDiagram && (
                  <span
                    style={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: "0.35rem",
                      padding: "4px 10px",
                      borderRadius: "5px",
                      backgroundColor: isDarkTheme ? "#27272a" : "#f4f4f5",
                      border: `1px solid ${isDarkTheme ? "#3f3f46" : "#e4e4e7"}`,
                      color: isDarkTheme ? "#e4e4e7" : "#3f3f46",
                      fontSize: "0.75rem",
                      fontWeight: 500,
                    }}
                  >
                    <span style={{ fontSize: "0.85rem" }}>📎</span>
                    <span>Diagram attached</span>
                  </span>
                )}
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
                <button
                  key="cancel"
                  onClick={closeSendMailDialog}
                  disabled={mailSubmitting}
                  style={{
                    padding: "6px 16px",
                    borderRadius: "6px",
                    border: isDarkTheme ? "1px solid #3f3f46" : "1px solid #d4d4d8",
                    background: isDarkTheme ? "#27272a" : "#ffffff",
                    color: isDarkTheme ? "#e5e7eb" : "#18181b",
                    cursor: mailSubmitting ? "not-allowed" : "pointer",
                    fontWeight: 500,
                    fontSize: "0.875rem",
                    transition: "all 0.2s ease",
                  }}
                >
                  Cancel
                </button>
                <button
                  key="send"
                  onClick={() => {
                    if (!mailInFlight.current) submitSendMail();
                  }}
                  disabled={mailSubmitting}
                  style={{
                    padding: "6px 16px",
                    borderRadius: "6px",
                    border: "none",
                    background: mailSubmitting
                      ? isDarkTheme ? "#52525b" : "#a1a1aa"
                      : isDarkTheme ? "#f4f4f5" : "#18181b",
                    color: mailSubmitting
                      ? "#d4d4d8"
                      : isDarkTheme ? "#18181b" : "#ffffff",
                    cursor: mailSubmitting ? "not-allowed" : "pointer",
                    fontWeight: 600,
                    fontSize: "0.875rem",
                    transition: "all 0.2s ease",
                  }}
                >
                  {mailSubmitting ? "Sending…" : "Send"}
                </button>
              </div>
            </div>
          }
        >
          <div style={{ display: "flex", flexDirection: "column", gap: "0.875rem", position: "relative" }}>
            {/* Email input with Azure AD suggestions */}
            <div style={{ position: "relative" }}>
              <input
                ref={mailInputRef}
                type="text"
                value={mailRecipient}
                onChange={handleMailInputChange}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !mailInFlight.current) {
                    setShowAdSuggestions(false);
                    submitSendMail();
                  }
                  if (e.key === "Escape") {
                    setShowAdSuggestions(false);
                  }
                }}
                placeholder="Type a name or email — e.g. john or john@org.com"
                autoFocus
                autoComplete="off"
                style={{
                  width: "100%",
                  backgroundColor: isDarkTheme ? "#27272a" : "#ffffff",
                  borderColor: isDarkTheme ? "#3f3f46" : "#d4d4d8",
                  color: isDarkTheme ? "#f4f4f5" : "#18181b",
                  borderRadius: "6px",
                  padding: "8px 12px",
                  fontSize: "14px",
                  border: `1px solid ${isDarkTheme ? "#3f3f46" : "#d4d4d8"}`,
                  outline: "none",
                  boxSizing: "border-box",
                  transition: "border-color 0.2s",
                }}
                onFocus={(e) => {
                  e.target.style.borderColor = "#3b82f6";
                }}
                onBlur={(e) => {
                  e.target.style.borderColor = isDarkTheme ? "#3f3f46" : "#d4d4d8";
                  setTimeout(() => setShowAdSuggestions(false), 200);
                }}
              />

              {/* AD Suggestions Popover - Positioned Below Input */}
              {showAdSuggestions && (
                <div
                  style={{
                    position: "absolute",
                    top: "calc(100% + 6px)",
                    left: 0,
                    right: 0,
                    zIndex: 9999,
                    borderRadius: "12px",
                    overflow: "hidden",
                    backdropFilter: "blur(16px) saturate(180%)",
                    WebkitBackdropFilter: "blur(16px) saturate(180%)",
                    backgroundColor: isDarkTheme
                      ? "rgba(24, 24, 27, 0.82)"
                      : "rgba(255, 255, 255, 0.85)",
                    border: `1px solid ${isDarkTheme ? "rgba(255, 255, 255, 0.12)" : "rgba(0, 0, 0, 0.1)"}`,
                    boxShadow: isDarkTheme
                      ? "0 12px 32px 0 rgba(0, 0, 0, 0.6), inset 0 1px 0 0 rgba(255, 255, 255, 0.1)"
                      : "0 12px 32px 0 rgba(31, 38, 135, 0.15), inset 0 1px 0 0 rgba(255, 255, 255, 0.6)",
                    maxHeight: "220px",
                    overflowY: "auto",
                  }}
                >
                  {/* Header */}
                  <div
                    style={{
                      padding: "8px 12px",
                      fontSize: "11px",
                      fontWeight: 600,
                      textTransform: "uppercase",
                      letterSpacing: "0.05em",
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      borderBottom: `1px solid ${isDarkTheme ? "rgba(255, 255, 255, 0.08)" : "rgba(0, 0, 0, 0.06)"}`,
                      backgroundColor: isDarkTheme ? "rgba(255, 255, 255, 0.04)" : "rgba(0, 0, 0, 0.02)",
                      color: isDarkTheme ? "#a1a1aa" : "#64748b",
                    }}
                  >
                    <span>Search Results</span>
                    {isSearchingAD && (
                      <Spin size="small" indicator={<LoadingOutlined style={{ fontSize: 12 }} spin />} />
                    )}
                  </div>

                  {/* Results */}
                  {isSearchingAD && adSuggestions.length === 0 ? (
                    <div style={{ padding: "12px", textAlign: "center", fontSize: "12px", color: "#9ca3af" }}>
                      Searching organization directory...
                    </div>
                  ) : adSuggestions.length === 0 ? (
                    <div style={{ padding: "12px", textAlign: "center", fontSize: "12px", color: "#9ca3af" }}>
                      No matching users found
                    </div>
                  ) : (
                    <div style={{ padding: "4px 0" }}>
                      {adSuggestions.map((u) => (
                        <div
                          key={u.id || u.email}
                          onMouseDown={(e) => {
                            e.preventDefault();
                            handleSelectAdSuggestion(u);
                          }}
                          style={{
                            display: "flex",
                            alignItems: "center",
                            gap: "10px",
                            padding: "8px 12px",
                            cursor: "pointer",
                            transition: "background 0.15s",
                          }}
                          onMouseEnter={(e) => {
                            e.currentTarget.style.backgroundColor = isDarkTheme ? "rgba(255, 255, 255, 0.1)" : "rgba(59, 130, 246, 0.1)";
                          }}
                          onMouseLeave={(e) => {
                            e.currentTarget.style.backgroundColor = "transparent";
                          }}
                        >
                          {/* Avatar */}
                          <div
                            style={{
                              width: 30,
                              height: 30,
                              borderRadius: "50%",
                              background: "linear-gradient(135deg, #2563eb, #7c3aed)",
                              display: "flex",
                              alignItems: "center",
                              justifyContent: "center",
                              color: "#fff",
                              fontWeight: 700,
                              fontSize: "12px",
                              flexShrink: 0,
                            }}
                          >
                            {(u.displayName || u.email).charAt(0).toUpperCase()}
                          </div>
                          {/* Name + email */}
                          <div style={{ flex: 1, minWidth: 0 }}>
                            <div
                              style={{
                                fontSize: "13px",
                                fontWeight: 600,
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                                color: isDarkTheme ? "#f3f4f6" : "#1f2937",
                              }}
                            >
                              {u.displayName}
                            </div>
                            <div
                              style={{
                                fontSize: "11px",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                                color: isDarkTheme ? "#9ca3af" : "#6b7280",
                              }}
                            >
                              {u.email}
                            </div>
                          </div>
                          <UserOutlined style={{ fontSize: "12px", color: "#9ca3af" }} />
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
        </Modal>

        {/* ⚠️ Agent deleted warning banner */}
        {agentDeleted && (
          <div
            style={{
              display: "flex",
              alignItems: "flex-start",
              gap: "0.625rem",
              margin: `0.5rem 0 ${isMobile ? "0.75rem" : "1rem"} 0`,
              padding: isMobile ? "0.625rem 0.875rem" : "0.75rem 1rem",
              borderRadius: "0.5rem",
              backgroundColor: isDarkTheme
                ? "rgba(239, 68, 68, 0.1)"
                : "#fef2f2",
              border: `1px solid ${isDarkTheme ? "rgba(239, 68, 68, 0.35)" : "#fecaca"}`,
            }}
          >
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              style={{
                width: isMobile ? "1rem" : "1.125rem",
                height: isMobile ? "1rem" : "1.125rem",
                color: "#dc2626",
                flexShrink: 0,
                marginTop: "0.1rem",
              }}
            >
              <circle cx="12" cy="8" r="4" />
              <path d="M4 20c0-4 3.6-7 8-7s8 3 8 7" />
              <line x1="17" y1="11" x2="23" y2="17" />
              <line x1="23" y1="11" x2="17" y2="17" />
            </svg>
            <div style={{ flex: 1 }}>
              <p
                style={{
                  margin: 0,
                  fontSize: isMobile ? "0.75rem" : "0.8125rem",
                  fontWeight: "600",
                  color: isDarkTheme ? "#f87171" : "#991b1b",
                  lineHeight: "1.4",
                }}
              >
                Agent Deleted
              </p>
              <p
                style={{
                  margin: "0.2rem 0 0 0",
                  fontSize: isMobile ? "0.6875rem" : "0.75rem",
                  color: isDarkTheme ? "#f87171" : "#b91c1c",
                  lineHeight: "1.4",
                }}
              >
                The agent used in this conversation has been deleted. This
                conversation cannot be continued.
              </p>
            </div>
          </div>
        )}

        {/* ⚠️ Model disabled warning banner */}
        {!conversationStatus.isContinuable && (
          <div
            style={{
              display: "flex",
              alignItems: "flex-start",
              gap: "0.625rem",
              margin: `0.5rem 0 ${isMobile ? "0.75rem" : "1rem"} 0`,
              padding: isMobile ? "0.625rem 0.875rem" : "0.75rem 1rem",
              borderRadius: "0.5rem",
              backgroundColor: isDarkTheme
                ? "rgba(234, 179, 8, 0.12)"
                : "#fefce8",
              border: `1px solid ${isDarkTheme ? "rgba(234, 179, 8, 0.4)" : "#fde047"}`,
            }}
          >
            {/* Warning icon */}
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              style={{
                width: isMobile ? "1rem" : "1.125rem",
                height: isMobile ? "1rem" : "1.125rem",
                color: "#ca8a04",
                flexShrink: 0,
                marginTop: "0.1rem",
              }}
            >
              <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" />
              <line x1="12" y1="9" x2="12" y2="13" />
              <line x1="12" y1="17" x2="12.01" y2="17" />
            </svg>
            <div style={{ flex: 1 }}>
              <p
                style={{
                  margin: 0,
                  fontSize: isMobile ? "0.75rem" : "0.8125rem",
                  fontWeight: "600",
                  color: "#92400e",
                  lineHeight: "1.4",
                }}
              >
                This model has been disabled
              </p>
              {conversationStatus.reason && (
                <p
                  style={{
                    margin: "0.2rem 0 0 0",
                    fontSize: isMobile ? "0.6875rem" : "0.75rem",
                    color: isDarkTheme ? "#ca8a04" : "#a16207",
                    lineHeight: "1.4",
                  }}
                >
                  {conversationStatus.reason}
                </p>
              )}
              {!conversationStatus.reason && (
                <p
                  style={{
                    margin: "0.2rem 0 0 0",
                    fontSize: isMobile ? "0.6875rem" : "0.75rem",
                    color: isDarkTheme ? "#ca8a04" : "#a16207",
                    lineHeight: "1.4",
                  }}
                >
                  This conversation cannot be continued. Please start a new
                  chat.
                </p>
              )}
            </div>
          </div>
        )}

        <div ref={messagesEndRef} />
      </div>
    );
  },
  (prevProps, nextProps) => {
    return (
      prevProps.messages === nextProps.messages &&
      prevProps.thinkingSteps === nextProps.thinkingSteps &&
      prevProps.isStreaming === nextProps.isStreaming &&
      prevProps.isModelSwitching === nextProps.isModelSwitching &&
      prevProps.editingMessageIndex === nextProps.editingMessageIndex &&
      prevProps.isMobile === nextProps.isMobile &&
      prevProps.isTablet === nextProps.isTablet &&
      prevProps.conversationStatus === nextProps.conversationStatus &&
      prevProps.agentDeleted === nextProps.agentDeleted &&
      prevProps.currentModelName === nextProps.currentModelName &&
      prevProps.handleRegenerate === nextProps.handleRegenerate &&
      prevProps.regenerateModelOptions === nextProps.regenerateModelOptions
    );
  },
);

export default ChatMessages;
