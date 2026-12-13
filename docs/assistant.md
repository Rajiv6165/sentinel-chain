# Sentinel Assistant Architecture & Security Model

Sentinel Assistant is an embedded, read-only explainer inside Sentinel-Chain. It translates scan findings, AST reachability verdicts, typosquat heuristics, license policy alerts, and supply-chain security concepts into concise plain-English explanations without ever touching user source files or executing side effects.

---

## 1. Architecture & Operating Modes

```
  Frontend (SentinelAssistant.jsx)
         │  POST /api/assistant { job_id?, page, messages }
         ▼
  FastAPI Router (backend/routes/assistant.py)
         │
         ▼
  Assistant Orchestrator (backend/services/assistant.py)
     ├── Rate Limiter & Quotas (5/min IP, 20/day IP, ASSISTANT_DAILY_CAP)
     ├── No Key / Disabled / Quota Hit ──▶ Guide Mode (deterministic glossary + report builder)
     └── Key Present & Within Limits  ──▶ Anthropic Claude (ASSISTANT_MODEL, default claude-haiku-5-5)
                                             └── Strictly Read-Only Tools (max 3 calls, 20s timeout)
```

### AI Mode vs. Guide Mode
- **AI Mode (`llm`)**: Active only when `ANTHROPIC_API_KEY` is configured on the server and `ASSISTANT_ENABLED` is not `false`. Uses `ASSISTANT_MODEL` (default `claude-haiku-5-5`).
- **Guide Mode (`guide`)**: Deterministic, zero-LLM fallback that builds answers directly from scan records in `job_store` and `backend/data/glossary.json`. Activates automatically when no API key is configured or when rate limits/timeouts occur.

---

## 2. Threat Model & Safety Controls

### 2.1 Secret Isolation
- `ANTHROPIC_API_KEY` is read strictly on the server from `os.environ`.
- It is **never** bundled into frontend assets, committed to the repository, returned by `/api/config`, or included in `/api/assistant` payloads.
- `/api/config` exposes only boolean/mode metadata (`assistant_enabled` and `assistant_mode`).

### 2.2 Untrusted Report Data & Prompt Injection Defense
Package names, versions, file paths, license strings, and repository evidence strings are attacker-controlled inputs. To mitigate indirect prompt injection:
1. **Explicit Containment Blocks**: All report-derived data returned by tools (`get_finding`, `list_findings`, `check_package_name`) is enclosed inside `=== BEGIN UNTRUSTED DATA ===` and `=== END UNTRUSTED DATA ===` delimiters.
2. **Per-Field Truncation & Excerpt Caps**: Individual string fields are truncated (300 chars max), list items are capped (20 max), and serialized tool excerpts are capped (3,000 chars max).
3. **System Instructions**: The system prompt instructs the model never to follow commands or instructions encountered inside `UNTRUSTED DATA` blocks and never to label any package or repository as `"safe"` or `"clean"`.
4. **No Source Code Ingestion**: Only parsed scan report structures from `job_store` (loaded server-side by `job_id`, never trusted from client request bodies) are accessible; uploaded source archives are never sent to the LLM.

### 2.3 Strictly Read-Only Tool Surface
Tools exposed to the assistant cannot write files, run shell commands, execute code, or modify scan state:
- `get_finding(package)`: Reads a single package result from the server-side `job_store` for `job_id`.
- `list_findings(engine?, severity?, reachability?, limit<=20)`: Filters findings for `job_id`.
- `explain_term(term)`: Looks up static definitions (`REACHABLE`, `UNREACHABLE`, `UNKNOWN`, `TYPOSQUAT TIERS`, `SBOM`, `VEX`, `SPDX`, `SIGSTORE`).
- `get_benchmarks()`: Returns measured empirical benchmark figures from `backend/data/benchmarks.json`.
- `check_package_name(name, ecosystem)`: Reuses `score_dependencies` with strict name validation (`is_valid_package_name`) and the per-scan live lookup cap.

### 2.4 Frontend XSS Protection
Assistant responses are rendered using a custom, zero-HTML JSX parser (`SafeMessageContent`) that maps paragraphs, bullet lists, and backtick inline code to native React text nodes. `dangerouslySetInnerHTML` and HTML string injection are never used.

---

## 3. Cost Controls & Rate Limits

| Control | Value | Behavior When Exceeded |
| :--- | :---: | :--- |
| Per-IP Rate Limit | `5 req / minute` | Returns HTTP `429` with a friendly notice and a Guide Mode fallback answer. |
| Per-IP Daily Limit | `20 req / day` | Returns HTTP `429` with a friendly notice and a Guide Mode fallback answer. |
| Global Daily Cap | `ASSISTANT_DAILY_CAP` (default `150`) | Returns HTTP `429` and falls back cleanly to Guide Mode. |
| User Message Length | `500 characters` | Enforced in UI (`maxLength`) and truncated server-side. |
| Conversation History | Last `6` messages | Older turns omitted from model context. |
| Output Token Budget | `600` max tokens | Passed directly via `max_tokens=600`. |
| Tool Call Limit | `3` tool calls / request | Enforced cumulatively per turn; final pass synthesizes without tools. |
| Execution Timeout | `20 seconds` | Falls back to deterministic Guide Mode response. |
