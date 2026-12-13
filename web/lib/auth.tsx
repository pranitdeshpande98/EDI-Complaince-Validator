"use client";
/**
 * Keycloak login (OpenID Connect, authorization code + PKCE). Tokens stay in this browser tab's session
 * storage and are sent only to the API. Roles come from the token; the API re-checks everything.
 */
import { UserManager, WebStorageStateStore, type User } from "oidc-client-ts";
import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

let manager: UserManager | null = null;

export function userManager(): UserManager {
  if (!manager) {
    const origin = window.location.origin;
    manager = new UserManager({
      authority: process.env.NEXT_PUBLIC_OIDC_ISSUER ?? "http://localhost:8080/realms/edi-price",
      client_id: process.env.NEXT_PUBLIC_OIDC_CLIENT_ID ?? "edi-price-dashboard",
      redirect_uri: `${origin}/callback`,
      post_logout_redirect_uri: `${origin}/`,
      response_type: "code",
      scope: "openid profile email",
      automaticSilentRenew: true,
      userStore: new WebStorageStateStore({ store: window.sessionStorage }),
    });
  }
  return manager;
}

type Auth = { user: User | null; ready: boolean; roles: string[]; login: () => void; logout: () => void };
const AuthContext = createContext<Auth>({ user: null, ready: false, roles: [], login: () => {}, logout: () => {} });

function rolesOf(user: User | null): string[] {
  if (!user) return [];
  try {
    const payload = JSON.parse(atob(user.access_token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
    return (payload.realm_access?.roles ?? []).filter((r: string) => /^[A-Z_]+$/.test(r));
  } catch {
    return [];
  }
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [ready, setReady] = useState(false);
  useEffect(() => {
    const um = userManager();
    um.getUser().then((u) => {
      setUser(u && !u.expired ? u : null);
      setReady(true);
    });
    const loaded = (u: User) => setUser(u);
    const unloaded = () => setUser(null);
    um.events.addUserLoaded(loaded);
    um.events.addUserUnloaded(unloaded);
    um.events.addSilentRenewError(unloaded);
    return () => {
      um.events.removeUserLoaded(loaded);
      um.events.removeUserUnloaded(unloaded);
      um.events.removeSilentRenewError(unloaded);
    };
  }, []);
  const value = useMemo<Auth>(() => ({
    user, ready, roles: rolesOf(user),
    login: () => userManager().signinRedirect({ state: window.location.pathname + window.location.search }),
    logout: () => userManager().signoutRedirect(),
  }), [user, ready]);
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export const useAuth = () => useContext(AuthContext);
