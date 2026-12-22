/**
 * ScholarLens API Client — typed fetch wrapper for the FastAPI backend.
 *
 * Auth: the backend sets an httpOnly session cookie on login/register. Every
 * request below sends `credentials: "include"` so the browser attaches that
 * cookie cross-origin (frontend on :3000 / Vercel, backend on :8000 / Railway).
 * Without it, every authenticated call returns 401.
 */

const API_BASE = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

// ── Session token storage ────────────────────────────────────
// Stored in localStorage as a fallback for cross-origin deployments
// where third-party cookies are blocked (Chrome 2024+).
// The httpOnly cookie is still set by the backend and used in same-origin
// or cookie-friendly environments.
const TOKEN_KEY = "sl_session_token";

function saveToken(token: string | null) {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch { /* SSR or storage disabled */ }
}

function getToken(): string | null {
  try { return localStorage.getItem(TOKEN_KEY); } catch { return null; }
}

// Optional async token source. When AUTH_PROVIDER=clerk, the ClerkProvider sets
// this to return Clerk's short-lived session JWT. Password auth leaves it null
// and the localStorage token is used — so this is a no-op until Clerk is wired.
let _tokenGetter: (() => Promise<string | null>) | null = null;
export function setAuthTokenGetter(fn: (() => Promise<string | null>) | null) {
  _tokenGetter = fn;
}
// Called when an authenticated request comes back 401 (session expired or
// revoked elsewhere), so the auth layer can drop to the login screen instead
// of every page showing its own "Not authenticated" error.
let _onUnauthorized: (() => void) | null = null;
export function setUnauthorizedHandler(fn: (() => void) | null) {
  _onUnauthorized = fn;
}

async function getAuthToken(): Promise<string | null> {
  if (_tokenGetter) {
    try { return await _tokenGetter(); } catch { return null; }
  }
  return getToken();
}

// ── Types ───────────────────────────────────────────────────

export interface Paper {
  id: string;
  title: string;
  authors: string[];
  abstract: string;
  year: number | null;
  source: string;
  doi?: string | null;
  arxiv_id?: string | null;
  page_count: number | null;
  created_at: string;
  analysis_types?: string[];
  chunk_count?: number;   // paper detail only: indexed text chunks
  claim_count?: number;   // paper list only: extracted claims
  analyses?: Analysis[];
  tags?: string[];
}

export interface BatchUploadResult {
  filename: string;
  status: "analyzing" | "duplicate" | "error";
  id?: string;
  title?: string;
  message?: string;
}

export interface Analysis {
  id: string;
  type: string;
  content: string;
  created_at: string;
}

export interface SearchResult {
  paper_id: string;
  paper_title: string;
  section: string | null;
  text: string;
  // Backend returns a raw cosine distance (lower = more similar) plus a tier.
  relevance_score: number;
  relevance_tier?: "highly_relevant" | "related" | "tangential";
  // Cross-encoder relevance from the Voyage reranker (0..1, higher = better).
  // Present when reranking ran; results are already ordered by it. Null on fallback.
  rerank_score?: number | null;
}

export interface ContradictionResult {
  id: string;
  relationship: "contradiction" | "nuance" | "support" | "unrelated" | "error";
  category: string;
  explanation: string;
  resolution: string;
  stronger_evidence: string;
  // Computed evidence-strength comparison (independent of the LLM verdict),
  // derived from the cues each claim states. Optional: older cached results
  // predate it.
  evidence_gap?: { gap: number; stronger: "claim_a" | "claim_b" | "neither" };
  similarity?: number;
  // The owner's saved verdict on this relationship, if any.
  user_feedback?: "agree" | "disagree" | "flag" | null;
  user_label?: Verdict | null;
  user_note?: string | null;
  claim_a: { paper_id: string; paper_title: string; text: string; confidence: string; evidence_strength?: EvidenceStrength };
  claim_b: { paper_id: string; paper_title: string; text: string; confidence: string; evidence_strength?: EvidenceStrength };
  created_at: string;
}

export interface EvidenceStrength {
  score: number;                              // 0..1, higher = better supported
  label: "strong" | "moderate" | "weak";
  design: string | null;                      // detected study design, if any
  signals: string[];                          // human-readable cues that drove the score
}

export interface Hypothesis {
  id: string;
  statement: string;
  rationale: string;
  supporting_papers: { paper_id: string; title: string; relevant_finding: string }[];
  source_conflicts: string[];               // validated relationship IDs
  // Readable labels for the cited conflicts (the conflicting paper pair + type).
  conflict_details?: { id: string; paper_a: string; paper_b: string; type: string }[];
  grounding: "detected_conflicts" | "single_paper_gaps" | string;
  methodology: string;
  challenges: string[];
  // Deterministic novelty signal (cosine distance from corpus). The old
  // self-assessed `novelty`/`impact` string tiers were removed server-side.
  novelty_score: number;
  novelty_tier: "high" | "medium" | "low" | "unknown";
  research_question: string;
  created_at: string;
}

export interface ImportResult {
  title: string;
  authors: string[];
  abstract: string;
  year: number | null;
  source: string;
  source_id: string;
  doi: string | null;
  pdf_url: string | null;
  citation_count: number | null;
  url: string;
}

export interface MonitorTopic {
  id: string;
  name: string;
  keywords: string[];
  sources: string[];
  is_active: boolean;
  cadence: "daily" | "weekly" | "paused";
  last_scanned_at: string | null;
  created_at: string;
}

// A new paper surfaced by the citation/author monitor.
export interface AlertPaper {
  title: string;
  authors: string[];
  year: number | null;
  abstract: string;
  url: string;
  pdf_url: string | null;
  source: string;
  source_id?: string;     // absent on results saved before it was persisted
  doi?: string | null;
  citation_count: number | null;
}
export interface CitationGroup { cited_paper_id: string; cited_title: string; citers: AlertPaper[]; }
export interface AuthorGroup { author: string; papers: AlertPaper[]; }

export interface MonitorDigest {
  topic: string;
  papers_found: number;
  papers_relevant: number;
  scan_time: string;
  papers: {
    title: string;
    authors: string[];
    year: number | null;
    source: string;
    abstract: string;
    url: string;
    pdf_url: string | null;
    source_id?: string;
    doi?: string | null;
    relevance_score: number;
    relevance_tier?: string;
    relevance_reason: string;
  }[];
}

export interface MonitorScanResponse {
  digests: MonitorDigest[];
  email_requested: boolean;
  email_sent: boolean;
  email_error: string | null;
  sources_failed: string[];
}

export interface HealthStatus {
  status: "ok" | "degraded";
  errors: string[];
  papers: number;
  embeddings: number;
  library_fingerprint: string;
  ai_paused?: boolean;  // the server is not buying AI calls right now
}

export interface PaperStatus {
  id: string;
  title: string;
  analysis_count: number;
  analysis_types: string[];
  complete: boolean;
  missing: string[];
  failed?: boolean;       // the last background analysis did not finish
  error?: string | null;  // why, in words for the user
}

export interface GraphNode {
  id: string;
  claim: string;
  paper_id: string;
  paper_title: string;
  section: string;
  confidence: string;
  degree: number;
}

export interface GraphEdge {
  source: string;
  target: string;
  relationship: "contradiction" | "support" | "nuance" | "unrelated";
  category: string;
  similarity: number;
  explanation: string;
}

export interface GraphPayload {
  nodes: GraphNode[];
  edges: GraphEdge[];
  papers: { id: string; title: string }[];
}

export interface HypothesisRunMeta {
  id: string;
  paper_count: number;
  paper_ids: string[];
  research_question: string | null;
  hypothesis_count: number;
  grounding: string;
  created_at: string;
}

export interface DebateCluster {
  id: string;
  name: string;
  research_question: string | null;
  description: string | null;
  claim_ids: string[];
  relationship_ids: string[];
  contradiction_count: number;
  support_count: number;
  nuance_count: number;
  paper_count: number;
  created_at: string;
}

export interface Insight {
  id: string;
  type: "contradiction" | "consensus" | "gap" | "hypothesis" | "new_paper";
  headline: string;
  claim: string;
  detail: string;
  papers: string[];
  created_at: string;
}

export interface ContradictionCount {
  counts: { contradiction: number; support: number; nuance: number; unrelated: number };
  total: number;
  last_scanned: string | null;
}

// ── Auth / settings types ───────────────────────────────────

export interface AuthUser {
  id: string;
  email: string;
  model: string;
  digest_email: string | null;
  library_name: string;
  has_api_key: boolean;
  // Free-tier meters (server key). BYOK users are uncapped.
  free_actions_used: number;
  free_action_limit: number;
  free_sonnet_used: number;
  free_sonnet_limit: number;
  // The shared read-only demo library (see POST /api/auth/demo).
  is_demo?: boolean;
}

export interface AllowedModel {
  id: string;
  label: string;
  tier: "haiku" | "sonnet" | "opus";
}

export interface UserSettings extends AuthUser {
  api_key_masked: string | null;
  allowed_models: AllowedModel[];
}

// ── Fetch helper ────────────────────────────────────────────

/** The message to show for a caught error of unknown type. */
export function errorText(e: unknown, fallback = "Something went wrong."): string {
  return e instanceof Error && e.message ? e.message : fallback;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
    this.name = "ApiError";
  }
}

/** A readable message from an error response. FastAPI validation errors
 *  (422) carry `detail` as an array of objects, and slowapi's 429 uses
 *  `error` — passing those straight to Error() showed "[object Object]". */
function errorMessage(body: unknown, res: Response): string {
  const b = (body ?? {}) as { detail?: unknown; error?: unknown };
  if (typeof b.detail === "string" && b.detail) return b.detail;
  if (Array.isArray(b.detail) && b.detail.length) {
    return b.detail
      .map((d) => {
        const item = d as { msg?: string; loc?: unknown[] };
        const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : undefined;
        const msg = (item.msg || "is invalid").replace(/^Value error, /, "");
        return field && typeof field === "string" && field !== "body" ? `${field}: ${msg}` : msg;
      })
      .join("; ");
  }
  if (typeof b.error === "string" && b.error) {
    return res.status === 429 ? `Too many requests — ${b.error}. Please wait and try again.` : b.error;
  }
  return res.statusText || `Request failed (${res.status})`;
}

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const token = await getAuthToken();
  const authHeaders: Record<string, string> = token
    ? { "Authorization": `Bearer ${token}` }
    : {};
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: "include", // send the httpOnly session cookie (same-origin)
    headers: { "Content-Type": "application/json", ...authHeaders, ...init?.headers },
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: res.statusText }));
    // Login/register/me answer 401 as part of normal flow; anything else means
    // the session is gone.
    if (res.status === 401 && !path.startsWith("/api/auth/")) _onUnauthorized?.();
    throw new ApiError(res.status, errorMessage(body, res));
  }
  // 204 / empty-body responses
  if (res.status === 204) return undefined as T;
  return res.json();
}

/** GET a file, signed in. */
async function apiDownload(path: string): Promise<Blob> {
  const token = await getAuthToken();
  const res = await fetch(`${API_BASE}${path}`, {
    credentials: "include",
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (!res.ok) throw new ApiError(res.status, errorMessage(await res.json().catch(() => ({})), res));
  return res.blob();
}

export type Verdict = "contradiction" | "nuance" | "support" | "unrelated";

/** One side of a pair, as the review page and a shared report show it. */
export interface PairSide {
  paper_title: string; text: string; conditions: string | null; quote: string | null; quote_verified: boolean | null;
}
export interface ReviewPair { id: string; claim_a: PairSide; claim_b: PairSide }
export interface ReviewAnswer { yours: Verdict; judge: Verdict; category: string | null; explanation: string | null; agreed: boolean }
export interface JudgeScore {
  blind: {
    n: number; agreed: number; range: [number, number] | null; kappa: number | null;
    by_verdict: { verdict: Verdict; n: number; agreed: number }[];
  };
  seen_first: { n: number; agreed: number; range: [number, number] | null };
}
export interface ReportLink { id: string; token: string; title: string; created_at: string }
export interface SharedReport {
  title: string; created_at: string; left_out: number;
  papers: { title: string; authors: string[]; year: number | null; doi: string | null; arxiv_id: string | null }[];
  pairs: {
    relationship: Verdict; reviewed: boolean; corrected: boolean; explanation: string | null; resolution: string | null;
    note: string | null; claim_a: PairSide; claim_b: PairSide;
  }[];
}

export const PAPER_PAGE_SIZE = 200;

// ── Background jobs ─────────────────────────────────────────

/** What an endpoint that starts a background job returns. `job_id` is null
 *  when there was nothing to do (e.g. an empty paper scope) — the call is
 *  then already "done", with any result inline. */
export interface JobStart<T = unknown> {
  job_id: string | null;
  status: string;
  result?: T;
  cached?: boolean;
}

export const isAbortError = (e: unknown): boolean =>
  e instanceof DOMException && e.name === "AbortError";

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new DOMException("Aborted", "AbortError"));
    const t = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {
      clearTimeout(t);
      reject(new DOMException("Aborted", "AbortError"));
    }, { once: true });
  });
}

/**
 * Wait for a background job to finish and return its result.
 *
 * One place for what every page used to hand-roll with setInterval:
 *  - a null job_id resolves immediately (there was nothing to run)
 *  - a job already "done" (cache hit) is fetched without waiting
 *  - a few consecutive network blips are retried instead of aborting
 *  - a 404 means the server restarted and lost the in-memory job
 *  - pass an AbortSignal and abort it on unmount: polling stops and the
 *    promise rejects with an AbortError (check with isAbortError)
 */
export async function waitForJob<T>(
  start: JobStart<T>,
  opts: { signal?: AbortSignal; intervalMs?: number; timeoutMs?: number } = {},
): Promise<T | null> {
  if (!start.job_id) return start.result ?? null;
  const { signal, intervalMs = 2500, timeoutMs = 15 * 60_000 } = opts;
  const deadline = Date.now() + timeoutMs;
  let failures = 0;
  let first = true;
  for (;;) {
    if (!(first && start.status === "done")) await sleep(intervalMs, signal);
    first = false;
    let job;
    try {
      job = await api.getJob<T>(start.job_id);
      failures = 0;
    } catch (e) {
      if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
      if (e instanceof ApiError && e.status === 404) {
        throw new ApiError(404, "This job is no longer available (the server may have restarted). Please run it again.");
      }
      if (e instanceof ApiError && e.status === 401) throw e;
      if (++failures >= 4) throw e;
      continue;
    }
    if (job.status === "done") return job.result;
    if (job.status === "error") throw new ApiError(500, job.error || "The job failed.");
    if (Date.now() > deadline) throw new ApiError(408, "This is taking longer than expected. Check back in a few minutes.");
  }
}

// ── API methods ─────────────────────────────────────────────

export const api = {
  health: () => apiFetch<HealthStatus>("/api/health"),
  /** Why this server can't email digests, or null if it can. */
  digestEmailProblem: () => apiFetch<{ problem: string | null }>("/api/monitor/email").then((r) => r.problem),

  // ── Auth ──────────────────────────────────────────────────
  register: async (email: string, password: string) => {
    const res = await apiFetch<AuthUser & { session_token?: string }>("/api/auth/register", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    });
    if (res.session_token) saveToken(res.session_token);
    return res;
  },

  login: async (email: string, password: string) => {
    const res = await apiFetch<AuthUser & { session_token?: string }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    });
    if (res.session_token) saveToken(res.session_token);
    return res;
  },

  demoAvailable: () => apiFetch<{ available: boolean }>("/api/auth/demo"),

  demo: async () => {
    const res = await apiFetch<AuthUser & { session_token?: string }>("/api/auth/demo", { method: "POST" });
    if (res.session_token) saveToken(res.session_token);
    return res;
  },

  logout: async () => {
    const res = await apiFetch<{ status: string }>("/api/auth/logout", { method: "POST" });
    saveToken(null);
    return res;
  },

  logoutAll: async () => {
    const res = await apiFetch<{ status: string }>("/api/auth/logout-all", { method: "POST" });
    saveToken(null);
    return res;
  },

  me: () => apiFetch<AuthUser>("/api/auth/me"),

  // ── Settings (BYOK) ───────────────────────────────────────
  getSettings: () => apiFetch<UserSettings>("/api/settings"),

  updateSettings: (patch: {
    model?: string;
    digestEmail?: string | null;
    libraryName?: string;
    apiKey?: string | null; // "" clears the stored key; omit to leave unchanged
  }) =>
    apiFetch<AuthUser>("/api/settings", {
      method: "PUT",
      body: JSON.stringify({
        model: patch.model,
        digest_email: patch.digestEmail,
        library_name: patch.libraryName,
        api_key: patch.apiKey,
      }),
    }),

  testApiKey: (apiKey?: string) =>
    apiFetch<{ valid: boolean; error?: string }>("/api/settings/test-key", {
      method: "POST",
      body: JSON.stringify({ api_key: apiKey ?? null }),
    }),

  // ── Papers ────────────────────────────────────────────────
  // Every page shares one cached "papers" list, so they all fetch the same
  // page size (the backend maximum) — otherwise whichever page ran last
  // decided how many papers the others saw.
  listPapers: (limit = PAPER_PAGE_SIZE, offset = 0, tag?: string) =>
    apiFetch<Paper[]>(`/api/papers?limit=${limit}&offset=${offset}${tag ? `&tag=${encodeURIComponent(tag)}` : ""}`),

  getPaper: (id: string) => apiFetch<Paper>(`/api/papers/${id}`),

  deletePaper: (id: string) =>
    apiFetch<{ status: string }>(`/api/papers/${id}`, { method: "DELETE" }),

  paperStatus: (id: string) => apiFetch<PaperStatus>(`/api/papers/${id}/status`),

  reanalyze: (id: string) =>
    apiFetch<{ id: string; status: string }>(`/api/papers/${id}/reanalyze`, { method: "POST" }),

  uploadPapersBatch: async (files: File[]) => {
    const formData = new FormData();
    for (const f of files) formData.append("files", f);
    const uploadToken = await getAuthToken();
    const headers: Record<string, string> = uploadToken ? { Authorization: `Bearer ${uploadToken}` } : {};
    const res = await fetch(`${API_BASE}/api/papers/upload-batch`, {
      method: "POST", body: formData, credentials: "include", headers,
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({ detail: res.statusText }));
      throw new ApiError(res.status, errorMessage(body, res));
    }
    return res.json() as Promise<{ results: BatchUploadResult[]; total: number; queued: number }>;
  },

  uploadPaper: async (file: File) => {
    const formData = new FormData();
    formData.append("file", file);
    // NOTE: no Content-Type header — the browser sets the multipart boundary.
    const uploadToken = await getAuthToken();
    const uploadAuthHeaders: Record<string, string> = uploadToken
      ? { "Authorization": `Bearer ${uploadToken}` }
      : {};
    const res = await fetch(`${API_BASE}/api/papers/upload`, {
      method: "POST",
      body: formData,
      credentials: "include",
      headers: uploadAuthHeaders,
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({ detail: res.statusText }));
      throw new ApiError(res.status, errorMessage(body, res));
    }
    return res.json() as Promise<{ id: string; title: string; status: string; message: string }>;
  },

  // ── Background jobs ──────────────────────────────────────
  getJob: <T = unknown>(jobId: string) =>
    apiFetch<{
      job_id: string;
      status: "running" | "done" | "error";
      result: T | null;
      error: string | null;
      endpoint: string;
    }>(`/api/jobs/${jobId}`),

  // ── Search / Ask ──────────────────────────────────────────
  search: (query: string, nResults = 10, paperId?: string) =>
    apiFetch<SearchResult[]>("/api/search", {
      method: "POST",
      body: JSON.stringify({ query, n_results: nResults, paper_id: paperId || null }),
    }),

  ask: (question: string, paperId?: string, history?: {role: string; content: string}[]) =>
    apiFetch<JobStart<{ answer: string; sources: SearchResult[] }>>("/api/ask", {
      method: "POST",
      body: JSON.stringify({
        question,
        paper_id: paperId || null,
        history: history || null,
      }),
    }),

  // ── Contradictions ────────────────────────────────────────
  listContradictions: () =>
    apiFetch<ContradictionResult[]>("/api/contradictions"),

  runContradictions: (opts?: { paperIds?: string[]; similarityThreshold?: number; maxPairs?: number }) =>
    apiFetch<JobStart<ContradictionResult[]>>("/api/contradictions", {
      method: "POST",
      body: JSON.stringify({
        paper_ids: opts?.paperIds || null,
        similarity_threshold: opts?.similarityThreshold ?? 0.5,
        max_pairs: opts?.maxPairs ?? 15,
      }),
    }),

  // Returns cached counts without triggering a new scan
  contradictionCount: () =>
    apiFetch<ContradictionCount>("/api/contradictions/count"),

  // ── Hypotheses ────────────────────────────────────────────
  getCachedHypotheses: () =>
    apiFetch<Hypothesis[]>("/api/hypotheses"),

  listHypothesisRuns: () =>
    apiFetch<HypothesisRunMeta[]>("/api/hypotheses/runs"),

  getHypothesisRun: (runId: string) =>
    apiFetch<Hypothesis[]>(`/api/hypotheses/runs/${runId}`),

  getHypothesisFeedback: () =>
    apiFetch<Record<string, "up" | "down">>("/api/hypotheses/feedback"),

  setHypothesisFeedback: (hypId: string, verdict: "up" | "down" | null) =>
    apiFetch<{ id: string; verdict: string | null }>(`/api/hypotheses/${hypId}/feedback`, {
      method: "POST",
      body: JSON.stringify({ verdict }),
    }),

  generateHypotheses: (opts?: { researchQuestion?: string; paperIds?: string[]; numHypotheses?: number; refresh?: boolean }) =>
    apiFetch<JobStart<Hypothesis[]>>("/api/hypotheses", {
      method: "POST",
      body: JSON.stringify({
        research_question: opts?.researchQuestion || null,
        paper_ids: opts?.paperIds || null,
        num_hypotheses: opts?.numHypotheses ?? 5,
        refresh: opts?.refresh ?? false,
      }),
    }),

  // ── Import ────────────────────────────────────────────────
  importSearch: (query: string, sources?: string[], maxPerSource?: number) =>
    apiFetch<ImportResult[]>("/api/import/search", {
      method: "POST",
      body: JSON.stringify({
        query,
        sources: sources || ["semantic_scholar", "openalex", "arxiv"],
        max_per_source: maxPerSource ?? 5,
      }),
    }),

  importLookup: (identifier: string) =>
    apiFetch<ImportResult>("/api/import/lookup", {
      method: "POST",
      body: JSON.stringify({ identifier }),
    }),

  importAdd: (paper: ImportResult) =>
    apiFetch<{ id: string; title: string; status: string }>("/api/import/add", {
      method: "POST",
      body: JSON.stringify(paper),
    }),

  // ── Monitor ───────────────────────────────────────────────
  monitorScan: (opts: {
    topics: { name: string; keywords: string[]; sources?: string[] }[];
    email?: string;
    relevanceThreshold?: number;
    maxPerSource?: number;
  }) =>
    apiFetch<JobStart<MonitorScanResponse>>("/api/monitor/scan", {
      method: "POST",
      body: JSON.stringify({
        topics: opts.topics,
        email: opts.email || null,
        relevance_threshold: opts.relevanceThreshold ?? 0.5,
        max_per_source: opts.maxPerSource ?? 5,
      }),
    }),

  // Latest persisted scan results across all topics — pure DB read, instant.
  getMonitorResults: () =>
    apiFetch<{ digests: MonitorDigest[] }>("/api/monitor/results"),

  // ── Monitor topics (saved) ───────────────────────────────
  listMonitorTopics: () =>
    apiFetch<MonitorTopic[]>("/api/monitor/topics"),

  createMonitorTopic: (topic: { name: string; keywords: string[]; sources?: string[]; cadence?: string }) =>
    apiFetch<MonitorTopic>("/api/monitor/topics", {
      method: "POST",
      body: JSON.stringify({
        name: topic.name,
        keywords: topic.keywords,
        sources: topic.sources ?? ["semantic_scholar", "openalex", "arxiv"],
        cadence: topic.cadence ?? "daily",
      }),
    }),

  updateMonitorTopic: (topicId: string, patch: { cadence?: string; is_active?: boolean }) =>
    apiFetch<{ status: string; id: string }>(`/api/monitor/topics/${topicId}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),

  deleteMonitorTopic: (topicId: string) =>
    apiFetch<{ status: string; id: string }>(`/api/monitor/topics/${topicId}`, {
      method: "DELETE",
    }),

  // ── Followed authors + citation / author alerts ──────────
  listFollowedAuthors: () =>
    apiFetch<{ authors: string[] }>("/api/monitor/authors"),

  followAuthor: (name: string) =>
    apiFetch<{ name: string; created: boolean }>("/api/monitor/authors", {
      method: "POST", body: JSON.stringify({ name }),
    }),

  unfollowAuthor: (name: string) =>
    apiFetch<{ status: string; name: string }>(`/api/monitor/authors/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),

  scanCitations: () =>
    apiFetch<JobStart<{ groups: CitationGroup[] }>>("/api/monitor/citations", { method: "POST" }),

  scanAuthors: () =>
    apiFetch<JobStart<{ groups: AuthorGroup[] }>>("/api/monitor/author-scan", { method: "POST" }),

  testDigest: () =>
    apiFetch<{
      status: string;
      email_sent: boolean;
      email_error: string | null;
      papers_relevant: number;
      topics_scanned: number;
      sources_failed: string[];
    }>("/api/monitor/test-digest", { method: "POST" }),

  // ── Tags ──────────────────────────────────────────────────
  listTags: () => apiFetch<{ tags: string[] }>("/api/tags"),

  addTag: (paperId: string, tag: string) =>
    apiFetch<{ tag: string; created: boolean }>(`/api/papers/${paperId}/tags`, {
      method: "POST",
      body: JSON.stringify({ tag }),
    }),

  removeTag: (paperId: string, tag: string) =>
    apiFetch<{ tag: string; deleted: boolean }>(
      `/api/papers/${paperId}/tags/${encodeURIComponent(tag)}`,
      { method: "DELETE" },
    ),

  // ── Citation export ───────────────────────────────────────
  exportCitation: async (paperId: string, format: "bibtex" | "ris" | "apa" | "chicago" | "mla") => {
    const token = await getAuthToken();
    const res = await fetch(`${API_BASE}/api/papers/${paperId}/export?format=${format}`, {
      credentials: "include",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!res.ok) throw new ApiError(res.status, "Export failed");
    return res.blob();
  },

  // ── Contradiction feedback ────────────────────────────────
  contradictionFeedback: (relId: string, verdict: "agree" | "disagree" | "flag") =>
    apiFetch<{ id: string; verdict: string }>(`/api/contradictions/${relId}/feedback`, {
      method: "POST",
      body: JSON.stringify({ verdict }),
    }),

  // The owner's own label for a pair; null clears it.
  saveReview: (relId: string, label: Verdict | null, note: string) =>
    apiFetch<{ id: string; user_label: Verdict | null; user_note: string | null; user_feedback: "agree" | "disagree" | null }>(
      `/api/contradictions/${relId}/review`, { method: "PUT", body: JSON.stringify({ label, note }) }),

  // ── Blind review of the judge ─────────────────────────────
  nextReview: () => apiFetch<{ waiting: number; pair: ReviewPair | null }>("/api/review/next"),
  answerReview: (relId: string, label: Verdict) =>
    apiFetch<ReviewAnswer>(`/api/review/${relId}`, { method: "POST", body: JSON.stringify({ label }) }),
  judgeScore: () => apiFetch<JudgeScore>("/api/review/score"),

  // ── Shared reports ────────────────────────────────────────
  listReports: () => apiFetch<ReportLink[]>("/api/reports"),
  createReport: (r: { title: string; onlyReviewed: boolean; includeNotes: boolean }) =>
    apiFetch<ReportLink>("/api/reports", {
      method: "POST",
      body: JSON.stringify({ title: r.title, only_reviewed: r.onlyReviewed, include_notes: r.includeNotes }),
    }),
  deleteReport: (id: string) => apiFetch<{ deleted: boolean }>(`/api/reports/${id}`, { method: "DELETE" }),
  /** Public: sends no session, so the page looks the same to everyone. */
  sharedReport: async (token: string): Promise<SharedReport> => {
    const res = await fetch(`${API_BASE}/api/shared/${encodeURIComponent(token)}`, { credentials: "omit" });
    if (!res.ok) throw new ApiError(res.status, errorMessage(await res.json().catch(() => ({})), res));
    return res.json();
  },

  // ── Whole library, account ────────────────────────────────
  libraryCitations: (format: "bibtex" | "ris") => apiDownload(`/api/library/citations?format=${format}`),
  libraryClaims: () => apiDownload("/api/library/claims"),
  exportAccount: () => apiDownload("/api/account/export"),
  deleteAccount: (email: string, password: string) =>
    apiFetch<{ deleted: boolean }>("/api/account/delete", { method: "POST", body: JSON.stringify({ email, password }) }),

  // ── Export reports ────────────────────────────────────────
  exportContradictions: async (format: "markdown" | "json" = "markdown") => {
    const token = await getAuthToken();
    const res = await fetch(`${API_BASE}/api/contradictions/export?format=${format}`, {
      credentials: "include",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!res.ok) throw new ApiError(res.status, "Export failed");
    return res.blob();
  },

  exportHypotheses: async (format: "markdown" | "json" = "markdown") => {
    const token = await getAuthToken();
    const res = await fetch(`${API_BASE}/api/hypotheses/export?format=${format}`, {
      credentials: "include",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!res.ok) throw new ApiError(res.status, "Export failed");
    return res.blob();
  },

  // ── Graph / Insights ──────────────────────────────────────
  graph: (opts?: { paperIds?: string[]; similarityThreshold?: number; maxPairs?: number; compute?: boolean }) =>
    apiFetch<GraphPayload>("/api/graph", {
      method: "POST",
      body: JSON.stringify({
        paper_ids: opts?.paperIds || null,
        similarity_threshold: opts?.similarityThreshold ?? 0.5,
        max_pairs: opts?.maxPairs ?? 30,
        compute: opts?.compute ?? false,
      }),
    }),

  // ── Clusters ──────────────────────────────────────────────
  listClusters: () =>
    apiFetch<DebateCluster[]>("/api/graph/clusters"),

  detectClusters: (paperIds?: string[]) =>
    apiFetch<JobStart<DebateCluster[]>>("/api/graph/clusters", {
      method: "POST",
      body: JSON.stringify({ paper_ids: paperIds || null }),
    }),

  insights: (opts?: { paperIds?: string[]; limit?: number }) =>
    apiFetch<Insight[]>("/api/insights", {
      method: "POST",
      body: JSON.stringify({ paper_ids: opts?.paperIds || null, limit: opts?.limit ?? 30 }),
    }),
};
