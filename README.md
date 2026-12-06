# OAuth Path

Look up an app, get a guide you can follow and share, and know what to do next.
OAuth Path tells a developer building an AI-agent integration **how hard** it is to get a provider OAuth app ready and approved, **how long** it takes, **what can block it**, and **what an agent can do versus where a human has to take over**.

- **Library:** 10 hand-verified guides chosen for different setup challenges: GitHub, Gmail, LinkedIn, Notion, Slack, Zoom, HubSpot, Meta, Shopify, X.
- **Live generation:** type any app name or website. An agent reads the provider's own docs, runs no-login checks, and writes a shareable guide in real time, including for apps outside the library.
- **Evidence labels on every claim:** `verified` (a source says it), `partial` (weaker or indirect), `unverified` (a lead to check). Review timelines are labelled `published`, `estimate` or `unknown`.
- **Composio angle:** every guide says whether Composio already provides the OAuth app, so a developer knows if they need to register their own at all.

## Run it

Python 3.9+. **No `pip install` needed** (standard library only).

```bash
cp .env.example .env        # put your Google AI Studio key after GEMINI_API_KEY=
python server.py            # http://localhost:3000

python agent.py --validate  # schema + evidence rules over guides/*.json
python agent.py --selftest  # 11 checks, no network, no API key (fake Gemini + fake docs site)
python agent.py "Asana"     # generate one guide from the command line
```

**Always start `python server.py` first** and open http://localhost:3000. The page is only the front end; the guides and the agent come from the Python server. If you open `public/index.html` some other way (VS Code Live Server, double-click), the page tells you to start the server, and if the server is running on port 3000 it connects to it automatically.

Without a key the library still works and live generation shows a clear message. Optional environment variables: `GEMINI_MODEL` (default `gemini-3.5-flash`; set it to any model your key can use), `PORT` (3000).

**Deploy** (Render, Railway, Fly): start command `python server.py`; set `GEMINI_API_KEY` as a secret and `TRUST_PROXY=1` so the per-IP rate limit sees real client addresses. SQLite lives in `data/` (use a persistent disk if you want saved guides to survive restarts; the library is unaffected).

## How the agent works (`agent.py`)

1. **Research.** Gemini with Google Search finds the provider's *own* docs pages (registration, review, scopes, listing, pricing). The agent then **fetches those pages itself**, so the model never gets to "remember" a policy.
2. **Probe.** No-login checks only: OAuth discovery documents (`/.well-known/...`), whether the authorize/token endpoints named in the docs respond (GET, no parameters, no credentials), and whether Composio already manages OAuth for the app, read from Composio's published catalog.
3. **Write.** Gemini writes the guide as JSON from *only* the fetched text and probe results. Every claim needs a source URL and a short verbatim quote.
4. **Verify.** Code, not the model, searches each quote in the page text that was actually fetched. A claim whose quote is missing, or whose source was never fetched, is **downgraded to unverified**. A "published" timeline without a matching quote becomes "estimate" or "unknown". Every downgrade is listed under **Corrected** in the guide.

Humans take over for: signing in, payments, legal acceptance, business or identity verification, screencasts, and final submission. The agent never does these.

## Key decisions

- **Scope: the decision, not just the steps.** Most apps are not one path. Gmail restricted scopes, Shopify custom vs public, and HubSpot private vs listed behave very differently. Every guide is organised by *track*, each with its own setup time, approval wait, effort, and limits before approval.
- **Evidence over fluency.** A confident but wrong guide costs a developer weeks. Nothing is "verified" unless a fetched page supports it, and that check is automated. "Not known" is an acceptable answer for a review timeline.
- **Composio first.** Of the 10 library apps, 8 have a Composio-managed OAuth app (GitHub, Gmail, LinkedIn, Notion, Slack, Zoom, HubSpot, Meta's Facebook/Instagram/WhatsApp); **Shopify and X (listed as Twitter) are bring-your-own**. For the 8, a developer can start without registering anything; they register their own for custom scopes, their own consent-screen name, or separate rate limits. Source: [Composio managed OAuth catalog](https://docs.composio.dev/toolkits/managed-auth), read on 2026-12-05.
- **Saved + shareable.** Generated guides are stored in SQLite and reused for 30 days. Every guide has a share link (`/#guide-<id>`), Markdown export, and a print-to-PDF view.
- **Cost and safety guards.** 6 generations per IP per hour, 2 at once, 150 s timeout, generation stops if the browser disconnects. The agent only fetches public https URLs: private, loopback, link-local and reserved addresses, redirects to them, and credentials in URLs are blocked. Page text is rendered with `textContent`, under a strict CSP.

## Layout

```
server.py         routes, SQLite, static hosting, live-generation stream (SSE)
agent.py          research -> probe -> write -> verify; validation, probes, Composio check, self-test
guides/*.json     the hand-verified library
public/           index.html, app.js, style.css
.env.example      GEMINI_API_KEY=
```
`data/` (the SQLite file) is created at runtime and is git-ignored, as is `.env`.
API: `GET /api/guides`, `/api/guides/<id>`, `/api/guides/<id>/markdown`, `/api/generate?q=` (server-sent events), `/api/recent`, `/api/health`. Shareable page: `/#guide-<id>` (older `/guide/<id>` links redirect to it).

---

## Verification log: what was checked, corrected, and not verified

Date of check: 2026-12-05. For Zoom, HubSpot, Meta, Shopify and X, provider docs and community threads were read through web search excerpts (not full-page crawls). The Composio catalog was read in full. **No provider account was created and no OAuth app was registered.**

| Guide | Claim checked | Result |
|---|---|---|
| Zoom | Private/beta apps need no review; public/unlisted do | Confirmed (Zoom docs) |
| Zoom | Security review includes OAuth scope evaluation (minimum scopes) | Confirmed (Zoom docs) |
| Zoom | Review duration | **Not published.** An old forum answer says "a couple of days"; Oct-Nov 2026 threads show reviews pending 1+ weeks. Guide labels it an estimate |
| HubSpot | Unlisted marketplace OAuth app capped at 25 installs; unlimited once listed | Confirmed |
| HubSpot | Listing needs 3 active unique installs; OAuth as sole auth | Confirmed |
| HubSpot | Review time | **Two figures, both shown:** initial review within 10 business days; whole feedback loop up to 60 days |
| Meta | Business apps get Standard Access automatically; Advanced Access needs App Review | Confirmed |
| Meta | Business Verification required for Advanced Access | Confirmed |
| Meta | Tech Provider access verification is required | **Corrected.** Older Meta pages still describe it; a Meta post dated Oct 9, 2026 says it is retired. Guide follows the newer post |
| Meta | App Review turnaround | Only a WhatsApp-specific average (~24 hours) found; community reports show verification steps running past posted SLAs. Not generalised |
| Shopify | Custom distribution: no review, one store or one Plus org | Confirmed |
| Shopify | Custom apps can be created in the store admin | **Corrected.** No longer possible per current docs |
| Shopify | Custom apps need an IP allowlist outside your org from Nov 20, 2026 | Confirmed |
| Shopify | Unlisted multi-merchant apps still need review | **Partial.** Only a community reply says so |
| X | Pay-per-use credits bought upfront, no subscription | Confirmed |
| X | Monthly post-read cap | **Unresolved conflict:** 3 million on the pricing page, 2 million on the API intro page. Guide tells the reader to check the Console |
| X | OAuth 2.0 user authorization is supported | **Could not verify** from the pages read; marked unverified |

**Composio managed OAuth (from the catalog):** managed for GitHub, Gmail, LinkedIn, Notion, Slack/Slackbot, Zoom, HubSpot, Facebook, Instagram, WhatsApp, Meta Ads. Bring your own for Shopify, Twitter (X), and the separate variants LinkedIn Ads, Notion MCP, Zoom Team Chat, X MCP. Not verified: whether using Composio's Gmail app removes the need for your own Google sensitive/restricted-scope verification.

**Not re-checked in this pass:** GitHub, Gmail, LinkedIn, Notion and Slack were written earlier (checked 2026-12-04). Before submitting, spot-check about 8 of their claims against the provider docs and record them here. Best candidates: Gmail's sensitive-scope (~10 business days) and restricted-scope (~6 weeks) estimates, and LinkedIn partner-program timelines.

**Not verified anywhere:** real approval times (nothing was submitted); anything behind a login (consent screens, dashboards, assessor fees); and live agent quality on a new app with a real Gemini key. Run a few real queries (e.g. Asana, Intercom) and add the results here.

## Limitations

- **10 guides, not 100.** The agent is the route to the rest.
- **No provider account, no OAuth app created, nothing submitted.** Approval times are published figures or labelled estimates, never observed. The probes only show that public endpoints respond.
- **Live generation was tested with a fake Gemini and a fake docs site (`--selftest`), not a real key.** The quote check, downgrade logic, SSRF guard and Composio parsing are covered; answer quality on a real provider depends on the model and on the docs being readable. JavaScript-only docs sites may return little text; the agent then skips them and says so.
- **Quote matching proves the words appear on the page, not that the guide reads them correctly.** Library guides were checked by a person; live guides are labelled as not hand-checked.
- Composio's catalog is read live (cached 6 hours). If its layout changes, the check reports "not checked" rather than guessing. Apps with no exact match are "unknown", never "no".
- Docs change. Each guide shows its `checked_on` date; re-check before a launch.

## Next steps

Re-fetch library pages on a schedule and diff them, add a "report a wrong claim" button, queue generation instead of running it inline, and extend probes to token-endpoint error behaviour once a throwaway test client exists.
