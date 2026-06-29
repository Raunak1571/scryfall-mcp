# Scryfall MCP Server

A local MCP server that gives Claude live access to Magic: The Gathering card data via the free [Scryfall API](https://scryfall.com/docs/api). No API key needed.

## Tools

- `scryfall_search_cards` — search by Scryfall query syntax (color, type, text, cost, set, price, etc.)
- `scryfall_get_card_by_name` — look up one card by name (fuzzy or exact)
- `scryfall_get_card_by_id` — look up one card by Scryfall UUID
- `scryfall_autocomplete_name` — resolve a partial/misremembered name into candidates
- `scryfall_get_rulings` — official rulings for a card
- `scryfall_random_card` — random card, optionally filtered
- `scryfall_get_cards_collection` — bulk lookup of up to 75 cards (e.g. a whole decklist) with total price
- `scryfall_check_deck_legality` — check a decklist against a format (Modern, Commander, etc.) and flag banned/restricted/not-legal cards

## Setup

### 1. Install dependencies

Requires Python 3.10+.

```bash
cd "scryfall_mcp"
pip install -r requirements.txt
```

### 2. Test it directly (optional)

```bash
python server.py
```

With no `PORT` environment variable set, this runs over stdio (for the MCP Inspector or a classic Claude Desktop config). You can also exercise it with the MCP Inspector:

```bash
npx @modelcontextprotocol/inspector python server.py
```

### 3. Register it as a connector in Cowork (this project)

Cowork's "Add custom connector" dialog only accepts a **remote MCP server URL** — it can't point at a local script. So `server.py` is set up to also run over **streamable-HTTP** automatically whenever a `PORT` environment variable is present (which is how Render and most PaaS hosts tell an app what to bind to). That's what makes it deployable.

**Deploy to Render (free tier):**

1. Push the contents of this `scryfall_mcp` folder to a new GitHub repo (the folder's contents should be the repo root — `server.py`, `requirements.txt`, and `render.yaml` at the top level).
   ```bash
   cd "scryfall_mcp"
   git init
   git add .
   git commit -m "Scryfall MCP server"
   git branch -M main
   git remote add origin https://github.com/<your-username>/scryfall-mcp.git
   git push -u origin main
   ```
2. Go to [render.com](https://render.com) → sign in with GitHub → **New** → **Blueprint** → select your `scryfall-mcp` repo. Render will read `render.yaml` and configure the service automatically (Python runtime, free plan, install + start commands). Click **Apply**.
3. Wait for the first deploy to finish (a few minutes). Render gives you a URL like `https://scryfall-mcp.onrender.com`.
4. Sanity-check it's alive by visiting `https://scryfall-mcp.onrender.com/mcp` in a browser — you should get a response (not a connection error). A 4xx/JSON error about missing headers is fine; that just means the MCP endpoint is up and expecting a real MCP client request, not a plain GET.
5. In Cowork, open **Settings → Connectors → Add custom connector**, and paste:
   - **Name**: `Scryfall` (or anything you like)
   - **Remote MCP server URL**: `https://scryfall-mcp.onrender.com/mcp`
   - Leave Advanced settings (OAuth) blank — this server has no auth.
6. Save. The Scryfall tools should now show up as a connector you can enable in any conversation.

**Note on the free tier:** Render's free web services spin down after ~15 minutes of inactivity and take 30-60 seconds to wake back up on the next request (cold start). That's normal — just expect the first card lookup after a break to be slow.

## Notes

- Scryfall is free and requires no authentication, but please don't hammer it — the server makes one request per tool call, well within Scryfall's ~10 req/sec guidance.
- `scryfall_get_cards_collection` and `scryfall_check_deck_legality` accept up to 75 card names per call — for a 100-card Commander list or a 60-card deck plus sideboard, you may need two calls.
- Card names passed to the bulk tools must be exact. Use `scryfall_autocomplete_name` first if you're not sure of the exact spelling.
