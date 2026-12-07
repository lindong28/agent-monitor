"""Offer the configured public catalog to already managed collectors over SSH."""
import json
import math
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import token_cost

from . import pricing_fetcher as prices


# Send the public tariff, its citation and no arbitrary catalog metadata.
_BASES = (token_cost.INPUT_RATE, token_cost.OUTPUT_RATE, token_cost.CACHE_READ_RATE,
          token_cost.CACHE_WRITE_RATE, token_cost.CACHE_WRITE_1H_RATE, token_cost.REASONING_RATE)
_RATE = re.compile(r"(?:" + "|".join(map(re.escape, _BASES)) + r")(?:_above_[0-9]+k?_tokens)?\Z")
NEEDED = "public-pricing-needed-v1"


@dataclass(frozen=True)
class Offer:
    fetched_at: float
    payload: str


def _price_rows(data):
    rows = {}
    for model, entry in data.items():
        if not isinstance(entry, dict):
            continue
        rates = {key: value for key, value in entry.items()
                 if _RATE.fullmatch(key) and type(value) in (int, float)
                 and math.isfinite(value) and value >= 0}
        if token_cost.INPUT_RATE not in rates and token_cost.OUTPUT_RATE not in rates:
            continue
        citation = entry.get("source")
        if isinstance(citation, str) and 0 < len(citation) <= 1024:
            try:
                url = urlsplit(citation)
                if url.scheme == "https" and url.hostname and not url.username and not url.password and not url.query:
                    rates["source"] = citation
            except ValueError:
                pass
        rows[model] = rates
    return rows


def read_offer(cache_path=prices.CACHE_PATH, *, now=time.time):
    cached = prices._read_fresh_cache(cache_path, now())
    if cached is None:
        return None
    table, fetched_at, _ = cached
    if (not table or not isinstance(table.sources, dict) or table.keys() != table.sources.keys()
            or any(source != prices.LITELLM_URL for source in table.sources.values())):
        return None
    rows = _price_rows(table)
    if not rows:
        return None
    payload = json.dumps({"source": prices.LITELLM_URL, "fetched_at": fetched_at,
                          "data": rows}, separators=(",", ":"), allow_nan=False)
    return Offer(fetched_at, payload)


def needs_offer(fetched_at, cache_path=prices.CACHE_PATH, *, now=time.time):
    stamp = now()
    if type(fetched_at) not in (float, int) or not 0 <= stamp - fetched_at <= prices.TTL_SECONDS:
        return False
    cached = prices._read_fresh_cache(cache_path, stamp)
    return cached is None or cached[1] < fetched_at


def receive(stream, offered_at, cache_path=prices.CACHE_PATH, *, now=time.time):
    if not needs_offer(offered_at, cache_path, now=now):
        return False
    value = json.load(stream)
    if (not isinstance(value, dict) or value.get("source") != prices.LITELLM_URL
            or value.get("fetched_at") != offered_at or not isinstance(value.get("data"), dict)):
        raise ValueError("invalid public pricing offer")
    rows = _price_rows(value["data"])
    if not rows or rows != value["data"]:
        raise ValueError("invalid public pricing terms")
    table = prices.PricingTable(rows, dict.fromkeys(rows, prices.LITELLM_URL))
    return prices._write_cache(cache_path, table, offered_at, now=now)
