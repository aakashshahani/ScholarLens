"use client";

import { createContext, useContext, useEffect, useState, useCallback, ReactNode } from "react";
import { api, setUnauthorizedHandler, type AuthUser } from "@/lib/api";
import { cache } from "@/lib/cache";

interface AuthState {
  user: AuthUser | null;
  loading: boolean;                                   // true until the initial me() resolves
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, password: string) => Promise<void>;
  enterDemo: () => Promise<void>;                     // sign in to the read-only demo library
  logout: () => Promise<void>;
  refresh: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);

  // Single source of truth for "who is logged in" — also points the
  // localStorage cache at this user's namespace so one account never reads
  // another's cached results on a shared browser.
  const applyUser = useCallback((u: AuthUser | null) => {
    setUser(u);
    cache.setUser(u?.id ?? null);
    // Non-secret hint so a full page load of "/" can tell a likely-returning
    // user (show a loader over the SSR'd landing) from a fresh visitor (show
    // the landing instantly). The real auth check is still api.me(); this only
    // avoids a marketing-page flash for signed-in users. Cleared by clearAll()
    // on logout (it strips every "sl_" key).
    try {
      if (u) localStorage.setItem("sl_session", "1");
      else localStorage.removeItem("sl_session");
    } catch { /* SSR / storage blocked */ }
  }, []);

  const refresh = useCallback(async () => {
    try {
      applyUser(await api.me());
    } catch {
      applyUser(null); // 401 (no/expired session) — not an error, just logged out
    } finally {
      setLoading(false);
    }
  }, [applyUser]);

  // Run the initial session check once on mount. The setState inside refresh()
  // happens after an await (not synchronously in the effect), so the
  // set-state-in-effect rule is a false positive here.
  // eslint-disable-next-line react-hooks/set-state-in-effect
  useEffect(() => { refresh(); }, [refresh]);

  const login = useCallback(async (email: string, password: string) => {
    applyUser(await api.login(email, password));
  }, [applyUser]);

  const register = useCallback(async (email: string, password: string) => {
    applyUser(await api.register(email, password));
  }, [applyUser]);

  const enterDemo = useCallback(async () => {
    applyUser(await api.demo());
  }, [applyUser]);

  // A 401 from any data request means the session expired (or was revoked via
  // "sign out everywhere"): clear local state so the login gate takes over.
  useEffect(() => {
    setUnauthorizedHandler(() => {
      cache.clearAll();
      applyUser(null);
    });
    return () => setUnauthorizedHandler(null);
  }, [applyUser]);

  const logout = useCallback(async () => {
    try { await api.logout(); } catch { /* clear locally regardless */ }
    cache.clearAll();   // wipe every cached result on this browser
    applyUser(null);
  }, [applyUser]);

  return (
    <AuthContext.Provider value={{ user, loading, login, register, enterDemo, logout, refresh }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within <AuthProvider>");
  return ctx;
}
