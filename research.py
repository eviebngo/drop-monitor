"""Hype + resale research for a drop, using Claude with web search.

For each new drop it looks up public info (release details, how limited it
is, social buzz, current resale listings and comparable past releases) and
returns a buy verdict with an estimated resale range after fees.

Needs ANTHROPIC_API_KEY. Costs roughly $0.05-0.25 per item researched
(tokens + web searches). Results are cached so each product is researched once.
"""
from __future__ import annotations

import json
import re

import anthropic

MODEL = "claude-opus-5-5"
MAX_CONTINUATIONS = 4

SYSTEM = """You are a sneaker and streetwear resale analyst. Someone just got an alert \
that an item dropped and has minutes to decide whether to buy it. Research it on the \
web and give a straight, honest call.

Look for:
- What it is: collab, colorway, general release vs. limited, stock numbers if reported.
- Hype: coverage on sneaker news sites, raffle counts, social buzz, how fast it sold out elsewhere.
- Pricing: retail price, and current resale asks/sales on StockX, GOAT, eBay or similar \
  as reported in search results. Use comparable past releases if this one has no resale data yet.
- Net profit after typical resale costs (about 12% seller fees + ~$15 shipping).

Be honest about uncertainty. Most releases do NOT resell above retail after fees; say so \
when that's the case. Don't invent numbers. If you can't find resale data, give null \
prices and low confidence.

Finish your answer with a single JSON object in a ```json code block, exactly these keys:
{
  "verdict": "cop" | "maybe" | "skip",
  "hype_score": integer 1-10,
  "retail": number or null,
  "resale_low": number or null,
  "resale_high": number or null,
  "confidence": "low" | "medium" | "high",
  "why": [up to 3 short reasons, each under 90 characters],
  "risk": "one short sentence on the main risk"
}
"cop" = likely worth buying (to wear or resell at a profit after fees). \
"maybe" = good to wear, little or no resale upside. "skip" = likely sits or drops below retail."""


def research_item(client: anthropic.Anthropic, item: dict) -> dict:
    """item: title, brand, store, price, sizes, url. Returns the verdict dict."""
    question = (
        f"Item: {item['title']}\n"
        f"Brand: {item.get('brand') or 'unknown'}\n"
        f"Store: {item['store']} ({item['url']})\n"
        f"Store price: {item.get('price') or 'unknown'}\n"
        f"Sizes in stock right now: {item.get('sizes') or 'unknown'}\n\n"
        "Is this worth buying, and is it likely to go up in value?"
    )
    messages = [{"role": "user", "content": question}]
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 5}]

    for _ in range(MAX_CONTINUATIONS + 1):
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            messages=messages,
            tools=tools,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if response.stop_reason != "pause_turn":
            break
        # Server-side search loop paused; resend so it picks up where it left off.
        messages = [messages[0], {"role": "assistant", "content": response.content}]

    if response.stop_reason == "refusal":
        raise RuntimeError("model declined to research this item")

    text = "".join(b.text for b in response.content if b.type == "text")
    return parse_verdict(text)


def parse_verdict(text: str) -> dict:
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text, re.DOTALL)
    if not blocks:
        raise ValueError("no JSON verdict in research reply")
    data = json.loads(blocks[-1])
    verdict = str(data.get("verdict", "maybe")).lower()
    return {
        "verdict": verdict if verdict in ("cop", "maybe", "skip") else "maybe",
        "hype_score": _int(data.get("hype_score")),
        "retail": _num(data.get("retail")),
        "resale_low": _num(data.get("resale_low")),
        "resale_high": _num(data.get("resale_high")),
        "confidence": str(data.get("confidence", "low")).lower(),
        "why": [str(w) for w in (data.get("why") or [])][:3],
        "risk": str(data.get("risk") or ""),
    }


def _num(v):
    try:
        return round(float(v)) if v is not None else None
    except (TypeError, ValueError):
        return None


def _int(v):
    n = _num(v)
    return max(1, min(10, n)) if n is not None else None


VERDICT_LABEL = {"cop": "🔥 COP", "maybe": "🤔 MAYBE", "skip": "❌ SKIP"}


def format_push(item: dict, v: dict) -> dict:
    """Turn a verdict into an ntfy push payload (without topic)."""
    lines = []
    hype = f"Hype {v['hype_score']}/10" if v["hype_score"] else "Hype ?"
    lines.append(f"{hype} · confidence {v['confidence']}")
    retail = v["retail"]
    if v["resale_low"] and v["resale_high"]:
        price = f"Retail ${retail}" if retail else "Retail ?"
        price += f" → resale ${v['resale_low']}–{v['resale_high']}"
        if retail:
            # rough net at the midpoint after ~12% fees + $15 shipping
            mid = (v["resale_low"] + v["resale_high"]) / 2
            net = round(mid * 0.88 - 15 - retail)
            price += f" (≈{'+' if net >= 0 else '−'}${abs(net)} net)"
        lines.append(price)
    else:
        lines.append("No reliable resale data yet")
    lines += [f"• {w}" for w in v["why"]]
    if v["risk"]:
        lines.append(f"Risk: {v['risk']}")

    return {
        "title": f"{VERDICT_LABEL[v['verdict']]} · {item['title']}"[:120],
        "message": "\n".join(lines),
        "click": item["url"],
        "priority": 5 if v["verdict"] == "cop" else 3,
        "tags": ["chart_with_upwards_trend"] if v["verdict"] == "cop" else ["mag"],
    }
