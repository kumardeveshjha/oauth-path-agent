# OAuth Path

How hard is it to get a provider OAuth app set up and approved? OAuth Path gives a developer building an AI-agent integration a guide with **difficulty, setup time, approval wait, requirements, blockers, and what an agent can do versus where a human must take over**.

- **Live link:** [PASTE YOUR DEPLOYED URL HERE]

## What it does

- **Library.** 10 researched guides chosen for different setup challenges: GitHub, Gmail, LinkedIn, Notion, Slack, Zoom, HubSpot, Meta, Shopify, X.
- **Live agent.** Type any app name or website. The agent researches the provider's own docs, runs no-login checks, and writes a guide in real time with its progress streamed on screen. Generated guides are saved and get a permanent share link (`/#guide-<id>`), Markdown export, and print view.
- **Evidence labels.** Every claim is `verified` (its quote was found word for word in a page the agent fetched), `partial`, or `unverified`. Review timelines are `published`, `estimate`, or `unknown`. Each guide lists what was tested, what was corrected, and what is not verified.
- **Composio angle.** Each guide says whether Composio already provides a managed OAuth app, read from Composio's published catalog.

## Screenshots  
## Home Page
<img width="800" height="1000" alt="Home Page" src="https://github.com/user-attachments/assets/78e85944-552a-4e1d-8742-182c800aac4f" />


## The Generated Developer Doc**
<img width="800" height="1000" alt="Generated Doc" src="https://github.com/user-attachments/assets/428fece8-8549-49fe-8fbc-68d455cd1271" />



## Run it

Python 3.9+. No `pip install` (standard library only).

```bash
cp .env.example .env          # put your Google AI Studio key after GEMINI_API_KEY=
python server.py              # http://localhost:3000

python agent.py --selftest    # 27 offline checks (fake Gemini + fake docs site), no key needed
python agent.py --doctor      # is everything ready? key, models, docs reachable, library valid
python agent.py --check       # which Gemini models work, with and without Google Search
python agent.py --regress "Asana,Intercom"   # live scorecard over several apps (uses API calls)
python agent.py "Asana"       # generate one guide from the command line
python agent.py --validate    # schema + evidence rules over guides/*.json
```

Environment variables (all optional except the key): `GEMINI_API_KEY`; `GEMINI_MODEL` writes the guide (comma-separated list is tried in order); `GEMINI_SEARCH_MODEL` runs the Google Search research step (default `gemini-2.5-flash,gemini-2.5-flash-lite`, because search quota differs from plain-call quota); `PORT` (3000); `TRUST_PROXY=1` behind a host so rate limits see real client IPs. Without a key the library still works and live generation shows a clear message.

**Deploy** (Render, Railway, Fly): start command `python server.py`; set the key as a secret. SQLite lives in `data/`; attach a persistent disk or saved generated guides disappear on restart (the library is unaffected).

## How the agent works (`agent.py`)

1. **Research.** Gemini with Google Search finds the provider's docs. If search is unavailable, the agent falls back to the model's suggested URLs, then to the sites' front pages, `llms.txt` and their Developers/Docs links. It fetches every page itself, so the model never gets to "remember" a policy.
2. **Probe.** No-login checks only: OAuth discovery documents, whether the authorize/token endpoints named in the docs respond (GET, no credentials), and the Composio catalog.
3. **Write.** Gemini writes the guide as JSON from the 8 most relevant fetched pages only. Every claim needs a source URL and a short verbatim quote.
4. **Verify (in code, not by the model).** Each quote must appear in the fetched text, otherwise the claim is downgraded to `unverified`. A "published" timeline without a matching quote becomes `estimate` or `unknown`. Dates and numbers in free text that no fetched page contains are flagged "not found in the pages read". Every downgrade is listed under **Corrected**.
5. **Quality check.** If the draft is thin (under 4 verified claims, no word on review, under 4 steps, no blockers), the agent reads more of the provider's pages and rewrites once, keeping the better draft.

Humans take over for: signing in, payments, legal acceptance, business or identity verification, screencasts, and final submission. The agent never does these.

## Key decisions

- **The decision, not just the steps.** Most apps are not one path (Gmail restricted scopes, Shopify custom vs public, Intercom public vs private). Every guide is split into tracks, each with its own setup time, approval wait, effort, and limits before approval.
- **Evidence over fluency.** A confident but wrong guide costs a developer weeks. Nothing is "verified" unless a fetched page supports it, and that check is automated. "Not known" is an acceptable answer for a review timeline.
- **Composio first.** For apps where Composio manages the OAuth app, a developer can start without registering anything; they register their own for custom scopes, their own consent-screen name, or separate rate limits. Source: [Composio managed OAuth catalog](https://docs.composio.dev/toolkits/managed-auth).
- **Fail loudly.** If no docs can be read, the agent says which pages failed and why instead of inventing a guide.
- **Cost and safety.** 6 generations per IP per hour, 2 at once, 240 s timeout, generation stops if the browser disconnects, saved guides reused for 30 days. The agent fetches only public https URLs: private, loopback, and link-local addresses, redirects to them, and credentials in URLs are blocked. Page text is rendered with `textContent` under a strict CSP.

## Verification log: what was checked, corrected, and not verified

**Live agent runs** (`python agent.py --regress`, 2026-12-06, model `gemini-3.5-flash-lite`):

| App | Pages read | Verified / total claims | Tracks | Steps |
|---|---|---|---|---|
| Asana | 7 | 5 / 6 | 2 | 6 |
| Linear | 8 | 5 / 6 | 2 | 5 |
| Typeform | 8 | 5 / 7 | 2 | 6 |

Zendesk, Calendly, Figma, Intercom, Dropbox, Discord and Microsoft Entra ID were also generated live on earlier versions of the agent. Edge cases checked: an invented app (`Zzqxapp`) fails with the list of addresses tried; a misspelling (`Zendeks`) fails clearly; an app with no OAuth (Pastebin) is reported as API-key based; empty input is rejected.

**Guides checked against the provider's own pages by a human:**

| Guide | Claim checked | Result |
|---|---|---|
| Entra ID | Publisher verification is free, no license required | Confirmed, word for word |
| Entra ID | "Unverified multitenant apps created after November 30, 2020" | **Corrected.** Microsoft's page says apps registered after **November 8, 2020**. The date sat in a free-text field the quote check did not cover, so the agent now flags dates and numbers that no fetched page contains |
| Entra ID | Verification time | Agent said "Not known"; Microsoft says developers who already meet the requirements "can be verified in minutes". No general timeframe is given, so "not known" remains fair for the whole process |
| Intercom | Review "can take up to seven business days"; private apps accessing only your own paid workspace data need no review; public apps must be reviewed and approved; icon 512x512 PNG; name 40 characters or less and not containing "Intercom" | Confirmed, word for word |
| Intercom | OAuth demo video | **Incomplete.** Intercom requires the video to show installation, the end-to-end experience, and **uninstallation** with OAuth; the guide mentioned the first two |
| Intercom | "Agent can configure settings in the Developer Hub" | **Overclaim.** That needs a login, so the agent now never lists dashboard-login steps as agent-doable |

### Library guide spot-checks

| Guide | Claim checked | Source opened | Result |
|---|---|---|---|
| Shopify | Custom apps require an IP allowlist for installation on stores outside the developer's organization from November 20, 2026 (S1) | Shopify app distribution documentation | Confirmed |
| Shopify | Custom distribution is limited to one store or one Shopify Plus organization, requires no review, and does not support the Billing API (S4) | Shopify app distribution documentation | Incorrect — claim rejected |
| Shopify | Unlisted apps installed by multiple merchants still require public distribution and review (S3) | Shopify distribution documentation | Confirmed |
| Shopify | Public distribution requires review, supports the Billing API, and the distribution choice cannot be changed (S5) | Shopify app distribution documentation | Incorrect — public distribution registration involves a one-time payment |
| GitHub | OAuth apps should be used when enterprise-level resources are needed (G4) | GitHub differences between GitHub Apps and OAuth Apps | Confirmed |
| GitHub | GitHub Marketplace listing requirements (G5) | GitHub Marketplace documentation | Confirmed |
| X | Monthly post-read cap is 3 million on the pricing page and 2 million on the API introduction page (X1) | X API pricing and introduction documentation | Incorrect — claim rejected |
| X | Creating a post costs $0.015 per request, or $0.200 with a URL (X2) | X API pricing documentation | Confirmed |
| X | A credit balance can go slightly negative (X4) | X API pricing documentation | Confirmed |
| X | X API uses pay-per-use pricing, with credits purchased upfront and no subscription (X5) | X API pricing documentation | Confirmed |
| Zoom | Insufficient test plan information is a common app rejection reason (Z5) | Zoom common rejection issues documentation | Confirmed |]

Earlier library research (2026-12-05) for Zoom, HubSpot, Meta, Shopify and X was done through search excerpts, not full-page reads. Items worth noting: Meta's Tech Provider verification is described as retired by a newer Meta post than older pages; Shopify custom apps can no longer be created in the store admin per current docs; X's monthly post-read cap differs between its pricing page (3 million) and API intro (2 million), so the guide tells the reader to check the console.

**Not verified anywhere:** real approval times (nothing was submitted); anything behind a login (consent screens, dashboards, assessor fees); whether using Composio's Gmail app removes the need for your own Google sensitive/restricted-scope verification.

## Limitations

- **10 library guides, not 100.** The live agent is the route to the rest.
- **No provider account, no OAuth app created, nothing submitted.** Approval times are published figures or labelled estimates, never observed. The probes only show that public endpoints respond.
- **Quote matching proves the words appear on the page, not that the guide reads them correctly.** The Entra date error above is the kind of mistake that can slip through; live guides carry a "not hand-checked" banner.
- **Docs that need a browser or block bots cannot be read.** The agent then says which pages failed and why, and writes no guide. Misspelled app names usually fail the same way.
- **Guides for apps with sparse or noisy docs may have fewer verified claims.** A quality check makes one extra research round, then states what remains unverified.
- **Generation takes 30 to 60 seconds** and uses real API calls, so it is rate limited.
- Composio's catalog is read live (cached 6 hours); a layout change reports "not checked" rather than guessing. Docs change, so each guide shows its `checked_on` date.

## Layout

```
server.py         routes, SQLite, static hosting, live-generation stream (SSE)
agent.py          research, probe, write, verify; validation, quality check, doctor, regress, self-test
guides/*.json     the library
public/           index.html, app.js, style.css
.env.example      GEMINI_API_KEY=
```

API: `GET /api/guides`, `/api/guides/<id>`, `/api/guides/<id>/markdown`, `/api/generate?q=` (server-sent events), `/api/recent`, `/api/health`.
