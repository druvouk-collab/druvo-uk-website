"""DRUVO Chat commerce intelligence — product search, policies, promotions, basket."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.config import get_settings
from app.services.catalog_visibility import is_live_catalog_product
from app.services.chat_message_normalizer import normalize_customer_message
from app.services.chat_sales_service import ChatSalesService
from app.services.website_knowledge_service import CartSummary, WebsiteKnowledgeService, WebsiteKnowledgeSnapshot
from app.types.commerce import Product, ProductVariant


_ORDER_HINT = "To order, add it to your basket and choose **Order by email** — we'll confirm stock, delivery and payment with you by email."


_PRODUCT_TYPES = (
    "hoodie", "jacket", "coat", "jumper", "sweater", "cardigan", "t-shirt", "tshirt", "shirt", "top",
    "dress", "skirt", "jeans", "trouser", "short", "legging", "jogger", "tracksuit", "trainer", "sneaker",
    "shoe", "boot", "sandal", "bag", "belt", "hat", "cap", "scarf", "watch", "sunglass", "wallet", "jewellery",
)


def _plural(word: str) -> str:
    if word in ("jeans", "jewellery"):
        return word
    if word.endswith("f"):
        return word[:-1] + "ves"
    if word.endswith(("s", "sh", "ch", "x")):
        return word + "es"
    return word + "s"


def _word_in(token: str, haystack: str) -> bool:
    """Match whole words (or word starts), so 'cat' doesn't match 'elasticated'."""
    return bool(re.search(rf"\b{re.escape(token)}", haystack))


def _singular(token: str) -> str:
    if len(token) > 4 and token.endswith("es") and token[-3] in "sxz":
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


@dataclass(frozen=True)
class ChatProductCard:
    slug: str
    name: str
    image: str
    price_gbp: float
    compare_at_price_gbp: float | None
    is_on_sale: bool
    in_stock: bool
    sizes: list[str]
    colours: list[str]
    url: str
    brand: str = ""
    sku: str = ""
    variant_id: int | None = None
    stock_total: int = 0

    def as_dict(self) -> dict:
        return {
            "slug": self.slug,
            "name": self.name,
            "image": self.image,
            "price_gbp": self.price_gbp,
            "compare_at_price_gbp": self.compare_at_price_gbp,
            "is_on_sale": self.is_on_sale,
            "in_stock": self.in_stock,
            "sizes": self.sizes,
            "colours": self.colours,
            "url": self.url,
            "brand": self.brand,
            "sku": self.sku,
            "variant_id": self.variant_id,
            "stock_total": self.stock_total,
        }


@dataclass
class ChatCommerceReply:
    text: str
    products: list[ChatProductCard] = field(default_factory=list)
    context_product_slugs: list[str] = field(default_factory=list)
    add_to_cart: dict | None = None
    product_request: dict | None = None


class ChatCommerceService:
    def __init__(self, knowledge: WebsiteKnowledgeService | None = None) -> None:
        self._knowledge = knowledge or WebsiteKnowledgeService()

    async def load_snapshot(self) -> WebsiteKnowledgeSnapshot:
        return await self._knowledge.load()

    def product_card(self, product: Product, site_url: str) -> ChatProductCard:
        variant = product.first_in_stock_variant()
        in_stock_sizes = sorted({v.size for v in product.variants if v.stock_quantity > 0})
        in_stock_colours = sorted({v.colour for v in product.variants if v.stock_quantity > 0})
        return ChatProductCard(
            slug=product.slug,
            name=product.name,
            image=product.images[0] if product.images else "/static/images/placeholder-product.svg",
            price_gbp=product.display_price_gbp,
            compare_at_price_gbp=product.compare_at_price_gbp if product.is_on_sale else None,
            is_on_sale=product.is_on_sale,
            in_stock=product.in_stock,
            sizes=in_stock_sizes,
            colours=in_stock_colours,
            url=f"{site_url}/product/{product.slug}",
            brand=product.brand,
            sku=variant.sku if variant else "",
            variant_id=variant.variant_id if variant else None,
            stock_total=product.total_stock,
        )

    def resolve_context_product(
        self,
        message: str,
        snapshot: WebsiteKnowledgeSnapshot,
        last_slugs: list[str],
    ) -> Product | None:
        lower = message.lower().strip()
        if re.search(r"\b(open it|take me there|show me that|that one|the second one|the first one)\b", lower):
            if "second" in lower and len(last_slugs) >= 2:
                return self._knowledge.product_by_slug(snapshot, last_slugs[1])
            if last_slugs:
                return self._knowledge.product_by_slug(snapshot, last_slugs[0])
        return None

    async def answer(
        self,
        message: str,
        snapshot: WebsiteKnowledgeSnapshot,
        *,
        cart_items: list[dict] | None = None,
        last_slugs: list[str] | None = None,
        page_product_slug: str | None = None,
        history: list | None = None,
    ) -> ChatCommerceReply | None:
        cart = self._knowledge.cart_summary(cart_items or []) if cart_items else None
        normalized = normalize_customer_message(message)
        lower = normalized.lower()
        email = snapshot.policies.contact_email
        last = last_slugs or []
        hist = history or []

        # Sales assistant: offers, delivery dates and delivery+returns come first so they always use the
        # storefront's live promotions, prices and delivery rules.
        sales = ChatSalesService()
        if sales.is_delivery_and_returns(lower):
            return self._sales_to_reply(sales.delivery_and_returns_reply(snapshot), snapshot)
        if sales.is_delivery_date_question(lower):
            return self._sales_to_reply(sales.delivery_date_reply(normalized, snapshot), snapshot)
        if sales.is_offers_question(lower) and not snapshot.degraded:
            return self._sales_to_reply(sales.offers_reply(snapshot), snapshot)

        context_product = self.resolve_context_product(message, snapshot, last)
        if context_product and is_live_catalog_product(context_product):
            card = self.product_card(context_product, snapshot.site_url)
            return ChatCommerceReply(
                text=self._format_product_detail(context_product, snapshot.site_url),
                products=[card],
                context_product_slugs=[context_product.slug],
            )

        assistant = self._shop_assistant_answer(lower, snapshot, cart)
        if assistant:
            return assistant

        page_product = self._resolve_page_product(
            message, normalized, snapshot, page_product_slug, last
        )
        if page_product and is_live_catalog_product(page_product):
            return self._products_answer(message, [page_product], snapshot)

        if sales.is_size_question(lower) and not snapshot.degraded and (
            re.search(r"\b(find my size|my size)\b", lower)
            or not (self._looks_like_specific_product_request(normalized) or self._match_products(normalized, snapshot.live_products))
        ):
            return self._sales_to_reply(sales.size_reply(normalized, snapshot), snapshot)

        if self._is_basket_question(lower) and cart and cart.item_count:
            return ChatCommerceReply(text=self._basket_summary(cart, snapshot))

        if self._is_catalog_overview(lower):
            return self._catalog_overview_reply(snapshot)

        if self._is_recommendation(lower):
            return self._recommendation_answer(lower, snapshot)

        if re.search(r"\b(throughout|across|all of|whole)\b.*\buk\b", lower) or "deliver to" in lower:
            return ChatCommerceReply(
                text=(
                    f"Yes — we deliver throughout the UK. {snapshot.policies.delivery_summary}"
                )
            )

        if "secure" in lower and any(w in lower for w in ("checkout", "payment", "pay")):
            if get_settings().email_orders_enabled:
                return ChatCommerceReply(text=snapshot.policies.payment_methods)
            return ChatCommerceReply(
                text=(
                    "Yes — checkout on druvo.uk is secure. "
                    f"{snapshot.policies.payment_methods}"
                )
            )

        if any(w in lower for w in ("faulty", "defective", "damaged item", "broken item")):
            return ChatCommerceReply(
                text=(
                    f"If your item is faulty or not as described, please contact us at {email} "
                    f"with your order details. {snapshot.policies.returns_summary}"
                )
            )

        if any(w in lower for w in ("delivery", "shipping", "postage", "dispatch", "arrive", "when will")):
            return ChatCommerceReply(text=self._delivery_answer(snapshot, cart))

        if any(w in lower for w in ("return", "refund", "exchange")):
            return ChatCommerceReply(text=snapshot.policies.returns_summary)

        if re.search(r"\b(collect|collection|pick\s*up|pickup|click and collect)\b", lower):
            return ChatCommerceReply(
                text=(
                    "We don't offer in-person collection — DRUVO UK is online-only with UK delivery. "
                    f"{snapshot.policies.delivery_summary}"
                )
            )

        if any(w in lower for w in ("payment", "stripe", "checkout", "pay", "card")):
            return ChatCommerceReply(text=snapshot.policies.payment_methods)

        if any(w in lower for w in ("contact", "email", "support", "human")):
            return ChatCommerceReply(text=f"You can reach DRUVO UK at {email}.")

        if snapshot.degraded:
            return ChatCommerceReply(
                text=(
                    "Our live product catalogue is temporarily unavailable, so I can't check stock or prices right now. "
                    f"Please try again shortly, or email {email}."
                )
            )

        if self._is_free_delivery_gap_question(lower) and cart and cart.item_count:
            return ChatCommerceReply(text=self._free_delivery_gap_answer(snapshot, cart))

        if self._is_promotion_question(lower):
            return ChatCommerceReply(text=self._promotion_answer(snapshot))

        if self._is_sale_question(lower):
            return self._sale_products_answer(snapshot)

        if self._is_cheapest_question(lower):
            return self._cheapest_answer(normalized, snapshot, hist, last)

        if price_cap := self._extract_max_price(lower):
            category_context = self._build_category_context("", hist, last, snapshot)
            if not self._category_tokens(category_context):
                category_context = self._build_category_context(normalized, hist, last, snapshot)
            return self._under_price_answer(price_cap, snapshot, category_context)

        if self._looks_like_specific_product_request(normalized):
            strict = self._strict_match_products(normalized, snapshot.live_products)
            if strict:
                return self._products_answer(message, strict, snapshot)
            parsed = self._parse_product_request(normalized)
            if get_settings().email_orders_enabled:
                return ChatCommerceReply(
                    text=(
                        "Sorry, we don't have that in our catalogue right now. "
                        f"Email {email} with the item, size and colour you're after and "
                        "the team will let you know if they can find it for you."
                    )
                )
            return ChatCommerceReply(
                text=(
                    "We don't currently have that item in our live catalogue. "
                    "I can pass your request to the DRUVO team — they may be able to source it for you. "
                    "Tap **Request this item** below and leave an email or phone number (with your consent)."
                ),
                product_request=parsed,
            )

        matched = self._match_products(normalized, snapshot.live_products)
        if matched:
            return self._products_answer(message, matched, snapshot)

        wanted_type = next((t for t in _PRODUCT_TYPES if re.search(rf"\b{t}s?\b", lower)), "")
        if wanted_type:
            in_stock = [p for p in snapshot.live_products if p.in_stock]
            reply = (
                f"Sorry, we don't have any {_plural(wanted_type)} in stock right now. If you're looking for something "
                f"specific, email {email} and the team will see if they can find it."
            )
            if in_stock:
                reply += "\n\nHere's what we do have:"
            return ChatCommerceReply(
                text=reply,
                products=[self.product_card(p, snapshot.site_url) for p in in_stock[:2]],
                context_product_slugs=[p.slug for p in in_stock[:2]],
            )

        if re.search(r"\b(it|this|that|this one|that one)\b", lower) and (
            self._extract_size(message) or re.search(r"\b(size|colour|color|price|cost|stock|left)\b", lower)
        ):
            return ChatCommerceReply(
                text=(
                    "Which item do you mean? Tell me the product name, or open the product page and ask me "
                    "there — I'll check the size, price and stock for you."
                )
            )

        if any(w in lower for w in ("product", "stock", "available", "size", "colour", "color", "price", "left")):
            if snapshot.live_products:
                names = ", ".join(p.name for p in snapshot.live_products[:5])
                return ChatCommerceReply(
                    text=(
                        f"I couldn't find an exact match in our catalogue. Browse /shop or try a product name. "
                        f"Items available now include: {names}. For anything else, email {email}."
                    )
                )

        return None

    def _sales_to_reply(self, sales_reply, snapshot: WebsiteKnowledgeSnapshot) -> ChatCommerceReply:
        return ChatCommerceReply(
            text=sales_reply.text,
            products=[self.product_card(p, snapshot.site_url) for p in sales_reply.products],
            context_product_slugs=[p.slug for p in sales_reply.products],
        )

    def _delivery_answer(self, snapshot: WebsiteKnowledgeSnapshot, cart: CartSummary | None) -> str:
        base = snapshot.policies.delivery_summary
        if get_settings().email_orders_enabled:
            base += (
                " Orders are usually dispatched within 1–2 working days once payment is confirmed, "
                "and we confirm the exact delivery cost by email before you pay."
            )
        promo = self._knowledge.active_free_delivery_promotion(snapshot)
        if promo and promo.description and promo.description not in base and "free on orders over" not in base:
            base = f"{base} {promo.description}"
        if cart and cart.amount_to_free_delivery_gbp is not None and cart.amount_to_free_delivery_gbp > 0:
            base += (
                f" Your basket is £{cart.subtotal_gbp:.2f} — "
                f"you're £{cart.amount_to_free_delivery_gbp:.2f} away from free delivery."
            )
        elif cart and cart.shipping.free_shipping and cart.item_count:
            base += " Your current basket qualifies for free delivery."
        return base

    @staticmethod
    def _free_delivery_gap_answer(snapshot: WebsiteKnowledgeSnapshot, cart: CartSummary) -> str:
        if cart.shipping.free_shipping:
            return "Your current basket already qualifies for free UK delivery."
        gap = cart.amount_to_free_delivery_gbp or 0
        if gap <= 0:
            return f"Free delivery applies on orders over £{snapshot.shipping_free_threshold_gbp:.2f}."
        return (
            f"You're £{gap:.2f} away from free delivery "
            f"(free on orders over £{snapshot.shipping_free_threshold_gbp:.2f}). "
            "Would you like me to show you something to help reach the threshold?"
        )

    def _promotion_answer(self, snapshot: WebsiteKnowledgeSnapshot) -> str:
        lines = self._knowledge.promotion_lines(snapshot)
        if not lines:
            return (
                "We don't have any special promotions active on druvo.uk right now. "
                "Browse /shop for our current live catalogue."
            )
        return "Current offers on DRUVO UK:\n\n" + "\n".join(f"• {line}" for line in lines)

    def _sale_products_answer(self, snapshot: WebsiteKnowledgeSnapshot) -> ChatCommerceReply:
        on_sale = [p for p in snapshot.live_products if p.is_on_sale and p.in_stock]
        if not on_sale:
            return ChatCommerceReply(
                text="We don't currently have any items marked on sale in our live catalogue.",
            )
        cards = [self.product_card(p, snapshot.site_url) for p in on_sale[:3]]
        parts = [self._format_product_detail(p, snapshot.site_url) for p in on_sale[:3]]
        suffix = "" if len(on_sale) <= 3 else f"\n\n({len(on_sale) - 3} more on sale — see /sale)"
        return ChatCommerceReply(
            text="\n\n".join(parts) + suffix,
            products=cards,
            context_product_slugs=[p.slug for p in on_sale[:3]],
        )

    def _resolve_page_product(
        self,
        raw_message: str,
        normalized: str,
        snapshot: WebsiteKnowledgeSnapshot,
        page_slug: str | None,
        last_slugs: list[str],
    ) -> Product | None:
        if not page_slug:
            return None
        product = self._knowledge.product_by_slug(snapshot, page_slug)
        if not product:
            return None
        lower = normalized.lower()
        if self._refers_to_current_product(lower):
            return product
        if self._is_implicit_product_question(lower):
            other_matches = self._match_products(normalized, snapshot.live_products)
            if not other_matches or (len(other_matches) == 1 and other_matches[0].slug == page_slug):
                return product
        if last_slugs and last_slugs[0] == page_slug and self._extract_size(raw_message):
            return product
        return None

    @staticmethod
    def _refers_to_current_product(lower: str) -> bool:
        patterns = (
            r"\bthis\b",
            r"\bit\b",
            r"\bthis one\b",
            r"\bthis item\b",
            r"\bthis product\b",
            r"\bgot this\b",
            r"\bhave this\b",
            r"\babout this\b",
            r"\btell me about this\b",
            r"\bdoes this\b",
            r"\bis this\b",
            r"\bthe product\b",
            r"\bon this page\b",
        )
        return any(re.search(pattern, lower) for pattern in patterns)

    @staticmethod
    def _is_implicit_product_question(lower: str) -> bool:
        return bool(
            re.search(
                r"\b(how much|price|stock|available|in stock|how many|left|size|sizes|colour|color|material|brand|condition|new|tell me about|do you have it|comes in)\b",
                lower,
            )
        )

    @staticmethod
    def _is_basket_question(lower: str) -> bool:
        return bool(
            re.search(
                r"(what'?s in my (basket|cart)|what is in my (basket|cart)|my basket|my cart|basket total|cart total|how much is my (basket|cart))",
                lower,
            )
        )

    def _basket_summary(self, cart: CartSummary, snapshot: WebsiteKnowledgeSnapshot) -> str:
        lines = [
            f"Your basket subtotal is £{cart.subtotal_gbp:.2f} ({cart.item_count} item"
            f"{'' if cart.item_count == 1 else 's'}).",
            f"Estimated UK shipping: £{cart.shipping.shipping_gbp:.2f}."
            + (" (free delivery applies)" if cart.shipping.free_shipping else ""),
        ]
        if cart.amount_to_free_delivery_gbp is not None and cart.amount_to_free_delivery_gbp > 0:
            lines.append(
                f"You're £{cart.amount_to_free_delivery_gbp:.2f} away from free delivery "
                f"(free on orders over £{snapshot.shipping_free_threshold_gbp:.2f})."
            )
        elif cart.shipping.free_shipping:
            lines.append("Your basket qualifies for free UK delivery.")
        return " ".join(lines)

    @staticmethod
    def _is_catalog_overview(lower: str) -> bool:
        return bool(
            re.search(
                r"what do you sell|what can i buy|what products do you|what do you have|what have you got|"
                r"show me everything|show me what you have|show me (all|your|the) (products|items|range|stock)|"
                r"all (your )?(products|items)|what'?s in stock|what is in stock|in stock right now|"
                r"find a product|browse",
                lower,
            )
        )

    def _catalog_overview(self, snapshot: WebsiteKnowledgeSnapshot) -> str:
        if not snapshot.live_products:
            return "Our live catalogue is temporarily empty — please check back soon or browse /shop."
        categories: dict[str, list[str]] = {}
        for product in snapshot.live_products[:12]:
            cat = product.category_name or "Other"
            categories.setdefault(cat, [])
            if product.name not in categories[cat] and len(categories[cat]) < 3:
                categories[cat].append(product.name)
        parts = ["We sell live items from our DRUVO UK catalogue, including:"]
        for cat, names in sorted(categories.items()):
            parts.append(f"• **{cat}**: {', '.join(names)}")
        parts.append(f"Browse the full range at {snapshot.site_url}/shop")
        return "\n".join(parts)

    def _catalog_overview_reply(self, snapshot: WebsiteKnowledgeSnapshot) -> ChatCommerceReply:
        in_stock = [p for p in snapshot.live_products if p.in_stock]
        email = snapshot.policies.contact_email
        if not in_stock:
            return ChatCommerceReply(
                text=(
                    "We don't have any items in stock on the website right now. "
                    f"Email {email} if you're looking for something specific."
                )
            )
        picks = in_stock[:4]
        count = len(in_stock)
        intro = (
            f"Here's what we have in stock right now ({count} item{'' if count == 1 else 's'}):"
            if count <= 4
            else f"We have {count} items in stock. Here are a few — browse them all at /shop:"
        )
        text = intro
        if get_settings().email_orders_enabled:
            text += f"\n\n{_ORDER_HINT}"
        text += "\n\nLooking for a particular size, colour or type? Just ask."
        return ChatCommerceReply(
            text=text,
            products=[self.product_card(p, snapshot.site_url) for p in picks],
            context_product_slugs=[p.slug for p in picks],
        )

    def _shop_assistant_answer(
        self,
        lower: str,
        snapshot: WebsiteKnowledgeSnapshot,
        cart: CartSummary | None,
    ) -> ChatCommerceReply | None:
        """Ordering, delivery/returns and shop-policy answers taken from published pages."""
        email = snapshot.policies.contact_email
        email_orders = get_settings().email_orders_enabled
        policies = snapshot.policies

        if email_orders and re.search(
            r"how (do|can|would) i (order|buy|purchase|place an order|checkout|check out)|"
            r"how to (order|buy|purchase)|place (an|my) order|ordering process|how does ordering work|"
            r"can i order|want to (order|buy)|ready to (order|buy)|^how to order",
            lower,
        ):
            return ChatCommerceReply(text=self._how_to_order_text(email, cart))

        delivery_words = ("delivery", "deliver", "shipping", "postage", "ship")
        returns_words = ("return", "refund", "exchange")
        if any(w in lower for w in delivery_words) and any(w in lower for w in returns_words):
            return ChatCommerceReply(
                text=(
                    f"**Delivery**\n{self._delivery_answer(snapshot, cart)}\n\n"
                    f"**Returns**\n{policies.returns_summary}"
                )
            )

        if re.search(
            r"\b(ireland|europe|eu|usa|america|abroad|overseas|international(ly)?|worldwide|outside (the )?uk|"
            r"other countr(y|ies)|france|germany|spain|canada|australia)\b",
            lower,
        ) and any(w in lower for w in delivery_words + ("send", "post")):
            return ChatCommerceReply(
                text=(
                    "Our published delivery service covers UK addresses only. "
                    f"If you're outside the UK, email {email} and the team will let you know if they can help."
                )
            )

        if re.search(r"\b(authentic|genuine|real|fake|legit|original)\b", lower):
            return ChatCommerceReply(
                text=(
                    "Every product page shows the brand, condition and clear photos, and designer pieces are "
                    "authenticated and condition-graded before listing. If you'd like more photos or details "
                    f"about an item, email {email}."
                )
            )

        if re.search(r"\b(contact|speak to|talk to|human|real person|phone number|call you|customer service|get in touch)\b", lower):
            return ChatCommerceReply(
                text=f"You can email the DRUVO UK team at {email} — they'll get back to you as soon as they can."
            )
        return None

    @staticmethod
    def _how_to_order_text(email: str, cart: CartSummary | None) -> str:
        steps = [
            "Ordering is simple — no payment is taken on the website:",
            "1. Open the item and press **Add to basket**.",
            "2. Go to your basket (/cart) and choose **Continue to order by email**.",
            f"3. Press **Order by email** — your email app opens with your basket filled in. "
            f"Add your name and delivery postcode and send it to {email}.",
            "4. We reply to confirm stock, the delivery cost and how to pay. Your order is only accepted "
            "once we've confirmed it with you.",
        ]
        if cart and cart.item_count:
            steps.append(
                f"\nYou have {cart.item_count} item{'' if cart.item_count == 1 else 's'} in your basket — "
                "you can go straight to /checkout."
            )
        return "\n".join(steps)

    @staticmethod
    def _is_measurement_question(lower: str) -> bool:
        return bool(
            re.search(
                r"measure|measurement|dimension|size guide|sizing|what size|fit\b|fits|chest|waist|length|how big|true to size",
                lower,
            )
        )

    @staticmethod
    def _measurement_answer(product: Product, email: str) -> str:
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", product.description or "")
        sizing = [
            s.strip()
            for s in sentences
            if re.search(r"\b(size|chest|waist|length|inch|inches|cm|measure|labelled|fit)\b", s, re.I)
        ]
        sizes = ", ".join(product.sizes) or "not listed"
        if not sizing:
            return (
                f"**{product.name}** is listed in size {sizes}. Detailed measurements aren't listed for this item — "
                f"email {email} and we'll measure it for you."
            )
        return f"**{product.name}** — sizing from the listing:\n" + "\n".join(f"• {s}" for s in sizing)

    @staticmethod
    def _is_recommendation(lower: str) -> bool:
        return bool(re.search(r"recommend|suggestion|suggest something|what would you recommend", lower))

    def _recommendation_answer(self, lower: str, snapshot: WebsiteKnowledgeSnapshot) -> ChatCommerceReply:
        tokens: list[str] = []
        if any(w in lower for w in ("travel", "travelling", "trip", "holiday", "airport")):
            tokens = ["tracksuit", "comfort", "jogger", "hoodie"]
        in_stock = [p for p in snapshot.live_products if p.in_stock]
        if tokens:
            scored = []
            for product in in_stock:
                hay = " ".join([product.name, product.category_name, product.description]).lower()
                score = sum(1 for t in tokens if t in hay)
                if score:
                    scored.append((score, product))
            scored.sort(key=lambda x: (-x[0], x[1].display_price_gbp))
            picks = [p for _, p in scored[:3]]
        else:
            picks = sorted(in_stock, key=lambda p: (-int(p.in_stock), p.display_price_gbp))[:3]
        if not picks:
            return ChatCommerceReply(text="I couldn't find in-stock live items to recommend right now.")
        cards = [self.product_card(p, snapshot.site_url) for p in picks]
        intro = (
            "For travel I'd suggest something comfortable and easy to wear — here are a few live options:"
            if tokens
            else "Here are a few in-stock items from our live catalogue:"
        )
        parts = [intro] + [self._format_product_detail(p, snapshot.site_url) for p in picks]
        return ChatCommerceReply(
            text="\n\n".join(parts),
            products=cards,
            context_product_slugs=[p.slug for p in picks],
        )

    def _build_category_context(
        self,
        message: str,
        history: list,
        last_slugs: list[str],
        snapshot: WebsiteKnowledgeSnapshot,
    ) -> str:
        if self._category_tokens(message):
            return message
        for slug in last_slugs:
            product = self._knowledge.product_by_slug(snapshot, slug)
            if product:
                return f"{product.category_name} {product.name}"
        for item in reversed(history):
            role = item.role if hasattr(item, "role") else item.get("role")
            content = item.content if hasattr(item, "content") else item.get("content", "")
            if role == "user" and self._catalogue_tokens(str(content), snapshot):
                return str(content)
        return ""

    def _catalogue_tokens(self, message: str, snapshot: WebsiteKnowledgeSnapshot) -> list[str]:
        """Category tokens from an earlier message that actually name something in the shop.

        Stops quick-button phrases like "Find my size" or "Any offers?" being treated as a category.
        """
        vocab = " ".join(f"{p.category_name} {p.name}".lower() for p in snapshot.live_products)
        return [t for t in self._category_tokens(message) if t in vocab]

    def _cheapest_answer(
        self,
        message: str,
        snapshot: WebsiteKnowledgeSnapshot,
        history: list | None = None,
        last_slugs: list[str] | None = None,
    ) -> ChatCommerceReply:
        category_context = self._build_category_context(message, history or [], last_slugs or [], snapshot)
        products = snapshot.live_products
        tokens = self._category_tokens(category_context or message)
        if tokens:
            products = [
                p
                for p in products
                if any(t in p.category_name.lower() or t in p.name.lower() for t in tokens)
            ]
        in_stock = [p for p in products if p.in_stock]
        if not in_stock:
            return ChatCommerceReply(
                text="I couldn't find any in-stock live products matching that category right now.",
            )
        cheapest = min(in_stock, key=lambda p: p.display_price_gbp)
        card = self.product_card(cheapest, snapshot.site_url)
        return ChatCommerceReply(
            text=(
                f"The cheapest matching item we have live right now is **{cheapest.name}** "
                f"at £{cheapest.display_price_gbp:.2f}."
                + (
                    f" (Reduced from £{cheapest.compare_at_price_gbp:.2f}.)"
                    if cheapest.is_on_sale and cheapest.compare_at_price_gbp
                    else ""
                )
                + f"\n\n{self._format_product_detail(cheapest, snapshot.site_url)}"
            ),
            products=[card],
            context_product_slugs=[cheapest.slug],
        )

    def _under_price_answer(
        self,
        max_price: float,
        snapshot: WebsiteKnowledgeSnapshot,
        category_context: str = "",
    ) -> ChatCommerceReply:
        products = snapshot.live_products
        tokens = self._category_tokens(category_context)
        if tokens:
            products = [
                p
                for p in products
                if any(t in p.category_name.lower() or t in p.name.lower() for t in tokens)
            ]
        matches = [
            p for p in products
            if p.in_stock and p.display_price_gbp <= max_price
        ]
        matches.sort(key=lambda p: p.display_price_gbp)
        if not matches:
            return ChatCommerceReply(
                text=f"We don't currently have any in-stock live items at or under £{max_price:.2f}.",
            )
        cards = [self.product_card(p, snapshot.site_url) for p in matches[:3]]
        parts = [self._format_product_detail(p, snapshot.site_url) for p in matches[:3]]
        suffix = "" if len(matches) <= 3 else f"\n\n({len(matches) - 3} more under £{max_price:.0f} — try /shop)"
        return ChatCommerceReply(
            text="\n\n".join(parts) + suffix,
            products=cards,
            context_product_slugs=[p.slug for p in matches[:3]],
        )

    def _products_answer(
        self,
        message: str,
        matched: list[Product],
        snapshot: WebsiteKnowledgeSnapshot,
    ) -> ChatCommerceReply:
        live_matched = [p for p in matched if is_live_catalog_product(p)]
        demo_matched = [p for p in matched if not is_live_catalog_product(p)]

        if not live_matched and demo_matched:
            return ChatCommerceReply(
                text=(
                    f"I found **{demo_matched[0].name}** on the website, but it's a development/demo sample "
                    "and is not available to purchase. Browse /shop for live items."
                ),
            )

        target = live_matched[:3]
        size = self._extract_size(message)
        colour = self._extract_colour(message, target[0] if target else None)

        if len(target) == 1:
            product = target[0]
            msg_lower = message.lower()
            if any(w in msg_lower for w in ("material", "fabric", "made of")):
                detail = product.description.strip() or "Material details aren't listed for this item."
                return ChatCommerceReply(
                    text=f"**{product.name}**: {detail}",
                    products=[self.product_card(product, snapshot.site_url)],
                    context_product_slugs=[product.slug],
                )
            if self._is_measurement_question(msg_lower):
                return ChatCommerceReply(
                    text=self._measurement_answer(product, snapshot.policies.contact_email),
                    products=[self.product_card(product, snapshot.site_url)],
                    context_product_slugs=[product.slug],
                )
            if any(w in msg_lower for w in ("brand", "who makes")):
                brand = product.brand or "Brand information isn't listed for this item."
                return ChatCommerceReply(
                    text=f"**{product.name}** is listed under brand: {brand}.",
                    products=[self.product_card(product, snapshot.site_url)],
                    context_product_slugs=[product.slug],
                )
            if any(w in msg_lower for w in ("new", "condition", "used", "pre-owned")):
                return ChatCommerceReply(
                    text=f"**{product.name}** is listed as: {product.condition}.",
                    products=[self.product_card(product, snapshot.site_url)],
                    context_product_slugs=[product.slug],
                )
            if any(w in msg_lower for w in ("how much", "price", "cost")):
                return ChatCommerceReply(
                    text=self._price_answer(product, size, colour),
                    products=[self.product_card(product, snapshot.site_url)],
                    context_product_slugs=[product.slug],
                )
            if any(w in message.lower() for w in ("how many", "left", "stock", "available")):
                return ChatCommerceReply(
                    text=self._stock_answer(product, size, colour),
                    products=[self.product_card(product, snapshot.site_url)],
                    context_product_slugs=[product.slug],
                )
            if size or colour:
                return ChatCommerceReply(
                    text=self._variant_answer(product, size, colour),
                    products=[self.product_card(product, snapshot.site_url)],
                    context_product_slugs=[product.slug],
                )

        cards = [self.product_card(p, snapshot.site_url) for p in target]
        parts = [self._format_product_detail(p, snapshot.site_url) for p in target]
        suffix = "" if len(live_matched) <= 3 else f"\n\n({len(live_matched) - 3} more matches — try /search)"
        if get_settings().email_orders_enabled and any(p.in_stock for p in target):
            suffix += f"\n\n{_ORDER_HINT}"
        return ChatCommerceReply(
            text="\n\n".join(parts) + suffix,
            products=cards,
            context_product_slugs=[p.slug for p in target],
        )

    @staticmethod
    def _format_product_detail(product: Product, site_url: str) -> str:
        price_line = f"**{product.name}** — £{product.display_price_gbp:.2f}"
        if product.is_on_sale and product.compare_at_price_gbp:
            price_line += f" (was £{product.compare_at_price_gbp:.2f})"
        stock = "In stock" if product.in_stock else "Out of stock"
        lines = [f"{price_line} ({stock})."]
        if product.brand:
            lines.append(f"Brand: {product.brand}.")
        category_line = f"Category: {product.category_name}."
        if (product.condition or "").strip():
            category_line = f"Category: {product.category_name} · Condition: {product.condition.strip()}."
        lines.append(category_line)
        sizes = sorted({v.size for v in product.variants if v.stock_quantity > 0})
        colours = sorted({v.colour for v in product.variants if v.stock_quantity > 0})
        if sizes:
            lines.append(f"Sizes in stock: {', '.join(sizes)}.")
        if colours:
            lines.append(f"Colours in stock: {', '.join(colours)}.")
        return "\n".join(lines)

    @staticmethod
    def _price_answer(product: Product, size: str, colour: str) -> str:
        variant = ChatCommerceService._find_variant(product, size, colour)
        if variant:
            return (
                f"**{product.name}** ({variant.size}/{variant.colour}) is £{variant.price_gbp:.2f}. "
                f"{'In stock' if variant.in_stock else 'Out of stock'} ({variant.stock_quantity} left)."
            )
        if product.is_on_sale and product.compare_at_price_gbp:
            return (
                f"**{product.name}** is currently £{product.display_price_gbp:.2f} "
                f"(reduced from £{product.compare_at_price_gbp:.2f})."
            )
        return f"**{product.name}** is £{product.display_price_gbp:.2f}."

    @staticmethod
    def _stock_answer(product: Product, size: str, colour: str) -> str:
        variant = ChatCommerceService._find_variant(product, size, colour)
        if variant:
            if variant.stock_quantity <= 0:
                return f"Sorry, **{product.name}** in {variant.size}/{variant.colour} is out of stock."
            return (
                f"We have **{variant.stock_quantity}** of **{product.name}** "
                f"({variant.size}/{variant.colour}) in stock."
            )
        if product.total_stock <= 0:
            return f"**{product.name}** is currently out of stock across all variants."
        return f"**{product.name}** has **{product.total_stock}** units in stock across available variants."

    @staticmethod
    def _variant_answer(product: Product, size: str, colour: str) -> str:
        if size and colour:
            variant = product.variant_for(size, colour)
            if not variant:
                return f"**{product.name}** isn't listed in {size}/{colour}."
            if variant.stock_quantity <= 0:
                return f"Sorry, **{product.name}** in {size}/{colour} is out of stock."
            return f"Yes — **{product.name}** is available in {size}/{colour} (£{variant.price_gbp:.2f}, {variant.stock_quantity} left)."
        if size:
            colours = product.colours_for_size(size)
            if not colours:
                return f"Sorry, we don't have **{product.name}** in size {size} in stock right now."
            return f"**{product.name}** in size {size} is available in: {', '.join(colours)}."
        if colour:
            sizes = product.sizes_for_colour(colour)
            if not sizes:
                return f"Sorry, we don't have **{product.name}** in {colour} in stock right now."
            return f"**{product.name}** in {colour} is available in sizes: {', '.join(sizes)}."
        return ChatCommerceService._format_product_detail(product, "")

    @staticmethod
    def _find_variant(product: Product, size: str, colour: str) -> ProductVariant | None:
        if size and colour:
            return product.variant_for(size, colour)
        if size:
            for v in product.variants:
                if v.size.lower() == size.lower() and v.in_stock:
                    return v
        if colour:
            for v in product.variants:
                if v.colour.lower() == colour.lower() and v.in_stock:
                    return v
        return product.first_in_stock_variant()

    @staticmethod
    def _match_products(message: str, products: list[Product]) -> list[Product]:
        tokens = [t for t in re.findall(r"[a-z0-9]+", message.lower()) if len(t) > 2]
        stop = {
            "have", "much", "what", "does", "this", "that", "with", "your", "about", "show", "tell",
            "the", "you", "are", "any", "got", "sell", "stock", "please", "looking", "for", "need",
            "want", "find", "can", "item", "items", "product", "products", "available",
        }
        tokens = [t for t in tokens if t not in stop]
        if not tokens:
            return []
        scored: list[tuple[int, Product]] = []
        for product in products:
            hay = " ".join(
                [product.name, product.brand, product.description, product.category_name, *product.tags]
            ).lower()
            score = sum(1 for token in tokens if _word_in(token, hay) or _word_in(_singular(token), hay))
            if score:
                scored.append((score, product))
        scored.sort(key=lambda x: (-x[0], x[1].name.lower()))
        return [p for _, p in scored[:5]]

    def _strict_match_products(self, message: str, products: list[Product]) -> list[Product]:
        """Require brand/type/size/colour constraints for specific sourcing-style queries."""
        lower = message.lower()
        brand = next((b for b in ("nike", "adidas", "puma", "reebok", "jordan", "north face") if b in lower), "")
        types = [t for t in ("air max", "trainer", "sneaker", "tracksuit", "hoodie", "jogger", "jacket") if t in lower]
        size = self._extract_size(message).lower()
        colour = self._extract_colour(message, None).lower()
        matches: list[Product] = []
        for product in products:
            hay = " ".join([product.name, product.brand, product.description]).lower()
            if brand and brand not in hay and brand not in product.brand.lower():
                continue
            if types and not any(t in hay for t in types):
                continue
            if size:
                in_stock_sizes = {
                    v.size.lower()
                    for v in product.variants
                    if v.in_stock
                }
                if size not in in_stock_sizes and size.replace("uk ", "") not in in_stock_sizes:
                    continue
            if colour:
                in_stock_colours = {
                    v.colour.lower()
                    for v in product.variants
                    if v.in_stock
                }
                if colour not in in_stock_colours:
                    continue
            matches.append(product)
        return matches[:5]

    @staticmethod
    def _extract_max_price(lower: str) -> float | None:
        match = re.search(r"(?:under|below|around|about)\s*£?\s*(\d+(?:\.\d+)?)", lower)
        if match:
            return float(match.group(1))
        match = re.search(r"£\s*(\d+(?:\.\d+)?)\s*(?:or less|max|maximum)", lower)
        if match:
            return float(match.group(1))
        return None

    @staticmethod
    def _extract_size(message: str) -> str:
        match = re.search(
            r"\b(XXS|XS|S|M|L|XL|XXL|XXXL|extra large|large|medium|small|\d{1,2})\b",
            message,
            re.I,
        )
        if not match:
            return ""
        token = match.group(1).lower()
        size_map = {"large": "L", "medium": "M", "small": "S", "extra large": "XL"}
        return size_map.get(token, match.group(1).upper())

    @staticmethod
    def _extract_colour(message: str, product: Product | None) -> str:
        lower = message.lower()
        known = {"black", "white", "navy", "blue", "red", "green", "grey", "gray", "cream", "beige", "brown", "pink"}
        if product:
            known.update(c.lower() for c in product.colours)
        for colour in sorted(known, key=len, reverse=True):
            if colour in lower:
                return colour.title() if colour != "gray" else "Grey"
        return ""

    @staticmethod
    def _category_tokens(message: str) -> list[str]:
        lower = message.lower()
        for word in (
            "cheapest", "cheap", "lowest", "price", "which", "what", "show", "something",
            "anything", "under", "below", "around", "about", "have", "any", "me", "buy",
        ):
            lower = lower.replace(word, "")
        return [t for t in re.findall(r"[a-z]+", lower) if len(t) > 3]

    @staticmethod
    def _is_sale_question(lower: str) -> bool:
        return any(w in lower for w in ("on sale", "special offer", "reduced", "discount", "any offers"))

    @staticmethod
    def _is_promotion_question(lower: str) -> bool:
        return any(w in lower for w in ("promotion", "promo", "current offer", "any deals"))

    @staticmethod
    def _is_cheapest_question(lower: str) -> bool:
        return "cheapest" in lower or "lowest price" in lower

    @staticmethod
    def _is_free_delivery_gap_question(lower: str) -> bool:
        return "free delivery" in lower and any(w in lower for w in ("away", "how much more", "need to spend", "basket", "cart"))

    @staticmethod
    def _looks_like_specific_product_request(message: str) -> bool:
        lower = message.lower()
        if any(w in lower for w in ("delivery", "return", "refund", "order", "track")):
            return False
        brands = ("nike", "adidas", "puma", "reebok", "north face", "jordan")
        product_types = ("trainer", "sneaker", "tracksuit", "hoodie", "jogger", "jacket", "air max")
        has_brand = any(b in lower for b in brands)
        has_type = any(t in lower for t in product_types)
        has_size = bool(re.search(r"\b(size|uk\s*\d{1,2}|\d{1,2})\b", lower))
        return (has_brand and (has_type or has_size)) or (has_type and has_size)

    def _parse_product_request(self, message: str) -> dict:
        lower = message.lower()
        brand = next((b.title() for b in ("Nike", "Adidas", "Puma", "Reebok", "Jordan") if b.lower() in lower), "")
        size = self._extract_size(message)
        colour = self._extract_colour(message, None)
        return {
            "requested_item": message.strip(),
            "brand": brand,
            "size": size,
            "colour": colour,
        }
