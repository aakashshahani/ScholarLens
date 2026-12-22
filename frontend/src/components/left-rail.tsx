"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { LogoBadge } from "@/components/logo";
import {
  LayoutDashboard, Library, Zap, FlaskConical, Radar, Plus, LogOut, Settings as SettingsIcon, Search, Network, Menu, X, Command,
} from "lucide-react";
import { useAuth } from "@/lib/auth";

const NAV = [
  { href: "/", label: "Dashboard", icon: LayoutDashboard },
  { href: "/library", label: "Library", icon: Library },
  { href: "/contradictions", label: "Contradictions", icon: Zap },
  { href: "/graph", label: "Graph", icon: Network },
  { href: "/hypotheses", label: "Hypotheses", icon: FlaskConical },
  { href: "/search", label: "Search", icon: Search },
  { href: "/monitor", label: "Monitor", icon: Radar },
];
/** The four a phone shows all the time; the rest are under More. */
const TABS = [NAV[0], NAV[1], { ...NAV[2], label: "Conflicts" }, NAV[5]];

const isActive = (href: string, pathname: string) => (href === "/" ? pathname === "/" : pathname.startsWith(href));

/** Three widths: names beside icons on a laptop, icons that open on hover or keyboard focus on a
 *  tablet, and a tab bar at the bottom of a phone. */
export function LeftRail() {
  return (
    <>
      <SideRail />
      <TabBar />
    </>
  );
}

// On a tablet the names are hidden until the rail opens; on a laptop they always show.
const label = "ml-3 whitespace-nowrap truncate t-all max-lg:opacity-0 group-hover/rail:opacity-100 group-has-focus-visible/rail:opacity-100";
const row = "relative flex items-center w-full h-9 px-[9px] rounded-[var(--r-md)] overflow-hidden t-all";
const quiet = "text-[var(--text-3)] hover:text-[var(--text-1)] hover:bg-[var(--surface-2)]";

function RailLink({ href, text, icon: Icon }: { href: string; text: string; icon: React.ElementType }) {
  const active = isActive(href, usePathname());
  return (
    <Link href={href} aria-current={active ? "page" : undefined} className={`${row} ${active ? "bg-[var(--surface-3)] text-[var(--text-1)]" : quiet}`}>
      {active && <span className="absolute left-0 top-1.5 bottom-1.5 w-[2.5px] rounded-full bg-[var(--gen)]" />}
      <Icon size={17} strokeWidth={active ? 2.2 : 1.8} className="shrink-0" />
      <span className={`text-[13.5px] ${label}`}>{text}</span>
    </Link>
  );
}

function SideRail() {
  const { user, logout } = useAuth();
  const libraryName = user?.library_name ?? null;

  return (
    <aside className="group/rail max-sm:hidden fixed inset-y-0 left-0 z-40 flex flex-col w-[60px] hover:w-[208px] has-focus-visible:w-[208px] lg:w-[208px] bg-[var(--surface-1)] border-r border-[var(--line)] t-all">
      <Link href="/" aria-label="ScholarLens dashboard" className="flex items-center h-14 px-[18px] shrink-0 overflow-hidden">
        <LogoBadge size={24} />
        <span className={`flex flex-col min-w-0 ${label}`}>
          <span className="font-display text-[15px] text-[var(--text-1)] leading-tight">ScholarLens</span>
          {libraryName && libraryName !== "My Library" && (
            <span className="text-[11px] text-[var(--text-4)] truncate leading-tight mt-0.5">{libraryName}</span>
          )}
        </span>
      </Link>

      <nav aria-label="Main" className="flex-1 px-2.5 pt-2 space-y-0.5 overflow-y-auto overflow-x-hidden">
        {NAV.map((n) => <RailLink key={n.href} href={n.href} text={n.label} icon={n.icon} />)}
      </nav>

      <div className="px-2.5 pb-3 space-y-1">
        <Link href="/add-papers" className={`${row} mb-2 bg-[var(--gen-solid)] text-white hover:opacity-90`}>
          <Plus size={17} strokeWidth={2.4} className="shrink-0" />
          <span className={`text-[13px] font-medium ${label}`}>Add papers</span>
        </Link>
        <button onClick={() => window.dispatchEvent(new Event("sl:palette"))} className={`${row} ${quiet}`}>
          <Command size={17} strokeWidth={1.8} className="shrink-0" />
          <span className={`text-[13.5px] flex-1 flex items-center justify-between ${label}`}>
            Jump to <kbd className="mono text-[11px] px-1.5 rounded bg-[var(--surface-3)] border border-[var(--line-2)]">Ctrl K</kbd>
          </span>
        </button>
        <RailLink href="/settings" text="Settings" icon={SettingsIcon} />
        {user && (
          <button onClick={logout} title={`Signed in as ${user.email}`} className={`${row} ${quiet}`}>
            <LogOut size={17} strokeWidth={1.8} className="shrink-0" />
            <span className={`text-[13.5px] ${label}`}>Sign out</span>
          </button>
        )}
      </div>
    </aside>
  );
}

function TabBar() {
  const pathname = usePathname();
  const { user, logout } = useAuth();
  const [openAt, setOpenAt] = useState<string | null>(null);
  const open = openAt === pathname;   // going to another page closes it
  const moreRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") { setOpenAt(null); moreRef.current?.focus(); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  const more = [...NAV.filter((n) => !TABS.some((t) => t.href === n.href)), { href: "/add-papers", label: "Add papers", icon: Plus }, { href: "/settings", label: "Settings", icon: SettingsIcon }];
  const tab = "flex-1 flex flex-col items-center justify-center gap-1 text-[11px]";

  return (
    <div className="sm:hidden">
      {open && (
        <>
          <div className="fixed inset-0 z-40 bg-black/55" onClick={() => setOpenAt(null)} />
          <div className="fixed inset-x-0 bottom-[var(--tabbar)] z-40 bg-[var(--surface-1)] border-t border-[var(--line-2)] rounded-t-[var(--r-xl)] p-3 mb-[env(safe-area-inset-bottom)]">
            {more.map(({ href, label: text, icon: Icon }) => (
              <Link key={href} href={href} onClick={() => setOpenAt(null)} className="flex items-center gap-3 h-12 px-3 rounded-[var(--r-md)] text-[15px] text-[var(--text-1)]">
                <Icon size={18} className="text-[var(--text-3)]" /> {text}
              </Link>
            ))}
            {user && (
              <button onClick={logout} className="flex items-center gap-3 h-12 px-3 w-full text-left text-[15px] text-[var(--text-1)]">
                <LogOut size={18} className="text-[var(--text-3)] shrink-0" /> Sign out <span className="ml-auto text-[12.5px] text-[var(--text-4)] truncate">{user.email}</span>
              </button>
            )}
          </div>
        </>
      )}
      <nav aria-label="Main" className="fixed inset-x-0 bottom-0 z-40 flex bg-[var(--surface-1)] border-t border-[var(--line-2)] pb-[env(safe-area-inset-bottom)]" style={{ minHeight: "var(--tabbar)" }}>
        {TABS.map(({ href, label: text, icon: Icon }) => {
          const active = isActive(href, pathname) && !open;
          return (
            <Link key={href} href={href} aria-current={active ? "page" : undefined} className={`${tab} ${active ? "text-[var(--gen-text)]" : "text-[var(--text-3)]"}`}>
              <Icon size={20} strokeWidth={active ? 2.2 : 1.8} /> {text}
            </Link>
          );
        })}
        <button ref={moreRef} onClick={() => setOpenAt(open ? null : pathname)} aria-expanded={open} className={`${tab} ${open ? "text-[var(--gen-text)]" : "text-[var(--text-3)]"}`}>
          {open ? <X size={20} /> : <Menu size={20} />} More
        </button>
      </nav>
    </div>
  );
}
