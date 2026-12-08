"use client";

import React, { useEffect, useState } from "react";
import { Clock, RefreshCw } from "lucide-react";
import { fetchApi, Marketplace } from "@/lib/api";

// Same card, field and button styles as the other sections of the Rules page.
const FIELD =
  "bg-white border border-gray-300 rounded-md px-2 py-1.5 text-xs font-bold text-[#0a0a0a] focus:outline-none focus:border-[#0a0a0a] focus:ring-1 focus:ring-[#0a0a0a]";
const PRIMARY =
  "px-3 py-1.5 bg-[#0a0a0a] hover:bg-[#222222] text-white rounded-md text-xs font-medium transition-all disabled:opacity-50 flex items-center gap-1.5 shadow-sm";
const CARD = "p-4 bg-gray-50/80 rounded-lg border border-gray-200 flex flex-col justify-between space-y-3 text-xs";

interface HandlingState {
  marketplace_id: number;
  handling_days: number | null;
  policy_id: string | null;
  kind: "ebay_policy" | "per_item" | "unsupported";
  policies: { id: string; name: string; handling_days: number | null }[];
  note: string;
  error: string | null;
  message?: string;
}

function StoreHandling({ marketplace }: { marketplace: Marketplace }) {
  const [state, setState] = useState<HandlingState | null>(null);
  const [days, setDays] = useState("");
  const [policyId, setPolicyId] = useState("");
  const [applyAll, setApplyAll] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);

  const show = (next: HandlingState) => {
    setState(next);
    const policy = next.policies.find((p) => p.id === next.policy_id) || next.policies.find((p) => p.handling_days !== null);
    setPolicyId(policy?.id || "");
    setDays(String(next.handling_days ?? policy?.handling_days ?? ""));
  };

  useEffect(() => {
    fetchApi<HandlingState>(`/operations/marketplaces/${marketplace.id}/handling`)
      .then(show)
      .catch((err) => setResult({ ok: false, text: err.message }));
  }, [marketplace.id]);

  if (state?.kind === "unsupported") return null;

  if (!state) {
    return (
      <div className={CARD}>
        <span className="font-bold text-sm text-[#0a0a0a]">{marketplace.name}</span>
        {result ? (
          <div role="alert" className="rounded-lg border border-rose-300 bg-rose-50 p-2.5 font-semibold text-rose-900">{result.text}</div>
        ) : (
          <span className="text-[#767676]">Reading the current setting...</span>
        )}
      </div>
    );
  }

  const changesLiveStore = state.kind === "ebay_policy" || applyAll;

  const save = async () => {
    setConfirming(false);
    setBusy(true);
    setResult(null);
    try {
      const next = await fetchApi<HandlingState>(`/operations/marketplaces/${marketplace.id}/handling`, {
        method: "PUT",
        body: JSON.stringify({ handling_days: Number(days), policy_id: policyId || null, apply_to_existing: applyAll }),
      });
      show(next);
      setResult({ ok: true, text: next.message || "Saved." });
    } catch (err: any) {
      setResult({ ok: false, text: err.message });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={CARD}>
      <div>
        <span className="font-bold text-sm text-[#0a0a0a]">{marketplace.name}</span>
        <p className="text-[11px] text-[#767676] mt-1.5">{state.note}</p>
      </div>
      {state.error && <div role="alert" className="rounded-lg border border-rose-300 bg-rose-50 p-2.5 font-semibold text-rose-900">{state.error}</div>}

      {state.kind === "ebay_policy" && (
        <label className="block">
          <span className="text-[#767676] font-medium">Shipping policy</span>
          <select
            value={policyId}
            onChange={(e) => {
              setPolicyId(e.target.value);
              setDays(String(state.policies.find((p) => p.id === e.target.value)?.handling_days ?? ""));
            }}
            className={`${FIELD} block w-full mt-1`}
          >
            {state.policies.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name} ({p.handling_days === null || p.handling_days === undefined ? "no handling time" : `${p.handling_days} day(s)`})
              </option>
            ))}
          </select>
        </label>
      )}
      {state.kind === "per_item" && (
        <label className="flex items-center gap-2 cursor-pointer text-[#1a1a1a]">
          <input type="checkbox" checked={applyAll} onChange={(e) => setApplyAll(e.target.checked)} className="accent-[#0a0a0a] h-3.5 w-3.5" />
          <span>Also change every item already in this store</span>
        </label>
      )}

      <div className="pt-2 border-t border-gray-200/60 flex items-center justify-between gap-3">
        <label className="flex items-center gap-1.5">
          <span className="text-[#767676] font-medium">Days to ship:</span>
          <input type="number" min={0} max={30} value={days} onChange={(e) => setDays(e.target.value)} className={`${FIELD} w-24`} />
        </label>
        <button type="button" disabled={busy || days === ""} onClick={() => (changesLiveStore ? setConfirming(true) : save())} className={PRIMARY}>
          {busy && <RefreshCw className="h-3 w-3 animate-spin text-[#D9720F]" />}
          <span>{busy ? "Saving..." : "Save"}</span>
        </button>
      </div>

      {confirming && (
        <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-amber-900">
          <div className="font-bold">This changes your live {marketplace.name} store.</div>
          <div className="mt-0.5">Buyers will see {days} day(s) handling time. Continue?</div>
          <div className="flex gap-2 mt-2">
            <button type="button" onClick={save} className={PRIMARY}>Yes, change it</button>
            <button type="button" onClick={() => setConfirming(false)} className="px-3 py-1.5 rounded-md border border-gray-300 bg-white font-medium">No</button>
          </div>
        </div>
      )}

      {result && (
        <div
          role="status"
          className={`rounded-lg border p-2.5 font-semibold ${result.ok ? "border-emerald-300 bg-emerald-50 text-emerald-900" : "border-rose-300 bg-rose-50 text-rose-900"}`}
        >
          {result.text}
        </div>
      )}
    </div>
  );
}

export default function HandlingTime({ marketplaces }: { marketplaces: Marketplace[] }) {
  return (
    <div className="bg-white p-6 rounded-lg border border-gray-100 space-y-4 shadow-sm">
      <div className="border-b border-gray-100 pb-3">
        <h2 className="text-base font-bold text-[#0a0a0a] flex items-center gap-2">
          <Clock className="h-4 w-4 text-[#D9720F]" />
          <span>Handling Time</span>
        </h2>
        <p className="text-xs text-[#767676] mt-0.5">
          How many business days you promise buyers before an order ships, set for each store.
        </p>
      </div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-1 items-start">
        {marketplaces.filter((m) => m.is_active).map((m) => <StoreHandling key={m.id} marketplace={m} />)}
      </div>
    </div>
  );
}
