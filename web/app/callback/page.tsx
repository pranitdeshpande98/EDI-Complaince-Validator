"use client";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { userManager } from "@/lib/auth";

export default function Callback() {
  const router = useRouter();
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    userManager().signinRedirectCallback()
      .then((u) => router.replace(typeof u.state === "string" && u.state.startsWith("/") ? u.state : "/"))
      .catch((e) => setError(String(e?.message ?? e)));
  }, [router]);
  return (
    <div className="center">
      {error ? <div className="panel login"><h1>Sign-in failed</h1><p>{error}</p><a href="/">Try again</a></div>
             : <span className="muted">Signing you in…</span>}
    </div>
  );
}
