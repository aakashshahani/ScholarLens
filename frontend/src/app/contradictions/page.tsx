"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { api, errorText, waitForJob, isAbortError, Paper, ContradictionResult, EvidenceStrength, Verdict } from "@/lib/api";
import { PageHeader, Card, EmptyState, Spinner, PrimaryButton, Claim, REL } from "@/components/ui";
import { SharePanel } from "@/components/share-panel";
import { Zap, Settings2, AlertCircle, Download, Flag, Share2, Scale } from "lucide-react";
import { cache } from "@/lib/cache";
import { downloadBlob } from "@/lib/download";

// ── Lightweight markdown renderer ────────────────────────────
function MarkdownAnswer({ text }: { text: string }) {
  const lines = text.split("\n");
  const elements: React.ReactNode[] = [];
  let listBuffer: string[] = [];

  const escHtml = (s: string) =>
    s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
     .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  const inlineMd = (s: string) => {
    const e = escHtml(s);
    return e
      .replace(/\*\*(.+?)\*\*/g, '<strong class="text-[var(--text-1)] font-semibold">$1</strong>')
      .replace(/\*(.+?)\*/g, "<em>$1</em>")
      .replace(/`(.+?)`/g, '<code class="mono text-[11px] bg-[var(--surface-3)] px-1 py-0.5 rounded text-[var(--gen-text)]">$1</code>');
  };

  const flushList = (key: string) => {
    if (!listBuffer.length) return;
    elements.push(
      <ul key={key} className="space-y-1 mb-2 pl-0 list-none">
        {listBuffer.map((item, i) => (
          <li key={i} className="flex items-start gap-2 text-[13px] text-[var(--text-1)] leading-[1.6]">
            <span className="mt-[7px] w-[3px] h-[3px] rounded-full bg-[var(--gen)] shrink-0" />
            <span dangerouslySetInnerHTML={{ __html: inlineMd(item) }} />
          </li>
        ))}
      </ul>
    );
    listBuffer = [];
  };

  lines.forEach((raw, idx) => {
    const line = raw.trim();
    if (!line) { flushList(`l${idx}`); return; }
    if (line.startsWith("## ")) {
      flushList(`l${idx}`);
      elements.push(<h2 key={idx} className="text-[13px] font-semibold text-[var(--text-1)] mt-3 mb-1">{line.slice(3)}</h2>);
      return;
    }
    if (line.startsWith("### ")) {
      flushList(`l${idx}`);
      elements.push(<h3 key={idx} className="text-[11.5px] font-semibold text-[var(--text-2)] first-letter:uppercase mt-2 mb-0.5">{line.slice(4)}</h3>);
      return;
    }
    if (line.startsWith("- ") || line.startsWith("* ")) { listBuffer.push(line.slice(2)); return; }
    const numbered = line.match(/^\d+\.\s+(.+)/);
    if (numbered) { listBuffer.push(numbered[1]); return; }
    flushList(`l${idx}`);
    elements.push(
      <p key={idx} className="text-[13px] text-[var(--text-1)] leading-[1.65] mb-1.5"
        dangerouslySetInnerHTML={{ __html: inlineMd(line) }} />
    );
  });
  flushList("end");
  return <div className="space-y-0">{elements}</div>;
}

// ── Evidence-strength badge ──────────────────────────────────
// Renders the computed evidence-strength signal (label + study design + the
// cues that produced it). Independent of the LLM's stronger_evidence verdict.
const STRENGTH_COLOR: Record<string, string> = {
  strong: "var(--support)", moderate: "var(--nuance)", weak: "var(--text-3)",
};
function EvidenceBadge({ es, compact = false }: { es?: EvidenceStrength; compact?: boolean }) {
  if (!es) return null;
  const c = STRENGTH_COLOR[es.label] || "var(--text-3)";
  return (
    <span
      className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[var(--r-sm)] text-[11px] font-medium bg-[var(--surface-3)]"
      style={{ color: c }}
      title={es.signals.length ? es.signals.join(", ") : "no quantitative cues stated"}
    >
      <span className="w-[4px] h-[4px] rounded-full" style={{ background: c }} />
      {es.label} evidence{es.design && !compact ? `, ${es.design}` : ""}
    </span>
  );
}

const PRESETS = {
  quick:    { label: "Quick",    threshold: 0.55, maxPairs: 25,  time: "~30s" },
  balanced: { label: "Balanced", threshold: 0.50, maxPairs: 50,  time: "~2min" },
  deep:     { label: "Deep",     threshold: 0.40, maxPairs: 100, time: "~5min" },
} as const;
type Preset = keyof typeof PRESETS;

// First real (non-unrelated, non-error) relationship — the default selection.
const firstReal = (rows: ContradictionResult[]) =>
  rows.find((r) => r.relationship !== "unrelated" && r.relationship !== "error") || null;

// Cached conflict map for an instant first paint (pages render client-side
// only, after sign-in, so reading localStorage in an initializer is safe).
const cachedResults = () => {
  const c = cache.read<ContradictionResult[]>("contradictions");
  return Array.isArray(c) ? c : [];
};

export default function ContradictionsPage() {
  const [papers, setPapers] = useState<Paper[]>(() => cache.read<Paper[]>("papers") ?? []);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [preset, setPreset] = useState<Preset>("balanced");
  const [results, setResults] = useState<ContradictionResult[]>(cachedResults);
  const [loading, setLoading] = useState(false);
  const [stage, setStage] = useState("");
  const [error, setError] = useState("");
  const [filter, setFilter] = useState<string | null>(null);
  const [paperFilter, setPaperFilter] = useState<string | null>(null);
  const [selected, setSelected] = useState<ContradictionResult | null>(() => firstReal(cachedResults()));
  const [showConfig, setShowConfig] = useState(false);
  const [libraryChanged, setLibraryChanged] = useState(false);
  const [showShare, setShowShare] = useState(false);
  const panelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    api.listPapers().then((p) => { setPapers(p); cache.write("papers", p); }).catch(() => {});

    // First paint came from localStorage (see the state initializers); now
    // replace it with the full persisted set from the backend so the conflict
    // map always shows ALL accumulated relationships — consistent with the
    // dashboard count, not just the last scan's slice.
    const cached = cachedResults();

    // Source of truth: the full relationship table (pure DB read, zero LLM).
    api.listContradictions()
      .then((full) => {
        if (Array.isArray(full)) {
          // The server is the truth even when it says "none": an empty list
          // (papers deleted since) must replace a cache that still names them.
          setResults(full);
          cache.write("contradictions", full);
          if (full.length > 0) {
            setSelected((prev) => (prev && full.some((r) => r.id === prev.id) ? prev : firstReal(full)));
            setShowConfig(false);
          } else {
            setSelected(null);
            setShowConfig(true);
          }
        } else if (!cached || cached.length === 0) {
          // Nothing persisted and nothing cached → first-run config prompt.
          setShowConfig(true);
        }
        // Keep the library-changed fingerprint check for the warning banner.
        api.health().then((h) => {
          const fingerprint = h.library_fingerprint || "default";
          const cachedFingerprint = cache.read<string>("contradictions_fp");
          if (cachedFingerprint && cachedFingerprint !== fingerprint) setLibraryChanged(true);
        }).catch(() => {});
      })
      .catch(() => {
        // Backend unreachable: fall back to whatever was cached; prompt if empty.
        if (!cached || cached.length === 0) setShowConfig(true);
      });
  }, []);

  const p = PRESETS[preset];

  // Aborted on unmount so an in-flight scan stops polling (and setting state).
  const scanAbortRef = useRef<AbortController | null>(null);
  useEffect(() => () => scanAbortRef.current?.abort(), []);

  const handleExport = async (fmt: "markdown" | "json") => {
    try {
      downloadBlob(await api.exportContradictions(fmt), `contradictions.${fmt === "markdown" ? "md" : "json"}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Export failed.");
    }
  };

  // What the owner said about one pair, kept with the pair itself.
  const applyReview = (relId: string, patch: Partial<ContradictionResult>) => {
    const merge = (r: ContradictionResult) => (r.id === relId ? { ...r, ...patch } : r);
    setResults((rows) => { const next = rows.map(merge); cache.write("contradictions", next); return next; });
    setSelected((s) => s && merge(s));
  };

  const select = (r: ContradictionResult) => {
    setSelected(r);
    // One column on a narrow screen: the panel is above the list, so go to it.
    if (window.innerWidth < 1024) requestAnimationFrame(() => panelRef.current?.scrollIntoView({ block: "start" }));
  };

  const runScan = async () => {
    // Keep the current results on screen while scanning — a failed scan must
    // not leave an empty map when the persisted relationships still exist.
    setLoading(true); setFilter(null); setPaperFilter(null); setError("");
    setLibraryChanged(false);
    const stages = ["Extracting claims from papers", "Embedding & comparing claims", "Judging relationships"];
    let si = 0; setStage(stages[0]);
    const ticker = setInterval(() => { si = Math.min(si + 1, stages.length - 1); setStage(stages[si]); }, 3000);

    scanAbortRef.current?.abort();
    const ctrl = new AbortController();
    scanAbortRef.current = ctrl;
    try {
      const start = await api.runContradictions({
        paperIds: selectedIds.length ? selectedIds : undefined,
        similarityThreshold: p.threshold,
        maxPairs: p.maxPairs,
      });
      await waitForJob(start, { signal: ctrl.signal });
      // Reload the full persisted set + refresh fingerprint in parallel
      const [full] = await Promise.all([
        api.listContradictions(),
        api.health().then((h) => {
          cache.write("contradictions_fp", h.library_fingerprint || "default");
        }).catch(() => {}),
      ]);
      setResults(full);
      cache.write("contradictions", full);
      setShowConfig(false);
      setSelected(firstReal(full));
    } catch (e) {
      if (isAbortError(e)) return;
      setError(e instanceof Error ? e.message : "Scan failed.");
    } finally {
      clearInterval(ticker);
      if (!ctrl.signal.aborted) { setLoading(false); setStage(""); }
    }
  }

  const counts: Record<string, number> = {};
  results.forEach((r) => { counts[r.relationship] = (counts[r.relationship] || 0) + 1; });
  const displayResults = results.filter((r) => r.relationship !== "error");

  // Unique papers involved in results
  const involvedPapers = (() => {
    const map = new Map<string, string>();
    displayResults.forEach((r) => {
      map.set(r.claim_a.paper_title, r.claim_a.paper_title);
      map.set(r.claim_b.paper_title, r.claim_b.paper_title);
    });
    return [...map.values()];
  })();

  const relOrder: Record<string, number> = { contradiction: 0, nuance: 1, support: 2, unrelated: 3 };
  const filtered = displayResults
    .filter((r) => {
      if (filter && r.relationship !== filter) return false;
      if (paperFilter && r.claim_a.paper_title !== paperFilter && r.claim_b.paper_title !== paperFilter) return false;
      return true;
    })
    // Keep relationship grouping (contradictions first), but within a group
    // surface the biggest evidence asymmetry first — the most decisive conflicts.
    .sort((a, b) => {
      const ra = relOrder[a.relationship] ?? 9, rb = relOrder[b.relationship] ?? 9;
      if (ra !== rb) return ra - rb;
      return Math.abs(b.evidence_gap?.gap ?? 0) - Math.abs(a.evidence_gap?.gap ?? 0);
    });

  return (
    <div>
      <PageHeader
        title="Contradictions"
        subtitle="Pairs of claims from different papers, and how each pair stands."
        action={
          <div className="flex items-center gap-2 flex-wrap">
            {results.length > 0 && (
              <>
                <Link href="/review" className="flex items-center gap-1.5 px-3 py-2 rounded-[var(--r-md)] border border-[var(--line)] bg-[var(--surface-2)] text-[12.5px] text-[var(--text-2)] t-all hover:border-[var(--line-2)] hover:text-[var(--text-1)]">
                  <Scale size={14} /> Test the judge
                </Link>
                <button onClick={() => setShowShare((s) => !s)} aria-expanded={showShare}
                  className="flex items-center gap-1.5 px-3 py-2 rounded-[var(--r-md)] border border-[var(--line)] bg-[var(--surface-2)] text-[12.5px] text-[var(--text-2)] t-all hover:border-[var(--line-2)] hover:text-[var(--text-1)]">
                  <Share2 size={14} /> Share
                </button>
              </>
            )}
            {results.length > 0 && (
              <button onClick={() => handleExport("markdown")}
                className="flex items-center gap-1.5 px-3 py-2 rounded-[var(--r-md)] border border-[var(--line)] bg-[var(--surface-2)] text-[12.5px] text-[var(--text-2)] t-all hover:border-[var(--line-2)] hover:text-[var(--text-1)]">
                <Download size={14} /> Export
              </button>
            )}
            {papers.length >= 2 && <button onClick={() => setShowConfig((s) => !s)}
              className="flex items-center gap-1.5 px-3 py-2 rounded-[var(--r-md)] border border-[var(--line)] bg-[var(--surface-2)] text-[12.5px] text-[var(--text-2)] t-all hover:border-[var(--line-2)] hover:text-[var(--text-1)]">
              <Settings2 size={14} /> {showConfig ? "Hide scan options" : "New scan"}
            </button>}
          </div>
        }
      />

      {showShare && <SharePanel />}

      {papers.length < 2 ? (
        <EmptyState icon={<Zap size={20} />} title="Add at least two papers"
          hint="Claims are compared between papers, so a scan needs two or more on the same topic."
          action={<Link href="/add-papers" className="px-4 py-2.5 rounded-[var(--r-md)] bg-[var(--gen-solid)] text-white text-[13px] font-medium hover:opacity-90 t-all">Add papers</Link>} />
      ) : (
        <>
          {/* Library changed banner — shows without forcing config */}
          {libraryChanged && !showConfig && (
            <div className="bg-[var(--nuance-dim)] border border-[var(--nuance-line)] rounded-[var(--r-lg)] p-4 mb-4 flex items-center gap-3">
              <AlertCircle size={15} className="text-[var(--nuance)] shrink-0" />
              <div className="flex-1 text-[13px] text-[var(--text-2)]">
                Your library has changed since this scan, so some pairs may be missing.
              </div>
              <button
                onClick={() => { setShowConfig(true); setLibraryChanged(false); }}
                className="text-[12px] text-[var(--gen-text)] font-medium hover:underline shrink-0 t-all"
              >
                Run new scan
              </button>
            </div>
          )}

          {showConfig && (
            <Card className="mb-6 fade-up">
              <div className="mb-5">
                <div className="text-[11px] font-medium text-[var(--text-3)] first-letter:uppercase mb-2.5">Scan depth</div>
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                  {(Object.entries(PRESETS) as [Preset, typeof PRESETS[Preset]][]).map(([key, val]) => (
                    <button key={key} onClick={() => setPreset(key)}
                      className={`p-3 rounded-[var(--r-md)] border text-left t-all ${preset === key ? "bg-[var(--gen-dim)] border-[var(--gen-line)] text-[var(--text-1)]" : "bg-[var(--surface-1)] border-[var(--line)] text-[var(--text-2)] hover:border-[var(--line-2)]"}`}>
                      <div className="text-[13px] font-medium mb-0.5">{val.label}</div>
                      <div className="text-[11px] text-[var(--text-3)]">{val.time}</div>
                    </button>
                  ))}
                </div>
                <div className="text-[11px] text-[var(--text-3)] mt-2">
                  {p.label}: compares up to {p.maxPairs} claim pairs across papers
                  {preset === "deep" && ", thorough but slow"}
                  {preset === "quick" && ", fast but may miss some pairs"}
                </div>
              </div>

              <div className="mb-5">
                <div className="text-[11px] font-medium text-[var(--text-3)] first-letter:uppercase mb-2.5">Papers (choose none to scan all)</div>
                <div className="flex flex-wrap gap-1.5">
                  {papers.map((p) => {
                    const active = selectedIds.includes(p.id);
                    return (
                      <button key={p.id} onClick={() => setSelectedIds((ids) => active ? ids.filter((x) => x !== p.id) : [...ids, p.id])}
                        className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-[var(--r-md)] text-[12px] border t-all ${active ? "bg-[var(--gen-dim)] text-[var(--gen-text)] border-[var(--gen-line)]" : "bg-[var(--surface-2)] text-[var(--text-2)] border-[var(--line)] hover:border-[var(--line-2)] hover:text-[var(--text-1)]"}`}>
                        {p.title.length > 40 ? p.title.slice(0, 40) + "…" : p.title}
                      </button>
                    );
                  })}
                </div>
              </div>

              <PrimaryButton onClick={runScan} disabled={loading}>
                <Zap size={15} /> {loading ? "Scanning…" : `Run ${p.label.toLowerCase()} scan`}
              </PrimaryButton>
            </Card>
          )}

          {loading && (
            <Card className="mb-6">
              <div className="flex items-center gap-3">
                <Spinner />
                <div>
                  <div className="text-[13px] text-[var(--text-1)] font-medium">{stage}</div>
                  <div className="text-[11px] text-[var(--text-3)] mt-0.5">Expected time: {p.time}</div>
                </div>
              </div>
            </Card>
          )}

          {error && (
            <div className="bg-[var(--contra-dim)] border border-[var(--contra-line)] rounded-[var(--r-lg)] p-4 mb-6 flex items-start gap-3">
              <AlertCircle size={16} className="text-[var(--contra)] mt-0.5 shrink-0" />
              <div>
                <div className="text-[13px] text-[var(--contra)] font-medium">Scan failed</div>
                <div className="text-[12px] text-[var(--text-2)] mt-0.5">{error}</div>
              </div>
            </div>
          )}

          {results.length > 0 && (
            <div className="fade-up">
              <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4">
                {(["contradiction", "nuance", "support", "unrelated"] as const).map((type) => {
                  const on = filter === type;
                  return (
                    <button key={type} onClick={() => setFilter(on ? null : type)} aria-pressed={on}
                      className={`relative bg-[var(--surface-2)] border rounded-[var(--r-lg)] p-4 text-left overflow-hidden t-all lift ${on ? "border-[var(--gen-line)] bg-[var(--surface-3)]" : "border-[var(--line)]"}`}>
                      <div className="font-display text-[24px] leading-none tabular-nums" style={{ color: REL[type].c }}>{counts[type] || 0}</div>
                      <div className="text-[12.5px] text-[var(--text-2)] mt-1.5">{{ contradiction: "contradict", nuance: "agree only in part", support: "support each other", unrelated: "unrelated" }[type]}</div>
                      <div className="absolute bottom-0 left-0 right-0 h-[2px]" style={{ background: REL[type].c }} />
                    </button>
                  );
                })}
              </div>

              {involvedPapers.length > 1 && (
                <div className="flex items-center gap-3 flex-wrap mb-4 text-[13px] text-[var(--text-2)]">
                  <label className="flex items-center gap-2 min-w-0 max-w-full">
                    Paper
                    <select value={paperFilter ?? ""} onChange={(e) => setPaperFilter(e.target.value || null)}
                      className="min-w-0 max-w-[420px] bg-[var(--surface-2)] border border-[var(--line-2)] rounded-[var(--r-md)] px-2.5 py-2 text-[13px] text-[var(--text-1)]">
                      <option value="">All {involvedPapers.length} papers</option>
                      {involvedPapers.map((title) => <option key={title} value={title}>{title}</option>)}
                    </select>
                  </label>
                  {(filter || paperFilter) && (
                    <>
                      <span role="status">{filtered.length} of {displayResults.length} pairs</span>
                      <button onClick={() => { setFilter(null); setPaperFilter(null); }} className="text-[var(--gen-text)] font-medium hover:underline">Clear filters</button>
                    </>
                  )}
                </div>
              )}

              <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_340px] gap-4">
                <div className="space-y-3">
                  {filtered.length === 0 ? (
                    <div className="text-[13px] text-[var(--text-3)] text-center py-8">No results match the current filters.</div>
                  ) : filtered.map((r) => {
                    const isSel = selected?.id === r.id;
                    return (
                      <button key={r.id} onClick={() => select(r)} aria-pressed={isSel}
                        className={`w-full text-left bg-[var(--surface-2)] border rounded-[var(--r-lg)] p-4 t-all ${isSel ? "bg-[var(--surface-3)]" : "border-[var(--line)] hover:border-[var(--line-2)]"}`}
                        style={isSel ? { borderColor: (REL[r.relationship] ?? REL["unrelated"]).c } : {}}>
                        <TensionPair r={r} />
                      </button>
                    );
                  })}
                </div>
                <div ref={panelRef} className="max-lg:order-first scroll-mt-16 lg:sticky lg:top-6 self-start min-w-0">
                  {selected ? (
                    <Adjudication key={selected.id} r={selected} onReview={(patch) => applyReview(selected.id, patch)} />
                  ) : (
                    <Card><div className="text-[13px] text-[var(--text-3)] text-center py-8">Select a pair to see the model&apos;s reasoning.</div></Card>
                  )}
                </div>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}

function TensionPair({ r }: { r: ContradictionResult }) {
  const s = REL[r.relationship] ?? REL["unrelated"];
  return (
    <div>
      <div className="flex items-center gap-2 mb-3">
        <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-medium first-letter:uppercase" style={{ background: s.dim, color: `color-mix(in oklab, ${s.c} 82%, white)` }}>
          <span className="w-[5px] h-[5px] rounded-full" style={{ background: s.c }} />{s.label}
        </span>
        <span className="text-[11px] text-[var(--text-4)] first-letter:uppercase">{r.category}</span>
        {r.user_label && r.user_label !== r.relationship && (
          <span className="text-[11px]" style={{ color: REL[r.user_label].c }}>you: {r.user_label}</span>
        )}
        <span className="ml-auto mono text-[11px] text-[var(--text-4)]">{r.similarity ? `similarity ${r.similarity.toFixed(2)}` : ""}</span>
      </div>
      <div className="grid sm:grid-cols-[1fr_auto_1fr] gap-3 items-center">
        <div>
          <div className="text-[11px] text-[var(--text-4)] mb-1 clamp-1">{r.claim_a.paper_title}</div>
          <Claim className="clamp-2 block">{r.claim_a.text}</Claim>
          {r.claim_a.evidence_strength && (
            <div className="mt-1.5"><EvidenceBadge es={r.claim_a.evidence_strength} compact /></div>
          )}
        </div>
        <div aria-hidden className="w-12 max-sm:hidden">
          <div className="h-[2px] w-full" style={{ background: s.line }} />
        </div>
        <div className="max-sm:border-t max-sm:border-[var(--line)] max-sm:pt-3">
          <div className="text-[11px] text-[var(--text-4)] mb-1 clamp-1">{r.claim_b.paper_title}</div>
          <Claim className="clamp-2 block">{r.claim_b.text}</Claim>
          {r.claim_b.evidence_strength && (
            <div className="mt-1.5"><EvidenceBadge es={r.claim_b.evidence_strength} compact /></div>
          )}
        </div>
      </div>
    </div>
  );
}

function Adjudication({ r, onReview }: { r: ContradictionResult; onReview: (patch: Partial<ContradictionResult>) => void }) {
  const s = REL[r.relationship] ?? REL["unrelated"];
  const stronger = r.stronger_evidence === "paper_a" ? r.claim_a.paper_title
    : r.stronger_evidence === "paper_b" ? r.claim_b.paper_title : null;

  return (
    <Card className="fade-up">
      <div className="flex items-center gap-2 mb-4">
        <span className="w-2 h-2 rounded-full" style={{ background: s.c }} />
        <span className="text-[12px] font-medium first-letter:uppercase" style={{ color: s.c }}>{r.relationship}</span>
        <span className="ml-auto text-[11px] text-[var(--text-4)] first-letter:uppercase">{r.category}</span>
      </div>

      {/* Resolution first — the actionable output the researcher needs */}
      {r.resolution && (
        <div className="mb-4 p-3 rounded-[var(--r-md)] bg-[var(--gen-dim)] border border-[var(--gen-line)]">
          <div className="text-[11px] font-semibold text-[var(--gen-text)] first-letter:uppercase mb-1.5">Path to resolution</div>
          <div className="text-[12.5px] text-[var(--text-1)] leading-[1.65]">{r.resolution}</div>
        </div>
      )}
      {stronger && (() => {
        // Compare the LLM's call against the deterministic computed gap so the
        // two evidence sections read as "model's opinion + whether the stated
        // cues back it up", not two redundant "stronger evidence" lines.
        const llmSide = r.stronger_evidence === "paper_a" ? "claim_a"
          : r.stronger_evidence === "paper_b" ? "claim_b" : null;
        const computed = r.evidence_gap?.stronger;
        const agree = llmSide && computed && computed !== "neither"
          ? (llmSide === computed ? "agree" : "differ") : null;
        return (
          <div className="mb-4 pb-4 border-b border-[var(--line)]">
            <div className="text-[11px] font-medium text-[var(--text-3)] first-letter:uppercase mb-1.5">Which paper the model finds stronger</div>
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-[12.5px] text-[var(--support)] font-medium">{stronger}</span>
              {agree === "agree" && (
                <span className="text-[11px] px-1.5 py-0.5 rounded-full bg-[var(--support-dim)] text-[var(--support)] border border-[var(--support-line)] first-letter:uppercase">stated cues agree</span>
              )}
              {agree === "differ" && (
                <span className="text-[11px] px-1.5 py-0.5 rounded-full bg-[var(--nuance-dim)] text-[var(--nuance)] border border-[var(--nuance-line)] first-letter:uppercase">stated cues differ</span>
              )}
            </div>
          </div>
        );
      })()}
      {/* Computed evidence strength — independent of the LLM's stronger_evidence
          verdict above. Derived from the cues each claim states. */}
      {(r.claim_a.evidence_strength || r.claim_b.evidence_strength) && (
        <div className="mb-4 pb-4 border-b border-[var(--line)]">
          <div className="text-[11px] font-medium text-[var(--text-3)] first-letter:uppercase mb-2">Evidence each claim states</div>
          <div className="space-y-2">
            {([
              { claim: r.claim_a, key: "claim_a" as const },
              { claim: r.claim_b, key: "claim_b" as const },
            ]).map(({ claim, key }) => {
              const es = claim.evidence_strength;
              const winner = r.evidence_gap?.stronger === key;
              return (
                <div key={key}
                  className={`p-2.5 rounded-[var(--r-md)] border ${winner ? "border-[var(--support-line)] bg-[var(--support-dim)]" : "border-[var(--line)] bg-[var(--surface-1)]"}`}>
                  <div className="flex items-center justify-between gap-2 mb-1.5">
                    <span className="text-[11px] text-[var(--text-4)] clamp-1">{claim.paper_title}</span>
                    <EvidenceBadge es={es} />
                  </div>
                  {es?.signals?.length ? (
                    <div className="flex flex-wrap gap-1">
                      {es.signals.map((sig, i) => (
                        <span key={i} className="text-[11px] px-1.5 py-0.5 rounded-[var(--r-sm)] bg-[var(--surface-3)] text-[var(--text-3)]">{sig}</span>
                      ))}
                    </div>
                  ) : (
                    <span className="text-[11px] text-[var(--text-4)]">No quantitative cues stated</span>
                  )}
                </div>
              );
            })}
          </div>
          {r.evidence_gap && r.evidence_gap.stronger !== "neither" && (
            <div className="text-[11px] text-[var(--text-3)] mt-2 leading-[1.5]">
              {(r.evidence_gap.stronger === "claim_a" ? r.claim_a.paper_title : r.claim_b.paper_title)} is better supported by stated evidence (gap {Math.abs(r.evidence_gap.gap).toFixed(2)}).
            </div>
          )}
        </div>
      )}

      <div className="text-[11px] font-medium text-[var(--text-3)] first-letter:uppercase mb-2">{r.relationship === "contradiction" ? "Why they disagree" : "How they relate"}</div>
      <MarkdownAnswer text={r.explanation || ""} />

      <YourVerdict r={r} onReview={onReview} />
    </Card>
  );
}

/** The owner's own label and note. Picking the judge's label agrees with it; any other corrects it. */
function YourVerdict({ r, onReview }: { r: ContradictionResult; onReview: (patch: Partial<ContradictionResult>) => void }) {
  const [note, setNote] = useState(r.user_note ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const label = r.user_label ?? null;

  const run = async (work: () => Promise<Partial<ContradictionResult>>) => {
    setBusy(true); setError("");
    try { onReview(await work()); } catch (e) { setError(errorText(e, "That wasn't saved. Try again.")); }
    setBusy(false);
  };
  const save = (next: Verdict | null) => run(async () => {
    const { user_label, user_note, user_feedback } = await api.saveReview(r.id, next, note);
    if (!next) setNote("");
    return { user_label, user_note, user_feedback };
  });
  const flag = () => run(async () => {
    await api.contradictionFeedback(r.id, "flag");
    return { user_label: null, user_feedback: "flag" };
  });
  const chip = "px-2.5 py-1.5 rounded-[var(--r-md)] text-[11.5px] border t-all disabled:opacity-50";
  const off = "bg-[var(--surface-1)] text-[var(--text-3)] border-[var(--line)] hover:border-[var(--line-2)] hover:text-[var(--text-1)]";

  return (
    <div className="mt-4 pt-4 border-t border-[var(--line)]">
      <div className="text-[11px] font-medium text-[var(--text-3)] first-letter:uppercase mb-1.5">What do you say it is?</div>
      <div className="flex flex-wrap gap-1.5 mb-2">
        {(["contradiction", "nuance", "support", "unrelated"] as const).map((v) => (
          <button key={v} onClick={() => save(v)} disabled={busy} aria-pressed={label === v} className={`${chip} ${label === v ? "" : off}`}
            style={label === v ? { background: REL[v].dim, color: REL[v].c, borderColor: REL[v].line } : undefined}>
            {REL[v].label}
          </button>
        ))}
        <button onClick={flag} disabled={busy} aria-pressed={r.user_feedback === "flag"}
          className={`${chip} flex items-center gap-1.5 ${r.user_feedback === "flag" ? "bg-[var(--nuance-dim)] text-[var(--nuance)] border-[var(--nuance-line)]" : off}`}>
          <Flag size={12} /> Not sure
        </button>
      </div>
      {label && (
        <>
          <textarea value={note} onChange={(e) => setNote(e.target.value)} maxLength={2000} rows={2} aria-label="Your note" placeholder="Why? (optional)"
            className="w-full bg-[var(--surface-1)] border border-[var(--line)] rounded-[var(--r-md)] px-2.5 py-2 text-[12px] text-[var(--text-1)] placeholder:text-[var(--text-4)] outline-none focus:border-[var(--gen-line)]" />
          <div className="flex items-center gap-3 mt-1 mb-2 text-[11.5px]">
            <button onClick={() => save(label)} disabled={busy || note.trim() === (r.user_note ?? "")} className="text-[var(--gen-text)] font-medium disabled:opacity-40">Save note</button>
            <button onClick={() => save(null)} disabled={busy} className="text-[var(--text-3)] hover:text-[var(--text-1)]">Clear my verdict</button>
          </div>
        </>
      )}
      {error && <div role="alert" className="text-[11.5px] text-[var(--contra)] mb-1.5">{error}</div>}
      <div className="text-[11px] text-[var(--text-4)]">
        {r.user_feedback === "agree" ? "You agree with the judge."
          : r.user_feedback === "disagree" && label ? "You corrected the judge. Reports and exports show your label, and this pair is left out of hypotheses."
          : r.user_feedback === "disagree" ? "You marked this as mislabeled, so it is left out of hypotheses and reports. Pick what it should be."
          : r.user_feedback === "flag" ? "Left out of shared reports until you decide."
          : "Pick the judge's own label to agree with it, or another to correct it."}
      </div>
    </div>
  );
}
