"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { api, ApiError, errorText, type SharedReport } from "@/lib/api";
import { Card, REL, RelPill, Spinner } from "@/components/ui";
import { ClaimSide } from "@/components/pair-side";
import { LogoBadge } from "@/components/logo";

const KINDS = ["contradiction", "nuance", "support"] as const;

const paperLink = (p: SharedReport["papers"][number]) =>
  p.doi ? `https://doi.org/${encodeURI(p.doi)}` : p.arxiv_id ? `https://arxiv.org/abs/${encodeURI(p.arxiv_id)}` : null;

/** A report someone shared, open to anyone with the link. */
export default function SharedReportPage() {
  const { token } = useParams<{ token: string }>();
  const [report, setReport] = useState<SharedReport | null>(null);
  const [error, setError] = useState<{ gone: boolean; text: string } | null>(null);
  const [kind, setKind] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    api.sharedReport(token).then((r) => alive && setReport(r)).catch((e) => alive && setError({
      gone: e instanceof ApiError && e.status === 404, text: errorText(e, "The report couldn't be loaded.") }));
    return () => { alive = false; };
  }, [token]);

  const shown = report?.pairs.filter((p) => !kind || p.relationship === kind) ?? [];

  return (
    <main className="min-h-screen max-w-[940px] mx-auto px-4 sm:px-8 py-8">
      <Link href="/" className="inline-flex items-center gap-2.5 mb-8 text-[var(--text-1)]"><LogoBadge size={22} /><span className="font-display text-[15px]">ScholarLens</span></Link>
      {error && (
        <Card>
          <h1 className="text-[15px] font-medium text-[var(--text-1)] mb-1">{error.gone ? "This report isn't available" : "The report couldn't be loaded"}</h1>
          <p className="text-[13px] text-[var(--text-2)]">{error.gone ? error.text : "The server may be waking up, which can take a minute. Reload the page to try again."}</p>
        </Card>
      )}
      {!report && !error && <Spinner label="Loading the report" />}
      {report && (
        <>
          <h1 className="font-display text-[28px] leading-tight text-[var(--text-1)] break-words">{report.title}</h1>
          <p className="text-[13.5px] text-[var(--text-2)] leading-[1.65] mt-2 max-w-[70ch]">
            How claims from {report.papers.length} papers relate, as of {new Date(report.created_at).toLocaleDateString()}. A language model
            wrote the claims and compared them. Labels marked &ldquo;checked&rdquo; were confirmed or corrected by the person who shared this; treat the rest as leads to check in the papers.
          </p>
          <div className="flex flex-wrap gap-2 mt-5 mb-4" role="group" aria-label="Show only">
            {KINDS.map((k) => {
              const n = report.pairs.filter((p) => p.relationship === k).length;
              return n > 0 && (
                <button key={k} onClick={() => setKind(kind === k ? null : k)} aria-pressed={kind === k}
                  className="px-3 py-1.5 rounded-full border text-[12.5px] text-[var(--text-1)] t-all"
                  style={{ borderColor: kind === k ? REL[k].c : "var(--line-2)", background: kind === k ? REL[k].dim : "transparent" }}>
                  <span className="inline-block w-[7px] h-[7px] rounded-full mr-2" style={{ background: REL[k].c }} />{REL[k].label} {n}
                </button>
              );
            })}
          </div>
          <div className="space-y-4">
            {shown.map((p, i) => (
              <Card key={i}>
                <div className="flex items-center gap-2 mb-3 flex-wrap">
                  <RelPill type={p.relationship} />
                  {p.reviewed && <span className="text-[11.5px] text-[var(--text-3)]">{p.corrected ? "checked: the model's label was changed" : "checked"}</span>}
                </div>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3"><ClaimSide side={p.claim_a} /><ClaimSide side={p.claim_b} /></div>
                {p.explanation && <p className="text-[13px] text-[var(--text-2)] leading-[1.65] mt-3 break-words">{p.explanation}</p>}
                {p.resolution && <p className="text-[13px] text-[var(--text-2)] leading-[1.65] mt-2 break-words"><span className="text-[var(--text-1)] font-medium">What would settle it: </span>{p.resolution}</p>}
                {p.note && <p className="text-[13px] text-[var(--text-1)] leading-[1.65] mt-2 whitespace-pre-wrap break-words"><span className="font-medium">Note: </span>{p.note}</p>}
              </Card>
            ))}
          </div>
          {report.left_out > 0 && <p className="text-[12.5px] text-[var(--text-3)] mt-4">{report.left_out} more pairs were left out to keep the page short.</p>}
          <h2 className="text-[15px] font-medium text-[var(--text-1)] mt-10 mb-3">Papers</h2>
          <ul className="space-y-2 pb-12">
            {report.papers.map((p, i) => {
              const href = paperLink(p);
              return (
                <li key={i} className="text-[13px] text-[var(--text-2)] leading-[1.55] break-words">
                  {href ? <a href={href} target="_blank" rel="noreferrer" className="text-[var(--gen-text)] hover:underline">{p.title}</a> : <span className="text-[var(--text-1)]">{p.title}</span>}
                  {p.authors.length > 0 && <>. {p.authors.slice(0, 3).join(", ")}{p.authors.length > 3 ? " and others" : ""}</>}{p.year ? `, ${p.year}` : ""}
                </li>
              );
            })}
          </ul>
        </>
      )}
    </main>
  );
}
