"use client";

import { useEffect, useState } from "react";
import { Check, Copy, ExternalLink, Share2, Trash2 } from "lucide-react";
import { api, errorText, type ReportLink } from "@/lib/api";
import { Card } from "@/components/ui";

const linkTo = (r: ReportLink) => `${window.location.origin}/shared/${r.token}`;

/** Make a read-only copy of the conflict map that anyone with the link can open, and manage the ones made. */
export function SharePanel() {
  const [reports, setReports] = useState<ReportLink[] | null>(null);
  const [title, setTitle] = useState("");
  const [onlyReviewed, setOnlyReviewed] = useState(false);
  const [includeNotes, setIncludeNotes] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState("");

  useEffect(() => {
    let alive = true;
    api.listReports().then((r) => alive && setReports(r))
      .catch((e) => alive && setError(errorText(e, "Your shared reports couldn't be loaded.")));
    return () => { alive = false; };
  }, []);

  async function create(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setError("");
    try {
      const made = await api.createReport({ title: title.trim(), onlyReviewed, includeNotes });
      setReports((r) => [made, ...(r ?? [])]);
      setTitle("");
    } catch (err) { setError(errorText(err, "The report wasn't created. Try again.")); }
    setBusy(false);
  }

  async function remove(r: ReportLink) {
    setBusy(true); setError("");
    try {
      await api.deleteReport(r.id);
      setReports((all) => (all ?? []).filter((x) => x.id !== r.id));
    } catch (err) { setError(errorText(err, "The report wasn't deleted, so its link still works. Try again.")); }
    setBusy(false);
  }

  async function copy(r: ReportLink) {
    try {
      await navigator.clipboard.writeText(linkTo(r));
      setCopied(r.id);
      setTimeout(() => setCopied(""), 2000);
    } catch { setError("The browser didn't allow copying. Open the report and copy its address."); }
  }

  const check = "flex items-start gap-2 text-[12.5px] text-[var(--text-2)] cursor-pointer";
  const icon = "p-1.5 rounded-[var(--r-sm)] text-[var(--text-3)] t-all hover:text-[var(--text-1)] hover:bg-[var(--surface-3)] disabled:opacity-40";

  return (
    <Card className="mb-6 fade-up">
      <h2 className="text-[14px] font-medium text-[var(--text-1)] mb-1">Share a report</h2>
      <p className="text-[12.5px] text-[var(--text-2)] leading-[1.6] mb-4 max-w-[70ch]">
        Anyone with the link can read it without an account, until you delete it. It is a copy of your conflicts as they are now, so later
        changes don&apos;t show. It includes the claims, their quotes and the papers&apos; titles, not your name or email.
      </p>
      <form onSubmit={create} className="space-y-3">
        <input value={title} onChange={(e) => setTitle(e.target.value)} required maxLength={200} aria-label="Report title" placeholder="Title, such as: Does self-correction work?"
          className="w-full bg-[var(--surface-1)] border border-[var(--line-2)] rounded-[var(--r-md)] px-3 py-2 text-[13px] text-[var(--text-1)] placeholder:text-[var(--text-4)] outline-none focus:border-[var(--gen-line)]" />
        <label className={check}>
          <input type="checkbox" className="mt-[3px]" checked={onlyReviewed} onChange={(e) => setOnlyReviewed(e.target.checked)} />
          Only conflicts I have reviewed
        </label>
        <label className={check}>
          <input type="checkbox" className="mt-[3px]" checked={includeNotes} onChange={(e) => setIncludeNotes(e.target.checked)} />
          Include my notes
        </label>
        <button type="submit" disabled={busy || !title.trim()}
          className="flex items-center gap-2 py-2 px-4 rounded-[var(--r-md)] bg-[var(--gen-solid)] text-white text-[13px] font-medium t-all hover:opacity-90 disabled:opacity-40">
          <Share2 size={14} /> Create link
        </button>
      </form>
      {error && <div role="alert" className="text-[12.5px] text-[var(--contra)] mt-3">{error}</div>}
      {reports && reports.length > 0 && (
        <ul className="mt-4 pt-2 border-t border-[var(--line)]">
          {reports.map((r) => (
            <li key={r.id} className="flex items-center gap-1 py-1.5">
              <span className="text-[13px] text-[var(--text-1)] truncate min-w-0">{r.title}</span>
              <span className="text-[11px] text-[var(--text-3)] shrink-0 ml-2 mr-auto">{new Date(r.created_at).toLocaleDateString()}</span>
              <button onClick={() => copy(r)} className={icon} aria-label={`Copy the link to ${r.title}`} title="Copy link">
                {copied === r.id ? <Check size={14} className="text-[var(--support)]" /> : <Copy size={14} />}
              </button>
              <a href={`/shared/${r.token}`} target="_blank" rel="noreferrer" className={icon} aria-label={`Open ${r.title}`} title="Open"><ExternalLink size={14} /></a>
              <button onClick={() => remove(r)} disabled={busy} className={icon} aria-label={`Delete ${r.title}, so its link stops working`} title="Delete, so the link stops working"><Trash2 size={14} /></button>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
