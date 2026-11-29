"""Build the search index from Polymarket's Gamma API.

Fetches all active events, filters closed/dead markets, tokenizes,
builds an inverted index with IDF, and writes public/search-data.json.

Can also run against a local snapshot file for development:
    python scripts/build-index.py --local data/events_active.jsonl
"""

from __future__ import annotations

import gzip
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://gamma-api.polymarket.com"
PUBLIC = Path(__file__).parent.parent / "public"
OUT = PUBLIC / "search-data.json"
ARCHIVED_OUT = PUBLIC / "search-data-archived.json"

USER_AGENT = "polymarket-search-indexer/0.1 (andrewburkard@gmail.com)"
API_PAGE_SIZE = 100
MAX_STORED_MARKETS = 12


def tokenize(text: str) -> list[str]:
    text = text.lower()
    text = text.replace("$", "").replace("%", "").replace(",", "")
    text = re.sub(r"[^a-z0-9.]", " ", text)
    tokens = text.split()
    tokens = [t.strip(".") for t in tokens]
    tokens = [t for t in tokens if len(t) >= 2]
    return expand_numeric_tokens(tokens)


def _format_number(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return str(value).rstrip("0").rstrip(".")


def expand_numeric_tokens(tokens: list[str]) -> list[str]:
    expanded: list[str] = []

    for token in tokens:
        expanded.append(token)
        k_match = re.match(r"^(\d+(?:\.\d+)?)k$", token)
        if k_match:
            value = float(k_match.group(1)) * 1000
            if value.is_integer():
                expanded.append(str(int(value)))
            continue

        m_match = re.match(r"^(\d+(?:\.\d+)?)m$", token)
        if m_match:
            value = float(m_match.group(1)) * 1000000
            if value.is_integer():
                expanded.append(str(int(value)))
            continue

        if re.match(r"^\d{4,}$", token) and token.endswith("000"):
            value = int(token)
            if value % 1000000 == 0:
                expanded.append(f"{_format_number(value / 1000000)}m")
            if value % 1000 == 0:
                expanded.append(f"{_format_number(value / 1000)}k")

    return expanded


def fetch_all_events(
    *,
    active: str = "true",
    closed: str = "false",
    page_size: int = 100,
    max_pages: int = 0,
) -> list[dict]:
    events = []
    cursor = ""
    pages = 0
    while True:
        params = {
            "active": active,
            "closed": closed,
            "limit": page_size,
        }
        if cursor:
            params["after_cursor"] = cursor
        qs = urllib.parse.urlencode(params)
        url = f"{BASE}/events/keyset?{qs}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    body = gzip.decompress(body)
                page = json.loads(body)
        except Exception as e:
            print(f"  ERROR at page={pages + 1}: {e}", file=sys.stderr)
            if not events:
                raise
            print(f"  Stopping early with {len(events)} events", file=sys.stderr)
            break

        if isinstance(page, dict):
            got = page.get("events") or []
            cursor = page.get("next_cursor") or ""
        else:
            got = page
            cursor = ""

        if not isinstance(got, list) or not got:
            break

        events.extend(got)
        pages += 1
        print(f"  fetched page={pages} got={len(got)} total={len(events)}")

        if len(got) < page_size or not cursor:
            break
        if max_pages and pages >= max_pages:
            print(f"  Reached max pages ({max_pages})")
            break

    return events


def load_local_events(path: str) -> list[dict]:
    events = []
    with open(path) as f:
        for line in f:
            events.append(json.loads(line))
    return events


def fetch_events_for_mode(*, archived: bool = False, max_pages: int = 0) -> list[dict]:
    # Gamma event pagination is capped at 100 results per page. Asking for more
    # can make a capped page look like the final page and truncate the index.
    return fetch_all_events(
        active="false" if archived else "true",
        closed="true" if archived else "false",
        page_size=API_PAGE_SIZE,
        max_pages=max_pages,
    )


def parse_outcome_prices(raw: str | None) -> list[float]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return [round(float(p), 4) for p in parsed]
    except (json.JSONDecodeError, ValueError, TypeError):
        return []


def market_search_text(m: dict) -> str:
    parts = [
        m.get("question", ""),
    ]
    group_title = m.get("groupItemTitle", "")
    numeric_label_parts = re.findall(
        r"\d[\d,]*(?:\.\d+)?[km]?",
        str(group_title).lower(),
    )
    parts.extend(numeric_label_parts)
    threshold = m.get("groupItemThreshold")
    if threshold is not None:
        parts.append(str(threshold))
    return " ".join(str(p) for p in parts if p)


def _outcome_tier(m: dict, event_title: str) -> int:
    git = (m.get("groupItemTitle") or "").strip()
    q = m.get("question", "")
    if not git or git == event_title or q == event_title:
        return 0  # moneyline
    gl = git.lower()
    if gl.startswith("spread") and "1h" not in gl:
        return 1
    if gl.startswith("o/u") and "1h" not in gl:
        return 2
    if gl.startswith("1h"):
        return 3
    if gl.startswith("team to"):
        return 4
    if ":" in gl:
        return 6  # player props
    return 5


def _norm_label(value: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).split())


def _team_aliases(team: dict) -> set[str]:
    aliases = {
        _norm_label(team.get("name")),
        _norm_label(team.get("abbreviation")),
    }
    return {a for a in aliases if a}


def _is_team_moneyline_market(m: dict, team: dict) -> bool:
    aliases = _team_aliases(team)
    if not aliases:
        return False

    label = _norm_label(m.get("groupItemTitle"))
    if label in aliases:
        return True

    question = _norm_label(m.get("question"))
    return any(
        question.startswith(f"will {alias} win") or f" {alias} win " in f" {question} "
        for alias in aliases
    )


def _is_draw_moneyline_market(m: dict) -> bool:
    text = _norm_label(f"{m.get('groupItemTitle', '')} {m.get('question', '')}")
    return " draw " in f" {text} "


def _closeness_to_even(m: dict) -> float:
    prices = parse_outcome_prices(m.get("outcomePrices"))
    if not prices:
        return 1.0
    return abs(prices[0] - 0.5)


def pick_sports_outcomes(
    markets: list[dict],
    event_title: str,
    teams: list[dict] | None = None,
) -> list[dict]:
    by_tier: dict[int, list[dict]] = {}
    for m in markets:
        tier = _outcome_tier(m, event_title)
        if tier >= 6:
            continue
        by_tier.setdefault(tier, []).append(m)

    picked: list[dict] = []
    picked_ids: set[int] = set()

    if teams:
        for team in teams[:2]:
            candidates = [m for m in markets if _is_team_moneyline_market(m, team)]
            if candidates:
                best = max(
                    candidates,
                    key=lambda m: float(m.get("volume24hr") or m.get("volume") or 0),
                )
                picked.append(best)
                picked_ids.add(id(best))

        draw_candidates = [m for m in markets if _is_draw_moneyline_market(m)]
        if draw_candidates and picked:
            best_draw = max(
                draw_candidates,
                key=lambda m: float(m.get("volume24hr") or m.get("volume") or 0),
            )
            picked.append(best_draw)
            picked_ids.add(id(best_draw))

    for tier in sorted(by_tier):
        if teams and tier in (0, 5):
            continue
        candidates = by_tier[tier]
        candidates = [m for m in candidates if id(m) not in picked_ids]
        if not candidates:
            continue
        if tier in (1, 2, 3):
            best = min(candidates, key=_closeness_to_even)
            picked.append(best)
            picked_ids.add(id(best))
        else:
            candidates.sort(key=lambda m: -float(m.get("volume24hr") or 0))
            picked.append(candidates[0])
            picked_ids.add(id(candidates[0]))
        if len(picked) >= 4:
            break
    return picked


def _is_sports_matchup(event_title: str, teams: list[dict] | None = None) -> bool:
    """True for normal two-side sports matchups, not futures/next-team props."""
    if not teams or len(teams) != 2:
        return False
    return bool(re.search(r"\bvs\.?\b", event_title, flags=re.IGNORECASE))


def _looks_ordered_label(label: str) -> bool:
    value = str(label or "").strip().lower()
    if re.match(r"^(?:[↓↑]|up|down|above|below|over|under|o/u)?\s*\$?-?\d", value):
        return True
    return bool(re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|q[1-4]|20\d\d)\b", value))


def _is_temporal_outcome_group(event_title: str, markets: list[dict]) -> bool:
    if len(markets) < 2 or not any(m.get("groupItemThreshold") is not None for m in markets):
        return False
    if not re.search(r"\.\.\.\?|___|\b(above|below|before|by|hit|price|reach|through|when)\b", event_title, flags=re.IGNORECASE):
        return False
    labels = [m.get("groupItemTitle") or "" for m in markets if m.get("groupItemTitle")]
    return len(labels) >= 2 and all(_looks_ordered_label(label) for label in labels)


def _best_price(m: dict) -> float:
    """Pick the most meaningful price for a market.

    For tight spreads (<5¢), mid is reliable.
    For wide spreads, use the best signal available:
    - max(bid, last) — bid is what someone will pay NOW,
      last is what someone DID pay. Take the higher of the two.
    - Fall back to mid if nothing else.
    """
    prices = parse_outcome_prices(m.get("outcomePrices"))
    mid = prices[0] if prices else 0

    if m.get("bestBid") is None and m.get("bestAsk") is None:
        return mid

    bid = float(m.get("bestBid") or 0)
    ask = float(m.get("bestAsk") or 1)
    spread = ask - bid
    last = float(m.get("lastTradePrice") or 0)
    vol = float(m.get("volume") or 0)

    if spread < 0.05:
        return mid
    if vol >= 1000 and last > 0:
        return max(bid, last)
    if bid > 0:
        return bid
    return 0


def _valid_price(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (ValueError, TypeError):
        return None
    return price if math.isfinite(price) and 0 <= price <= 1 else None


def polymarket_display_prices(m: dict) -> list[float]:
    """Midpoint through a 10¢ spread, last trade above it; never normalize.

    Preserve settled prices. With incomplete quotes or no last trade, fall
    back to the source price; missing data stays unavailable.
    """
    raw = m.get("outcomePrices") or []
    try:
        raw = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        raw = []
    if not isinstance(raw, list):
        raw = []
    source = _valid_price(raw[0]) if raw else None
    price = source
    if not m.get("closed"):
        bid = _valid_price(m.get("bestBid"))
        ask = _valid_price(m.get("bestAsk"))
        last = _valid_price(m.get("lastTradePrice"))
        if bid is not None and ask is not None and bid <= ask:
            if round(ask - bid, 10) <= 0.10:
                price = (bid + ask) / 2
            elif last is not None:
                price = last
        elif price is None:
            price = last
    if price is None:
        return []
    # Match JavaScript's Math.round so a refresh cannot change a half-tick.
    price = math.floor(price * 10000 + 0.5) / 10000
    complement = math.floor((1 - price) * 10000 + 0.5) / 10000
    return [price] if len(raw) == 1 else [price, complement]


STOP_WORDS = {
    "the", "be", "to", "of", "and", "in", "that", "have", "it", "for",
    "not", "on", "with", "he", "as", "you", "do", "at", "this", "but",
    "his", "by", "from", "they", "we", "say", "her", "she", "or", "an",
    "will", "my", "one", "all", "would", "there", "their", "what", "so",
    "up", "out", "if", "about", "who", "get", "which", "go", "me", "when",
    "make", "can", "like", "time", "no", "just", "him", "know", "take",
    "people", "into", "year", "your", "good", "some", "could", "them",
    "see", "other", "than", "then", "now", "look", "only", "come", "its",
    "over", "think", "also", "back", "after", "use", "two", "how", "our",
    "work", "first", "well", "way", "even", "new", "want", "because",
    "any", "these", "give", "day", "most", "us", "has", "been", "had",
    "are", "was", "were", "did", "does", "is", "am", "may", "might",
    "more", "between", "since", "while", "during", "before", "under",
    "through", "against", "both", "each", "few", "those", "own", "same",
    "where", "such", "should", "still", "last", "much", "another",
    "following", "recent", "among", "ahead", "per", "amid", "including",
    "current", "within", "across", "leading", "driven", "expected",
    "according", "based", "around", "however", "despite", "whether",
    "likely", "remains", "continued", "significant", "announced",
    "trader", "traders", "consensus", "probability", "implied",
    "market", "markets", "trading", "volume", "confidence", "pricing",
    "momentum", "sentiment", "activity", "positions", "bets",
}


def load_enrichments(path: Path | None = None) -> dict[str, list[str]]:
    if path is None:
        path = Path(__file__).parent.parent / "data" / "enrichments.jsonl"
    enrichments: dict[str, list[str]] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            enrichments[entry["slug"]] = entry["aliases"]
    return enrichments


def build_index(
    events: list[dict],
    *,
    include_closed_markets: bool = False,
    archived: bool = False,
    enrichments_path: Path | None = None,
) -> dict:
    docs = []
    idx: dict[str, list] = {}
    ctx: dict[str, list] = {}
    df: dict[str, int] = {}
    doc_lens: list[int] = []
    enrichments = load_enrichments(enrichments_path)
    n_enriched = 0

    for ev in events:
        event_title = ev.get("title", "")
        event_slug = ev.get("slug", "")
        tag_labels = " ".join(
            t.get("label", "") if isinstance(t, dict) else str(t)
            for t in (ev.get("tags") or [])
        )

        active_markets = []
        for m in ev.get("markets") or []:
            if m.get("closed") and not include_closed_markets:
                continue
            vol = float(m.get("volume") or 0)
            vol24 = float(m.get("volume24hr") or 0)
            if vol == 0 and vol24 == 0:
                continue
            active_markets.append(m)

        if not active_markets:
            continue

        doc_idx = len(docs)

        market_text = " ".join(market_search_text(m) for m in active_markets)
        base_text = f"{event_title} {market_text} {tag_labels}"
        base_tokens = tokenize(base_text)
        base_terms = set(base_tokens)

        base_tf: dict[str, int] = {}
        for t in base_tokens:
            base_tf[t] = base_tf.get(t, 0) + 1
        doc_lens.append(len(base_tokens))

        context_raw = (ev.get("eventMetadata") or {}).get("context_description", "")
        context_tokens = tokenize(context_raw)
        context_terms = set(context_tokens) - base_terms - STOP_WORDS

        ctx_tf: dict[str, int] = {}
        for t in context_tokens:
            if t in context_terms:
                ctx_tf[t] = ctx_tf.get(t, 0) + 1

        llm_aliases = enrichments.get(event_slug, [])
        if llm_aliases:
            n_enriched += 1
        for alias in llm_aliases:
            for t in tokenize(alias):
                if t not in base_terms:
                    context_terms.add(t)
                    ctx_tf[t] = ctx_tf.get(t, 0) + 1

        for t in base_terms:
            if t not in idx:
                idx[t] = []
            idx[t].append([doc_idx, base_tf[t]])
            df[t] = df.get(t, 0) + 1

        for t in context_terms:
            if t not in ctx:
                ctx[t] = []
            ctx[t].append([doc_idx, ctx_tf.get(t, 1)])
            df[t] = df.get(t, 0) + 1

        is_polymarket = ev.get("source", "polymarket") == "polymarket"
        is_exclusive = not is_polymarket and bool(ev.get("negRisk") or ev.get("enableNegRisk"))

        norm_factor = 1
        if is_exclusive and len(active_markets) > 1:
            best_prices = []
            for m in active_markets:
                best_prices.append(_best_price(m))
            meaningful = [p for p in best_prices if p > 0.005]
            if len(meaningful) > 1:
                norm_factor = sum(meaningful)

        total_vol24 = sum(float(m.get("volume24hr") or 0) for m in active_markets)
        total_vol = sum(float(m.get("volume") or 0) for m in active_markets)

        is_sports = bool(ev.get("sport") or ev.get("teams"))

        is_temporal = _is_temporal_outcome_group(event_title, active_markets)

        teams = ev.get("teams") or []
        if is_sports and _is_sports_matchup(event_title, teams):
            top_markets = pick_sports_outcomes(active_markets, event_title, teams)
        elif is_temporal:
            top_markets = sorted(
                active_markets,
                key=lambda m: float(m.get("groupItemThreshold") or 999),
            )[:MAX_STORED_MARKETS]
        else:
            top_markets = sorted(
                active_markets,
                key=lambda m: (parse_outcome_prices(m.get("outcomePrices")) or [0])[0],
                reverse=True,
            )[:MAX_STORED_MARKETS]

        outcomes = []
        for m in top_markets:
            raw_prices = parse_outcome_prices(m.get("outcomePrices"))
            best = _best_price(m) if not is_polymarket else None
            if is_polymarket:
                display_prices = polymarket_display_prices(m)
            elif is_exclusive and norm_factor > 0 and len(active_markets) > 1:
                normed = [round(best / norm_factor, 4)]
                if len(raw_prices) > 1:
                    normed.append(round(1 - normed[0], 4))
                display_prices = normed
            elif best != (raw_prices[0] if raw_prices else 0):
                display_prices = [round(best, 4)]
                if len(raw_prices) > 1:
                    display_prices.append(round(1 - best, 4))
            else:
                display_prices = raw_prices

            bid = _valid_price(m.get("bestBid"))
            ask = _valid_price(m.get("bestAsk"))
            last = _valid_price(m.get("lastTradePrice"))

            o = {
                "q": m.get("question", ""),
                "l": m.get("groupItemTitle", ""),
                "op": display_prices,
                "v": round(float(m.get("volume24hr") or 0)),
            }
            if bid is not None: o["bid"] = round(bid, 4)
            if ask is not None: o["ask"] = round(ask, 4)
            if last is not None: o["last"] = round(last, 4)
            if bid is not None and ask is not None and ask - bid >= 0.10: o["thin"] = 1
            mimg = m.get("image") or m.get("icon") or ""
            if mimg and mimg != ev.get("image", ""):
                o["im"] = mimg
            live_id = m.get("liveId")
            if live_id:
                o["id"] = str(live_id)
            outcomes.append(o)

        doc = {
            "q": event_title,
            "s": event_slug,
            "ed": (ev.get("endDate") or "")[:10],
            "im": ev.get("image", ""),
            "v": round(total_vol24),
            "vt": round(total_vol),
            "tg": [t.get("label", "") if isinstance(t, dict) else str(t) for t in (ev.get("tags") or []) if (t.get("label") if isinstance(t, dict) else str(t))],
            "mc": len(active_markets),
            "mk": outcomes,
        }
        if archived:
            doc["ar"] = 1

        if is_sports:
            teams = ev.get("teams") or []
            if teams:
                doc["tm"] = [
                    {
                        "n": t.get("name", ""),
                        "l": t.get("logo", ""),
                        "r": t.get("record", ""),
                        "abbr": t.get("abbreviation", ""),
                    }
                    for t in teams[:2]
                ]
            doc["gd"] = ev.get("eventDate") or ""
            if ev.get("live"):
                doc["live"] = True
                doc["sc"] = ev.get("score", "")
                doc["per"] = ev.get("period", "")

        docs.append(doc)

    n = len(docs)
    avg_dl = sum(doc_lens) / n if n else 0

    idf = {}
    for term, freq in df.items():
        idf[term] = round(math.log((n - freq + 0.5) / (freq + 0.5) + 1), 4)

    result = {
        "v": 3,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "n": n,
        "avgDl": round(avg_dl, 2),
        "dl": doc_lens,
        "idf": idf,
        "idx": idx,
        "ctx": ctx,
        "docs": docs,
    }
    result["_n_enriched"] = n_enriched
    return result


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--local", help="Read events from a local JSONL snapshot")
    parser.add_argument("--snapshot-only", action="store_true", help="Fetch the active event snapshot for enrichment without building an index")
    parser.add_argument(
        "--archived",
        action="store_true",
        help="Build the archived/closed-event index instead of the active index",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=0,
        help="Maximum pages to fetch from Gamma API (0 means no cap)",
    )
    args = parser.parse_args()
    if args.snapshot_only and (args.local or args.archived):
        parser.error("--snapshot-only fetches active events and cannot be combined with --local or --archived")

    local_path = None
    if args.local:
        local_path = args.local

    print("Building search index...")

    if local_path:
        print(f"  Loading from local file: {local_path}")
        events = load_local_events(local_path)
    else:
        print("  Fetching from Polymarket API...")
        events = fetch_events_for_mode(archived=args.archived, max_pages=args.max_pages)
        if not args.archived:
            snapshot_path = Path(__file__).parent.parent / "data" / "events_active.jsonl"
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            with snapshot_path.open("w") as f:
                for ev in events:
                    f.write(json.dumps(ev, separators=(",", ":")) + "\n")
            print(f"  Saved snapshot: {snapshot_path}")
            if args.snapshot_only:
                return

    print(f"  Total events: {len(events)}")

    data = build_index(
        events,
        include_closed_markets=args.archived,
        archived=args.archived,
    )
    print(f"  Indexed: {data['n']} events, {len(data['idf'])} unique terms, {data.get('_n_enriched', 0)} enriched")

    out = ARCHIVED_OUT if args.archived else OUT
    out.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, separators=(",", ":"))
    out.write_text(raw)

    size_mb = len(raw) / 1024 / 1024
    print(f"  Written: {out} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()
