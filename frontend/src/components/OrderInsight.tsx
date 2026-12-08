"use client";

import React, { useState } from "react";
import { AlertCircle, AlertTriangle } from "lucide-react";
import { fetchApi, OrderDetail } from "@/lib/api";

const ADDRESS_FIELDS: [string, string][] = [
  ["name", "Recipient name"],
  ["company", "Company"],
  ["street", "Street address"],
  ["street2", "Apartment / unit"],
  ["city", "City"],
  ["state", "State"],
  ["zip", "ZIP code"],
  ["country", "Country"],
  ["phone", "Phone"],
  ["email", "Email"],
];

const money = (value: any) => (value === undefined || value === null || value === "" ? null : `$${Number(value).toFixed(2)}`);
const day = (value?: string | null) => (value ? new Date(value).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : null);

function Rows({ title, rows }: { title: string; rows: [string, React.ReactNode][] }) {
  const shown = rows.filter(([, value]) => value);
  return (
    <div className="bg-white rounded-lg border border-gray-200 p-3 text-xs">
      <h4 className="text-xs font-bold text-gray-700 uppercase tracking-wide mb-2">{title}</h4>
      {shown.length === 0 && <div className="text-gray-500">Not provided.</div>}
      <dl className="space-y-1">
        {shown.map(([label, value]) => (
          <div key={label} className="flex justify-between gap-3">
            <dt className="text-gray-500 shrink-0">{label}</dt>
            <dd className="text-gray-900 text-right break-words min-w-0">{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

// Everything about one order in plain words: what is wrong and how to fix it,
// who bought it, where it goes, and the money including tax.
export default function OrderInsight({ order, onChanged }: { order: OrderDetail; onChanged: () => void }) {
  const [editing, setEditing] = useState(false);
  const [form, setForm] = useState<Record<string, string>>({});
  const [skus, setSkus] = useState<Record<number, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const address = order.shipping_address || {};
  const details = order.details || {};
  const buyer = details.buyer || {};
  const delivery = details.delivery || {};
  const payment = details.payment || {};
  const totals = details.money || {};
  const unlinked = order.items.filter((item) => !item.product_id);
  const supplierTax = order.purchase_orders.reduce((sum, po) => sum + Number(po.actual_tax || 0), 0);
  const supplierFreight = order.purchase_orders.reduce((sum, po) => sum + Number(po.actual_freight || 0), 0);
  const issues = order.issues || [];

  const save = async (url: string, body: object, done: () => void) => {
    setBusy(true);
    setError(null);
    try {
      await fetchApi(url, { method: "PUT", body: JSON.stringify(body) });
      done();
      onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const startEditing = () => {
    setForm(Object.fromEntries(ADDRESS_FIELDS.map(([key]) => [key, String(address[key] || (key === "zip" ? address.postalCode || "" : ""))])));
    setEditing(true);
  };

  return (
    <div className="space-y-3">
      {issues.length > 0 && (
        <div className="space-y-2" role="alert">
          {issues.map((issue, index) => {
            const stop = issue.level === "stop";
            return (
              <div
                key={`${issue.code}-${index}`}
                className={`rounded-lg border p-3 text-xs flex gap-2.5 ${stop ? "bg-rose-50 border-rose-300 text-rose-900" : "bg-amber-50 border-amber-300 text-amber-900"}`}
              >
                {stop ? <AlertCircle className="h-4 w-4 shrink-0" /> : <AlertTriangle className="h-4 w-4 shrink-0" />}
                <div>
                  <div className="font-bold">{stop ? "Cannot be ordered: " : "Check this: "}{issue.problem}</div>
                  <div className="mt-0.5">What to do: {issue.fix}</div>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {error && <div className="rounded-lg border border-rose-300 bg-rose-50 p-3 text-xs font-semibold text-rose-900" role="alert">{error}</div>}

      {unlinked.map((item) => (
        <div key={item.id} className="bg-white rounded-lg border border-gray-200 p-3 text-xs flex flex-wrap items-center gap-2">
          <span className="text-gray-900 font-medium">Link “{item.title}” to a catalog product:</span>
          <input
            aria-label="Catalog SKU"
            placeholder="Catalog SKU"
            value={skus[item.id] || ""}
            onChange={(e) => setSkus({ ...skus, [item.id]: e.target.value })}
            className="glass-input rounded-md px-2 py-1.5 font-mono w-48"
          />
          <button
            disabled={busy || !skus[item.id]?.trim()}
            onClick={() => save(`/orders/${order.id}/items/${item.id}/product`, { sku: skus[item.id] }, () => {})}
            className="px-3 py-1.5 rounded-md bg-gray-900 text-white font-semibold disabled:opacity-50"
          >
            Link product
          </button>
          <a href="/catalog" className="text-[#A8560A] font-semibold underline">Find the SKU in the catalog</a>
        </div>
      ))}

      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-2">
        <Rows
          title="Buyer"
          rows={[
            ["Name", buyer.name || order.buyer_name],
            ["Username", buyer.username || order.buyer_username],
            ["Email", buyer.email || address.email],
            ["Phone", buyer.phone],
            ["Note from buyer", details.buyer_note],
          ]}
        />

        <div className="bg-white rounded-lg border border-gray-200 p-3 text-xs">
          <div className="flex items-center justify-between mb-2">
            <h4 className="text-xs font-bold text-gray-700 uppercase tracking-wide">Ship to</h4>
            {!editing && ["PENDING_ROUTING", "ROUTED", "PO_SUBMITTED"].includes(order.status) && (
              <button onClick={startEditing} className="text-[#A8560A] font-semibold underline">Edit address</button>
            )}
          </div>
          <address className="not-italic text-gray-900 space-y-0.5">
            {[address.name, address.company, address.street, address.street2].filter(Boolean).map((line, i) => <div key={i}>{line}</div>)}
            <div>{[address.city, address.state, address.zip || address.postalCode].filter(Boolean).join(", ")}</div>
            <div>{address.country}</div>
            {address.phone && <div>Phone: {address.phone}</div>}
            {address.email && <div className="break-all">{address.email}</div>}
          </address>
          {details.address_edited && <div className="mt-1 text-gray-500">Edited by your team.</div>}
        </div>

        <Rows
          title="Delivery and payment"
          rows={[
            ["Ordered", day(order.ordered_at)],
            ["Ship by", day(order.ship_by)],
            ["Deliver by", day(delivery.deliver_to)],
            ["Buyer chose", delivery.service],
            ["Payment", payment.status],
            ["Paid with", payment.method],
            ["Marketplace says", order.marketplace_state?.replace(/_/g, " ")],
          ]}
        />

        <Rows
          title="Money and tax"
          rows={[
            ["Items", money(totals.subtotal)],
            ["Shipping paid by buyer", money(totals.shipping_charged)],
            ["Discount", Number(totals.discount) ? money(totals.discount) : null],
            ["Order total", money(order.order_total)],
            [totals.fee_is_estimate ? "Marketplace fee (estimate)" : "Marketplace fee", money(order.marketplace_fees)],
            ["Your payout", money(totals.payout)],
            ["Refunded", Number(totals.refunded) ? money(totals.refunded) : null],
            ["Sales tax on order", money(order.tax_total)],
            ["Tax handled by", totals.tax_collected_by],
            ["Supplier billed freight", supplierFreight ? money(supplierFreight) : null],
            ["Supplier billed tax", supplierTax ? money(supplierTax) : null],
          ]}
        />
      </div>

      {editing && (
        <div className="bg-white rounded-lg border border-gray-200 p-3 text-xs space-y-3">
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-2">
            {ADDRESS_FIELDS.map(([key, label]) => (
              <label key={key} className="block">
                <span className="text-gray-600 font-semibold">{label}</span>
                <input
                  value={form[key] || ""}
                  onChange={(e) => setForm({ ...form, [key]: e.target.value })}
                  className="glass-input rounded-md px-2 py-1.5 w-full mt-0.5"
                />
              </label>
            ))}
          </div>
          <div className="flex gap-2">
            <button
              disabled={busy}
              onClick={() => save(`/orders/${order.id}/address`, form, () => setEditing(false))}
              className="px-3 py-1.5 rounded-md bg-gray-900 text-white font-semibold disabled:opacity-50"
            >
              {busy ? "Saving..." : "Save address"}
            </button>
            <button onClick={() => setEditing(false)} className="px-3 py-1.5 rounded-md border border-gray-300 font-semibold">Cancel</button>
          </div>
        </div>
      )}
    </div>
  );
}
