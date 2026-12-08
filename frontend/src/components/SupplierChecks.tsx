"use client";

import React, { useEffect, useState } from "react";
import { fetchApi } from "@/lib/api";

interface FreightState {
  per_lb: string | null;
  minimum: string;
  items_checked: number;
  items_with_freight: number;
  items_unknown: number;
  items: { supplier_product_id: number; sku: string; title: string; weight_lbs: number | null; amount: string | null; source: string | null }[];
}

interface Mismatch {
  supplier_product_id: number;
  product_sku: string;
  product_title: string;
  issue: string | null;
  offers: { supplier: string; supplier_sku: string; title: string; brand: string | null; mpn: string | null; cost: string; flagged: boolean }[];
}

const SOURCE_LABEL: Record<string, string> = {
  manual: "typed by your team",
  freight_billed: "last billed by D&H",
  freight_rate: "estimated from your rate",
  freight_unknown: "",
};

function Problem({ text }: { text: string | null }) {
  if (!text) return null;
  return <div role="alert" className="rounded-lg border border-rose-300 bg-rose-50 p-2.5 font-semibold text-rose-900">{text}</div>;
}

export function FreightPanel() {
  const [state, setState] = useState<FreightState | null>(null);
  const [perLb, setPerLb] = useState("");
  const [minimum, setMinimum] = useState("");
  const [amounts, setAmounts] = useState<Record<number, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const show = (next: FreightState) => {
    setState(next);
    setPerLb(next.per_lb || "");
    setMinimum(Number(next.minimum) ? next.minimum : "");
  };

  useEffect(() => {
    fetchApi<FreightState>("/operations/freight").then(show).catch((err) => setError(err.message));
  }, []);

  const put = async (url: string, body: object) => {
    setError(null);
    setSaved(false);
    try {
      show(await fetchApi<FreightState>(url, { method: "PUT", body: JSON.stringify(body) }));
      setSaved(true);
    } catch (err: any) {
      setError(err.message);
    }
  };

  return (
    <section className="bg-white rounded-lg border border-gray-200 p-5 text-xs space-y-3">
      <h2 className="text-sm font-bold text-gray-900">D&amp;H freight</h2>
      <p className="text-gray-600 max-w-[70ch]">
        The items below are <strong>not free freight</strong>. D&amp;H does not send the charge to this app, so check it on
        D&amp;H&apos;s website and type it in. You can also set a rate per pound to estimate the rest.
      </p>
      <Problem text={error} />
      <div className="flex flex-wrap items-end gap-3">
        <label className="block">
          <span className="text-gray-600 font-semibold">$ per pound</span>
          <input type="number" step="0.01" min="0" value={perLb} onChange={(e) => setPerLb(e.target.value)} className="glass-input block rounded-md px-2 py-1.5 mt-0.5 w-28" />
        </label>
        <label className="block">
          <span className="text-gray-600 font-semibold">Minimum charge $</span>
          <input type="number" step="0.01" min="0" value={minimum} onChange={(e) => setMinimum(e.target.value)} className="glass-input block rounded-md px-2 py-1.5 mt-0.5 w-28" />
        </label>
        <button onClick={() => put("/operations/freight", { per_lb: perLb || null, minimum: minimum || null })} className="px-3 py-1.5 rounded-md bg-gray-900 text-white font-semibold">
          Save rate
        </button>
        {saved && <span className="text-emerald-700 font-semibold">Saved.</span>}
      </div>

      {state && (
        <div className="text-gray-700">
          {state.items_checked} D&amp;H items checked so far (more are checked at every sync). {state.items_with_freight} carry freight
          {state.items_unknown > 0 && <strong className="text-rose-700"> and {state.items_unknown} have no amount yet, so they cannot be listed or auto-ordered</strong>}.
        </div>
      )}

      {state && state.items.length > 0 && (
        <div className="overflow-x-auto max-h-80 overflow-y-auto border border-gray-200 rounded-lg">
          <table className="w-full">
            <thead className="bg-gray-50 text-gray-500 font-semibold">
              <tr>
                <th className="px-3 py-2 text-left">Item</th>
                <th className="px-3 py-2 text-right">Weight</th>
                <th className="px-3 py-2 text-left">Freight per unit</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {state.items.map((item) => (
                <tr key={item.supplier_product_id}>
                  <td className="px-3 py-2"><div className="text-gray-900">{item.title}</div><div className="font-mono text-gray-500">{item.sku}</div></td>
                  <td className="px-3 py-2 text-right whitespace-nowrap">{item.weight_lbs ? `${item.weight_lbs} lb` : "unknown"}</td>
                  <td className="px-3 py-2 whitespace-nowrap">
                    <span className="mr-2">{item.amount ? `$${item.amount}` : "Check D&H website"} <span className="text-gray-500">{SOURCE_LABEL[item.source || ""] || ""}</span></span>
                    <input
                      aria-label={`Freight for ${item.sku}`}
                      type="number"
                      step="0.01"
                      min="0"
                      placeholder="$"
                      value={amounts[item.supplier_product_id] || ""}
                      onChange={(e) => setAmounts({ ...amounts, [item.supplier_product_id]: e.target.value })}
                      className="glass-input rounded-md px-2 py-1 w-24"
                    />
                    <button
                      disabled={!amounts[item.supplier_product_id]}
                      onClick={() => put(`/operations/freight/items/${item.supplier_product_id}`, { amount: amounts[item.supplier_product_id] })}
                      className="ml-1 px-2 py-1 rounded-md border border-gray-300 font-semibold disabled:opacity-50"
                    >
                      Set
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export function MismatchPanel() {
  const [rows, setRows] = useState<Mismatch[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const load = () =>
    fetchApi<{ mismatches: Mismatch[] }>("/operations/mismatches")
      .then((res) => setRows(res.mismatches))
      .catch((err) => setError(err.message));

  useEffect(() => {
    load();
  }, []);

  const decide = async (id: number, choice: "same" | "split") => {
    setError(null);
    setMessage(null);
    try {
      const res = await fetchApi<{ message: string }>(`/operations/mismatches/${id}/${choice}`, { method: "POST" });
      setMessage(res.message);
      await load();
    } catch (err: any) {
      setError(err.message);
    }
  };

  return (
    <section id="mismatches" className="bg-white rounded-lg border border-gray-200 p-5 text-xs space-y-3">
      <h2 className="text-sm font-bold text-gray-900">Product mismatches{rows && rows.length > 0 ? ` (${rows.length})` : ""}</h2>
      <p className="text-gray-600 max-w-[70ch]">
        Two suppliers share a code but seem to describe different products. The flagged supplier is not used for orders,
        prices or stock until you decide.
      </p>
      <Problem text={error} />
      {message && <div role="status" className="rounded-lg border border-emerald-300 bg-emerald-50 p-2.5 font-semibold text-emerald-900">{message}</div>}
      {rows && rows.length === 0 && <div className="text-gray-500">Nothing to review. Products are checked as each supplier syncs.</div>}

      {rows?.map((row) => (
        <div key={row.supplier_product_id} className="border border-gray-200 rounded-lg p-3 space-y-2">
          <div className="font-bold text-gray-900">{row.product_title} <span className="font-mono font-normal text-gray-500">{row.product_sku}</span></div>
          <div className="rounded border border-amber-300 bg-amber-50 text-amber-900 p-2">{row.issue}</div>
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead className="text-gray-500 font-semibold">
                <tr>{["Supplier", "Their description", "Brand", "Part number", "Cost"].map((h) => <th key={h} className="px-2 py-1 text-left">{h}</th>)}</tr>
              </thead>
              <tbody className="divide-y divide-gray-100">
                {row.offers.map((offer) => (
                  <tr key={`${offer.supplier}-${offer.supplier_sku}`} className={offer.flagged ? "bg-amber-50/60" : ""}>
                    <td className="px-2 py-1 whitespace-nowrap">{offer.supplier}{offer.flagged && <strong> (flagged)</strong>}</td>
                    <td className="px-2 py-1">{offer.title}</td>
                    <td className="px-2 py-1">{offer.brand}</td>
                    <td className="px-2 py-1 font-mono">{offer.mpn}</td>
                    <td className="px-2 py-1">${offer.cost}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex gap-2">
            <button onClick={() => decide(row.supplier_product_id, "same")} className="px-3 py-1.5 rounded-md border border-gray-300 font-semibold">Same product, use it</button>
            <button onClick={() => decide(row.supplier_product_id, "split")} className="px-3 py-1.5 rounded-md bg-gray-900 text-white font-semibold">Different product, separate them</button>
          </div>
        </div>
      ))}
    </section>
  );
}
