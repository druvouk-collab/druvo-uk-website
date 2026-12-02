"""DRUVO UK Assistant — sales answers built from the same snapshot as the storefront.

Offers, find-my-size, delivery-date estimates and shopping help. Everything here reads the live
catalogue (prices, sale prices, stock per size/colour), active promotions from DRUVO and the shop's
delivery settings, so answers change as soon as prices, stock or offers change in DRUVO.
Delivery dates are always estimates from the published rules (/delivery), never guarantees.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.services.catalog_visibility import is_live_catalog_product

UK_TZ = ZoneInfo("Europe/London")

# Published rules (/delivery): dispatch within 1–2 working days (Mon–Fri, excluding UK bank holidays),
# delivered usually 2–4 working days after dispatch.
DISPATCH_WORKING_DAYS = (1, 2)
TRANSIT_WORKING_DAYS = (2, 4)

# England & Wales bank holidays (gov.uk). Extend yearly.
UK_BANK_HOLIDAYS = {
    date(2026, 12, 25), date(2026, 12, 28),
    date(2027, 1, 1), date(2027, 3, 26), date(2027, 3, 29), date(2027, 5, 3), date(2027, 5, 31),
    date(2027, 8, 30), date(2027, 12, 27), date(2027, 12, 28),
}

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_SIZE_WORDS = {"small": "S", "medium": "M", "large": "L", "extra large": "XL", "x-large": "XL", "x large": "XL",
               "2xl": "XXL", "3xl": "XXXL"}
_ABROAD = re.compile(r"\b(abroad|international|overseas|europe|usa|america|canada|australia|france|spain|germany|"
                     r"italy|netherlands|republic of ireland|dublin|eire)\b")
_REMOTE_UK = re.compile(r"\b(northern ireland|belfast|highlands?|scottish islands?|isle of \w+|orkney|shetland|"
                        r"hebrides|scilly|channel islands|jersey|guernsey)\b|\bbt\d")


@dataclass
class SalesReply:
    text: str
    products: list = field(default_factory=list)   # Product objects; turned into cards by the caller


def _money(v: float) -> str:
    return f"£{v:.2f}"


def _working_day(d: date) -> bool:
    return d.weekday() < 5 and d not in UK_BANK_HOLIDAYS


def add_working_days(start: date, n: int) -> date:
    d = start
    while n > 0:
        d += timedelta(days=1)
        if _working_day(d):
            n -= 1
    return d


def delivery_window(now: datetime) -> tuple[date, date]:
    """Earliest and latest estimated delivery date for an order placed `now` (UK time)."""
    today = now.astimezone(UK_TZ).date()
    earliest = add_working_days(add_working_days(today, DISPATCH_WORKING_DAYS[0]), TRANSIT_WORKING_DAYS[0])
    latest = add_working_days(add_working_days(today, DISPATCH_WORKING_DAYS[1]), TRANSIT_WORKING_DAYS[1])
    return earliest, latest


def _fmt_day(d: date) -> str:
    return d.strftime("%a %-d %b")


def parse_target_date(lower: str, now: datetime) -> tuple[date | None, str]:
    """'by Friday', 'by tomorrow', 'by 12 December', 'before christmas' -> (date, label)."""
    today = now.astimezone(UK_TZ).date()
    if "tomorrow" in lower:
        return today + timedelta(days=1), "tomorrow"
    if re.search(r"\btoday\b", lower):
        return today, "today"
    if "christmas" in lower or "xmas" in lower:
        year = today.year if today <= date(today.year, 12, 24) else today.year + 1
        return date(year, 12, 24), "Christmas (24 Dec)"
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]{3})[a-z]*\b", lower) or None
    if m and m.group(2) in _MONTHS:
        day, month = int(m.group(1)), _MONTHS[m.group(2)]
        try:
            d = date(today.year, month, day)
            if d < today:
                d = date(today.year + 1, month, day)
            return d, _fmt_day(d)
        except ValueError:
            pass
    for i, name in enumerate(_WEEKDAYS):
        if re.search(rf"\b{name}\b", lower):
            ahead = (i - today.weekday()) % 7
            if "next " + name in lower and ahead == 0:
                ahead = 7
            d = today + timedelta(days=ahead)
            return d, name.capitalize() + f" ({d.strftime('%-d %b')})"
    return None, ""


class ChatSalesService:
    """Sales answers. `snapshot` is the WebsiteKnowledgeSnapshot the storefront also uses."""

    # ---------- intent detection ----------
    @staticmethod
    def is_offers_question(lower: str) -> bool:
        return bool(re.search(r"\b(offers?|deals?|discounts?|promo(tion)?s?|promo codes?|vouchers?|coupons?|on sale|"
                              r"in the sale|sale items?|what'?s on sale|reduced|savings?|shop offers)\b", lower))

    @staticmethod
    def is_delivery_date_question(lower: str) -> bool:
        if not re.search(r"\b(arrive|get here|get it|delivered|delivery|receive|come|reach)\b", lower):
            return False
        return bool(re.search(r"\b(by|before|on|for|in time|when will|how long|how soon|when would|when does)\b", lower))

    @staticmethod
    def is_size_question(lower: str) -> bool:
        return bool(re.search(r"\b(find my size|my size|in (a )?size|size\s+(xxs|xs|s|m|l|xl|xxl|xxxl|\d{1,2})\b|"
                              r"what sizes?|which sizes?|sizes? (do you have|available|in stock))", lower))

    @staticmethod
    def is_delivery_and_returns(lower: str) -> bool:
        return bool(re.search(r"\bdelivery\b.*\breturns?\b|\breturns?\b.*\bdelivery\b|^delivery (&|and) returns", lower))

    @staticmethod
    def extract_size(message: str) -> str:
        lower = message.lower()
        for word, code in sorted(_SIZE_WORDS.items(), key=lambda kv: -len(kv[0])):
            if re.search(rf"\b{re.escape(word)}\b", lower) and re.search(r"\bsize|fit|in a\b|\bin\b", lower):
                return code
        m = re.search(r"\bsize\s*:?\s*(xxs|xs|s|m|l|xl|xxl|xxxl|uk\s*\d{1,2}|\d{1,2})\b", lower) \
            or re.search(r"\bin\s+(xxs|xs|xl|xxl|xxxl|s|m|l)\b(?!\w)", lower) \
            or re.search(r"\b(xxs|xs|xl|xxl|xxxl)\b", lower)
        if not m:
            return ""
        return m.group(1).replace("uk", "").strip().upper()

    @staticmethod
    def extract_colour(message: str, products: list) -> str:
        lower = message.lower()
        colours = {v.colour.lower(): v.colour for p in products for v in p.variants if v.colour}
        for key in sorted(colours, key=len, reverse=True):
            if re.search(rf"\b{re.escape(key)}\b", lower):
                return colours[key]
        return ""

    # ---------- offers ----------
    def offers_reply(self, snapshot, now: datetime | None = None) -> SalesReply:
        now = now or datetime.now(UK_TZ)
        products = [p for p in snapshot.live_products if is_live_catalog_product(p)]
        by_id = {str(p.id): p for p in products}
        lines: list[str] = []
        promos = [pr for pr in snapshot.promotions if pr.is_currently_active(now)]
        for pr in promos:
            what = self._promo_benefit(pr)
            bits = [f"**{pr.name or 'Offer'}** — {what}."]
            if pr.description and pr.description.strip() and pr.description.strip() not in what:
                bits.append(pr.description.strip())
            conds = []
            if pr.min_spend_gbp:
                conds.append(f"on orders over {_money(float(pr.min_spend_gbp))}")
            if pr.promo_code:
                conds.append(f"use code **{pr.promo_code}** at checkout")
            if pr.eligible_product_ids:
                names = [by_id[str(i)].name for i in pr.eligible_product_ids if str(i) in by_id]
                conds.append("on " + (", ".join(names[:3]) if names else "selected items"))
            elif pr.eligible_category_slugs:
                conds.append("on " + ", ".join(s.replace("-", " ") for s in pr.eligible_category_slugs[:3]))
            if conds:
                bits.append("Applies " + "; ".join(conds) + ".")
            if pr.customer_terms:
                bits.append(pr.customer_terms.strip())
            bits.append(self._expiry_text(pr.end_at))
            lines.append(" ".join(bits))
        on_sale = [p for p in products if p.is_on_sale and p.in_stock and p.compare_at_price_gbp]
        on_sale.sort(key=lambda p: (p.compare_at_price_gbp - p.display_price_gbp), reverse=True)
        for p in on_sale[:4]:
            was, now_p = float(p.compare_at_price_gbp), float(p.display_price_gbp)
            save = was - now_p
            lines.append(f"**{p.name}** — now {_money(now_p)}, was {_money(was)} "
                         f"(save {_money(save)}, {round(save / was * 100)}% off).")
        if not lines:
            return SalesReply("There are no offers running right now — everything is at its normal price. "
                              "Tap **What's in stock?** to see what you can buy today.")
        head = "Here's what's on offer right now:" if len(lines) > 1 else "Current offer:"
        more = f"\n\nSee all sale items at /sale." if len(on_sale) > 4 else ""
        return SalesReply(head + "\n\n" + "\n".join(f"• {x}" for x in lines) + more, products=on_sale[:4])

    @staticmethod
    def _promo_benefit(pr) -> str:
        t, v = (pr.discount_type or "").lower(), float(pr.discount_value or 0)
        if t in ("percentage", "percent", "percent_off") and v:
            return f"{v:g}% off"
        if t in ("fixed_amount", "amount_off", "fixed") and v:
            return f"{_money(v)} off"
        if t == "fixed_price" and v:
            return f"now {_money(v)}"
        if t == "free_shipping":
            return "free UK delivery"
        return pr.description.strip() or "special offer"

    @staticmethod
    def _expiry_text(end_at: str) -> str:
        if not end_at:
            return "No end date set."
        try:
            end = datetime.fromisoformat(end_at.replace("Z", "+00:00")).astimezone(UK_TZ)
        except ValueError:
            return ""
        return f"Ends {end.strftime('%a %-d %b at %H:%M')}."

    # ---------- find my size ----------
    def size_reply(self, message: str, snapshot) -> SalesReply:
        products = [p for p in snapshot.live_products if is_live_catalog_product(p)]
        size = self.extract_size(message)
        colour = self.extract_colour(message, products)
        if not size:
            counts: dict[str, int] = {}
            for p in products:
                for s in {v.size for v in p.variants if v.stock_quantity > 0 and v.size}:
                    counts[s] = counts.get(s, 0) + 1
            if not counts:
                return SalesReply("Nothing is in stock in any size right now — please check back soon.")
            sizes = ", ".join(f"{s} ({n} item{'s' if n > 1 else ''})" for s, n in sorted(counts.items()))
            return SalesReply(f"What size are you after? In stock now: {sizes}. Reply with a size, e.g. “size L”.")
        fits, sold_out = [], []
        for p in products:
            sized = [v for v in p.variants if (v.size or "").upper() == size and (not colour or v.colour == colour)]
            if not sized:
                continue
            if any(v.stock_quantity > 0 for v in sized):
                fits.append(p)
            else:
                others = sorted({v.size for v in p.variants if v.stock_quantity > 0})
                sold_out.append(f"**{p.name}** is sold out in {size}{' ' + colour if colour else ''}"
                                + (f" — still available in {', '.join(others)}." if others else "."))
        label = f"size {size}" + (f" in {colour}" if colour else "")
        if not fits:
            text = f"Sorry, nothing is in stock in {label} right now."
            if sold_out:
                text += "\n" + "\n".join(sold_out)
            return SalesReply(text)
        text = f"In stock in {label}:\n" + "\n".join(
            f"• **{p.name}** — {_money(p.display_price_gbp)}"
            + (f" (was {_money(p.compare_at_price_gbp)})" if p.is_on_sale and p.compare_at_price_gbp else "")
            + f" · /product/{p.slug}" for p in fits[:5])
        if sold_out:
            text += "\n\n" + "\n".join(sold_out)
        return SalesReply(text, products=fits[:4])

    # ---------- delivery ----------
    def delivery_date_reply(self, message: str, snapshot, now: datetime | None = None) -> SalesReply:
        now = now or datetime.now(UK_TZ)
        lower = message.lower()
        policies = snapshot.policies
        if _ABROAD.search(lower):
            return SalesReply("Sorry — we only deliver to UK addresses at the moment. " + policies.delivery_summary)
        earliest, latest = delivery_window(now)
        target, label = parse_target_date(lower, now)
        est = f"Order today and it should arrive **{_fmt_day(earliest)}–{_fmt_day(latest)}** (estimate, not guaranteed)."
        remote = " Deliveries to Northern Ireland, the Highlands and islands can take a day or two longer." \
            if _REMOTE_UK.search(lower) else ""
        if target is None:
            return SalesReply(f"{est}{remote} We dispatch within 1–2 working days and delivery usually takes "
                              "2–4 working days after that. Where is it going, if it's outside mainland GB?")
        if target >= latest and not remote:
            verdict = f"Yes — it should arrive by {label}."
        elif target >= earliest:
            verdict = f"It might arrive by {label}, but I can't promise it."
        else:
            verdict = f"It's unlikely to arrive by {label}."
        return SalesReply(f"{verdict} {est}{remote} Delivery dates are estimates — we can't guarantee a day.")

    def delivery_and_returns_reply(self, snapshot) -> SalesReply:
        p = snapshot.policies
        return SalesReply(
            f"**Delivery:** {p.delivery_summary}\n\n**Returns:** {p.returns_summary}\n\n"
            "**Tracking:** we email your tracking number when your order is dispatched; you can also see your "
            "order and tracking securely at /account/orders.")
