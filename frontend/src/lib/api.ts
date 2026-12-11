import { getToken, clearAuth } from "@/lib/auth";

const API_BASE = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api/v1";

export async function fetchApi<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
  const url = `${API_BASE}${endpoint}`;
  const token = getToken();
  let response: Response;
  const loading = !options.method || options.method === "GET";
  const fail = (message: string) => {
    if (loading && typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent("app:load-error", { detail: message }));
    }
    return new Error(message);
  };
  try {
    response = await fetch(url, {
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(options.headers || {}),
      },
      ...options,
    });
  } catch (_) {
    throw fail("Could not reach the app's server. Check your internet connection and try again. If you were saving or ordering something, check whether it went through before repeating it.");
  }

  if (response.status === 401) {
    clearAuth();
    if (typeof window !== "undefined" && window.location.pathname !== "/login") {
      window.location.href = "/login";
    }
    throw new Error("Session expired. Please log in again.");
  }

  if (!response.ok) {
    let errorDetail = "";
    const body = await response.text().catch(() => "");
    try {
      const detail = JSON.parse(body).detail;
      errorDetail = Array.isArray(detail)
        ? detail.map((d: any) => d?.msg || String(d)).join("; ")
        : typeof detail === "string" ? detail : "";
    } catch (_) {
      // not JSON: a gateway or proxy error page
    }
    if (!errorDetail) {
      errorDetail = response.status === 403
        ? "Your account is not allowed to do this. Ask an administrator."
        : `The server could not complete this (error ${response.status}). Try again in a minute; if it keeps happening, tell your administrator.`;
    }
    throw fail(errorDetail);
  }

  if (response.status === 204) {
    return {} as T;
  }

  const text = await response.text();
  if (!text || !text.trim()) {
    return {} as T;
  }

  try {
    return JSON.parse(text);
  } catch (_) {
    return {} as T;
  }
}

export interface Listing {
  handling_days?: number | null;
  id: number;
  product_id: number;
  product_sku?: string;
  product_title?: string;
  marketplace_id: number;
  marketplace_name?: string;
  external_listing_id?: string;
  status: string;
  selling_price: number;
  price_mode?: "RULE" | "MANUAL";
  manual_profit?: number | null;
  // What the store itself shows, checked regularly: LIVE, NOT_LIVE or NOT_FOUND.
  store_status?: "LIVE" | "NOT_LIVE" | "NOT_FOUND" | null;
  store_problem?: string | null;
  store_checked_at?: string | null;
  listed_qty: number;
  last_updated_at?: string;
  created_at: string;
  updated_at: string;
}

export interface Product {
  id: number;
  sku: string;
  upc?: string;
  ean?: string;
  mpn?: string;
  title: string;
  brand?: string;
  description?: string;
  category?: string;
  images: string[];
  specs_json: Record<string, any>;
  is_enabled: boolean;
  total_stock: number;
  is_unlimited_stock?: boolean;
  lowest_cost?: number;
  suggested_price?: number | null;
  supplier_products: {
    id: number;
    supplier_id: number;
    supplier_name: string;
    supplier_sku: string;
    cost: number;
    qty_available: number;
    is_unlimited_stock: boolean;
    stock_status: string;
    availability_status: string;
    shipping_info: Record<string, any>;
    base_shipping_charge?: number | null;
    shipping_source?: string | null;
    shipping_status?: string | null;
    free_freight_eligible?: boolean | null;
    last_seen_at?: string;
  }[];
  created_at: string;
  updated_at: string;
}

export interface Supplier {
  id: number;
  name: string;
  adapter_class: string;
  is_active: boolean;
  default_shipping_charge?: number | null;
  last_synced_at?: string;
  product_count: number;
}

export interface Marketplace {
  id: number;
  name: string;
  adapter_class: string;
  is_active: boolean;
  has_credentials: boolean;
  active_listings_count: number;
  total_listings_count: number;
  created_at: string;
  updated_at: string;
}

export interface DashboardStats {
  total_products: number;
  active_listings: number;
  in_stock_products: number;
  out_of_stock_products: number;
  needs_attention: number;
  total_orders_today: number;
  pending_orders: number;
  revenue_30d: number;
  pricing_changes_24h: number;
  recent_price_changes: {
    product_id: number;
    product_sku?: string | null;
    product_title?: string | null;
    supplier_name?: string | null;
    old_value?: string | null;
    new_value?: string | null;
    changed_at: string;
  }[];
  suppliers_health: {
    id: number;
    name: string;
    is_active: boolean;
    status: string;
    last_synced_at?: string;
    product_count: number;
  }[];
  marketplaces_health: {
    id: number;
    name: string;
    is_active: boolean;
    status: string;
    listing_count: number;
    supports_orders: boolean;
    credentials_expires_at?: string | null;
    days_until_credentials_expire?: number | null;
  }[];
  recent_errors: {
    id: number;
    error_type: string;
    order_id?: number | null;
    product_sku?: string;
    supplier_name?: string;
    marketplace_name?: string;
    message: string;
    retry_count: number;
    status: string;
    created_at: string;
  }[];
  credential_warnings: string[];
}

export interface PricingRule {
  id: number;
  product_id?: number | null;
  product_sku?: string | null;
  product_title?: string | null;
  marketplace_id?: number | null;
  marketplace_name?: string | null;
  rule_type: string;
  fixed_amount: number;
  percentage: number;
  marketplace_fee: number;
  desired_margin: number;
  notes?: string | null;
  created_at: string;
  updated_at: string;
}

export interface InventoryRule {
  id: number;
  product_id?: number | null;
  product_sku?: string | null;
  product_title?: string | null;
  safety_buffer: number;
  out_of_stock_action: string;
  created_at: string;
  updated_at: string;
}

export interface SupplierPriority {
  id: number;
  product_id: number;
  product_sku?: string | null;
  product_title?: string | null;
  supplier_id: number;
  supplier_name?: string | null;
  priority_rank: number;
  selection_rule: string;
  created_at: string;
  updated_at: string;
}

export interface OrderItem {
  id: number;
  order_id: number;
  product_id?: number | null;
  listing_id?: number | null;
  marketplace_item_id?: string | null;
  sku?: string | null;
  title?: string | null;
  quantity: number;
  unit_price: number;
  supplier_cost?: number | null;
  shipping_cost?: number | null;
  supplier_id?: number | null;
  supplier_name?: string | null;
  status: string;
  routing_note?: string | null;
  product_sku?: string | null;
  listing_status?: string | null;
  listing_price?: number | null;
  listing_price_mode?: "RULE" | "MANUAL" | null;
}

export interface PurchaseOrder {
  id: number;
  order_id: number;
  supplier_id?: number | null;
  supplier_name?: string | null;
  po_number: string;
  supplier_order_id?: string | null;
  status: string;
  total_cost: number;
  tracking_number?: string | null;
  carrier?: string | null;
  submitted_at?: string | null;
  shipped_at?: string | null;
  created_at?: string | null;
  actual_freight?: number | null;
  actual_tax?: number | null;
}

export interface OrderEvent {
  id: number;
  order_id: number;
  event_type: string;
  details: Record<string, any>;
  created_at?: string | null;
}

export interface Order {
  id: number;
  marketplace_id?: number | null;
  marketplace_name?: string | null;
  marketplace_order_id: string;
  buyer_username?: string | null;
  buyer_name?: string | null;
  shipping_address: Record<string, any>;
  order_total: number;
  marketplace_fees: number;
  currency: string;
  status: string;
  ordered_at?: string | null;
  shipped_at?: string | null;
  delivered_at?: string | null;
  notes?: string | null;
  items_count: number;
  // OUR_LISTINGS = sold from listings made in this app; PARTLY; NOT_LISTED = link items before routing
  source?: "OUR_LISTINGS" | "PARTLY" | "NOT_LISTED";
  items_from_listings?: number;
  auto_order_status?: string | null;
  auto_order_note?: string | null;
  created_at?: string | null;
  marketplace_state?: string | null;
  ship_by?: string | null;
  tax_total?: number | null;
}

export interface OrderDetail extends Order {
  items: OrderItem[];
  purchase_orders: PurchaseOrder[];
  events: OrderEvent[];
  details?: Record<string, any> | null;
  issues?: { code: string; level: "stop" | "warning"; problem: string; fix: string }[];
}

export interface OrderStats {
  total_orders: number;
  pending_routing: number;
  awaiting_shipment: number;
  shipped: number;
  delivered: number;
  cancelled: number;
  revenue_30d: number;
  orders_today: number;
  avg_order_value: number;
}

export interface RevenueTrendPoint {
  date: string;
  revenue: number;
  profit: number;
}

export interface SupplierMargin {
  supplier_id: number;
  supplier_name: string;
  revenue: number;
  cost: number;
  margin_pct: number;
}

export interface TopSku {
  sku: string;
  title: string;
  units_sold: number;
  revenue: number;
  profit: number;
}

export interface CategoryPerformance {
  category: string;
  units_sold: number;
  revenue: number;
  profit: number;
  margin_pct: number;
}

export interface PeriodComparison {
  previous_period_days: number;
  revenue_change_pct: number | null;
  profit_change_pct: number | null;
  order_count_change_pct: number | null;
  previous_revenue_total: number;
  previous_net_profit_total: number;
  previous_order_count: number;
}

export interface AnalyticsSummary {
  period_days: number;
  revenue_total: number;
  cost_total: number;
  fees_total: number;
  net_profit_total: number;
  gross_margin_pct: number;
  order_count: number;
  uncosted_orders?: number;
  uncosted_revenue?: number;
  sales_tax_total?: number;
  supplier_tax_total?: number;
  revenue_trend: RevenueTrendPoint[];
  margin_by_supplier: SupplierMargin[];
  top_skus: TopSku[];
  category_performance: CategoryPerformance[];
  comparison: PeriodComparison | null;
}

export interface SupplierScore {
  supplier_id: number;
  supplier_name: string;
  po_count: number;
  avg_fulfillment_days: number | null;
  cancellation_rate_pct: number;
  routed_item_count: number;
  catalog_missing_data_rate_pct: number | null;
}

export interface RulePreview {
  product_id: number;
  product_sku: string;
  product_title: string;
  selected_supplier: {
    supplier_id: number;
    supplier_name: string;
    cost: number;
    stock: number;
    lead_time_days?: number | null;
  } | null;
  inventory: {
    raw_supplier_stock: number;
    safety_buffer_applied: number;
    calculated_marketplace_qty: number;
    out_of_stock_action: string;
    target_listing_status: string;
  };
  pricing: {
    supplier_cost: number;
    base_shipping_charge?: number;
    effective_cost?: number;
    rule_type: string;
    calculated_price: number;
    fixed_amount: number;
    percentage: number;
    marketplace_fee: number;
    desired_margin: number;
  };
}

export interface ProductRestriction {
  id: number;
  product_id?: number | null;
  product_sku?: string | null;
  product_title?: string | null;
  category?: string | null;
  brand?: string | null;
  marketplace_id?: number | null;
  marketplace_name?: string | null;
  restriction_type: "BLOCKED" | "REQUIRES_APPROVAL";
  reason: string;
  approved_at?: string | null;
  created_at: string;
}

