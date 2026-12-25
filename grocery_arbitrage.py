import re
from dataclasses import dataclass


@dataclass
class StoreFees:
    delivery_fee: float = 0.0
    handling_fee: float = 0.0
    surge_fee: float = 0.0
    small_cart_fee: float = 0.0
    free_delivery_min: float = 199.0
    coupon_discount: float = 0.0

    def total_extra(self, subtotal: float) -> float:
        if subtotal <= 0:
            return 0.0
        deliv = 0.0 if subtotal >= self.free_delivery_min else self.delivery_fee
        small = self.small_cart_fee if 0 < subtotal < 149 else 0.0
        return round(max(0.0, deliv + self.handling_fee + self.surge_fee + small - self.coupon_discount), 2)


DEFAULT_STORE_FEES: dict[str, StoreFees] = {
    "blinkit": StoreFees(delivery_fee=25.0, handling_fee=9.0, free_delivery_min=199.0),
    "zepto": StoreFees(delivery_fee=25.0, handling_fee=10.0, free_delivery_min=199.0),
    "instamart": StoreFees(delivery_fee=25.0, handling_fee=9.0, free_delivery_min=199.0),
}


def parse_pack_size_to_base(label: str) -> tuple[float, str]:
    txt = (label or "").lower().replace(",", "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(kg|g|gm|gms|l|ltr|litre|ml|pcs?|pack|units?)\b", txt)
    if not m:
        return 1.0, "pc"
    val = float(m.group(1))
    unit = m.group(2)
    if unit == "kg":
        return val * 1000.0, "g"
    if unit in ("g", "gm", "gms"):
        return val, "g"
    if unit in ("l", "ltr", "litre"):
        return val * 1000.0, "ml"
    if unit == "ml":
        return val, "ml"
    return val, "pc"


def unit_price_per_100(price_inr: float, pack_label: str) -> tuple[float, str]:
    qty, unit = parse_pack_size_to_base(pack_label)
    if qty <= 0:
        return round(price_inr, 2), "pc"
    if unit in ("g", "ml"):
        return round((price_inr / qty) * 100.0, 2), f"100{unit}"
    return round(price_inr / qty, 2), "pc"


def _effective_item_price(item: dict) -> float:
    price = float(item.get("price_inr") or 0.0)
    return price if price > 0 else 0.0


def compute_optimal_basket(
    store_quotes: dict[str, dict],
    requested_items: list[dict],
) -> dict:
    """
    Compares single-store net-payable carts and 2-store split carts.
    STRICT GUARD: Stores with subtotal <= 0 or 0 in-stock items are EXCLUDED
    so a logged-out / empty page can never win on fees alone.
    """
    active_stores = {k: v for k, v in store_quotes.items() if v}
    if not active_stores:
        return {
            "winner_type": "none",
            "winner_store": None,
            "best_single_net": 0.0,
            "savings_inr": 0.0,
            "summary_text": "No live store quotes available. Please check sign-in & delivery location.",
        }

    single_totals: dict[str, dict] = {}
    skipped_stores: list[str] = []

    for store, data in active_stores.items():
        fees_raw = data.get("fees") or {}
        base_f = DEFAULT_STORE_FEES.get(store, StoreFees())
        fees = StoreFees(
            delivery_fee=float(fees_raw.get("delivery_fee", base_f.delivery_fee)),
            handling_fee=float(fees_raw.get("handling_fee", base_f.handling_fee)),
            surge_fee=float(fees_raw.get("surge_fee", base_f.surge_fee)),
            small_cart_fee=float(fees_raw.get("small_cart_fee", base_f.small_cart_fee)),
            free_delivery_min=float(fees_raw.get("free_delivery_min", base_f.free_delivery_min)),
            coupon_discount=float(fees_raw.get("coupon_discount", base_f.coupon_discount)),
        )
        items_list = data.get("items") or []
        in_stock_items = [i for i in items_list if i.get("in_stock", True) and _effective_item_price(i) > 0]
        item_sum = sum(_effective_item_price(i) for i in in_stock_items)
        fallback_total = float(data.get("total") or 0.0)

        # Strict guard: ignore store if no items matched AND no valid live cart total
        if item_sum <= 0 and fallback_total <= 0:
            skipped_stores.append(f"{store.title()} (no live prices / login or address needed)")
            continue

        if item_sum <= 0:
            item_sum = fallback_total

        extra = fees.total_extra(item_sum)
        net = round(item_sum + extra, 2)
        single_totals[store] = {
            "subtotal": round(item_sum, 2),
            "extra_fees": extra,
            "net_total": net,
            "eta": int(data.get("eta") or 12),
            "in_stock_count": len(in_stock_items),
            "total_requested": len(requested_items),
            "logged_in": bool(data.get("logged_in", False)),
            "fees_obj": fees,
        }

    ranked_single = sorted(
        [(s, d) for s, d in single_totals.items() if d["net_total"] > 0],
        # Prefer MORE matched items first, then lowest net payable
        key=lambda x: (-x[1]["in_stock_count"], x[1]["net_total"]),
    )
    if not ranked_single:
        return {
            "winner_type": "none",
            "winner_store": None,
            "best_single_net": 0.0,
            "savings_inr": 0.0,
            "summary_text": (
                "Could not read live prices from any store.\n"
                + ("\n".join(f"• {s}" for s in skipped_stores) if skipped_stores else "")
            ),
        }

    best_single_store, best_single_data = ranked_single[0]
    same_coverage = [d["net_total"] for _, d in ranked_single if d["in_stock_count"] == best_single_data["in_stock_count"]]
    worst_single_net = max(same_coverage) if same_coverage else best_single_data["net_total"]

    # Smart Split-Cart Math across stores that actually have itemized prices
    best_split = None
    stores_with_items = [s for s in single_totals if active_stores[s].get("items")]
    if len(stores_with_items) >= 2:
        item_names = [i.get("name", "").strip() for i in requested_items if i.get("name")]
        if item_names:
            assignments: dict[str, list[dict]] = {s: [] for s in stores_with_items}
            for req_name in item_names:
                q_low = req_name.lower()
                best_choice = None
                best_norm_price = float("inf")
                for s in stores_with_items:
                    for cand in active_stores[s].get("items", []):
                        if not cand.get("in_stock", True):
                            continue
                        p = _effective_item_price(cand)
                        if p <= 0:
                            continue
                        if q_low.split()[0] in (cand.get("name", "").lower()):
                            norm_p, norm_unit = unit_price_per_100(p, cand.get("pack", "1 pc"))
                            if norm_p < best_norm_price:
                                best_norm_price = norm_p
                                best_choice = (s, {**cand, "norm_label": f"₹{norm_p}/{norm_unit}"})
                if best_choice:
                    assignments[best_choice[0]].append(best_choice[1])

            used_stores = {s: its for s, its in assignments.items() if its}
            if len(used_stores) >= 2:
                split_net = 0.0
                split_breakdown = {}
                for s, its in used_stores.items():
                    sub = sum(_effective_item_price(i) for i in its)
                    extra = single_totals[s]["fees_obj"].total_extra(sub)
                    split_net += sub + extra
                    split_breakdown[s] = {
                        "items": its,
                        "subtotal": round(sub, 2),
                        "extra_fees": extra,
                        "net_total": round(sub + extra, 2),
                    }
                split_net = round(split_net, 2)
                if split_net + 15.0 < best_single_data["net_total"]:
                    best_split = {
                        "net_total": split_net,
                        "stores": split_breakdown,
                        "savings_vs_best_single": round(best_single_data["net_total"] - split_net, 2),
                    }

    savings_vs_worst = round(max(0.0, worst_single_net - best_single_data["net_total"]), 2)
    lines = ["**Net-Payable Checkout Comparison**"]
    for s, d in ranked_single:
        auth_tag = "Signed In" if d["logged_in"] else "Guest"
        fee_note = f" (items ₹{d['subtotal']:.0f} + ₹{d['extra_fees']:.0f} fees)"
        lines.append(
            f"• **{s.title()}** [{auth_tag}]: **₹{d['net_total']:.0f}**{fee_note} | "
            f"{d['in_stock_count']}/{d['total_requested']} items | ETA ~{d['eta']}m"
        )
    if skipped_stores:
        lines.append("\n**Skipped (Incomplete):**")
        for sk in skipped_stores:
            lines.append(f"• {sk}")

    if best_split:
        split_parts = " + ".join(
            f"{s.title()} ({len(b['items'])} items, ₹{b['net_total']:.0f})"
            for s, b in best_split["stores"].items()
        )
        lines.append(
            f"\n**Smart Split-Cart Winner:** ₹{best_split['net_total']:.0f} — {split_parts}\n"
            f"• Saves **₹{best_split['savings_vs_best_single']:.0f}** vs cheapest single cart (**{best_single_store.title()}**)."
        )
        return {
            "winner_type": "split",
            "winner_store": best_single_store,
            "best_single_store": best_single_store,
            "best_single_net": best_single_data["net_total"],
            "split_plan": best_split,
            "savings_inr": round(worst_single_net - best_split["net_total"], 2),
            "single_totals": {s: {k: v for k, v in d.items() if k != "fees_obj"} for s, d in single_totals.items()},
            "summary_text": "\n".join(lines),
        }

    lines.append(
        f"\n**Winner: {best_single_store.upper()}** (saves **₹{savings_vs_worst:.0f}** vs highest cart)"
    )
    return {
        "winner_type": "single",
        "winner_store": best_single_store,
        "best_single_store": best_single_store,
        "best_single_net": best_single_data["net_total"],
        "split_plan": None,
        "savings_inr": savings_vs_worst,
        "single_totals": {s: {k: v for k, v in d.items() if k != "fees_obj"} for s, d in single_totals.items()},
        "summary_text": "\n".join(lines),
    }