"use client";

import React, { useEffect, useState } from "react";
import { AlertTriangle } from "lucide-react";

/**
 * Shown whenever a screen could not load its data, so an empty table is never
 * mistaken for "there is nothing here". fetchApi announces the failures.
 */
export default function LoadError() {
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    const show = (event: Event) => setMessage((event as CustomEvent<string>).detail);
    window.addEventListener("app:load-error", show);
    return () => window.removeEventListener("app:load-error", show);
  }, []);

  if (!message) return null;

  return (
    <div role="alert" className="fixed bottom-4 left-1/2 -translate-x-1/2 z-[70] w-[min(92vw,36rem)] rounded-lg border border-rose-300 bg-rose-50 p-3.5 text-xs text-rose-900 flex items-start gap-2.5">
      <AlertTriangle className="h-4 w-4 shrink-0 text-rose-600" />
      <div className="flex-1">
        <div className="font-bold">Some information could not be loaded, so this screen may look empty or out of date.</div>
        <div className="mt-0.5">{message}</div>
      </div>
      <button type="button" onClick={() => window.location.reload()} className="shrink-0 font-semibold underline">Reload</button>
      <button type="button" onClick={() => setMessage(null)} className="shrink-0 underline">Dismiss</button>
    </div>
  );
}
