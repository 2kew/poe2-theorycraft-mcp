"""Build PoE2 trade site searches for a guide's items.

Rares use the site's weighted sum: each stat counts for what PoB2 measured it to be worth on this build, and a listing
must reach a share of the guide item's own total. Uniques are searched by name with minimum rolls. The site only accepts
weighted sums from players who are logged in.

The last stage (`pinnacle`) chases the guide's own item: its exact base, best listings first. Every earlier stage is open:
any base of the item type within a budget players can change. The guide still names the base to aim for. Rares always list the
best first: the site shows only 100 listings, and the 100 cheapest of 10,000 are the ones that barely pass.

Searches are stored short, because every guide page and share code carries them. `tradeQuery` in web_guide.py turns one
into the site's own format. Keys, all optional:
  name, type, category   unique name, base type, item category (no name means non-unique items only)
  lvl                    highest level requirement
  equipment              {"pdps" | "dps" | "ar" | "ev" | "es": minimum}
  stats                  {trade stat id: minimum roll}
  weights, min           "statHash:weight ..." (an "i" prefix marks an implicit) and the lowest total to accept
  max                    highest price, in exalted orbs or their worth in other currency
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import time
from collections.abc import Iterable
from functools import lru_cache
from urllib.parse import quote
from urllib.request import Request, urlopen
from pathlib import Path
from typing import Any

from poe2_mcp.config import POB2_SRC_DIR

TRADE_LEAGUE = "Conquerors of Wraeclast"  # used when the site's own list cannot be read
_LEAGUES_URL = "https://www.pathofexile.com/api/trade2/data/leagues"

# The site allows a logged-in query a complexity of 200. A weighted group costs 54 and each stat in it 4.
MAX_WEIGHTED_STATS = 16

# Guide items have near-perfect rolls that are rarely for sale, so listings only need a share of their total value. The
# best are listed first, so a higher bar would only risk an empty page.
_VALUE_SHARE = 0.5
_OPEN_VALUE_SHARE = 0.4
_ONE_BASE_VALUE_SHARE = 0.45
# Exalted orbs per item, checked against real listings on 2026-12-17, when a divine was worth about 200 and a chaos 9.
# Prices rise during a league, so check these again when links start to show few items.
_BUDGET = {"campaign_early": 5, "campaign_late": 10, "early_maps": 50, "endgame": 400}
_BASE_SHARE = 0.6  # weapon DPS and the main defence
_OPEN_BASE_SHARE = 0.5  # the same for the open stages
_ONE_BASE_SHARE = 0.45  # weapon DPS when only one base will do: there are few of those for sale
_UNIQUE_SHARE = 0.75
_OPEN_UNIQUE_SHARE = 0.5

# Stats the guide relies on that are poorly shown by damage or EHP, or that decide the item.
_SKILL_LEVEL_RE = re.compile(r"to Level of all .*Skills?$", re.I)
_MOVEMENT_RE = re.compile(r"increased Movement Speed$", re.I)
_SPIRIT_RE = re.compile(r"to Spirit$", re.I)

_LOCAL_DAMAGE = {"1509134228", "1940865751", "709508406", "1037193709", "3336890334"}
_LOCAL_DEFENCE = {  # trade filter: (item field, its "+# to" stat)
    "ar": ("armour", "explicit.stat_3484657501"),
    "ev": ("evasion", "explicit.stat_53045048"),
    "es": ("energy_shield", "explicit.stat_4052037485"),
}
_STAT_ID_RE = re.compile(r'\["id"\] = "([a-z]+\.[^"]+)",\s*\["text"\] = "((?:[^"\\]|\\.)*)"')


_LEAGUES: dict[str, Any] = {}
_RETRY_AFTER_S = 60.0


def _fetch_leagues() -> tuple[str, ...]:
    """The leagues the trade site searches, or nothing when the site cannot be read."""
    try:
        with urlopen(Request(_LEAGUES_URL, headers={"User-Agent": "poe2-theorycraft-mcp"}), timeout=5) as res:
            return tuple(str(row["id"]) for row in json.load(res)["result"] if row.get("realm") == "poe2")
    except Exception:
        return ()


def _trade_leagues() -> tuple[str, ...]:
    """`_fetch_leagues`, asked once per run. A failed request is asked again a minute later, not on every link."""
    if "names" not in _LEAGUES and time.monotonic() - _LEAGUES.get("failed_at", -_RETRY_AFTER_S) >= _RETRY_AFTER_S:
        if names := _fetch_leagues():
            _LEAGUES["names"] = names
        else:
            _LEAGUES["failed_at"] = time.monotonic()
    return _LEAGUES.get("names", ())


def current_league() -> str:
    """The running softcore trade league, so that links keep working after a new league starts. POE2_TRADE_LEAGUE
    overrides it; while the site cannot be read, the league this version shipped with."""
    if chosen := os.environ.get("POE2_TRADE_LEAGUE", "").strip():
        return chosen
    names = _trade_leagues()
    return next((n for n in names if n not in ("Standard", "Hardcore") and not re.match(r"(HC|SSF|Hardcore|Solo)\b", n)), TRADE_LEAGUE)


current_league.cache_clear = _LEAGUES.clear  # type: ignore[attr-defined]


def can_trade(league: str | None) -> bool:
    """False for a solo self-found league, whose characters cannot trade."""
    return not re.search(r"\bSSF\b|\bSolo\b", str(league or ""), re.I)


def trade_league_for(league: str | None) -> str | None:
    """The trade league a character in `league` buys from. A league that has ended moved its characters to Standard
    (or Hardcore). None for a solo league, which cannot trade, or when the league is unknown."""
    league = str(league or "").strip()
    if not league or not can_trade(league):
        return None
    leagues = _trade_leagues()
    if same := next((n for n in (*leagues, current_league()) if n.lower() == league.lower()), None):
        return same
    if not leagues:
        return league  # the site's list could not be read, so it is not known whether the league has ended
    return "Hardcore" if re.search(r"\b(HC|Hardcore)\b", league, re.I) else "Standard"


def trade_url(search: dict[str, Any], league: str | None = None) -> str:
    """One stored search as a link. The guide page does the same in JavaScript (`tradeQuery` in web_guide.py)."""

    def at_least(values: dict[str, float]) -> dict[str, Any]:
        return {"filters": {key: {"min": value} for key, value in values.items()}}

    kind: dict[str, Any] = {} if search.get("name") else {"rarity": {"option": "nonunique"}}
    if search.get("category"):
        kind["category"] = {"option": search["category"]}
    filters: dict[str, Any] = {"type_filters": {"filters": kind}}
    if search.get("lvl"):
        filters["req_filters"] = {"filters": {"lvl": {"max": search["lvl"]}}}
    if search.get("max"):
        filters["trade_filters"] = {"filters": {"price": {"max": search["max"]}}}
    if search.get("equipment"):
        filters["equipment_filters"] = at_least(search["equipment"])
    stats: list[dict[str, Any]] = []
    if search.get("weights"):
        weighted = []
        for part in search["weights"].split(" "):
            stat, weight = part.split(":")
            stat_id = f"implicit.stat_{stat[1:]}" if stat.startswith("i") else f"explicit.stat_{stat}"
            weighted.append({"id": stat_id, "value": {"weight": float(weight)}})
        stats.append({"type": "weight", "value": {"min": search["min"]}, "filters": weighted})
    if search.get("stats"):
        stats.append({"type": "and", "filters": [{"id": i, "value": {"min": v}} for i, v in search["stats"].items()]})
    query = {
        "query": {
            "status": {"option": "securable"},
            **{key: search[key] for key in ("name", "type") if search.get(key)},
            "filters": filters,
            "stats": stats,
        },
        "sort": {"statgroup.0": "desc"} if search.get("weights") else {"price": "asc"},
    }
    return f"https://www.pathofexile.com/trade2/search/poe2/{quote(league or current_league())}?q={quote(json.dumps(query, separators=(',', ':')))}"


@lru_cache(maxsize=1)
def _site_stats() -> tuple[frozenset[str], dict[str, str]]:
    """All stat ids the trade site knows, and the ids of stats that name their skill or passive in the id."""
    path = Path(POB2_SRC_DIR) / "Data" / "TradeSiteStats.lua"
    # PoB2's copy of the site's list predates 1.0. The extra file holds the entries it lacks, as of 2026-12-16.
    extra = json.loads((Path(__file__).parent / "trade_stats_extra.json").read_text(encoding="utf-8"))
    ids: set[str] = set()
    options: dict[str, str] = {}
    for stat_id, text in [*_STAT_ID_RE.findall(path.read_text(encoding="utf-8")), *extra.items()]:
        ids.add(stat_id)
        if "|" in stat_id:
            options[f"{stat_id.split('.')[0]}:{_template(text)}"] = stat_id
    return frozenset(ids), options


def _template(text: str) -> str:
    return re.sub(r"[+-]?(?:\d+(?:\.\d+)?|#)", "#", text).strip().lower()


def _hash_of(stat_id: str) -> str:
    return stat_id.split("stat_", 1)[-1]


def _round(value: float) -> float | int:
    """Round down to what a player would type: whole numbers, or two decimals under 1."""
    return math.floor(value) if value >= 1 else math.floor(value * 100) / 100


def _line_stats(line: dict[str, Any], rollable: Iterable[str] = ()) -> list[str]:
    """The trade stats a line can be. One text can be a local and a global stat, so prefer what the item can roll."""
    known, options = _site_stats()
    kind = line.get("kind") or "explicit"
    option = options.get(f"{kind}:{_template(line.get('text') or '')}")
    if option:
        return [option]
    ids = [f"{kind}.stat_{h}" for h in line.get("hashes") or []]
    ids = [i for i in ids if i in known]
    return [i for i in ids if i in rollable] or ids


def _value(line: dict[str, Any]) -> float | None:
    if line.get("value") is not None:
        return float(line["value"])
    found = re.search(r"-?\d+(?:\.\d+)?", line.get("text") or "")
    return float(found.group()) if found else None


def _minimums(item: dict[str, Any], share: float, limit: int) -> dict[str, float]:
    """Minimum rolls for the item's explicit mods. Two possible ids are skipped: the wrong one would hide every listing."""
    out: dict[str, float] = {}
    rollable = set(item.get("rollable") or ()) | {w["id"] for w in item.get("weights") or []}
    for line in item.get("lines") or []:
        value = _value(line)
        ids = _line_stats(line, rollable) if line.get("kind") == "explicit" else []
        if item.get("rollable") and ids and ids[0] not in rollable:
            continue  # the same check as the weighted search: nothing for sale can have it
        if len(ids) == 1 and value is not None and value > 0 and len(out) < limit:
            # The top skill level is often not for sale at all, so take one level less.
            out[ids[0]] = _round(max(1, value - 1) if _SKILL_LEVEL_RE.search(line["text"]) else value * share)
    return out


def _rare_query(item: dict[str, Any], stage_type: str) -> dict[str, Any] | None:
    tight = stage_type == "pinnacle"
    share = _VALUE_SHARE if tight else _OPEN_VALUE_SHARE
    measured = {w["id"]: float(w["weight"]) for w in item.get("weights") or []}
    rollable = set(item.get("rollable") or ()) | set(measured)
    lines: list[tuple[str, float, str]] = []
    for line in item.get("lines") or []:
        value = _value(line)
        ids = _line_stats(line, rollable) if line.get("kind") in ("explicit", "implicit") else []
        if line.get("kind") == "explicit" and item.get("rollable") and ids and ids[0] not in rollable:
            continue  # nothing for sale can have it, so asking for it would hide every listing
        if ids and value is not None and value > 0:
            lines.append((ids[0], value, line["text"]))

    # The guide picked the unmeasured stats for something PoB2 does not count (Impale, utility), so each counts as much
    # as a typical useful mod for this slot.
    nominal = statistics.median(w["mean"] for w in item["weights"]) if item.get("weights") else 10.0
    weights = dict(measured)
    for stat_id, value, _ in lines:
        if stat_id.startswith("explicit.") and stat_id not in weights:
            weights[stat_id] = nominal / value

    own = {stat_id for stat_id, _, _ in lines}
    # Stats worth little would only make the link longer.
    floor = 0.06 * max((w["mean"] for w in item.get("weights") or []), default=0)
    extra = [w["id"] for w in item.get("weights") or [] if w["id"] not in own and w["mean"] >= floor]
    order = [i for i in weights if i in own] + extra
    target = sum(weights[i] * v for i, v, _ in lines if i in weights)
    if not order or target <= 0:
        return None

    required: dict[str, float] = {}
    for stat_id, value, text in lines:
        if not tight and stat_id.startswith("implicit."):
            continue  # only the guide's own base has it
        if _SKILL_LEVEL_RE.search(text):
            if tight:  # skill levels are expensive. They still score in the open stages.
                required[stat_id] = math.ceil(value * 0.7)
        elif _MOVEMENT_RE.search(text):
            required[stat_id] = max(10, _round(value) - (5 if tight else 10))
        elif _SPIRIT_RE.search(text):
            required[stat_id] = _round(value * 0.66)

    query: dict[str, Any] = {"category": item["category"]}
    hashes = {_hash_of(i) for i in measured}
    if item["category"].startswith("weapon."):
        base_share = _BASE_SHARE if tight else _OPEN_BASE_SHARE
        if tight and item.get("base_has_implicit"):
            query["type"] = item["base_name"]  # only this base has the implicit the guide uses
            # Asking for high damage and a skill level on top of one base found nothing on 2026-12-16. Both still score.
            base_share, share = _ONE_BASE_SHARE, min(share, _ONE_BASE_VALUE_SHARE)
            required = {}
        if hashes & _LOCAL_DAMAGE and item.get("dps"):
            field = "pdps" if item["pdps"] >= 0.6 * item["dps"] else "dps"
            query["equipment"] = {field: _round(item[field] * base_share)}
    elif item["category"] == "jewel":
        if tight:
            query["type"] = item["base_name"]
    elif item["category"].startswith("armour."):
        # What the item's own armour, evasion and energy shield are worth here, so the base type suits the build.
        useful = {
            field: (item.get(key) or 0) * measured.get(stat, 0) for field, (key, stat) in _LOCAL_DEFENCE.items()
        }
        best = max(useful, key=lambda k: useful[k])
        if useful[best] > 0:
            query["equipment"] = {best: _round(item[_LOCAL_DEFENCE[best][0]] * (_BASE_SHARE if tight else _OPEN_BASE_SHARE))}
    if required:
        query["stats"] = required
    scale = 100 / target  # the guide's own item scores 100
    query["weights"] = " ".join(
        f"{'i' if stat_id.startswith('implicit.') else ''}{_hash_of(stat_id)}:{float(f'{weights[stat_id] * scale:.2g}'):g}"
        for stat_id in order[:MAX_WEIGHTED_STATS]
    )
    query["min"] = round(share * 100)
    if not tight:
        query["max"] = _BUDGET.get(stage_type, _BUDGET["endgame"])
    return query


def build_trade_searches(measured: dict[str, Any], stage_type: str, level: int = 0, budget: float | None = None) -> dict[str, dict[str, Any]]:
    """Turn the worker's `trade_weights` result into one trade search per equipped item, keyed by PoB2 slot name."""
    level = level or int(measured.get("level") or 0)
    items = {i["key"]: i for i in measured.get("items") or []}
    unique_share = _UNIQUE_SHARE if stage_type == "pinnacle" else _OPEN_UNIQUE_SHARE
    out: dict[str, dict[str, Any]] = {}
    for key, item in items.items():
        if item.get("rarity") in ("UNIQUE", "RELIC"):
            out[key] = {"name": item["name"], "type": item["base_name"], "stats": _minimums(item, unique_share, 8)}
            if 0 < level < 100:
                out[key]["lvl"] = level
            if budget:
                out[key]["max"] = _round(budget)
            continue
        if not item.get("weights") and key.startswith("Weapon "):
            # PoB2 only measures the weapon set the main skill uses. The same weapon often sits in both sets.
            twin = items.get(key.removesuffix(" Swap") if key.endswith(" Swap") else f"{key} Swap")
            if twin and (twin["name"], twin["lines"]) == (item["name"], item["lines"]):
                item = twin
        query = None
        if item.get("category") and not item["category"].startswith("flask"):
            query = _rare_query(item, stage_type)
        if query and budget:
            query["max"] = _round(budget)
        # Flasks, charms and items without a measurable stat: the same base with the guide's mods at a fair roll.
        out[key] = query or {"type": item["base_name"], "stats": _minimums(item, _BASE_SHARE, 4)}
        if not query and (budget or stage_type != "pinnacle"):
            out[key]["max"] = _round(budget) if budget else _BUDGET.get(stage_type, _BUDGET["endgame"])  # the player's price cap holds for every link
        if 0 < level < 100:
            out[key]["lvl"] = level
    return out
