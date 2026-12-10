"use client";

import React, { useEffect, useState } from "react";
import { fetchApi } from "@/lib/api";

interface Details {
  selling_price: number;
  store_fee_percentage: number | null;
  store_fee_amount: number;
  store_fixed_fee: number;
  profit: number;
  profit_percent_of_price: number | null;
  break_even_price: number;
  store_fee_not_set: boolean;
  map_price: number | null;
  below_map: boolean;
}

interface Preview {
  selected_supplier: { supplier_name: string } | null;
  pricing: {
    supplier_cost: number;
    base_shipping_charge: number;
    effective_cost: number;
    rule_text: string;
    rule_price: number;
    calculated_price: number;
    raised_to_break_even: boolean;
    raised_to_map: boolean;
    rule_price_details: Details | null;
    price_details: Details | null;
  };
}

const money = (n: number) => `$${n.toFixed(2)}`;

function Row({ label, value, strong, minus, note }: { label: React.ReactNode; value: string; strong?: boolean; minus?: boolean; note?: string }) {
  return (
    <div className={`flex items-baseline justify-between gap-3 py-1 ${strong ? "font-bold text-[#0a0a0a] border-t border-gray-200 mt-1 pt-1.5" : "text-[#1a1a1a]"}`}>
      <span>
        {label}
        {note && <span className="block text-[10px] text-[#767676] font-normal">{note}</span>}
      </span>
      <span className="tabular-nums whitespace-nowrap">{minus ? "− " : ""}{value}</span>
    </div>
  );
}

/**
 * Every amount behind a price: supplier cost, shipping, the rule used, the
 * store's fees, your profit, the break-even price and the manufacturer's
 * minimum advertised price (MAP) when there is one.
 * price = a typed or current listing price to explain; omit for the rule price.
 */
export default function PriceBreakdown({
  productId,
  marketplaceId,
  price,
  storeName,
  mode,
}: {
  productId: number;
  marketplaceId: number;
  price?: number | null;
  storeName?: string;
  mode?: "RULE" | "MANUAL";
}) {
  const [data, setData] = useState<Preview | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const timer = setTimeout(() => {
      const query = new URLSearchParams({ marketplace_id: String(marketplaceId) });
      if (price && price > 0) query.set("price", String(price));
      fetchApi<Preview>(`/rules/preview/${productId}?${query.toString()}`)
        .then((res) => { if (!cancelled) { setData(res); setError(null); } })
        .catch((err) => { if (!cancelled) setError(err.message); });
    }, 350);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [productId, marketplaceId, price]);

  if (error) return <div className="text-[11px] text-rose-800">Could not work out the price details: {error}</div>;
  if (!data) return <div className="text-[11px] text-[#767676]">Working out the price details...</div>;

  const p = data.pricing;
  if (!p.effective_cost) {
    return <div className="text-[11px] text-[#767676]">No usable supplier cost, so there is no price to explain.</div>;
  }
  const usingTyped = Boolean(price && price > 0 && p.price_details);
  const d = (usingTyped ? p.price_details : p.rule_price_details) as Details;
  const store = storeName || "the store";
  const isManual = mode === "MANUAL" || (usingTyped && mode !== "RULE");
  const loss = d.profit < 0;

  return (
    <div className="rounded-lg border border-gray-200 bg-white p-3 text-[11px]">
      <Row label={`Supplier cost${data.selected_supplier ? ` (${data.selected_supplier.supplier_name})` : ""}`} value={money(p.supplier_cost)} />
      <Row label="Shipping from the supplier" value={money(p.base_shipping_charge)} />
      <Row label="Landed cost" value={money(p.effective_cost)} strong />

      {!usingTyped && (
        <Row
          label="Pricing rule"
          note={p.rule_text + (p.raised_to_map
            ? `. That gave ${money(p.rule_price)}, below the manufacturer's minimum price (MAP), so it was raised to MAP.`
            : p.raised_to_break_even ? `. That gave ${money(p.rule_price)}, below break-even, so it was raised.` : "")}
          value={money(d.selling_price)}
        />
      )}
      <Row
        label={isManual ? "Your price" : "Selling price"}
        note={isManual ? "Stays as typed; moves with the supplier cost so your profit stays the same" : undefined}
        value={money(d.selling_price)}
        strong
      />
      <Row
        label={d.store_fee_percentage != null ? `${store} fee (${d.store_fee_percentage}% of the price)` : `${store} fee`}
        note={d.store_fee_not_set ? "Not set: add it under Store Fees on the Pricing & Stock Rules page" : undefined}
        value={money(d.store_fee_amount)}
        minus
      />
      {d.store_fixed_fee > 0 && <Row label={`${store} fixed fee per order`} value={money(d.store_fixed_fee)} minus />}
      <Row label="Landed cost" value={money(p.effective_cost)} minus />
      <div className={`flex items-baseline justify-between gap-3 border-t border-gray-200 mt-1 pt-1.5 font-bold ${loss ? "text-rose-800" : "text-emerald-800"}`}>
        <span>{loss ? "Loss per sale" : "Your profit per sale"}</span>
        <span className="tabular-nums">
          {money(d.profit)}
          {d.profit_percent_of_price != null && <span className="font-normal"> ({d.profit_percent_of_price}% of the price)</span>}
        </span>
      </div>
      <div className="mt-1.5 text-[#767676]">
        Break-even price on {store}: <span className="font-semibold text-[#1a1a1a]">{money(d.break_even_price)}</span>. No price goes below this.
      </div>
      {d.map_price != null && (
        <div className={`mt-1 ${d.below_map ? "font-semibold text-rose-800" : "text-[#767676]"}`}>
          Manufacturer&apos;s minimum advertised price (MAP): <span className="font-semibold text-[#1a1a1a]">{money(d.map_price)}</span>.
          {d.below_map ? " This price is below it and will be refused." : " No price goes below this."}
        </div>
      )}
    </div>
  );
}
