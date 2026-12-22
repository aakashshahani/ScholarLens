import type { PairSide } from "@/lib/api";

/** One claim with what it was tested on and the sentence it came from. */
export function ClaimSide({ side }: { side: PairSide }) {
  return (
    <div className="rounded-[var(--r-md)] border border-[var(--line)] bg-[var(--surface-1)] p-4 min-w-0">
      <div className="text-[11.5px] text-[var(--text-3)] mb-2 break-words">{side.paper_title}</div>
      <p className="text-[14.5px] text-[var(--text-1)] leading-[1.6] break-words">{side.text}</p>
      {side.conditions && <p className="text-[12.5px] text-[var(--text-2)] leading-[1.55] mt-2.5 break-words">Tested on: {side.conditions}</p>}
      {side.quote && (
        <blockquote className="text-[12.5px] text-[var(--text-3)] leading-[1.55] mt-2.5 pl-3 border-l-2 border-[var(--line-2)] break-words">
          “{side.quote}”
          {side.quote_verified === true && <span className="block text-[11px] text-[var(--support)] mt-1">Found word for word in the paper</span>}
          {side.quote_verified === false && <span className="block text-[11px] text-[var(--nuance)] mt-1">Not found word for word in the paper</span>}
        </blockquote>
      )}
    </div>
  );
}
