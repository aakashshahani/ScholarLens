"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Scale } from "lucide-react";
import { api, errorText, type JudgeScore, type ReviewAnswer, type ReviewPair, type Verdict } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { Card, EmptyState, PageHeader, PrimaryButton, REL, Spinner } from "@/components/ui";
import { ClaimSide } from "@/components/pair-side";

const CHOICES: { v: Verdict; what: string }[] = [
  { v: "contradiction", what: "They can't both be true" },
  { v: "nuance", what: "They differ because the conditions differ" },
  { v: "support", what: "They point the same way" },
  { v: "unrelated", what: "They are about different things" },
];
const ENOUGH = 20; // below this the range is too wide to say much

const pct = (x: number) => `${Math.round(x * 100)}%`;

export default function ReviewPage() {
  const { user } = useAuth();
  const [pair, setPair] = useState<ReviewPair | null>(null);
  const [waiting, setWaiting] = useState<number | null>(null);
  const [answer, setAnswer] = useState<ReviewAnswer | null>(null);
  const [score, setScore] = useState<JudgeScore | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const next = useCallback(async () => {
    setBusy(true); setError("");
    try {
      const [n, s] = await Promise.all([api.nextReview(), api.judgeScore()]);
      setPair(n.pair); setWaiting(n.waiting); setScore(s); setAnswer(null);
    } catch (e) { setError(errorText(e, "The next pair couldn't be loaded.")); }
    setBusy(false);
  }, []);
  // eslint-disable-next-line react-hooks/set-state-in-effect -- first load
  useEffect(() => { next(); }, [next]);

  const choose = useCallback(async (label: Verdict) => {
    if (!pair) return;
    setBusy(true); setError("");
    try {
      setAnswer(await api.answerReview(pair.id, label));
      setWaiting((w) => (w === null ? w : w - 1));
      setScore(await api.judgeScore());
    } catch (e) { setError(errorText(e, "Your answer wasn't saved. Try again.")); }
    setBusy(false);
  }, [pair]);

  const readOnly = user?.is_demo ?? false;
  const canAnswer = !!pair && !answer && !busy && !readOnly;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey || (e.target as HTMLElement).closest("input, textarea, [role=dialog]")) return;
      const choice = CHOICES[Number(e.key) - 1];
      if (choice && canAnswer) choose(choice.v);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [canAnswer, choose]);

  return (
    <div>
      <PageHeader title="Test the judge" subtitle="Label a pair of claims first, then see what the model said." />
      {error && (
        <div role="alert" className="text-[13px] text-[var(--contra)] mb-4">
          {error} <button onClick={next} className="underline ml-1">Reload</button>
        </div>
      )}
      <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_300px] gap-5 items-start">
        <div className="min-w-0">
          {waiting === null ? (!error && <Spinner label="Loading a pair" />) : !pair ? (
            <EmptyState icon={<Scale size={20} />} title="No pairs waiting"
              hint={score?.blind.n ? "You have labeled every pair. New scans add more." : "Pairs appear here after a contradiction scan."}
              action={<Link href="/contradictions" className="text-[13px] text-[var(--gen-text)] font-medium">Open contradictions</Link>} />
          ) : (
            <Card>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3"><ClaimSide side={pair.claim_a} /><ClaimSide side={pair.claim_b} /></div>
              {!answer ? (
                <fieldset disabled={!canAnswer} className="mt-5">
                  <legend className="text-[13px] font-medium text-[var(--text-1)] mb-2.5">How do these two claims relate?</legend>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                    {CHOICES.map(({ v, what }, i) => (
                      <button key={v} onClick={() => choose(v)}
                        className="flex items-start gap-3 text-left p-3 rounded-[var(--r-md)] border border-[var(--line-2)] bg-[var(--surface-1)] t-all hover:border-[var(--text-3)] disabled:opacity-50">
                        <span className="mono text-[11px] text-[var(--text-3)] mt-[3px]">{i + 1}</span>
                        <span>
                          <span className="block text-[13.5px] font-medium" style={{ color: REL[v].c }}>{REL[v].label}</span>
                          <span className="block text-[12px] text-[var(--text-3)] mt-0.5">{what}</span>
                        </span>
                      </button>
                    ))}
                  </div>
                  {readOnly && <p className="text-[12.5px] text-[var(--text-3)] mt-3">The demo library is read-only. With your own account you can answer here.</p>}
                </fieldset>
              ) : (
                <div className="mt-5" aria-live="polite">
                  <div className="text-[14px] font-medium text-[var(--text-1)]">
                    {answer.agreed ? "The judge said the same: " : "The judge said "}
                    <span style={{ color: REL[answer.judge].c }}>{REL[answer.judge].label.toLowerCase()}</span>
                    {!answer.agreed && <>, you said <span style={{ color: REL[answer.yours].c }}>{REL[answer.yours].label.toLowerCase()}</span></>}.
                  </div>
                  {answer.explanation && <p className="text-[13px] text-[var(--text-2)] leading-[1.65] mt-2 mb-4">{answer.explanation}</p>}
                  <PrimaryButton onClick={next} disabled={busy} full={false}>{waiting ? "Next pair" : "Finish"}</PrimaryButton>
                </div>
              )}
            </Card>
          )}
          {waiting !== null && waiting > 0 && <p className="text-[12px] text-[var(--text-3)] mt-3">{waiting} {waiting === 1 ? "pair" : "pairs"} waiting. Keys 1 to 4 also answer.</p>}
        </div>
        {score && <ScoreCard s={score} />}
      </div>
    </div>
  );
}

function ScoreCard({ s }: { s: JudgeScore }) {
  const { blind, seen_first: seen } = s;
  return (
    <Card>
      <h2 className="text-[13px] font-medium text-[var(--text-1)] mb-2">How often it agrees with you</h2>
      {blind.n === 0 ? (
        <p className="text-[12.5px] text-[var(--text-3)] leading-[1.6]">Nothing yet. Your first answer to each pair is the one that counts.</p>
      ) : (
        <>
          <div className="font-display text-[30px] leading-none text-[var(--text-1)] tabular-nums">{blind.agreed} of {blind.n}</div>
          {blind.range && (
            <p className="text-[12.5px] text-[var(--text-2)] leading-[1.6] mt-2">
              The true rate is likely between {pct(blind.range[0])} and {pct(blind.range[1])}
              {blind.n < ENOUGH ? `. That range is wide with ${blind.n} ${blind.n === 1 ? "pair" : "pairs"}; it narrows as you label more.` : "."}
            </p>
          )}
          <table className="w-full text-[12.5px] mt-4">
            <thead><tr className="text-[var(--text-3)] text-left"><th className="font-normal pb-1.5">When it says</th><th className="font-normal pb-1.5 text-right">you agree</th></tr></thead>
            <tbody>
              {blind.by_verdict.map((v) => (
                <tr key={v.verdict} className="border-t border-[var(--line)]">
                  <td className="py-1.5 text-[var(--text-1)]"><span className="inline-block w-[7px] h-[7px] rounded-full mr-2" style={{ background: REL[v.verdict].c }} />{REL[v.verdict].label.toLowerCase()}</td>
                  <td className="py-1.5 text-right tabular-nums text-[var(--text-2)]">{v.agreed} of {v.n}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {blind.kappa !== null && <p className="text-[11.5px] text-[var(--text-3)] leading-[1.6] mt-3">Cohen&apos;s kappa: {blind.kappa.toFixed(2)}. 1 is full agreement, 0 is what guessing would give.</p>}
        </>
      )}
      {seen.n > 0 && (
        <p className="text-[11.5px] text-[var(--text-3)] leading-[1.6] mt-3 pt-3 border-t border-[var(--line)]">
          On the conflict map, where you see the verdict first, you agreed with {seen.agreed} of {seen.n}. That is not counted above.
        </p>
      )}
    </Card>
  );
}
