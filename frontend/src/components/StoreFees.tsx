"use client";

import React, { useEffect, useState } from "react";
import { Percent, RefreshCw } from "lucide-react";
import { fetchApi, Marketplace } from "@/lib/api";

// Same card, field and button styles as the other sections of the Rules page.
const FIELD =
  "w-20 bg-white border border-gray-300 rounded-md px-2 py-1.5 text-xs font-bold text-[#0a0a0a] focus:outline-none focus:border-[#0a0a0a] focus:ring-1 focus:ring-[#0a0a0a]";
const PRIMARY =
  "px-3 py-1.5 bg-[#0a0a0a] hover:bg-[#222222] text-white rounded-md text-xs font-medium transition-all disabled:opacity-50 flex items-center gap-1.5 shadow-sm";
const CARD = "p-4 bg-gray-50/80 rounded-lg border border-gray-200 space-y-3 text-xs";

function StoreFee({ marketplace }: { marketplace: Marketplace }) {
  const [fee, setFee] = useState("");
  const [fixed, setFixed] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [isSet, setIsSet] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    fetchApi<{ fee_percentage: number | string | null; fixed_fee: number | string | null }>(
      `/marketplaces/${marketplace.id}/fee-schedule`
    )
      .then((res) => {
        setIsSet(res.fee_percentage != null);
        setFee(res.fee_percentage == null ? "" : String(Number(res.fee_percentage)));
        setFixed(res.fixed_fee == null ? "" : Number(res.fixed_fee).toFixed(2));
        setLoaded(true);
      })
      .catch((err) => setResult({ ok: false, text: err.message }));
  }, [marketplace.id]);

  const save = async () => {
    const pct = Number(fee);
    const perOrder = fixed.trim() === "" ? null : Number(fixed);
    if (fee.trim() === "" || isNaN(pct) || pct < 0 || pct >= 60) {
      setResult({ ok: false, text: "Enter the store's fee as a percent between 0 and 60, e.g. 13.25." });
      return;
    }
    if (perOrder !== null && (isNaN(perOrder) || perOrder < 0 || perOrder > 100)) {
      setResult({ ok: false, text: "Enter the fixed fee per order in dollars, e.g. 0.40, or leave it empty." });
      return;
    }
    setBusy(true);
    setResult(null);
    try {
      await fetchApi(`/marketplaces/${marketplace.id}/fee-schedule`, {
        method: "PUT",
        body: JSON.stringify({ fee_percentage: pct, fixed_fee: perOrder }),
      });
      setIsSet(true);
      setResult({ ok: true, text: `Saved. ${marketplace.name} prices are re-checked against this within a few minutes.` });
    } catch (err: any) {
      setResult({ ok: false, text: err.message });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={CARD}>
      <div className="flex items-center justify-between gap-2">
        <span className="font-bold text-[#0a0a0a]">{marketplace.name}</span>
        {loaded && !isSet && <span className="text-[11px] font-semibold text-amber-800">Not set</span>}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <input
          type="number" step="0.01" min="0" max="60"
          value={fee}
          onChange={(e) => setFee(e.target.value)}
          placeholder="13.25"
          aria-label={`${marketplace.name} fee percent`}
          className={FIELD}
        />
        <span className="text-[#767676]">% of the price</span>
        <span className="text-[#767676]">+ $</span>
        <input
          type="number" step="0.01" min="0"
          value={fixed}
          onChange={(e) => setFixed(e.target.value)}
          placeholder="0.40"
          aria-label={`${marketplace.name} fixed fee per order`}
          className={FIELD}
        />
        <span className="text-[#767676]">per order</span>
        <button type="button" onClick={save} disabled={busy || !loaded} className={`${PRIMARY} ml-auto`}>
          {busy && <RefreshCw className="h-3 w-3 animate-spin" />}
          <span>{busy ? "Saving..." : "Save"}</span>
        </button>
      </div>
      {result && (
        <div
          role={result.ok ? "status" : "alert"}
          className={`rounded-lg border p-2.5 font-semibold ${result.ok ? "border-emerald-300 bg-emerald-50 text-emerald-900" : "border-rose-300 bg-rose-50 text-rose-900"}`}
        >
          {result.text}
        </div>
      )}
    </div>
  );
}

export default function StoreFees({ marketplaces }: { marketplaces: Marketplace[] }) {
  return (
    <div className="bg-white p-6 rounded-lg border border-gray-100 space-y-4 shadow-sm">
      <div className="border-b border-gray-100 pb-3">
        <h2 className="text-base font-bold text-[#0a0a0a] flex items-center gap-2">
          <Percent className="h-4 w-4 text-[#D9720F]" />
          <span>Store Fees</span>
        </h2>
        <p className="text-xs text-[#767676] mt-0.5 max-w-2xl">
          What each store keeps from every sale: a percent of the price, plus any fixed charge per order. Prices never go
          below what covers your cost, shipping and these fees, and a price you type keeps the same profit after them.
          Use the rates for your category on each store&apos;s fee page.
        </p>
      </div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-1 items-start">
        {marketplaces.filter((m) => m.is_active).map((m) => <StoreFee key={m.id} marketplace={m} />)}
      </div>
    </div>
  );
}
