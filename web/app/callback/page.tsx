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
      {error ? (
        <div className="panel login">
          <h1>Sign-in did not finish</h1>
          <p className="muted">{error}</p>
          <a className="button" href="/">Try again</a>
        </div>
      ) : <p className="muted" role="status">Signing you in…</p>}
    </div>
  );
}
