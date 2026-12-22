"use client";

/**
 * Dashboard: how the claims in the library stand against each other, the strongest
 * disagreement, and what to look at next. Every number is real: no invented deltas,
 * scores, or trends. A new account sees the three steps instead.
 */

import { useEffect, useState } from "react";
import Link from "next/link";
import { api, errorText, HealthStatus, Paper, Insight, Hypothesis, GraphPayload } from "@/lib/api";
import { cache } from "@/lib/cache";
import { Loader2, Plus } from "lucide-react";
import { PageHeader, REL, SkeletonCard } from "@/components/ui";

interface RelCounts { contradiction: number; support: number; nuance: number; unrelated: number; }
interface TopContra { explanation: string; paper_a: string; paper_b: string; }

// Strip leading markdown heading chars + fix common Windows-1252 mojibake
function cleanHeadline(s: string): string {
  return s
    .replace(/^#+\s*/, "")
    .replace(/â€¦/g, "…")
    .replace(/â€™/g, "’")
    .replace(/â€œ/g, "“")
    .replace(/Ã©/g, "é")
    .replace(/Ã /g, "à")
    .trim();
}

// The headline contradiction card, from the (priority-ordered) insight feed.
function topContraFrom(rows: Insight[]): TopContra | null {
  const contra = rows.find((i) => i.type === "contradiction");
  if (!contra) return null;
  return {
    explanation: cleanHeadline(contra.detail || contra.headline),
    paper_a: contra.papers?.[0] || "",
    paper_b: contra.papers?.[1] || "",
  };
}

// Most-connected papers in the graph, by summed claim degree.
function topicsFrom(g: GraphPayload | null): { title: string; links: number }[] {
  if (!g?.nodes?.length) return [];
  const byPaper: Record<string, number> = {};
  g.nodes.forEach((n) => {
    byPaper[n.paper_title] = (byPaper[n.paper_title] || 0) + (n.degree || 0);
  });
  return Object.entries(byPaper)
    .map(([title, links]) => ({ title, links }))
    .sort((a, b) => b.links - a.links)
    .slice(0, 5);
}

const REQUIRED = ["summary", "methods", "findings", "limitations", "key_claims", "research_gaps"];
const card = "bg-[var(--surface-2)] border border-[var(--line)] rounded-[var(--r-lg)] p-5";
const plural = (n: number, one: string, many = one + "s") => `${n} ${n === 1 ? one : many}`;

export default function Dashboard() {
  // Cache-first: stale data paints from the initializers (the page renders
  // client-side only, after sign-in), then the effect refreshes everything.
  const [health, setHealth]       = useState<HealthStatus | null>(() => cache.read<HealthStatus>("health"));
  const [papers, setPapers]       = useState<Paper[]>(() => cache.read<Paper[]>("papers") ?? []);
  const [loaded, setLoaded]       = useState(() => cache.read<Paper[]>("papers") !== null);
  const [insights, setInsights]   = useState<Insight[]>(() => cache.read<Insight[]>("insights_short") ?? []);
  const [relCounts, setRelCounts] = useState<RelCounts | null>(() => cache.read<RelCounts>("rel_counts"));
  const [topContra, setTopContra] = useState<TopContra | null>(() => topContraFrom(cache.read<Insight[]>("insights_long") ?? []));
  const [topHypo, setTopHypo]     = useState<Hypothesis | null>(() => cache.read<Hypothesis[]>("hypotheses")?.[0] ?? null);
  const [topics, setTopics]       = useState<{ title: string; links: number }[]>(() => topicsFrom(cache.read<GraphPayload>("graph")));
  const [error, setError]         = useState("");

  useEffect(() => {
    // ── Fire all API calls in parallel ────────────────────────────────────
    Promise.allSettled([
      api.health()
        .then((h) => { setHealth(h); cache.write("health", h); })
        .catch((e) => setError(errorText(e, "No answer from the server"))),
      api.listPapers()
        .then((p) => { setPapers(p); setLoaded(true); cache.write("papers", p); }),
      api.contradictionCount()
        .then((d) => { const c = d.counts || null; setRelCounts(c); if (c) cache.write("rel_counts", c); }),
      // One insights fetch, not two — the short feed is just the first slice of
      // the long list (same endpoint, same ordering). Saves a round trip.
      api.insights({ limit: 30 })
        .then((rows) => {
          cache.write("insights_long", rows);
          const contra = topContraFrom(rows);
          if (contra) setTopContra(contra);
          const shortList = rows.slice(0, 8);
          setInsights(shortList);
          cache.write("insights_short", shortList);
        }),
      api.getCachedHypotheses()
        .then((hyps) => {
          if (hyps && hyps.length > 0) { setTopHypo(hyps[0]); cache.write("hypotheses", hyps); }
        }),
    ]);

    // Graph topics: live fetch (no compute — reads existing relationships).
    api.graph({ compute: false })
      .then((g) => { cache.write("graph", g); const t = topicsFrom(g); if (t.length) setTopics(t); })
      .catch(() => {});
  }, []);

  const analyzed = papers.filter((p) => {
    const types = new Set(p.analysis_types || []);
    return REQUIRED.every((t) => types.has(t));
  }).length;
  // Only flag papers with zero analyses — those are freshly uploaded and queued.
  // Papers with partial analyses are old/failed runs, not actively processing.
  const waiting = papers.filter((p) => (p.analysis_types?.length ?? 0) === 0).length;
  // The server's per-user count is authoritative; the loaded list is capped
  // at one page, so it only stands in until health() answers.
  const paperCount = health?.papers ?? papers.length;
  const links = relCounts ? relCounts.contradiction + relCounts.support + relCounts.nuance : 0;

  // Show gap insights regardless of which papers appeared in contradiction cards.
  // A dedup that skipped every paper in a relationship meant that, after a
  // scan, no gap insight ever surfaced. The two cards show different signals.
  const gapInsight = insights.find((i) => i.type === "gap") || null;

  if (error) return (
    <div role="alert" className="bg-[var(--contra-dim)] border border-[var(--contra-line)] rounded-[var(--r-lg)] p-5">
      <p className="text-[var(--contra)] text-[14px] font-medium">Your library couldn&apos;t be loaded</p>
      <p className="text-[var(--text-2)] text-[13px] mt-1.5">{error}. Your papers are safe. Reload the page in a minute to try again.</p>
    </div>
  );

  const addPapers = (
    <Link href="/add-papers"
      className="flex items-center gap-1.5 px-4 py-2.5 rounded-[var(--r-md)] bg-[var(--gen-solid)] text-white text-[13px] font-medium hover:opacity-90 t-all">
      <Plus size={15} /> Add papers
    </Link>
  );

  if (!loaded) return <><PageHeader title="Dashboard" /><div className="space-y-3"><SkeletonCard /><SkeletonCard /></div></>;
  if (paperCount === 0) return <><PageHeader title="Dashboard" /><GettingStarted action={addPapers} /></>;

  return (
    <div>
      <PageHeader
        title="Dashboard"
        subtitle={`${plural(paperCount, "paper")}, ${analyzed === papers.length ? "all analyzed" : `${analyzed} fully analyzed`}`}
        action={addPapers}
      />

      {waiting > 0 && (
        <div className="flex items-center gap-3 bg-[var(--gen-dim)] border border-[var(--gen-line)] rounded-[var(--r-lg)] px-4 py-3 mb-4 text-[13px] text-[var(--text-2)]">
          <Loader2 size={14} className="text-[var(--gen-text)] animate-spin shrink-0" />
          <span className="flex-1">{plural(waiting, "paper is", "papers are")} waiting for analysis.</span>
          <Link href="/library" className="shrink-0 text-[var(--gen-text)] font-medium hover:underline">Check progress</Link>
        </div>
      )}

      <Balance counts={relCounts} links={links} enough={paperCount > 1} />

      <div className="grid lg:grid-cols-[3fr_2fr] gap-4 mb-4">
        <section className={`${card} flex flex-col`}>
          <h2 className="font-display text-[17px] mb-3">Latest contradiction</h2>
          {topContra ? (
            <>
              <div className="border-l-2 border-[var(--contra)] pl-3.5 mb-4 text-[13.5px] leading-snug">
                <div className="font-medium">{topContra.paper_a}</div>
                <div className="text-[var(--contra)] text-[12.5px] my-1">contradicts</div>
                <div className="font-medium">{topContra.paper_b}</div>
              </div>
              <p className="text-[14px] text-[var(--text-2)] leading-relaxed clamp-5 mb-4">{topContra.explanation}</p>
              <Link href="/contradictions" className="cardlink mt-auto">See both claims</Link>
            </>
          ) : (
            <Nothing text="No contradictions found yet." href="/contradictions" cta="Run a scan" />
          )}
        </section>
        <div className="grid sm:grid-cols-2 lg:grid-cols-1 gap-4">
          <section className={`${card} flex flex-col`}>
            <h2 className="font-display text-[17px] mb-2">Open question</h2>
            {gapInsight ? (
              <>
                <p className="text-[13.5px] text-[var(--text-2)] leading-relaxed clamp-4 mb-3">{cleanHeadline(gapInsight.headline)}</p>
                <Link href="/contradictions" className="cardlink mt-auto">See the pairs behind it</Link>
              </>
            ) : (
              <Nothing text="Gaps in the evidence show up here once papers are analyzed." href="/library" cta="Check your library" />
            )}
          </section>
          <section className={`${card} flex flex-col`}>
            <h2 className="font-display text-[17px] mb-2">Suggested hypothesis</h2>
            {topHypo ? (
              <>
                <p className="text-[13.5px] text-[var(--text-2)] leading-relaxed clamp-4 mb-3">{topHypo.statement}</p>
                <Link href="/hypotheses" className="cardlink mt-auto">See all hypotheses</Link>
              </>
            ) : (
              <Nothing text="Nothing generated yet. Hypotheses are built from your gaps and conflicts." href="/hypotheses" cta="Generate hypotheses" />
            )}
          </section>
        </div>
      </div>

      <div className="grid lg:grid-cols-[3fr_2fr] gap-4">
        <section className={card}>
          <div className="flex items-baseline justify-between mb-2">
            <h2 className="font-display text-[17px]">Recently added</h2>
            <Link href="/library" className="cardlink">Open library</Link>
          </div>
          <ul className="divide-y divide-[var(--line)]">
            {papers.slice(0, 5).map((p) => (
              <li key={p.id}>
                <Link href={`/paper/${p.id}`} className="group flex items-baseline gap-4 py-2.5">
                  <span className="flex-1 min-w-0">
                    <span className="block text-[13.5px] text-[var(--text-1)] leading-snug group-hover:underline">{p.title}</span>
                    <span className="block text-[12px] text-[var(--text-3)] mt-0.5">{[(p.authors || []).slice(0, 2).join(", "), p.year].filter(Boolean).join(", ")}</span>
                  </span>
                  <span className="shrink-0 text-[12px] text-[var(--text-3)] tabular-nums">{p.analysis_types?.length || 0} of 6 analyses</span>
                </Link>
              </li>
            ))}
          </ul>
        </section>
        <section className={card}>
          <h2 className="font-display text-[17px] mb-3">Most connected papers</h2>
          {topics.length ? (
            <ul className="space-y-3">
              {topics.map((t) => (
                <li key={t.title}>
                  <div className="flex gap-3 text-[13px] text-[var(--text-2)]">
                    <span className="clamp-1 flex-1">{t.title}</span>
                    <span className="tabular-nums text-[12px] text-[var(--text-3)]">{plural(t.links, "link")}</span>
                  </div>
                  <div className="mt-1.5 h-[3px] rounded-full bg-[var(--surface-3)] overflow-hidden">
                    <div className="h-full rounded-full bg-[var(--text-3)]" style={{ width: `${(t.links / (topics[0].links || 1)) * 100}%` }} />
                  </div>
                </li>
              ))}
            </ul>
          ) : (
            <Nothing text="Links between papers appear after a scan." href="/contradictions" cta="Run a scan" />
          )}
        </section>
      </div>
    </div>
  );
}

/** How the claims in the library stand against each other, as one bar. */
function Balance({ counts, links, enough }: { counts: RelCounts | null; links: number; enough: boolean }) {
  if (!counts || links === 0) return (
    <section className={`${card} mb-4`}>
      <h2 className="font-display text-[17px] mb-2">Do your papers agree?</h2>
      {enough
        ? <Nothing text="Run a scan to compare claims across your papers." href="/contradictions" cta="Run a scan" />
        : <Nothing text="Add at least one more paper, so there is something to compare." href="/add-papers" cta="Add papers" />}
    </section>
  );
  const parts = [
    { type: "contradiction", text: counts.contradiction === 1 ? "contradiction" : "contradictions" },
    { type: "nuance", text: "agree only in part" },
    { type: "support", text: "support each other" },
  ] as const;
  return (
    <section className={`${card} mb-4`}>
      <h2 className="font-display text-[17px] mb-4">{plural(links, "linked pair")} of claims across your papers</h2>
      <div className="flex gap-[2px] h-2.5 mb-4" aria-hidden>
        {parts.filter((p) => counts[p.type] > 0).map((p) => (
          <div key={p.type} className="rounded-[3px]" style={{ flexGrow: counts[p.type], flexBasis: 6, background: REL[p.type].c }} />
        ))}
      </div>
      <ul className="flex flex-wrap gap-x-9 gap-y-3">
        {parts.map((p) => (
          <li key={p.type}>
            <Link href="/contradictions" className="group flex items-baseline gap-2">
              <span className="w-2 h-2 rounded-[2px]" style={{ background: REL[p.type].c }} />
              <span className="font-display text-[22px] leading-none tabular-nums">{counts[p.type]}</span>
              <span className="text-[13px] text-[var(--text-2)] group-hover:underline">{p.text}</span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}

function Nothing({ text, href, cta }: { text: string; href: string; cta: string }) {
  return (
    <>
      <p className="text-[13.5px] text-[var(--text-3)] leading-relaxed mb-3">{text}</p>
      <Link href={href} className="cardlink mt-auto">{cta}</Link>
    </>
  );
}

/** What a new account sees: the order things happen in, and the one thing to do now. */
function GettingStarted({ action }: { action: React.ReactNode }) {
  const steps = [
    { t: "Add two or more papers on one topic", d: "Upload PDFs, or import from arXiv, Semantic Scholar and OpenAlex." },
    { t: "Each paper is analyzed", d: "You get a summary, methods, findings, limitations, key claims and research gaps, with the claims quoted from the paper." },
    { t: "Scan for contradictions", d: "Claims are compared across papers, and you see which ones disagree and why." },
  ];
  return (
    <section className={`${card} max-w-[680px] sm:p-7`}>
      <h2 className="font-display text-[21px] mb-5">Find out where your papers disagree</h2>
      <ol className="space-y-4 mb-7">
        {steps.map((s, i) => (
          <li key={s.t} className="flex gap-4">
            <span className="font-display text-[17px] w-4 text-[var(--gen-text)]">{i + 1}</span>
            <div>
              <div className="text-[14.5px] font-medium">{s.t}</div>
              <div className="text-[13.5px] text-[var(--text-2)] leading-relaxed mt-0.5">{s.d}</div>
            </div>
          </li>
        ))}
      </ol>
      <div className="flex">{action}</div>
    </section>
  );
}
