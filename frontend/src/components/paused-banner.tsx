"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";

/** Says up front that uploads, scans, answers and search are off, before someone tries one.
 *  The demo can't run any of them, so it doesn't need telling. */
export function PausedBanner() {
  const { user } = useAuth();
  const [paused, setPaused] = useState(false);

  useEffect(() => {
    let alive = true;
    api.health().then((h) => alive && setPaused(!!h.ai_paused)).catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  if (!paused || user?.is_demo) return null;
  return (
    <div role="status" className="pl-[var(--rail)] border-b border-[var(--line-2)] bg-[var(--surface-2)]">
      <div className="max-w-[1180px] mx-auto px-4 sm:px-8 py-2.5 text-[13px] text-[var(--text-2)]">
        <span className="text-[var(--text-1)] font-medium">New AI analysis is paused.</span> Uploads, scans, answers
        and search are off for now. Everything already in your library can still be read.
      </div>
    </div>
  );
}
