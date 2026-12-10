"use client";

import React from "react";
import { AlertTriangle } from "lucide-react";
import { fetchApi } from "@/lib/api";

export interface PublishCheck {
  warnings: string[];
  blocked: boolean; // publishing would be refused
  advice: string | null; // what to do about it
}

export const checkBeforePublish = (productId: number, marketplaceId?: number) =>
  fetchApi<PublishCheck>(
    `/operations/products/${productId}/publish-warnings${marketplaceId ? `?marketplace_id=${marketplaceId}` : ""}`
  );

export default function PublishWarning({
  check,
  onContinue,
  onCancel,
}: {
  check: PublishCheck;
  onContinue: () => void;
  onCancel: () => void;
}) {
  return (
    <div className="fixed inset-0 z-[60] bg-black/40 flex items-center justify-center p-4">
      <div role="alertdialog" aria-labelledby="publish-warning-title" className="bg-[#FAFAF8] border border-gray-200 rounded-lg max-w-md w-full p-6 shadow-xl space-y-4">
        <h3 id="publish-warning-title" className="text-lg font-bold text-[#0a0a0a] flex items-center gap-2">
          <AlertTriangle className="h-5 w-5 text-[#D9720F] shrink-0" />
          <span>{check.blocked ? "This can't be listed yet" : "Check shipping before listing"}</span>
        </h3>
        <ul className="space-y-2">
          {check.warnings.map((warning) => (
            <li key={warning} className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-xs font-semibold text-amber-900">
              {warning}
            </li>
          ))}
        </ul>
        <p className="text-xs text-[#767676]">
          {check.advice || "If the real shipping cost is higher than the app thinks, you could sell this at a loss."}
        </p>
        <div className="flex justify-end gap-2.5 pt-3 border-t border-gray-200">
          <button type="button" onClick={onCancel} className="px-4 py-2 rounded-md border border-gray-300 bg-white text-xs font-medium text-[#0a0a0a]">
            {check.blocked ? "Close" : "Cancel"}
          </button>
          {!check.blocked && (
            <button type="button" onClick={onContinue} className="px-4 py-2 rounded-md bg-[#0a0a0a] hover:bg-[#222222] text-white text-xs font-medium">
              List it anyway
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
