#!/usr/bin/env python3
"""
MCP Server for the Scryfall API (Magic: The Gathering card data).

This server gives an LLM tools to search and look up Magic: The Gathering
card data, rulings, prices, and format legality via the free, public
Scryfall API (https://scryfall.com/docs/api). No API key is required.

Tools:
    - scryfall_search_cards: full Scryfall query syntax search (paginated)
    - scryfall_get_card_by_name: exact or fuzzy name lookup
    - scryfall_get_card_by_id: lookup by Scryfall UUID
    - scryfall_autocomplete_name: name autocomplete suggestions
    - scryfall_get_rulings: official rulings for a card
    - scryfall_random_card: a random card, optionally filtered by query
    - scryfall_get_cards_collection: bulk lookup of up to 75 cards at once
    - scryfall_check_deck_legality: check a list of card names against a format
"""

import json
import os
from enum import Enum
from typing import Any, Dict, List, Optional

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, field_validator

# Initialize the MCP server.
#
# host/port/stateless_http/json_response only matter when running over the
# streamable-http transport (i.e. when deployed, see __main__ below). They're
# harmless to set when running locally over stdio.
mcp = FastMCP(
    "scryfall_mcp",
    host="0.0.0.0",
    port=int(os.environ.get("PORT", 8000)),
    stateless_http=True,
    json_response=True,
)

# Constants
API_BASE_URL = "https://api.scryfall.com"
# Scryfall asks clients to stay under ~10 req/sec; we issue requests one at a
# time per tool call, which is well within that limit for interactive use.
REQUEST_TIMEOUT = 30.0
USER_AGENT = "scryfall-mcp/1.0 (+https://modelcontextprotocol.io)"
MAX_COLLECTION_IDENTIFIERS = 75  # Scryfall's hard limit for /cards/collection


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class ResponseFormat(str, Enum):
    """Output format for tool responses."""
    MARKDOWN = "markdown"
    JSON = "json"


class MagicFormat(str, Enum):
    """Constructed Magic: The Gathering formats Scryfall reports legality for."""
    STANDARD = "standard"
    PIONEER = "pioneer"
    MODERN = "modern"
    LEGACY = "legacy"
    VINTAGE = "vintage"
    COMMANDER = "commander"
    PAUPER = "pauper"
    HISTORIC = "historic"
    ALCHEMY = "alchemy"
    BRAWL = "brawl"
    PENNY = "penny"
    OATHBREAKER = "oathbreaker"
    EXPLORER = "explorer"
    TIMELESS = "timeless"
    GLADIATOR = "gladiator"


# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------
async def _make_api_request(
    endpoint: str, method: str = "GET", **kwargs: Any
) -> Dict[str, Any]:
    """Reusable async request helper for all Scryfall API calls."""
    async with httpx.AsyncClient() as client:
        response = await client.request(
            method,
            f"{API_BASE_URL}/{endpoint}",
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            **kwargs,
        )
        # Scryfall returns 4xx with a JSON body describing the problem;
        # surface that body to the caller before raising.
        if response.status_code >= 400:
            try:
                detail = response.json().get("details", response.text)
            except Exception:
                detail = response.text
            response_error = httpx.HTTPStatusError(
                f"Scryfall API error ({response.status_code}): {detail}",
                request=response.request,
                response=response,
            )
            response_error.scryfall_detail = detail  # type: ignore[attr-defined]
            raise response_error
        return response.json()


def _handle_api_error(e: Exception, context: str = "") -> str:
    """Consistent, actionable error formatting across all tools."""
    prefix = f"Error{f' ({context})' if context else ''}: "
    if isinstance(e, httpx.HTTPStatusError):
        detail = getattr(e, "scryfall_detail", str(e))
        status = e.response.status_code
        if status == 404:
            return f"{prefix}Not found. {detail} Check spelling, or use scryfall_autocomplete_name / scryfall_search_cards to find the right card."
        if status == 422:
            return f"{prefix}Invalid query. {detail} Check Scryfall search syntax (https://scryfall.com/docs/syntax)."
        if status == 429:
            return f"{prefix}Rate limit exceeded. Wait a moment before making more requests."
        return f"{prefix}Request failed with status {status}. {detail}"
    if isinstance(e, httpx.TimeoutException):
        return f"{prefix}Request to Scryfall timed out. Please try again."
    return f"{prefix}Unexpected error: {type(e).__name__}: {e}"


def _format_price_line(prices: Dict[str, Optional[str]]) -> str:
    parts = []
    if prices.get("usd"):
        parts.append(f"${prices['usd']} USD")
    if prices.get("usd_foil"):
        parts.append(f"${prices['usd_foil']} USD (foil)")
    if prices.get("eur"):
        parts.append(f"€{prices['eur']} EUR")
    if prices.get("tix"):
        parts.append(f"{prices['tix']} tix (MTGO)")
    return ", ".join(parts) if parts else "No price data available"


def _card_summary_markdown(card: Dict[str, Any]) -> List[str]:
    """Render one card object as a markdown block. Shared by multiple tools."""
    lines = []
    name = card.get("name", "Unknown")
    mana_cost = card.get("mana_cost", "")
    type_line = card.get("type_line", "")
    lines.append(f"## {name} {mana_cost}".rstrip())
    lines.append(f"*{type_line}*")
    if card.get("oracle_text"):
        lines.append("")
        lines.append(card["oracle_text"])
    if card.get("power") is not None and card.get("toughness") is not None:
        lines.append(f"\n**P/T**: {card['power']}/{card['toughness']}")
    if card.get("loyalty"):
        lines.append(f"\n**Loyalty**: {card['loyalty']}")
    lines.append(f"\n**Set**: {card.get('set_name', '?')} ({card.get('set', '?').upper()}) · **Rarity**: {card.get('rarity', '?')}")
    lines.append(f"**Price**: {_format_price_line(card.get('prices', {}))}")
    if card.get("scryfall_uri"):
        lines.append(f"**Scryfall**: {card['scryfall_uri']}")
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# Pydantic input models
# ---------------------------------------------------------------------------
class SearchCardsInput(BaseModel):
    """Input model for searching cards with Scryfall query syntax."""
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    query: str = Field(
        ...,
        description=(
            "Scryfall search query, e.g. 't:dragon c:red', 'o:\"draw a card\" cmc<=2', "
            "'f:commander id:wbug', or just a card name fragment. "
            "Full syntax: https://scryfall.com/docs/syntax"
        ),
        min_length=1,
        max_length=500,
    )
    page: Optional[int] = Field(default=1, description="Page number of results (50 per page)", ge=1, le=100)
    order: Optional[str] = Field(
        default=None,
        description="Sort order: name, set, released, rarity, color, usd, edhrec, etc. Defaults to relevance.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format")

    @field_validator("query")
    @classmethod
    def validate_query(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Query cannot be empty or whitespace only")
        return v.strip()


class GetCardByNameInput(BaseModel):
    """Input model for looking up a single card by name."""
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    name: str = Field(..., description="Card name, e.g. 'Lightning Bolt'. Need not be exact if fuzzy=true.", min_length=1, max_length=200)
    fuzzy: bool = Field(default=True, description="If true, allow approximate/partial name matching (recommended). If false, requires an exact name match.")
    set_code: Optional[str] = Field(default=None, description="Optional 3-4 letter set code to get a specific printing, e.g. 'lea' for Limited Edition Alpha.", max_length=10)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format")


class GetCardByIdInput(BaseModel):
    """Input model for looking up a card by its Scryfall ID."""
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    scryfall_id: str = Field(..., description="The card's Scryfall UUID, e.g. 'e3285e6b-3e79-4d7c-bf96-d920f973b122'.", min_length=10, max_length=100)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format")


class AutocompleteInput(BaseModel):
    """Input model for card name autocomplete."""
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    query: str = Field(..., description="Partial card name to autocomplete, e.g. 'thra' -> 'Thragtusk', 'Thraben Inspector', ...", min_length=1, max_length=100)


class GetRulingsInput(BaseModel):
    """Input model for fetching official rulings for a card."""
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    name: str = Field(..., description="Card name to fetch rulings for, e.g. 'Teferi, Time Raveler'.", min_length=1, max_length=200)


class RandomCardInput(BaseModel):
    """Input model for fetching a random card."""
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    query: Optional[str] = Field(default=None, description="Optional Scryfall query to constrain the random pick, e.g. 't:legendary t:creature' for a random commander.", max_length=500)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format")


class CardsCollectionInput(BaseModel):
    """Input model for bulk card lookups, e.g. an entire decklist."""
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    names: List[str] = Field(
        ...,
        description="List of exact card names to fetch in one batch, e.g. ['Sol Ring', 'Arcane Signet']. Up to 75 per call.",
        min_length=1,
        max_length=MAX_COLLECTION_IDENTIFIERS,
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format")


class CheckDeckLegalityInput(BaseModel):
    """Input model for checking a decklist's legality in a given format."""
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    names: List[str] = Field(
        ...,
        description="List of exact card names in the deck to check, e.g. ['Ragavan, Nimble Pilferer', 'Black Lotus']. Up to 75 per call.",
        min_length=1,
        max_length=MAX_COLLECTION_IDENTIFIERS,
    )
    format: MagicFormat = Field(..., description="The constructed format to check legality against, e.g. 'modern' or 'commander'.")


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
@mcp.tool(
    name="scryfall_search_cards",
    annotations={
        "title": "Search Magic: The Gathering Cards",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def scryfall_search_cards(params: SearchCardsInput) -> str:
    """Search for Magic: The Gathering cards using Scryfall's query syntax.

    This is the primary discovery tool: use it to find cards by type, color,
    mana cost, oracle text, set, format legality, price, and more. It does
    NOT modify anything; it only searches the public card database.

    Args:
        params (SearchCardsInput): Validated input containing:
            - query (str): Scryfall search syntax, e.g. 'c:red t:dragon cmc<=4'
            - page (Optional[int]): Page number, 50 results per page (default 1)
            - order (Optional[str]): Sort key, e.g. 'cmc', 'usd', 'edhrec' (default relevance)
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: Markdown summary of matching cards, or a JSON object with schema:
        {
            "total_cards": int,
            "page": int,
            "has_more": bool,
            "cards": [ <Scryfall card object>, ... ]
        }

        Error response: "Error: <message>" or "No cards found matching '<query>'"

    Examples:
        - "What red dragons cost 4 or less?" -> query="c:red t:dragon cmc<=4"
        - "Find commander-legal blue draw spells" -> query="f:commander c:u o:\"draw a card\""
        - Don't use when you already know the exact card name (use scryfall_get_card_by_name).
    """
    try:
        request_params: Dict[str, Any] = {"q": params.query, "page": params.page}
        if params.order:
            request_params["order"] = params.order
        data = await _make_api_request("cards/search", params=request_params)

        cards = data.get("data", [])
        if not cards:
            return f"No cards found matching '{params.query}'"

        if params.response_format == ResponseFormat.JSON:
            return json.dumps(
                {
                    "total_cards": data.get("total_cards", len(cards)),
                    "page": params.page,
                    "has_more": data.get("has_more", False),
                    "cards": cards,
                },
                indent=2,
            )

        lines = [f"# Search results for `{params.query}`", ""]
        lines.append(f"{data.get('total_cards', len(cards))} total match(es), showing page {params.page} ({len(cards)} cards)")
        lines.append("")
        for card in cards:
            lines.extend(_card_summary_markdown(card))
        if data.get("has_more"):
            lines.append(f"_More results available — call again with page={params.page + 1}._")
        return "\n".join(lines)

    except Exception as e:
        return _handle_api_error(e, "scryfall_search_cards")


@mcp.tool(
    name="scryfall_get_card_by_name",
    annotations={
        "title": "Get Card by Name",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def scryfall_get_card_by_name(params: GetCardByNameInput) -> str:
    """Look up a single Magic: The Gathering card by its name.

    Use this when you know (or roughly know) the card's name and want its
    full details: oracle text, mana cost, type, legalities, rulings link,
    and current prices. Supports fuzzy matching for misspellings/partial names.

    Args:
        params (GetCardByNameInput): Validated input containing:
            - name (str): Card name, exact or partial, e.g. 'Lightning Bolt'
            - fuzzy (bool): Allow approximate matching (default True)
            - set_code (Optional[str]): Restrict to a specific set printing
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: Markdown card summary, or JSON of the full Scryfall card object
        (includes fields like name, mana_cost, type_line, oracle_text, power,
        toughness, legalities, prices, image_uris, scryfall_uri).

        Error response: "Error: <message>" (e.g. not found, ambiguous name)

    Examples:
        - "What does Swords to Plowshares do?" -> name="Swords to Plowshares"
        - "Get me the Alpha printing of Black Lotus" -> name="Black Lotus", set_code="lea"
        - Don't use for searching by criteria other than name (use scryfall_search_cards).
    """
    try:
        endpoint = "cards/named"
        request_params: Dict[str, Any] = {}
        if params.fuzzy:
            request_params["fuzzy"] = params.name
        else:
            request_params["exact"] = params.name
        if params.set_code:
            request_params["set"] = params.set_code.lower()

        card = await _make_api_request(endpoint, params=request_params)

        if params.response_format == ResponseFormat.JSON:
            return json.dumps(card, indent=2)
        return "\n".join(_card_summary_markdown(card))

    except Exception as e:
        return _handle_api_error(e, "scryfall_get_card_by_name")


@mcp.tool(
    name="scryfall_get_card_by_id",
    annotations={
        "title": "Get Card by Scryfall ID",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def scryfall_get_card_by_id(params: GetCardByIdInput) -> str:
    """Look up a single Magic: The Gathering card by its exact Scryfall UUID.

    Use this when you already have a scryfall_id (e.g. returned from a
    previous search) and want the full, unambiguous card record for that
    specific printing.

    Args:
        params (GetCardByIdInput): Validated input containing:
            - scryfall_id (str): The card's Scryfall UUID
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: Markdown card summary, or JSON of the full Scryfall card object.

        Error response: "Error: <message>" (e.g. "Not found" if the ID is invalid)

    Examples:
        - Use when: you have an id from scryfall_search_cards and need full detail on that exact printing.
        - Don't use when: you only know the card's name (use scryfall_get_card_by_name instead).
    """
    try:
        card = await _make_api_request(f"cards/{params.scryfall_id}")
        if params.response_format == ResponseFormat.JSON:
            return json.dumps(card, indent=2)
        return "\n".join(_card_summary_markdown(card))
    except Exception as e:
        return _handle_api_error(e, "scryfall_get_card_by_id")


@mcp.tool(
    name="scryfall_autocomplete_name",
    annotations={
        "title": "Autocomplete Card Name",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def scryfall_autocomplete_name(params: AutocompleteInput) -> str:
    """Get up to 20 card name suggestions matching a partial string.

    Use this to resolve a vague or partially-remembered card name into exact
    candidate names before calling scryfall_get_card_by_name with fuzzy=false,
    or when a user gives an ambiguous fragment.

    Args:
        params (AutocompleteInput): Validated input containing:
            - query (str): Partial card name, e.g. 'thra'

    Returns:
        str: JSON-formatted string: {"query": str, "suggestions": [str, ...]}

        Error response: "Error: <message>"

    Examples:
        - "I'm thinking of a card called something like 'Thrag...'" -> query="thrag"
        - Don't use when: you need full card details (use scryfall_get_card_by_name on the chosen suggestion).
    """
    try:
        data = await _make_api_request("cards/autocomplete", params={"q": params.query})
        suggestions = data.get("data", [])
        return json.dumps({"query": params.query, "suggestions": suggestions}, indent=2)
    except Exception as e:
        return _handle_api_error(e, "scryfall_autocomplete_name")


@mcp.tool(
    name="scryfall_get_rulings",
    annotations={
        "title": "Get Card Rulings",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def scryfall_get_rulings(params: GetRulingsInput) -> str:
    """Get official rulings for a Magic: The Gathering card by name.

    Rulings clarify how a card interacts with rules and other cards, sourced
    from Wizards of the Coast and Scryfall's judge community. Useful for
    resolving rules questions about a specific card's behavior.

    Args:
        params (GetRulingsInput): Validated input containing:
            - name (str): Exact or near-exact card name

    Returns:
        str: Markdown list of rulings, each with source and comment, or
        "No rulings found for '<name>'" if none exist.

        Error response: "Error: <message>" (e.g. card not found)

    Examples:
        - "How does Teferi, Time Raveler interact with instants?" -> name="Teferi, Time Raveler"
        - Don't use for general card text (use scryfall_get_card_by_name; oracle_text is included there).
    """
    try:
        card = await _make_api_request("cards/named", params={"fuzzy": params.name})
        rulings_uri = card.get("rulings_uri")
        if not rulings_uri:
            return f"No rulings URI found for '{params.name}'"

        async with httpx.AsyncClient() as client:
            response = await client.get(rulings_uri, timeout=REQUEST_TIMEOUT, headers={"User-Agent": USER_AGENT})
            response.raise_for_status()
            rulings_data = response.json()

        rulings = rulings_data.get("data", [])
        if not rulings:
            return f"No rulings found for '{card.get('name', params.name)}'"

        lines = [f"# Rulings for {card.get('name')}", ""]
        for ruling in rulings:
            lines.append(f"- **{ruling.get('published_at', '?')}** ({ruling.get('source', '?')}): {ruling.get('comment', '')}")
        return "\n".join(lines)

    except Exception as e:
        return _handle_api_error(e, "scryfall_get_rulings")


@mcp.tool(
    name="scryfall_random_card",
    annotations={
        "title": "Get a Random Card",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def scryfall_random_card(params: RandomCardInput) -> str:
    """Get a single random Magic: The Gathering card, optionally filtered.

    Useful for brewing ideas, "pack opening" style exploration, or finding a
    random legal option within constraints (e.g. a random legendary creature
    to build a Commander deck around).

    Args:
        params (RandomCardInput): Validated input containing:
            - query (Optional[str]): Scryfall query to constrain the pick, e.g. 't:legendary t:creature f:commander'
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: Markdown card summary, or JSON of the full Scryfall card object.

        Error response: "Error: <message>" (e.g. no cards match the query)

    Examples:
        - "Give me a random commander idea" -> query="t:legendary t:creature f:commander"
        - "Surprise me with any card" -> query=None
    """
    try:
        request_params: Dict[str, Any] = {}
        if params.query:
            request_params["q"] = params.query
        card = await _make_api_request("cards/random", params=request_params)
        if params.response_format == ResponseFormat.JSON:
            return json.dumps(card, indent=2)
        return "\n".join(_card_summary_markdown(card))
    except Exception as e:
        return _handle_api_error(e, "scryfall_random_card")


@mcp.tool(
    name="scryfall_get_cards_collection",
    annotations={
        "title": "Bulk Lookup Cards (Decklist)",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def scryfall_get_cards_collection(params: CardsCollectionInput) -> str:
    """Look up up to 75 cards at once by exact name — ideal for a whole decklist.

    Much more efficient than calling scryfall_get_card_by_name once per card.
    Use this when analyzing a full decklist (mana curve, prices, legalities)
    in one shot.

    Args:
        params (CardsCollectionInput): Validated input containing:
            - names (List[str]): Exact card names to fetch (max 75)
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: Markdown table summary, or JSON object with schema:
        {
            "found": [ <Scryfall card object>, ... ],
            "not_found": [ <name str>, ... ]
        }

        Error response: "Error: <message>"

    Examples:
        - "Here's my decklist, what's the total price and mana curve?" -> names=[<all 60 card names>]
        - Don't use for fuzzy/partial names — names must be exact (use scryfall_autocomplete_name first if unsure).
    """
    try:
        identifiers = [{"name": n} for n in params.names]
        data = await _make_api_request(
            "cards/collection",
            method="POST",
            json={"identifiers": identifiers},
        )
        found = data.get("data", [])
        not_found = data.get("not_found", [])

        if params.response_format == ResponseFormat.JSON:
            return json.dumps({"found": found, "not_found": not_found}, indent=2)

        lines = [f"# Collection lookup: {len(found)}/{len(params.names)} found", ""]
        total_usd = 0.0
        for card in found:
            usd = card.get("prices", {}).get("usd")
            if usd:
                total_usd += float(usd)
            lines.append(f"- **{card.get('name')}** {card.get('mana_cost', '')} — {card.get('type_line', '')} — {_format_price_line(card.get('prices', {}))}")
        lines.append("")
        lines.append(f"**Estimated total (USD, non-foil, found cards only): ${total_usd:.2f}**")
        if not_found:
            lines.append("")
            lines.append("**Not found** (check spelling):")
            for item in not_found:
                lines.append(f"- {item.get('name', item)}")
        return "\n".join(lines)

    except Exception as e:
        return _handle_api_error(e, "scryfall_get_cards_collection")


@mcp.tool(
    name="scryfall_check_deck_legality",
    annotations={
        "title": "Check Decklist Legality for a Format",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def scryfall_check_deck_legality(params: CheckDeckLegalityInput) -> str:
    """Check whether every card in a decklist is legal in a given Magic format.

    Fetches each card's per-format legality from Scryfall and flags any card
    that is banned, restricted, not_legal, or simply not found. Use this
    before finalizing a deck for a specific format (e.g. Modern, Commander).

    Args:
        params (CheckDeckLegalityInput): Validated input containing:
            - names (List[str]): Exact card names in the deck (max 75)
            - format (MagicFormat): Format to check, e.g. 'modern', 'commander'

    Returns:
        str: Markdown report listing legal/banned/restricted/not_legal/not_found
        cards for the chosen format.

        Error response: "Error: <message>"

    Examples:
        - "Is my Modern deck legal?" -> names=[<decklist>], format="modern"
        - "Check this list for Commander bans" -> names=[<decklist>], format="commander"
    """
    try:
        identifiers = [{"name": n} for n in params.names]
        data = await _make_api_request(
            "cards/collection",
            method="POST",
            json={"identifiers": identifiers},
        )
        found = data.get("data", [])
        not_found = data.get("not_found", [])

        legal, banned, restricted, not_legal = [], [], [], []
        for card in found:
            status = card.get("legalities", {}).get(params.format.value, "not_legal")
            name = card.get("name")
            if status == "legal":
                legal.append(name)
            elif status == "banned":
                banned.append(name)
            elif status == "restricted":
                restricted.append(name)
            else:
                not_legal.append(name)

        lines = [f"# Legality check: {params.format.value}", ""]
        lines.append(f"{len(legal)} legal, {len(banned)} banned, {len(restricted)} restricted, {len(not_legal)} not legal in this format, {len(not_found)} not found")
        lines.append("")
        if banned:
            lines.append("## ❌ Banned")
            lines.extend(f"- {n}" for n in banned)
            lines.append("")
        if restricted:
            lines.append("## ⚠️ Restricted (max 1 copy)")
            lines.extend(f"- {n}" for n in restricted)
            lines.append("")
        if not_legal:
            lines.append("## 🚫 Not Legal in this format")
            lines.extend(f"- {n}" for n in not_legal)
            lines.append("")
        if not_found:
            lines.append("## ❓ Not Found (check spelling)")
            for item in not_found:
                lines.append(f"- {item.get('name', item)}")
            lines.append("")
        if not banned and not restricted and not not_legal and not not_found:
            lines.append(f"✅ All {len(legal)} cards are legal in {params.format.value}.")
        return "\n".join(lines)

    except Exception as e:
        return _handle_api_error(e, "scryfall_check_deck_legality")


if __name__ == "__main__":
    # Render (and most PaaS hosts) set $PORT to tell the app what to bind to.
    # When deployed, serve over streamable-http so it's reachable as a remote
    # MCP connector. When run locally with no $PORT set, fall back to stdio
    # for quick local testing (`python server.py`).
    if os.environ.get("PORT"):
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
