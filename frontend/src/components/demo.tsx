"use client";

import { useEffect, useState } from "react";
import { BookOpen } from "lucide-react";
import { api, errorText } from "@/lib/api";
import { useAuth } from "@/lib/auth";

// One request per page load, shared by every button that asks.
let availability: Promise<boolean> | null = null;

function demoAvailable(): Promise<boolean> {
  availability ??= api.demoAvailable().then((r) => r.available).catch(() => false);
  return availability;
}

/** True once we know the server has a demo library; false until then and on any error. */
export function useDemoAvailable(): boolean {
  const [available, setAvailable] = useState(false);
  useEffect(() => {
    let alive = true;
    demoAvailable().then((v) => alive && setAvailable(v));
    return () => {
      alive = false;
    };
  }, []);
  return available;
}

/** "Explore the demo library": signs the visitor into the shared read-only account. */
export function DemoButton({ className, label = "Explore the demo library" }: { className?: string; label?: string }) {
  const { enterDemo } = useAuth();
  const available = useDemoAvailable();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!available) return null;

  async function open() {
    setBusy(true);
    setError(null);
    try {
      await enterDemo();
    } catch (e) {
      setError(errorText(e, "The demo couldn't be opened. Try again in a moment."));
      setBusy(false);
    }
  }

  return (
    <span className="inline-flex flex-col items-center gap-2">
      <button onClick={open} disabled={busy} className={className}>
        {busy ? (
          <span className="w-4 h-4 border-2 border-current/40 border-t-current rounded-full animate-spin" />
        ) : (
          <BookOpen size={15} />
        )}
        {label}
      </button>
      {error && <span className="text-[12px] text-[var(--contra)]">{error}</span>}
    </span>
  );
}

/** Shown above every page while a visitor is in the demo library. */
export function DemoBanner() {
  const { user, logout } = useAuth();
  if (!user?.is_demo) return null;
  return (
    <div className="sticky top-0 z-30 pl-[var(--rail)] border-b border-[var(--line-2)] bg-[var(--surface-2)]/95 backdrop-blur">
      <div className="max-w-[1180px] mx-auto px-4 sm:px-8 py-2.5 flex items-center gap-3 flex-wrap text-[13px]">
        <span className="text-[var(--text-1)] font-medium">You&apos;re in the demo library.</span>
        <span className="text-[var(--text-2)]">
          Nine papers on LLM reasoning and self-correction, already analysed. Look around freely; uploading and
          running new analyses needs your own account.
        </span>
        <button
          onClick={logout}
          className="ml-auto text-[13px] font-medium text-[var(--gen-text)] hover:opacity-80 t-all"
        >
          Create your own library
        </button>
      </div>
    </div>
  );
}
