"use client";

import { type ReactNode, useEffect, useState } from "react";
import { api } from "@/lib/api";

/** What to expect from digest emails: `children` when this server can send them, otherwise why it can't. */
export function DigestStatus({ children }: { children: ReactNode }) {
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    api.digestEmailProblem().then((p) => alive && setProblem(p)).catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  if (!problem) return <>{children}</>;
  return <span role="status">{problem} Scan results still appear on the Monitor page.</span>;
}
