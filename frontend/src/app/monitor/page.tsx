"use client";

import { useEffect, useRef, useState } from "react";
import { DigestStatus } from "@/components/digest-status";
import { api, errorText, waitForJob, isAbortError, MonitorDigest, MonitorTopic, CitationGroup, AuthorGroup, AlertPaper } from "@/lib/api";
import { PageHeader, Card, EmptyState, Spinner, PrimaryButton, SectionLabel } from "@/components/ui";
import { Radar, Plus, X, ExternalLink, AlertCircle, CheckCircle2, Clock, BookPlus, Loader2, Quote, Users } from "lucide-react";
import { cache } from "@/lib/cache";
import { safeHref } from "@/lib/html";

// Local draft type — what the user is building before saving

const TIER_META: Record<string, { label: string; color: string }> = {
  highly_relevant: { label: "Highly relevant", color: "var(--support)" },
  related:         { label: "Related",          color: "var(--nuance)" },
  tangential:      { label: "Broader field",    color: "var(--text-3)" },
};

function formatLastScanned(iso: string | null): string {
  if (!iso) return "Never scanned";
  const d = new Date(iso);
  const now = new Date();
  const diffH = Math.round((now.getTime() - d.getTime()) / 3600000);
  if (diffH < 1) return "Just now";
  if (diffH < 24) return `${diffH}h ago`;
  const diffD = Math.floor(diffH / 24);
  return `${diffD}d ago`;
}

function AlertCard({ p, addingIds, onAdd }: {
  p: AlertPaper;
  addingIds: Record<string, "loading" | "done" | "error" | "dup">;
  onAdd: (p: AlertPaper) => void;
}) {
  const status = addingIds[p.title];
  return (
    <div className="flex items-start justify-between gap-3 p-3 rounded-[var(--r-md)] bg-[var(--surface-1)] border border-[var(--line)]">
      <div className="flex-1 min-w-0">
        <div className="text-[13px] font-medium text-[var(--text-1)] leading-snug">{p.title}</div>
        <div className="text-[11px] text-[var(--text-3)] mt-0.5">
          {(p.authors || []).slice(0, 3).join(", ")}{(p.authors?.length || 0) > 3 ? ` +${p.authors.length - 3}` : ""}
          {p.year ? ` · ${p.year}` : ""}{p.citation_count != null ? ` · ${p.citation_count} cited` : ""}
        </div>
      </div>
      <div className="flex items-center gap-1.5 shrink-0">
        {status === "done" ? (
          <span className="text-[11px] text-[var(--support)] flex items-center gap-1"><CheckCircle2 size={12} /> Added</span>
        ) : status === "dup" ? (
          <span className="text-[11px] text-[var(--text-3)]">In library</span>
        ) : status === "error" ? (
          <span className="text-[11px] text-[var(--contra)]">Failed</span>
        ) : (
          <button onClick={() => onAdd(p)} disabled={status === "loading"}
            className="flex items-center gap-1 px-2 py-1 rounded-[var(--r-sm)] border border-[var(--line)] text-[11px] text-[var(--text-2)] t-all hover:border-[var(--gen-line)] hover:text-[var(--gen-text)] disabled:opacity-40">
            {status === "loading" ? <Loader2 size={11} className="animate-spin" /> : <BookPlus size={11} />} Add
          </button>
        )}
        {safeHref(p.url) && <a href={safeHref(p.url)} target="_blank" rel="noopener noreferrer" className="p-1 text-[var(--text-3)] hover:text-[var(--gen-text)] t-all"><ExternalLink size={13} /></a>}
      </div>
    </div>
  );
}

export default function MonitorPage() {
  // Saved topics (from DB)
  const [savedTopics, setSavedTopics] = useState<MonitorTopic[]>([]);
  const [loadingTopics, setLoadingTopics] = useState(true);

  // Draft topic input
  const [topicName, setTopicName] = useState("");
  const [topicKeywords, setTopicKeywords] = useState("");

  // Scan config — digest email comes from account settings, not entered here
  // Stale-while-revalidate: last results paint instantly from localStorage.
  const [results, setResults] = useState<MonitorDigest[]>(() => cache.read<MonitorDigest[]>("monitor_results") ?? []);

  const [sourcesFailed, setSourcesFailed] = useState<string[]>([]);
  const [showTangential, setShowTangential] = useState<Record<number, boolean>>({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [showConfig, setShowConfig] = useState(() => !(cache.read<MonitorDigest[]>("monitor_results")?.length));
  const [savingTopic, setSavingTopic] = useState(false);

  // Alerts: followed authors + citation/author scans
  const [followed, setFollowed] = useState<string[]>([]);
  const [authorInput, setAuthorInput] = useState("");
  const [citeGroups, setCiteGroups] = useState<CitationGroup[] | null>(null);
  const [authorGroups, setAuthorGroups] = useState<AuthorGroup[] | null>(null);
  const [citeLoading, setCiteLoading] = useState(false);
  const [authorLoading, setAuthorLoading] = useState(false);

  // Load saved topics + persisted results on mount.
  // Stale-while-revalidate: paint localStorage instantly, then replace with the
  // DB-persisted results (which survive restarts and are shared across devices).
  useEffect(() => {
    api.getMonitorResults()
      .then(({ digests }) => {
        if (digests && digests.length > 0) {
          setResults(digests);
          cache.write("monitor_results", digests);
          setShowConfig(false);
        }
      })
      .catch(() => {});

    api.listMonitorTopics()
      .then((topics) => {
        setSavedTopics(topics);
        setLoadingTopics(false);
      })
      .catch(() => setLoadingTopics(false));

    api.listFollowedAuthors().then(({ authors }) => setFollowed(authors)).catch(() => {});
  }, []);

  const addTopic = async () => {
    if (!topicName.trim() || !topicKeywords.trim()) return;
    setSavingTopic(true);
    try {
      const topic = await api.createMonitorTopic({
        name: topicName.trim(),
        keywords: topicKeywords.split(",").map((k) => k.trim()).filter(Boolean),
        sources: ["semantic_scholar", "openalex", "arxiv"],
      });
      setSavedTopics((prev) => [...prev, topic]);
      setTopicName("");
      setTopicKeywords("");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setSavingTopic(false);
    }
  };

  const removeTopic = async (topicId: string) => {
    try {
      await api.deleteMonitorTopic(topicId);
      setSavedTopics((prev) => prev.filter((t) => t.id !== topicId));
    } catch (e) {
      setError(errorText(e));
    }
  };

  const setCadence = async (topicId: string, cadence: "daily" | "weekly" | "paused") => {
    setSavedTopics((prev) => prev.map((t) => t.id === topicId ? { ...t, cadence } : t));
    try { await api.updateMonitorTopic(topicId, { cadence }); }
    catch (e) { setError(errorText(e)); }
  };

  const addAuthor = async () => {
    const name = authorInput.trim();
    if (!name) return;
    setFollowed((prev) => prev.includes(name) ? prev : [...prev, name].sort());
    setAuthorInput("");
    try { await api.followAuthor(name); } catch (e) { setError(errorText(e)); }
  };

  const removeAuthor = async (name: string) => {
    setFollowed((prev) => prev.filter((a) => a !== name));
    try { await api.unfollowAuthor(name); } catch { /* ignore */ }
  };

  // One controller per in-flight job, all aborted on unmount so polling stops.
  const jobAborts = useRef<Record<string, AbortController>>({});
  useEffect(() => () => Object.values(jobAborts.current).forEach((c) => c.abort()), []);
  const newJobSignal = (key: string) => {
    jobAborts.current[key]?.abort();
    const ctrl = new AbortController();
    jobAborts.current[key] = ctrl;
    return ctrl.signal;
  };

  const runCitationScan = async () => {
    setCiteLoading(true); setError(""); setCiteGroups(null);
    const signal = newJobSignal("citations");
    try {
      const result = await waitForJob(await api.scanCitations(), { signal });
      setCiteGroups(result?.groups ?? []);
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Citation scan failed.");
    } finally {
      if (!signal.aborted) setCiteLoading(false);
    }
  };

  const runAuthorScan = async () => {
    if (followed.length === 0) { setError("Follow an author first."); return; }
    setAuthorLoading(true); setError(""); setAuthorGroups(null);
    const signal = newJobSignal("authors");
    try {
      const result = await waitForJob(await api.scanAuthors(), { signal });
      setAuthorGroups(result?.groups ?? []);
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Author scan failed.");
    } finally {
      if (!signal.aborted) setAuthorLoading(false);
    }
  };

  const runScan = async () => {
    if (savedTopics.length === 0) { setError("Add at least one topic to monitor."); return; }
    setLoading(true); setError("");
    const signal = newJobSignal("scan");
    try {
      const start = await api.monitorScan({
        topics: savedTopics.map((t) => ({ name: t.name, keywords: t.keywords, sources: t.sources })),
        email: undefined,
        relevanceThreshold: 0.5,
        maxPerSource: 5,
      });
      const result = await waitForJob(start, { signal });
      if (result) {
        setResults(result.digests);
        setSourcesFailed(result.sources_failed || []);
        cache.write("monitor_results", result.digests);
        setShowConfig(false);
      }
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Scan failed.");
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  };

  const totalStrong = results.reduce(
    (n, r) => n + r.papers.filter((p) =>
      p.relevance_tier === "highly_relevant" || p.relevance_tier === "related"
    ).length,
    0
  );

  const [addingIds, setAddingIds] = useState<Record<string, "loading" | "done" | "error" | "dup">>({});

  const addToLibrary = async (p: AlertPaper | MonitorDigest["papers"][0]) => {
    const key = p.title;
    setAddingIds((s) => ({ ...s, [key]: "loading" }));
    // The real source id matters: for arXiv it becomes the stored arXiv id,
    // which dedup and citation alerts resolve. Results saved before the id was
    // persisted only have a URL, so recover the id from it.
    const arxivFromUrl = p.url?.match(/arxiv\.org\/(?:abs|pdf)\/([^/?#]+?)(?:\.pdf)?$/i)?.[1];
    const sourceId = p.source_id || (p.source === "arxiv" ? arxivFromUrl : undefined) || p.url || p.title;
    try {
      const res = await api.importAdd({
        title: p.title,
        authors: p.authors || [],
        abstract: p.abstract || "",
        year: p.year,
        source: p.source || "semantic_scholar",
        source_id: sourceId,
        doi: p.doi ?? null,
        pdf_url: p.pdf_url || null,
        url: p.url || "",
        citation_count: null,
      });
      setAddingIds((s) => ({ ...s, [key]: res.status === "duplicate" ? "dup" : "done" }));
    } catch {
      setAddingIds((s) => ({ ...s, [key]: "error" }));
    }
  };

  const renderPaper = (p: MonitorDigest["papers"][0], idx: number) => {
    const tier = TIER_META[p.relevance_tier || "tangential"] || TIER_META.tangential;
    const addStatus = addingIds[p.title];
    return (
      <Card key={idx} className="!p-4">
        <div className="flex items-start justify-between gap-3 mb-2">
          <div className="text-[13.5px] font-medium text-[var(--text-1)] leading-snug flex-1">{p.title}</div>
          <div className="flex items-center gap-1.5 shrink-0">
            {/* Add to library */}
            {addStatus === "done" ? (
              <span className="text-[11px] text-[var(--support)] flex items-center gap-1">
                <CheckCircle2 size={12} /> Added
              </span>
            ) : addStatus === "dup" ? (
              <span className="text-[11px] text-[var(--text-3)]">Already in library</span>
            ) : addStatus === "error" ? (
              <span className="text-[11px] text-[var(--contra)]">Failed</span>
            ) : (
              <button onClick={() => addToLibrary(p)} disabled={addStatus === "loading"}
                className="flex items-center gap-1 px-2.5 py-1.5 rounded-[var(--r-sm)] border border-[var(--line)] text-[11.5px] text-[var(--text-2)] t-all hover:border-[var(--gen-line)] hover:text-[var(--gen-text)] disabled:opacity-40">
                {addStatus === "loading"
                  ? <Loader2 size={12} className="animate-spin" />
                  : <BookPlus size={12} />}
                Add
              </button>
            )}
            <a href={safeHref(p.url)} target="_blank" rel="noopener noreferrer"
              className="p-1.5 text-[var(--text-3)] hover:text-[var(--gen-text)] t-all">
              <ExternalLink size={14} />
            </a>
          </div>
        </div>
        <div className="text-[11.5px] text-[var(--text-3)] mb-2.5">
          {p.authors?.slice(0, 3).join(", ") || "Unknown authors"}
          {(p.authors?.length || 0) > 3 && ` +${p.authors.length - 3}`}
          {p.year ? ` · ${p.year}` : ""}
          {" · "}
          <span className="capitalize">{p.source?.replace("_", " ")}</span>
        </div>
        <div className="text-[12.5px] text-[var(--text-2)] leading-[1.6] mb-3 line-clamp-3">
          {p.abstract}
        </div>
        <div className="flex items-center justify-between">
          <span className="text-[11px] font-medium" style={{ color: tier.color }}>{tier.label}</span>
          {p.relevance_reason && (
            <span className="text-[11px] text-[var(--text-3)] italic line-clamp-1 max-w-[60%] text-right">
              {p.relevance_reason}
            </span>
          )}
        </div>
      </Card>
    );
  };

  return (
    <div>
      <PageHeader
        title="Monitor"
        subtitle="New papers from arXiv, OpenAlex and Semantic Scholar on the topics you follow, checked every day."
        action={results.length > 0 && (
          <button onClick={() => setShowConfig((s) => !s)}
            className="flex items-center gap-1.5 px-3 py-2 rounded-[var(--r-md)] border border-[var(--line)] bg-[var(--surface-2)] text-[12.5px] text-[var(--text-2)] t-all hover:border-[var(--line-2)] hover:text-[var(--text-1)]">
            <Radar size={14} /> {showConfig ? "Hide" : "Configure"}
          </button>
        )}
      />

      {showConfig && (
        <div className="fade-up">
          {/* Add topic */}
          <Card className="mb-4">
            <SectionLabel>Add a topic to watch</SectionLabel>
            <div className="grid sm:grid-cols-[1fr_2fr_auto] gap-2 mb-1">
              <input value={topicName} onChange={(e) => setTopicName(e.target.value)}
                aria-label="Topic name" placeholder="Topic name, e.g. LLM negotiation"
                className="bg-[var(--surface-1)] border border-[var(--line)] rounded-[var(--r-md)] px-3.5 py-2.5 text-[13.5px] text-[var(--text-1)]" />
              <input value={topicKeywords} onChange={(e) => setTopicKeywords(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && addTopic()}
                aria-label="Keywords, separated by commas" placeholder="Keywords, separated by commas"
                className="bg-[var(--surface-1)] border border-[var(--line)] rounded-[var(--r-md)] px-3.5 py-2.5 text-[13.5px] text-[var(--text-1)]" />
              <button onClick={addTopic} disabled={savingTopic || !topicName.trim() || !topicKeywords.trim()}
                className="flex items-center gap-1.5 px-3 py-2.5 rounded-[var(--r-md)] bg-[var(--gen-dim)] border border-[var(--gen-line)] text-[var(--gen-text)] text-[12.5px] font-medium t-all hover:opacity-90 disabled:opacity-40 disabled:pointer-events-none">
                <Plus size={14} /> {savingTopic ? "Saving…" : "Save"}
              </button>
            </div>
            <div className="text-[11px] text-[var(--text-3)] mt-1.5">
              Topics are saved permanently and scanned on each topic&apos;s cadence
              (daily, weekly, or paused). Sources: Semantic Scholar, OpenAlex (250M+ works), and arXiv.
            </div>
          </Card>

          {/* Saved topics list */}
          {loadingTopics ? (
            <Card className="mb-4"><Spinner label="Loading saved topics…" /></Card>
          ) : savedTopics.length > 0 && (
            <Card className="mb-4">
              <SectionLabel>Saved topics ({savedTopics.length})</SectionLabel>
              <div className="space-y-2">
                {savedTopics.map((t) => (
                  <div key={t.id} className="flex items-center gap-3 p-3 rounded-[var(--r-md)] bg-[var(--surface-1)] border border-[var(--line)]">
                    <div className="flex-1 min-w-0">
                      <div className="text-[13px] font-medium text-[var(--text-1)]">{t.name}</div>
                      <div className="text-[11.5px] text-[var(--text-3)] mt-0.5">{t.keywords.join(", ")}</div>
                      {t.last_scanned_at && (
                        <div className="flex items-center gap-1 text-[11px] text-[var(--text-4)] mt-1">
                          <Clock size={10} />
                          {formatLastScanned(t.last_scanned_at)}
                        </div>
                      )}
                    </div>
                    <select value={t.cadence} onChange={(e) => setCadence(t.id, e.target.value as "daily" | "weekly" | "paused")}
                      title="Scan cadence"
                      className="text-[11px] bg-[var(--surface-2)] border border-[var(--line)] rounded-[var(--r-sm)] px-2 py-1 text-[var(--text-2)] focus:outline-none focus:border-[var(--gen-line)] shrink-0">
                      <option value="daily">Daily</option>
                      <option value="weekly">Weekly</option>
                      <option value="paused">Paused</option>
                    </select>
                    <button onClick={() => removeTopic(t.id)}
                      className="p-1.5 rounded text-[var(--text-3)] hover:text-[var(--contra)] hover:bg-[var(--surface-3)] t-all shrink-0">
                      <X size={14} />
                    </button>
                  </div>
                ))}
              </div>
            </Card>
          )}

          <div className="mb-4 px-1 text-[12px] text-[var(--text-3)]">
            <DigestStatus>
              Daily digests are sent to the email set in{" "}
              <a href="/settings" className="text-[var(--gen-text)] hover:underline">Settings</a>.
              The scheduler runs automatically every day at 09:00 UTC.
            </DigestStatus>
          </div>

          <PrimaryButton onClick={runScan} disabled={loading || savedTopics.length === 0}>
            <Radar size={15} />
            {loading ? "Scanning…" : `Run scan now${savedTopics.length > 0 ? ` (${savedTopics.length} topic${savedTopics.length !== 1 ? "s" : ""})` : ""}`}
          </PrimaryButton>
        </div>
      )}

      {loading && !showConfig && (
        <Card className="mb-6">
          <Spinner label="Searching Semantic Scholar, OpenAlex, and arXiv. This takes 30 to 60 seconds…" />
        </Card>
      )}

      {error && (
        <div className="bg-[var(--contra-dim)] border border-[var(--contra-line)] rounded-[var(--r-lg)] p-4 mb-6 flex items-start gap-3">
          <AlertCircle size={16} className="text-[var(--contra)] mt-0.5 shrink-0" />
          <div>
            <div className="text-[13px] text-[var(--contra)] font-medium">Error</div>
            <div className="text-[12px] text-[var(--text-2)] mt-0.5">{error}</div>
          </div>
        </div>
      )}

      {/* ── Citation & author alerts ── */}
      <Card className="mt-4 mb-6">
        <SectionLabel>Citation &amp; author alerts</SectionLabel>
        <p className="text-[12px] text-[var(--text-3)] mb-3 leading-relaxed">
          Find new papers <span className="text-[var(--text-1)]">citing your library</span> or written by authors you follow.
        </p>
        <div className="flex flex-wrap items-center gap-2 mb-4">
          <button onClick={runCitationScan} disabled={citeLoading}
            className="flex items-center gap-1.5 px-3 py-2 rounded-[var(--r-md)] border border-[var(--gen-line)] bg-[var(--gen-dim)] text-[var(--gen-text)] text-[12.5px] font-medium t-all hover:opacity-90 disabled:opacity-50">
            {citeLoading ? <Loader2 size={14} className="animate-spin" /> : <Quote size={14} />}
            {citeLoading ? "Scanning citations…" : "Find papers citing my library"}
          </button>
          <button onClick={runAuthorScan} disabled={authorLoading || followed.length === 0}
            className="flex items-center gap-1.5 px-3 py-2 rounded-[var(--r-md)] border border-[var(--line)] bg-[var(--surface-2)] text-[12.5px] text-[var(--text-2)] t-all hover:border-[var(--line-2)] hover:text-[var(--text-1)] disabled:opacity-40">
            {authorLoading ? <Loader2 size={14} className="animate-spin" /> : <Users size={14} />}
            {authorLoading ? "Scanning authors…" : "New papers by followed authors"}
          </button>
        </div>

        {/* Follow authors */}
        <div className="text-[11px] text-[var(--text-4)] first-letter:uppercase mb-1.5">Following</div>
        <div className="flex flex-wrap gap-1.5 mb-2">
          {followed.length === 0 && <span className="text-[12px] text-[var(--text-4)]">No authors followed yet.</span>}
          {followed.map((a) => (
            <span key={a} className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11.5px] bg-[var(--surface-3)] text-[var(--text-2)]">
              {a}
              <button onClick={() => removeAuthor(a)} aria-label={`Stop following ${a}`} className="hover:text-[var(--contra)] ml-0.5 t-all"><X size={10} /></button>
            </span>
          ))}
        </div>
        <form onSubmit={(e) => { e.preventDefault(); addAuthor(); }} className="flex gap-1.5 max-w-[380px]">
          <input value={authorInput} onChange={(e) => setAuthorInput(e.target.value)}
            aria-label="Author name" placeholder="Follow an author by name…"
            className="flex-1 px-2.5 py-1.5 text-[12.5px] bg-[var(--surface-1)] border border-[var(--line)] rounded-[var(--r-sm)] text-[var(--text-1)] placeholder-[var(--text-4)] focus:outline-none focus:border-[var(--gen-line)]" />
          <button type="submit" aria-label="Follow author" disabled={!authorInput.trim()}
            className="flex items-center px-2.5 py-1.5 rounded-[var(--r-sm)] bg-[var(--gen-dim)] border border-[var(--gen-line)] text-[var(--gen-text)] text-[12px] font-medium disabled:opacity-40"><Plus size={13} /></button>
        </form>

        {/* Citation results */}
        {citeGroups && (
          <div className="mt-4 space-y-3">
            {citeGroups.length === 0 ? (
              <div className="text-[12.5px] text-[var(--text-3)]">No new papers citing your library right now.</div>
            ) : citeGroups.map((g) => (
              <div key={g.cited_paper_id}>
                <div className="text-[11.5px] text-[var(--text-3)] mb-1.5 clamp-1">
                  <span className="text-[var(--gen-text)] font-medium">Cited by</span> {g.cited_title}
                </div>
                <div className="space-y-2">{g.citers.map((p, i) => <AlertCard key={i} p={p} addingIds={addingIds} onAdd={addToLibrary} />)}</div>
              </div>
            ))}
          </div>
        )}

        {/* Author results */}
        {authorGroups && (
          <div className="mt-4 space-y-3">
            {authorGroups.length === 0 ? (
              <div className="text-[12.5px] text-[var(--text-3)]">No new papers from followed authors.</div>
            ) : authorGroups.map((g) => (
              <div key={g.author}>
                <div className="text-[11.5px] text-[var(--text-3)] mb-1.5">
                  <span className="text-[var(--gen-text)] font-medium">New from</span> {g.author}
                </div>
                <div className="space-y-2">{g.papers.map((p, i) => <AlertCard key={i} p={p} addingIds={addingIds} onAdd={addToLibrary} />)}</div>
              </div>
            ))}
          </div>
        )}
      </Card>

      {results.length > 0 && (
        <div className="fade-up space-y-6">
          <Card>
            <div className="flex items-center gap-2">
              <CheckCircle2 size={16} className="text-[var(--support)]" />
              <span className="text-[13px] text-[var(--text-1)]">
                Found <span className="font-medium">{totalStrong}</span> strong match{totalStrong !== 1 ? "es" : ""} across {results.length} topic{results.length !== 1 ? "s" : ""}
              </span>

            </div>
          </Card>

          {sourcesFailed.length > 0 && (
            <div className="bg-[var(--nuance-dim)] border border-[var(--nuance-line)] rounded-[var(--r-lg)] p-3.5 flex items-start gap-2.5">
              <AlertCircle size={15} className="text-[var(--nuance)] mt-0.5 shrink-0" />
              <div className="text-[12.5px] text-[var(--text-2)] leading-relaxed">
                {sourcesFailed.join(" and ")} {sourcesFailed.length === 1 ? "was" : "were"} unavailable this scan. The results are from the sources that responded.
              </div>
            </div>
          )}

          {results.map((digest, di) => {
            const strong = digest.papers.filter((p) =>
              p.relevance_tier === "highly_relevant" || p.relevance_tier === "related"
            );
            const tangential = digest.papers.filter((p) =>
              p.relevance_tier === "tangential" || !p.relevance_tier
            );

            return (
              <div key={di}>
                <div className="flex items-center gap-2 mb-3">
                  <h2 className="text-[14px] font-semibold text-[var(--text-1)]">{digest.topic}</h2>
                  <span className="text-[11.5px] text-[var(--text-3)]">
                    {digest.papers_relevant} relevant of {digest.papers_found} found
                  </span>
                </div>

                {digest.papers.length === 0 ? (
                  <Card><div className="text-[13px] text-[var(--text-3)] py-2">No papers found for this topic.</div></Card>
                ) : strong.length === 0 ? (
                  <>
                    <div className="text-[12px] text-[var(--text-3)] mb-2.5">
                      No close matches. These are broader papers from the field.
                    </div>
                    <div className="space-y-2.5">{tangential.map(renderPaper)}</div>
                  </>
                ) : (
                  <div className="space-y-2.5">
                    {strong.map(renderPaper)}
                    {tangential.length > 0 && (
                      <div>
                        <button onClick={() => setShowTangential((s) => ({ ...s, [di]: !s[di] }))}
                          className="text-[12px] text-[var(--gen-text)] font-medium hover:underline my-1">
                          {showTangential[di] ? "Hide" : "Show"} {tangential.length} broader field match{tangential.length !== 1 ? "es" : ""}
                        </button>
                        {showTangential[di] && (
                          <div className="space-y-2.5 mt-2.5">{tangential.map(renderPaper)}</div>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {!showConfig && results.length === 0 && !loading && (
        <EmptyState icon={<Radar size={20} />} title="No results yet"
          hint={savedTopics.length === 0 ? "Add topics above to start monitoring." : "Run a scan to see new papers."} />
      )}
    </div>
  );
}
