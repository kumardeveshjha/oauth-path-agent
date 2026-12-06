#!/usr/bin/env python3
"""OAuth Path agent: research -> probe -> write -> verify.  Standard library only.

  1 research  Gemini + Google Search finds the provider's OWN docs URLs; we fetch those pages ourselves
  2 probe     no-login checks: OAuth discovery documents, endpoint liveness, Composio managed-OAuth catalog
  3 write     Gemini writes the guide as JSON from ONLY the fetched pages and probe results
  4 verify    code (not the model) checks every quote against the fetched text and downgrades what fails

Command line:
  python agent.py "Asana"       generate a guide and print it as JSON
  python agent.py --doctor      one command: is everything ready? (key, models, docs reachable, library valid)
  python agent.py --regress "Asana,Intercom"   live scorecard over several apps; run after any change
  python agent.py --check       tests your Gemini key/models (with and without Search) and prints the real errors
  python agent.py --validate    schema + evidence rules over guides/*.json
  python agent.py --selftest    runs the whole pipeline against a fake Gemini and a fake docs site

Guide shape (what validate_guide enforces):
  id, name, website(https), category, summary, difficulty{score 1-5, label Easy|Moderate|Hard|Gated, why},
  tracks[{name, setup_time, approval_wait, approval_wait_basis published|estimate|unknown|none|partial,
          approval_source, approval_quote, effort, needs_approval, limits_until_approved}],
  requirements[], steps[{title, who agent|human|either, detail, track, source}], blockers[{issue, what_to_do}],
  agent_can[], human_must[], composio{managed_oauth yes|no|unknown, note, source},
  claims[{text, status verified|partial|unverified, source, quote, note}], sources[{title,url}],
  verification{checked_on, tested[], corrected[], unverified[]}, probes[], trace[]
  RULE: "verified" needs a source; in live guides the quote must also be found in the fetched page.
"""
import concurrent.futures as cf
import datetime
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
UA = "OAuthPathBot/1.0 (research agent; reads public docs only)"
LABELS = ["Easy", "Moderate", "Hard", "Gated"]
WHO = ["agent", "human", "either"]
BASIS = ["published", "estimate", "unknown", "none", "partial"]
STATUS = ["verified", "partial", "unverified"]


class AgentError(Exception):
    """A problem worth showing to the user as-is."""


def load_env():
    """Tiny .env loader (no python-dotenv). Real environment variables win."""
    f = HERE / ".env"
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def allow_private():  # tests only
    return os.environ.get("ALLOW_PRIVATE_FETCH") == "1"


def slugify(s):
    s = str(s or "").lower()
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^www\.", "", s)
    s = re.sub(r"/.*$", "", s)
    s = re.sub(r"\.(com|io|org|net|co|app|dev|ai)$", "", s)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def label_for(score):
    return "Easy" if score <= 2 else "Moderate" if score == 3 else "Hard" if score == 4 else "Gated"


def norm(s):
    s = str(s or "").lower().replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", "'").replace("\u201d", "'")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def word_count(s):
    return len(str(s or "").split())


def url_key(u):
    return re.sub(r"/+$", "", re.sub(r"#.*$", "", str(u or "")))


def is_https(u):
    if not isinstance(u, str):
        return False
    return u.startswith("https://") or (allow_private() and re.match(r"^http://127\.0\.0\.1[:/]", u) is not None)


def parse_query(q):
    s = str(q).strip()[:120]
    m = re.match(r"^(?:https?://)?([a-z0-9.-]+\.[a-z]{2,})(?:/|$)", s, re.I)
    host = m.group(1).lower().removeprefix("www.") if m else None
    return {"raw": s, "host": host, "key": slugify(s)}


# ============================================================ validation
def validate_guide(g):
    errs = []
    need = lambda cond, msg: errs.append(msg) if not cond else None  # noqa: E731
    if not isinstance(g, dict):
        return ["guide must be an object"]
    for k in ("id", "name", "website", "summary"):
        need(isinstance(g.get(k), str) and g.get(k), f"missing {k}")
    need(re.match(r"^[a-z0-9-]+$", g.get("id") or "") is not None, "id must be kebab-case")
    need(is_https(g.get("website")), "website must be an https URL")
    d = g.get("difficulty") or {}
    need(isinstance(d.get("score"), int) and 1 <= d["score"] <= 5, "difficulty.score must be 1-5")
    need(d.get("label") in LABELS, "difficulty.label invalid")
    need(bool(d.get("why")), "difficulty.why required")
    tracks = g.get("tracks")
    need(isinstance(tracks, list) and len(tracks) > 0, "tracks required")
    for i, t in enumerate(tracks or []):
        for k in ("name", "setup_time", "approval_wait", "effort"):
            need(isinstance(t.get(k), str) and t.get(k), f"tracks[{i}].{k} missing")
        need(isinstance(t.get("needs_approval"), bool), f"tracks[{i}].needs_approval must be boolean")
        need(t.get("approval_wait_basis") in BASIS, f"tracks[{i}].approval_wait_basis invalid")
    for k in ("requirements", "blockers", "agent_can", "human_must"):
        need(isinstance(g.get(k), list), f"{k} must be an array")
    steps = g.get("steps")
    need(isinstance(steps, list) and len(steps) > 0, "steps required")
    for i, s in enumerate(steps or []):
        need(s.get("title") and s.get("detail"), f"steps[{i}] needs title and detail")
        need(s.get("who") in WHO, f"steps[{i}].who invalid")
    need(isinstance(g.get("claims"), list), "claims must be an array")
    for i, c in enumerate(g.get("claims") or []):
        need(bool(c.get("text")), f"claims[{i}].text missing")
        need(c.get("status") in STATUS, f"claims[{i}].status invalid")
        # Evidence discipline: a "verified" claim must name a source.
        need(c.get("status") != "verified" or is_https(c.get("source")), f"claims[{i}] is verified but has no source URL")
        need(not c.get("quote") or word_count(c["quote"]) < 15, f"claims[{i}].quote must be under 15 words")
    need(isinstance(g.get("sources"), list), "sources required")
    v = g.get("verification") or {}
    need(isinstance(v.get("tested"), list) and isinstance(v.get("unverified"), list), "verification.tested/unverified required")
    return errs


def trim_quote(q, n=14):
    """A prefix of a verbatim quote is still verbatim. Keeps validation (<15 words) from failing a whole guide."""
    w = str(q).split()
    return " ".join(w[:n]) if len(w) > n else q


def verify_evidence(g, pages):
    """pages: {url: {"text":..., "title":...}} actually fetched. Downgrades anything the page text does not support."""
    index = {url_key(u): {"url": u, "norm": norm(p["text"]), "title": p.get("title")} for u, p in pages.items()}
    corrections, cited = [], set()

    def supported(source, quote):
        page = index.get(url_key(source))
        if not page:
            return "source was not one of the pages the agent fetched"
        if word_count(quote) < 4:
            return "no usable verbatim quote"
        if norm(quote) not in page["norm"]:
            return "quote not found in the fetched page text"
        return None

    for c in g.get("claims", []):
        if c.get("status") == "unverified":
            c.pop("source", None)
            continue
        why = supported(c.get("source"), c.get("quote"))
        if why:
            corrections.append(f'Downgraded to unverified: "{c["text"][:90]}" ({why}).')
            c["status"] = "unverified"
            c["note"] = " ".join(x for x in [c.get("note"), f"Auto-downgraded: {why}."] if x)
            c.pop("source", None)
        else:
            cited.add(url_key(c["source"]))

    for t in g.get("tracks", []):
        if t.get("approval_wait_basis") == "published":
            why = supported(t.get("approval_source"), t.get("approval_quote"))
            if why:
                new = "unknown" if re.search(r"not known|unknown", t.get("approval_wait", ""), re.I) else "estimate"
                corrections.append(f'Timeline for "{t["name"]}" downgraded from published to {new} ({why}).')
                t["approval_wait_basis"] = new
            else:
                cited.add(url_key(t["approval_source"]))

    for s in g.get("steps", []):
        if s.get("source"):
            if url_key(s["source"]) in index:
                cited.add(url_key(s["source"]))
            else:
                s.pop("source", None)

    for c in g.get("claims", []):
        if c.get("quote"):
            c["quote"] = trim_quote(c["quote"])
    for t in g.get("tracks", []):
        if t.get("approval_quote"):
            t["approval_quote"] = trim_quote(t["approval_quote"])
    g["sources"] = [{"title": p["title"] or p["url"], "url": p["url"]} for k, p in index.items() if k in cited]
    return corrections


# ============================================================ tools: safe fetching
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def assert_public_url(raw):
    """URLs come from a model and from the user, so never let them reach our own network."""
    u = urllib.parse.urlparse(raw)
    if not u.hostname:
        raise ValueError("invalid URL")
    if not allow_private() and u.scheme != "https":
        raise ValueError("only https URLs are fetched")
    if u.username or u.password:
        raise ValueError("credentials in URL are not allowed")
    if allow_private():
        return u
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or 443, proto=socket.IPPROTO_TCP)
    except OSError:
        raise ValueError("host did not resolve")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise ValueError("private address blocked")
    return u


def html_to_text(html):
    m = re.search(r"<title[^>]*>([\s\S]*?)</title>", html, re.I)
    title = re.sub(r"\s+", " ", m.group(1)).strip()[:140] if m else ""
    t = re.sub(r"<(script|style|noscript|svg|nav|footer|header)[\s\S]*?</\1>", " ", html, flags=re.I)
    t = re.sub(r"<!--[\s\S]*?-->", " ", t)
    t = re.sub(r"</(p|div|li|h[1-6]|tr|section|article|br)>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    for a, b in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")):
        t = t.replace(a, b)
    t = re.sub(r"[ \t\f\v]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t).strip()
    return title, t


def _fail(url, final, status, note):
    return {"url": url, "final_url": final, "status": status, "ok": False, "title": "", "text": "", "note": note}


def fetch_page(url, timeout=12, max_bytes=1_500_000):
    cur = url
    for _ in range(4):
        try:
            assert_public_url(cur)
        except ValueError as e:
            return _fail(url, cur, 0, f"blocked: {e}")
        req = urllib.request.Request(cur, headers={"User-Agent": UA, "Accept": "text/html,text/markdown,text/plain,application/json;q=0.8"})
        try:
            with _opener.open(req, timeout=timeout) as r:
                status, ctype = r.status, r.headers.get("Content-Type", "")
                raw = r.read(max_bytes)
                charset = r.headers.get_content_charset() or "utf-8"
        except urllib.error.HTTPError as e:
            if 300 <= e.code < 400 and e.headers.get("Location"):
                cur = urllib.parse.urljoin(cur, e.headers["Location"])
                continue
            return _fail(url, cur, e.code, "")
        except Exception as e:  # timeouts, DNS, TLS, connection refused
            return _fail(url, cur, 0, str(getattr(e, "reason", e)) or e.__class__.__name__)
        if not re.search(r"text|json|xml", ctype):
            return _fail(url, cur, status, "unsupported content type " + ctype)
        body = raw.decode(charset, errors="replace")
        title, text = html_to_text(body) if "html" in ctype else ("", body)
        pat = r'href=["\']([^"\'#\s]+)' if "html" in ctype else r"\]\(([^)\s#]+)"
        links = [urllib.parse.urljoin(cur, h) for h in re.findall(pat, body)]
        return {"url": url, "final_url": cur, "status": status, "ok": True, "title": title, "text": text, "links": links}
    return _fail(url, cur, 0, "too many redirects")


_KEYWORDS = re.compile(r"oauth|authoriz|scope|review|verif|approv|publish|marketplace|listing|submit|security|assessment|redirect|client id|client secret|rate limit|pricing|fee|partner|install|business|permission|token|weeks?|days?\b", re.I)


def excerpt(text, limit=12000):
    """Keep the chunks of a long page most likely to matter for OAuth setup and approval."""
    if len(text) <= limit:
        return text
    size = 700
    chunks = [(i, text[i:i + size]) for i in range(0, len(text), size)]
    top = sorted(chunks, key=lambda c: len(_KEYWORDS.findall(c[1])), reverse=True)[: -(-limit // size)]
    return "\n...\n".join(c[1] for c in sorted(top))[: limit + 500]


_LINK_WORDS = re.compile(r"review|verif|approv|publish|marketplace|listing|submit|oauth|scope|permission|security|partner|register|getting-started|authenticat", re.I)
_STRONG = re.compile(r"review|approv|publish|marketplace|listing|verif|submit|directory", re.I)
_NOISE = re.compile(r"/help/|/articles?/|canvas-kit|changelog|/blog|/references?/|/community|/forum|/support/", re.I)
_SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|svg|css|js|ico|pdf|zip|woff2?|xml)(\?|$)", re.I)


def _root(h):
    return h if re.match(r"^[\d.]+$", h or "") else ".".join(str(h).split(".")[-2:])


def pick_links(results, tried, limit=4):
    """The agent follows links on the provider's own pages that look like review / OAuth / scope docs."""
    scored = {}
    for r in results:
        if not r.get("ok"):
            continue
        base = urllib.parse.urlparse(r["final_url"]).hostname or ""
        for l in r.get("links", []):
            u = url_key(urllib.parse.urldefrag(l)[0])
            host = urllib.parse.urlparse(u).hostname or ""
            if not is_https(u) or u in tried or _SKIP_EXT.search(u) or _root(host) != _root(base):
                continue
            path = urllib.parse.urlparse(u).path
            score = len(_LINK_WORDS.findall(path)) + 3 * len(_STRONG.findall(path)) - 4 * len(_NOISE.findall(path))
            if score > 0:
                scored[u] = max(score, scored.get(u, 0))
    return sorted(scored, key=lambda u: (-scored[u], len(u)))[:limit]


_DEFAULT_GUESSES = ("https://developers.{d},https://developer.{d},https://docs.{d},https://{d}/developers,https://developers.{d}/llms.txt,https://docs.{d}/llms.txt,"
                    "https://{d},https://{k}.app,https://{k}.io,https://{k}.app/developers,https://{k}.io/developers,https://{k}.dev")


_DEV = re.compile(r"^(developers?|docs?|api)\.|/(developers?|docs?|api)(/|$)", re.I)


def pick_dev_links(results, tried, limit=3):
    """From a company homepage (or any page), find its Developers / Docs / API entry points on the same site."""
    out = []
    for r in results:
        if not r.get("ok"):
            continue
        base = urllib.parse.urlparse(r["final_url"]).hostname or ""
        for l in r.get("links", []):
            u = url_key(urllib.parse.urldefrag(l)[0])
            p = urllib.parse.urlparse(u)
            host = p.hostname or ""
            if is_https(u) and u not in tried and not _SKIP_EXT.search(u) and _root(host) == _root(base) and _DEV.search(host + p.path) and u not in out:
                out.append(u)
    return sorted(out, key=len)[:limit]


def guess_docs_urls(host, key):
    """Likely developer-docs addresses, used only when the suggested pages could not be read (e.g. search unavailable)."""
    tmpl = os.environ.get("DOCS_GUESS_TEMPLATES")
    tmpl = _DEFAULT_GUESSES if tmpl is None else tmpl
    d = _root(host) if host else f"{key.replace('-', '')}.com"
    return [t.strip().format(d=d, k=key) for t in tmpl.split(",") if t.strip()]


# ============================================================ tools: probes (no login, GET only)
_ENDPOINT_RE = re.compile(r"""https://[a-z0-9.-]+/[^\s"'<>)\]`]*?(?:oauth2?/(?:v2/)?(?:authorize|token|access_token)|oauth/(?:authorize|token)|/authorize|/access_token|/token)(?=[\s"'<>)\]`?]|$)""", re.I)


def find_endpoint_candidates(texts):
    found = []
    for t in texts:
        for m in _ENDPOINT_RE.findall(t):
            m = m.rstrip(".,;:")
            if m not in found and not re.search(r"[{}<>]|example\.com", m):
                found.append(m)
    return found[:4]


def _hosts_for(urls):
    out = []
    for u in urls:
        h = urllib.parse.urlparse(u).hostname
        if not h:
            continue
        for x in ([h] + (['.'.join(h.split('.')[-2:])] if h.count('.') > 1 else [])):
            if x not in out:
                out.append(x)
    return out[:4]


def probe_oauth(page_urls, page_texts):
    """What can be learned about OAuth without logging in or sending credentials."""
    probes = []
    # 1) discovery documents (RFC 8414 / OIDC). Many providers publish none; that is a finding too.
    for host in _hosts_for(page_urls):
        for p in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
            url = f"https://{host}{p}"
            r = fetch_page(url, timeout=6)
            finding, ok, detail = (f"not available (HTTP {r['status'] or r.get('note') or 'error'})"), False, None
            if r["ok"]:
                try:
                    j = json.loads(r["text"])
                    detail = {"authorization_endpoint": j.get("authorization_endpoint"), "token_endpoint": j.get("token_endpoint"),
                              "pkce": j.get("code_challenge_methods_supported"), "grants": j.get("grant_types_supported")}
                    finding, ok = "discovery document found", True
                except ValueError:
                    finding = "responded but was not JSON"
            probes.append({"kind": "discovery", "url": url, "ok": ok, "status": r["status"], "finding": finding, "detail": detail})
    # 2) do the authorize/token endpoints named in the docs respond? GET only, no parameters, no credentials.
    for url in find_endpoint_candidates(page_texts):
        try:
            assert_public_url(url)
            try:
                with _opener.open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=7) as r:
                    status = r.status
            except urllib.error.HTTPError as e:
                status = e.code
            live = status < 500
            finding = f"endpoint responds (HTTP {status}); a client error without client_id is expected" if live else f"server error (HTTP {status})"
            probes.append({"kind": "endpoint", "url": url, "ok": live, "status": status, "finding": finding})
        except Exception as e:
            probes.append({"kind": "endpoint", "url": url, "ok": False, "status": 0, "finding": f"did not respond: {getattr(e, 'reason', e)}"})
    return probes


def probe_summary(probes):
    lines = []
    disc = [p for p in probes if p["kind"] == "discovery"]
    found = [p for p in disc if p["ok"]]
    if disc:
        lines.append(f"OAuth discovery document found at {', '.join(p['url'] for p in found)}." if found
                     else f"Checked {len(disc)} well-known discovery URLs; none returned a usable document.")
    lines += [f"{p['url']}: {p['finding']}." for p in probes if p["kind"] == "endpoint"]
    return lines


# ============================================================ tools: Composio managed-OAuth catalog
COMPOSIO_SRC = "https://docs.composio.dev/toolkits/managed-auth"
_catalog = {"at": 0.0, "entries": None}


def _alnum(s):
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def parse_catalog(md):
    """Parses the two tables on Composio's page: managed OAuth available / bring your own OAuth app."""
    entries, section = [], None
    for line in str(md).split("\n"):
        if re.match(r"^##\s+Composio-managed OAuth", line, re.I):
            section = "managed"
        elif re.match(r"^##\s+Bring your own OAuth", line, re.I):
            section = "byo"
        elif line.startswith("## "):
            section = None
        m = re.match(r"^\|\s*\[([^\]]+)\]\(([^)]+)\)\s*\|\s*`([^`]+)`\s*\|", line)
        if m and section:
            entries.append({"name": m.group(1).strip(), "slug": m.group(3).strip(), "managed": section == "managed"})
    return entries


def load_catalog():
    if _catalog["entries"] and time.time() - _catalog["at"] < 6 * 3600:
        return _catalog["entries"]
    r = fetch_page(os.environ.get("COMPOSIO_CATALOG_URL", COMPOSIO_SRC + ".md"), timeout=10)
    entries = parse_catalog(r["text"]) if r["ok"] else []
    if not entries or (len(entries) < 20 and not allow_private()):  # layout changed: do not trust a partial parse
        return None
    _catalog.update(at=time.time(), entries=entries)
    return entries


def match_toolkits(entries, names):
    """Exact name or slug decides yes/no. A name that merely starts like the query is 'related', never decisive."""
    wanted = {_alnum(n) for n in names if len(_alnum(n)) >= 2}
    exact = [e for e in entries if _alnum(e["name"]) in wanted or _alnum(e["slug"]) in wanted]
    related = [e for e in entries if e not in exact and any(len(w) >= 4 and _alnum(e["name"]).startswith(w) for w in wanted)]
    return exact, related[:6]


def composio_managed(names):
    entries = load_catalog()
    if not entries:
        return {"checked": False, "managed_oauth": "unknown", "note": "Could not read Composio's managed-OAuth catalog, so this was not checked. See " + COMPOSIO_SRC + "."}
    exact, related = match_toolkits(entries, names)
    lst = lambda xs: ", ".join(f"{e['name']} ({e['slug']})" for e in xs)  # noqa: E731
    if any(e["managed"] for e in exact):
        return {"checked": True, "managed_oauth": "yes", "source": COMPOSIO_SRC,
                "note": f"Composio lists a managed OAuth app for {lst([e for e in exact if e['managed']])}, so you may not need to register your own app to start. "
                        "Register your own to show your app name on the consent screen, request custom scopes, or get a separate rate-limit quota; the managed app shares provider rate limits."}
    if exact:
        return {"checked": True, "managed_oauth": "no", "source": COMPOSIO_SRC,
                "note": f"Composio lists {lst(exact)} as bring your own OAuth app: register an OAuth app with the provider and give Composio its client ID and secret."}
    note = (f"No exact Composio toolkit match. Possibly related: {lst(related)}. Check the directory before registering your own app." if related
            else "No Composio toolkit with this name was found in its OAuth catalog (it may use API keys only, or not exist yet).")
    return {"checked": True, "managed_oauth": "unknown", "source": COMPOSIO_SRC, "note": note}


# ============================================================ Gemini
def _base():
    return os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com")


class GeminiError(AgentError):
    """A Gemini API failure that keeps the HTTP status so callers can decide on a fallback."""

    def __init__(self, msg, code=0):
        super().__init__(msg)
        self.code = code


def _models():
    """GEMINI_MODEL may list several models, comma separated. They are tried in order."""
    return [m.strip() for m in os.environ.get("GEMINI_MODEL", "gemini-3.6-flash,gemini-3.6-flash").split(",") if m.strip()]


def _search_models():
    """Models used for the Google-Search research step. Kept separate because search quota differs from plain-call quota."""
    return [m.strip() for m in os.environ.get("GEMINI_SEARCH_MODEL", "gemini-3.6-flash,gemini-3.6-flash").split(",") if m.strip()]


def _err_text(body):
    try:
        return str((json.loads(body).get("error") or {}).get("message") or body)[:240]
    except (ValueError, AttributeError):
        return str(body)[:240]


def _retry_delay(text):
    """Google's own wait time for a per-minute limit, e.g. "retryDelay": "27s"."""
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', text)
    return float(m.group(1)) if m else None


def gemini(prompt, system=None, json_mode=False, search=False, models=None):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise AgentError("GEMINI_API_KEY is not set on the server.")
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, **({"responseMimeType": "application/json"} if json_mode else {})}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if search:
        body["tools"] = [{"google_search": {}}]
    delay = float(os.environ.get("GEMINI_RETRY_DELAY", "15"))
    last = None
    for model in (models or _models()):
        url = f"{_base()}/v1beta/models/{model}:generateContent"
        for attempt in range(3):
            req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": key})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    j = json.load(r)
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")
                if e.code in (429, 503):  # quota or overload: wait, retry, then try the next model
                    last = GeminiError(f"Gemini API {e.code} on {model}: {_err_text(text)}", e.code)
                    daily = "PerDay" in text or "per day" in text.lower()
                    wait = _retry_delay(text)
                    per_minute = wait is not None or "PerMinute" in text or "per minute" in text.lower() or e.code == 503
                    if attempt < 2 and not daily and per_minute:  # per-minute limit: wait as long as Google asks (capped), then retry
                        time.sleep(min(45.0, (wait or delay * (attempt + 1)) + 1))
                        continue
                    break  # daily limit or still limited: next model
                if e.code == 404:  # model name not available to this key: try the next one
                    last = GeminiError(f"Gemini API 404 on {model}: {_err_text(text)}", 404)
                    break
                raise GeminiError(f"Gemini API error {e.code} on {model}: {_err_text(text)}", e.code)
            except Exception as e:
                raise GeminiError(f"Gemini API unreachable: {getattr(e, 'reason', e)}")
            parts = ((j.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts)
            if not text:
                raise GeminiError(f"Gemini returned no text on {model} (blocked or empty).")
            return text
    raise last or GeminiError("Gemini returned nothing.")


def parse_json(t):
    t = re.sub(r"^```(?:json)?\s*", "", t.strip(), flags=re.I)
    return json.loads(re.sub(r"```\s*$", "", t).strip())


# ============================================================ the pipeline
_FIG = re.compile(r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+\d{4}"
                  r"|\b\d[\d,.]*\s*(?:business\s+days?|days?|weeks?|months?|hours?|minutes?|seconds?|requests?|%|percent)\b", re.I)


def flag_unsupported_figures(g, pages):
    """Dates and numbers written in free text (not in a quoted claim) must appear in a page we read, or they are flagged."""
    corpus = [norm(p["text"]) for p in pages.values()]
    found = []

    def ok(m):
        return norm(m) in " ".join(corpus) if len(corpus) == 1 else any(norm(m) in c for c in corpus)

    for t in g.get("tracks", []):
        for f in ("approval_wait", "limits_until_approved"):
            txt = str(t.get(f) or "")
            for m in dict.fromkeys(x.strip() for x in _FIG.findall(txt)):
                if not ok(m):
                    found.append(f'"{m}" ({t.get("name", "track")}, {f.replace("_", " ")})')
                    t[f] = t[f].replace(m, m + " [not found in the pages read]")
    for where, txt in (("summary", g.get("summary")), ("difficulty reason", (g.get("difficulty") or {}).get("why"))):
        for m in dict.fromkeys(x.strip() for x in _FIG.findall(str(txt or ""))):
            if not ok(m):
                found.append(f'"{m}" ({where})')
    return found


def finalize_labels(g):
    """Keep unsourced numbers honest: setup time is an estimate; unknown approval is said to be unconfirmed."""
    for t in g.get("tracks", []):
        st = str(t.get("setup_time") or "")
        if st and not re.match(r"\s*(estimate|not known)", st, re.I):
            t["setup_time"] = "Estimate: " + st
        if t.get("approval_wait_basis") == "unknown" and not t.get("needs_approval"):
            lim = str(t.get("limits_until_approved") or "")
            if "not confirmed" not in lim.lower():
                t["limits_until_approved"] = ("Whether approval is required was not confirmed from the pages read. " + lim).strip()


_REL = re.compile(r"oauth|scope|review|approv|publish|listing|marketplace|verif|submit|redirect|client[ _]secret|authoriz", re.I)


def rank_pages(pages, n=8):
    """The writer sees only the most relevant pages. Twenty pages dilute the evidence and the guide gets thinner."""
    def score(item):
        u, p = item
        path = urllib.parse.urlparse(u).path
        return len(_REL.findall(p["text"])) / (1 + len(p["text"]) / 20000) + 15 * (len(_LINK_WORDS.findall(path)) + 2 * len(_STRONG.findall(path)))
    return dict(sorted(pages.items(), key=score, reverse=True)[:n])


def guide_score(g):
    return sum(1 for c in g.get("claims", []) if c.get("status") == "verified")


def coverage_gaps(g):
    """What a reader needs and the guide lacks. Drives one extra, targeted research round."""
    gaps = []
    n = guide_score(g)
    if n < 4:
        gaps.append(f"only {n} verified claim(s)")
    text = " ".join(str(c.get("text", "")) for c in g.get("claims", [])) + " " + " ".join(str(t.get("approval_wait", "")) for t in g.get("tracks", []))
    if not re.search(r"review|approv|publish|verif|listing|marketplace", text, re.I):
        gaps.append("nothing about whether review or approval is required")
    if len(g.get("steps", [])) < 4:
        gaps.append("fewer than 4 steps")
    if not g.get("blockers"):
        gaps.append("no blockers listed")
    return gaps


def generate_guide(query, emit, cancel=None):
    """emit(kind, text) streams progress. cancel is a threading.Event set when the client leaves or time runs out."""
    trace = []

    def say(text):
        trace.append(text)
        emit("status", text)

    def check():
        if cancel is not None and cancel.is_set():
            raise AgentError("Stopped: the request timed out or was cancelled.")

    q = parse_query(query)
    raw, host, key = q["raw"], q["host"], q["key"]
    if not raw:
        raise AgentError("Enter an app name or website.")
    today = datetime.date.today().isoformat()

    # ---- 1. research ----
    say(f'Researching "{raw}": asking Gemini with Google Search for the provider\'s official developer docs...')
    disc_args = dict(
        system="You find official developer documentation URLs. Output only URLs, one per line, nothing else.",
        prompt=f"App: {raw}{f' (website {host})' if host else ''}. Today is {today}.\n"
               "List up to 8 URLs from the provider's OWN developer documentation (not blogs, forums or third-party guides) covering: "
               "(1) creating/registering an OAuth app or API client, (2) app review / verification / approval / publishing requirements, "
               "(3) scopes and permissions, (4) marketplace or listing requirements, (5) API access pricing or rate limits. "
               "Prefer the most specific page for each. If the app has no OAuth, list its authentication docs instead.")
    try:
        disc = gemini(search=True, models=_search_models(), **disc_args)
    except GeminiError as e:
        if e.code not in (400, 403, 404, 429, 503):
            raise
        say(f"Google Search tool unavailable ({e}). Asking the model for docs URLs from its own knowledge instead; every page is still fetched and every quote still checked.")
        disc = gemini(search=False, **disc_args)
    check()
    urls = [u.rstrip(".;") for u in re.findall(r"https?://[^\s)\]>\"'`,]+", disc)]
    candidates = [u for u in urls if (allow_private() or u.startswith("https://")) and not re.search(r"vertexaisearch|google\.com/search", u)]
    if host:
        candidates.insert(0, f"https://{host}")
    candidates = list(dict.fromkeys(candidates))[:6]
    if not candidates:
        raise AgentError("Could not find official documentation for that app. Try its website address.")
    say(f"Found {len(candidates)} candidate pages. Fetching them directly so every claim can be checked against real text...")

    pages, skipped, seen, attempted = {}, [], [], set()

    def read_all(urls):
        attempted.update(url_key(u) for u in urls)
        with cf.ThreadPoolExecutor(max_workers=5) as ex:
            res = list(ex.map(fetch_page, urls))
        seen.extend(res)
        for r in res:
            if r["ok"] and len(r["text"]) > 300:
                pages[r["url"]] = {"text": r["text"], "title": r["title"]}
                say(f"Read {r['url']} ({round(len(r['text']) / 1000)}k chars)")
            else:
                why = r.get("note") or ("HTTP " + str(r["status"]) if r["status"] else "too little text (page may need JavaScript)")
                skipped.append(f"{urllib.parse.urlparse(r['url']).netloc}{urllib.parse.urlparse(r['url']).path}: {why}")
                say(f"Skipped {r['url']}: {why}")
        return res

    results = read_all(candidates)
    extra = pick_links(results, {url_key(c) for c in candidates})
    if extra:
        say(f"Following {len(extra)} link(s) from those pages that look like review, OAuth or scope docs...")
        read_all(extra)
    if not pages:
        # the model's URLs failed, but their HOSTS are often right (right site, wrong path): start from those sites' front pages
        roots = []
        for c in candidates:
            h = urllib.parse.urlparse(c).hostname
            if h and f"https://{h}/" not in roots and (allow_private() or "." in h):
                roots += [f"https://{h}/", f"https://{h}/llms.txt"]
        guesses = [u for u in dict.fromkeys(roots + guess_docs_urls(host, key)) if url_key(u) not in attempted]
        if guesses:
            say("None of the suggested pages could be read. Trying the sites' front pages and likely developer-docs addresses...")
            res = read_all(guesses)
            hop = list(dict.fromkeys(pick_dev_links(res, attempted) + pick_links(res, attempted)))[:4]
            if hop:
                say(f"Following {len(hop)} developer/docs link(s) found there...")
                res2 = read_all(hop)
                deeper = pick_links(res2, attempted, limit=3)
                if deeper:
                    read_all(deeper)
    if not pages:
        raise AgentError("None of the documentation pages could be read (" + "; ".join(skipped[:4]) + "). Nothing to base a guide on. Try the provider's developer-docs address.")
    check()

    # ---- 2. probe ----
    say("Running no-login probes: OAuth discovery documents and authorize/token endpoints named in the docs...")
    probes = probe_oauth(list(pages), [p["text"] for p in pages.values()])
    probe_lines = probe_summary(probes)
    for line in probe_lines:
        say("Probe: " + line)
    composio = composio_managed([raw, key, host.split(".")[0] if host else None])
    say("Composio: " + composio["note"])
    check()

    def build(note=""):
        nonlocal composio
        # ---- 3. write ----
        say("Writing the guide from the fetched pages only...")
        ranked = rank_pages(pages)
        if len(ranked) < len(pages):
            say(f"Using the {len(ranked)} most relevant of {len(pages)} pages read, so the evidence stays focused...")
        budget = max(3500, 60000 // max(1, len(ranked)))
        evidence = "\n\n".join(f"### SOURCE {i + 1}: {u}\n{excerpt(p['text'], budget)}" for i, (u, p) in enumerate(ranked.items()))
        prompt = f"""Write an OAuth app setup and approval guide for a developer building an AI agent integration with: {raw}.
Today is {today}. Use ONLY the SOURCE pages and probe results below. Anything not supported by them must be marked unverified or "Not known".

PROBE RESULTS (no-login checks the agent ran):
{chr(10).join(probe_lines) or 'none'}

{evidence}
{note}

Return ONE JSON object with exactly these keys:
id (kebab-case), name (the product's own name only, e.g. "Asana", never "Asana OAuth Integration"), website (https URL of developer docs), category, summary (2-3 plain sentences: how hard, how long, what blocks),
difficulty {{score 1-5, label Easy|Moderate|Hard|Gated, why}},
tracks [ {{name, who_it_is_for, setup_time (your estimate: start it with "Estimate:"), approval_wait, approval_wait_basis ("published"|"estimate"|"unknown"|"none"), approval_source (a SOURCE url, only if published), approval_quote (verbatim, under 12 words, only if published), effort, needs_approval (boolean), limits_until_approved}} ]  <- separate testing/internal from public production when they differ,
requirements [strings],
steps (4-8 ordered steps covering registration, scopes, the auth flow, and any review or listing) [ {{title, who ("agent"|"human"|"either"), detail, track, source (a SOURCE url if the step comes from one)}} ],
blockers [ {{issue, what_to_do}} ],
agent_can [strings], human_must [strings],
claims [ {{text, status ("verified"|"partial"|"unverified"), source (a SOURCE url), quote (VERBATIM from that source, 5-12 words), note}} ] (6-10 of the load-bearing facts; include one about whether app review, approval or publishing is required, and one about rate limits or token lifetime. If the pages do not say whether review is required, add that as an unverified claim),
verification {{unverified: [what you could not confirm]}}.
Rules:
- "verified" means the quote appears word for word in the cited SOURCE. Never invent a quote. If you cannot quote it, use "unverified" and no source.
- Never invent a review timeline. If no source states one, approval_wait = "Not known" and approval_wait_basis = "unknown". A timeline from a source is "published". Your own guess is "estimate" and must say so in the text.
- Never list something as agent-doable if it needs a login to the provider's dashboard; the agent can only prepare drafts, code and files for the human to enter or upload.
- Humans take over for logins, payments, identity or business verification, legal acceptance, screencasts, and final submission. Agents can do research, scope selection, flow implementation, drafts, and checklists.
- If the app does not offer OAuth, say so plainly in the summary and explain the alternative auth.
- No credentials. Be concise. Plain language."""
        try:
            g = parse_json(gemini(prompt, system="You write precise, evidence-labelled developer guides. Reply with JSON only.", json_mode=True))
        except ValueError:
            raise AgentError("The model returned malformed JSON. Try again.")
        if not isinstance(g, dict):
            raise AgentError("The model returned an unexpected shape. Try again.")
        check()

        # ---- 4. verify ----
        say("Verifying: checking every quote against the page text we actually fetched...")
        g["id"] = key or slugify(g.get("id") or g.get("name")) or "app"
        g["mode"] = "live"
        g["generated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        d = g["difficulty"] = g.get("difficulty") if isinstance(g.get("difficulty"), dict) else {}
        d["score"] = min(5, max(1, d["score"])) if isinstance(d.get("score"), int) else 3
        if d.get("label") not in LABELS:
            d["label"] = label_for(d["score"])
        d["why"] = d.get("why") or "See tracks below."
        for k in ("tracks", "requirements", "steps", "blockers", "agent_can", "human_must", "claims"):
            if not isinstance(g.get(k), list):
                g[k] = []
        for t in g["tracks"]:
            if t.get("approval_wait_basis") not in ("published", "estimate", "unknown", "none"):
                t["approval_wait_basis"] = "unknown"
            if not isinstance(t.get("needs_approval"), bool):
                t["needs_approval"] = str(t.get("needs_approval")).lower() in ("yes", "true")
        for s in g["steps"]:
            if s.get("who") not in WHO:
                s["who"] = "either"
        for c in g["claims"]:
            if c.get("status") not in STATUS:
                c["status"] = "unverified"
        if not is_https(g.get("website")):
            g["website"] = candidates[0]

        if composio["managed_oauth"] == "unknown" and g.get("name") and slugify(g["name"]) != key:
            again = composio_managed([g["name"], g["id"]])
            if again["managed_oauth"] != "unknown":
                composio = again
                say("Composio (by guide name): " + again["note"])
        corrections = verify_evidence(g, pages)
        finalize_labels(g)
        unchecked = flag_unsupported_figures(g, pages)
        g["composio"] = {"managed_oauth": composio["managed_oauth"], "note": composio["note"], **({"source": composio["source"]} if composio.get("source") else {})}
        g["probes"] = [{k: p[k] for k in ("kind", "url", "ok", "status", "finding")} for p in probes]
        kept = sum(1 for c in g["claims"] if c["status"] == "verified")
        model_unverified = g.get("verification", {}).get("unverified") if isinstance(g.get("verification"), dict) else None
        g["verification"] = {
            "checked_on": today,
            "tested": [
                "Read {} documentation page(s) from the provider: {}.".format(len(pages), ", ".join(urllib.parse.urlparse(u).netloc + urllib.parse.urlparse(u).path for u in list(pages)[:10]) + (f" (+{len(pages) - 10} more)" if len(pages) > 10 else "")),
                f"Automated check: {kept} claim(s) kept as verified because their quote was found word for word in the fetched page; {len(corrections)} failed and were downgraded.",
                *probe_lines[:6],
            ],
            "corrected": corrections,
            "unverified": [str(x) for x in (model_unverified if isinstance(model_unverified, list) else [])]
            + [f"Figure {x} was not found in any page the agent read, so treat it as unconfirmed." for x in unchecked]
            + ["No account was created and nothing was submitted to the provider. Approval timelines marked estimate or unknown were not observed."],
        }
        g["trace"] = trace

        return g

    g = build()
    gaps = coverage_gaps(g)
    if gaps:
        say("Quality check: " + "; ".join(gaps) + ". Looking for more of the provider's docs...")
        extra = pick_links(seen, attempted, limit=4)
        before = len(pages)
        if extra:
            read_all(extra)
        if len(pages) > before:
            say(f"Investigating further: read {len(pages) - before} more page(s). Rewriting with them...")
            try:
                g2 = build("Quality gaps in the previous draft: " + "; ".join(gaps) + ". New SOURCE pages were added; cover these only where the pages support it.")
                if (guide_score(g2), -len(coverage_gaps(g2))) >= (guide_score(g), -len(gaps)):
                    g = g2
            except AgentError as e:
                if "Stopped" in str(e):
                    raise
                say("Could not rewrite with the extra pages; keeping the first draft.")
        else:
            say("No further relevant pages found; the guide below states what remains unverified.")
    g["trace"] = trace
    errs = validate_guide(g)
    if errs:
        say("Fixing schema problems and re-checking...")
        try:
            fixed = parse_json(gemini(f"Fix this JSON so it satisfies these errors, changing as little as possible. Reply with JSON only.\nERRORS: {'; '.join(errs)}\nJSON: {json.dumps(g)}", json_mode=True))
            keep = {k: g[k] for k in ("composio", "probes", "trace", "verification")}
            g.update(fixed)
            g.update(keep, id=key or slugify(fixed.get("id") or g["id"]), mode="live")
            verify_evidence(g, pages)
            errs = validate_guide(g)
        except (ValueError, AgentError):
            pass
        if errs:
            raise AgentError("Guide failed validation: " + "; ".join(errs[:3]))
    say("Done. Guide generated and verified against fetched sources.")
    return g


# ============================================================ CLI + self-test
def validate_library():
    bad = 0
    for f in sorted((HERE / "guides").glob("*.json")):
        g = json.loads(f.read_text(encoding="utf-8"))
        errs = validate_guide(g)
        if g.get("id") != f.stem:
            errs.append("id does not match file name")
        counts = {s: sum(1 for c in g.get("claims", []) if c.get("status") == s) for s in STATUS}
        print(f"{'FAIL' if errs else 'ok  '} {f.name:18} claims: {counts['verified']} verified / {counts['partial']} partial / {counts['unverified']} unverified   composio: {g.get('composio', {}).get('managed_oauth', '-')}")
        for e in errs:
            print("       -", e)
        bad += bool(errs)
    return 1 if bad else 0


def check_gemini():
    """python agent.py --check : shows exactly what Gemini answers for each configured model, with and without the Search tool."""
    if not os.environ.get("GEMINI_API_KEY"):
        print("GEMINI_API_KEY is not set (create .env from .env.example).")
        return 1
    saved = os.environ.get("GEMINI_MODEL")
    bad = tried = 0
    for model in dict.fromkeys(_models() + _search_models()):
        os.environ["GEMINI_MODEL"] = model
        for label, kw in (("plain call      ", {}), ("with google_search", {"search": True})):
            tried += 1
            t0 = time.time()
            try:
                out = gemini("Reply with the single word OK.", **kw)
                print(f"ok    {model:24} {label}  {time.time() - t0:4.1f}s  -> {out.strip()[:30]!r}")
            except AgentError as e:
                bad += 1
                print(f"FAIL  {model:24} {label}  {e}")
    if saved is None:
        os.environ.pop("GEMINI_MODEL", None)
    else:
        os.environ["GEMINI_MODEL"] = saved
    print("\nIf every line fails with 429: your key has no free quota for that model or tool right now (check usage in Google AI Studio, or enable billing).")
    print("If a model fails with 404: it is not available to your key. Put one that works in .env, e.g. GEMINI_MODEL=gemini-2.5-flash")
    print("Search runs on GEMINI_SEARCH_MODEL (default gemini-2.5-flash,gemini-2.5-flash-lite); writing runs on GEMINI_MODEL. One OK line with google_search is enough.")
    return 1 if bad == tried else 0


def doctor():
    """python agent.py --doctor : one command that says what works and what to fix, before you demo."""
    import tempfile
    problems = []

    def line(ok, name, detail=""):
        print(("ok    " if ok else "FAIL  ") + name.ljust(36) + detail)
        if not ok:
            problems.append(name)

    line(sys.version_info >= (3, 9), "Python 3.9+", sys.version.split()[0])
    line(bool(os.environ.get("GEMINI_API_KEY")), "GEMINI_API_KEY is set", "" if os.environ.get("GEMINI_API_KEY") else "put it in .env")
    n = len(list((HERE / "guides").glob("*.json")))
    bad = [f.name for f in (HERE / "guides").glob("*.json") if validate_guide(json.loads(f.read_text(encoding="utf-8")))]
    line(n > 0 and not bad, "library guides valid", f"{n} files" + (f"; invalid: {', '.join(bad)}" if bad else ""))
    try:
        with tempfile.NamedTemporaryFile(dir=HERE):
            pass
        line(True, "folder is writable (SQLite data/)")
    except OSError as e:
        line(False, "folder is writable (SQLite data/)", str(e))
    r = fetch_page("https://developers.asana.com/docs/oauth")
    line(r["ok"] and len(r["text"]) > 300, "can read a public docs page", f"HTTP {r['status']} {r.get('note', '')}".strip())
    line(bool(load_catalog()), "Composio catalog readable")
    if os.environ.get("GEMINI_API_KEY"):
        print("\nGemini models (plain call and Google Search):")
        line(check_gemini() == 0, "at least one Gemini model works")
    print("\n" + ("READY: no problems found." if not problems else "FIX THESE: " + "; ".join(problems)))
    return 1 if problems else 0


def regress(apps):
    """python agent.py --regress "Asana,Intercom" : runs the live agent on several apps and prints a scorecard.
    Run it after any change; it shows quickly whether guides got thinner or started failing. Uses real API calls."""
    apps = apps or ["Asana", "Intercom", "Dropbox", "Zendesk"]
    print(f"{'app':14}{'secs':>6}{'pages':>7}{'verified':>10}{'claims':>8}{'tracks':>8}{'steps':>7}  notes")
    worst = 0
    for a in apps:
        t0 = time.time()
        try:
            g = generate_guide(a, lambda k, x: None)
        except AgentError as e:
            print(f"{a:14}{time.time() - t0:6.0f}  FAILED: {str(e)[:150]}")
            worst = 1
            continue
        reads = sum(1 for x in g.get("trace", []) if x.startswith("Read "))
        gaps = coverage_gaps(g)
        print(f"{a:14}{time.time() - t0:6.0f}{reads:7}{guide_score(g):10}{len(g['claims']):8}{len(g['tracks']):8}{len(g['steps']):7}  " + ("; ".join(gaps) if gaps else "ok"))
        worst = worst or (1 if gaps else 0)
    return worst


def selftest():
    """No network, no API key. A fake Gemini and a fake docs site exercise the whole agent."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    os.environ.update(ALLOW_PRIVATE_FETCH="1", GEMINI_API_KEY="test-key", GEMINI_RETRY_DELAY="0")
    behave = {}
    passed = [0]

    def t(name, fn):
        fn()
        passed[0] += 1
        print("ok  " + name)

    def serve(handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    review = ("Public apps must pass app review before customers can install them. The review team checks that your app requests only the minimum scopes it needs. "
              "Review usually takes about 10 business days from submission. ") * 3
    catalog_md = ("## Composio-managed OAuth available (1)\n\n| Toolkit | Slug |\n|---|---|\n| [Asana](/toolkits/asana.md) | `ASANA` |\n\n"
                  "## Bring your own OAuth app (2)\n\n| Toolkit | Slug |\n|---|---|\n| [Acme](/toolkits/acme.md) | `ACME` |\n| [Acme Pro MCP](/toolkits/acme_pro_mcp.md) | `ACME_PRO_MCP` |\n")

    class Docs(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            if self.path == "/docs/review":
                body, ctype = f"<html><title>Review process</title><body><p>{review}</p><p><a href='/docs/app-review-process'>App review process</a> <a href='/img/logo.png'>logo</a></p><p>Authorize at https://127.0.0.1:1/oauth/authorize then https://127.0.0.1:1/oauth/token</p></body></html>", "text/html"
            elif self.path == "/home":
                body, ctype = "<html><title>Acme</title><body><a href='/pricing'>Pricing</a> <a href='/developers'>Developers</a></body></html>", "text/html"
            elif self.path == "/developers":
                body, ctype = "<html><title>Acme developers</title><body><p>" + "Build integrations with the Acme API using OAuth. Public apps need review. " * 6 + "</p></body></html>", "text/html"
            elif self.path == "/docs/acme":
                body, ctype = "<html><title>Acme developers</title><body><p>" + "Create an app and request OAuth scopes. Public apps need review before launch. " * 6 + "</p></body></html>", "text/html"
            elif self.path == "/docs/app-review-process":
                body, ctype = "<html><title>App review process</title><body><p>" + "Submit your app for review and wait for the team to respond. " * 8 + "</p><a href='/docs/oauth-scopes'>Scopes</a></body></html>", "text/html"
            elif self.path == "/docs/oauth-scopes":
                body, ctype = "<html><title>OAuth scopes</title><body><p>" + "Request only the OAuth scopes your app needs; extra scopes slow review. " * 8 + "</p></body></html>", "text/html"
            elif self.path == "/catalog.md":
                body, ctype = catalog_md, "text/markdown"
            else:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header("Content-Type", ctype); self.end_headers(); self.wfile.write(body.encode())

    docs, docs_base = serve(Docs)
    docs_url = docs_base + "/docs/review"
    os.environ["COMPOSIO_CATALOG_URL"] = docs_base + "/catalog.md"

    calls = []

    class Gem(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_POST(self):
            j = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = re.search(r"/models/([^:]+):", self.path).group(1)
            calls.append((model, bool(j.get("tools"))))
            fail = 404 if behave.get("missing_model") == model else 429 if (behave.get("all_429") or (behave.get("search_429") and j.get("tools"))) else 0
            if fail:
                out = json.dumps({"error": {"message": f"simulated {fail} for {model}"}}).encode()
                self.send_response(fail); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out); return
            if j.get("tools"):
                text = f"Here you go:\n{docs_base + '/nope' if behave.get('bad_urls') else docs_url}\nhttp://169.254.169.254/latest/meta-data"
            else:
                text = json.dumps({
                    "id": "Acme App", "name": "Acme", "website": docs_url, "category": "Test", "summary": "Needs review for public apps.",
                    "difficulty": {"score": 3, "label": "Moderate", "why": "Review required."},
                    "tracks": [
                        {"name": "Public", "setup_time": "1 day", "approval_wait": "about 10 business days", "approval_wait_basis": "published", "approval_source": docs_url,
                         "approval_quote": "Review usually takes about 10 business days from submission", "effort": "Medium", "needs_approval": True},
                        {"name": "Fabricated", "setup_time": "1 hour", "approval_wait": "2 hours", "approval_wait_basis": "published", "approval_source": docs_url,
                         "approval_quote": "Approval is instant for everyone always", "effort": "Low", "needs_approval": False}],
                    "requirements": ["An account"], "blockers": [{"issue": "Rejected", "what_to_do": "Resubmit"}], "agent_can": ["Draft"], "human_must": ["Submit"],
                    "steps": [{"title": "Create app", "who": "human", "detail": "Sign in.", "source": docs_url},
                              {"title": "Read", "who": "agent", "detail": "x", "source": "https://not-fetched.example/page"}],
                    "claims": [
                        {"text": "Public apps need review.", "status": "verified", "source": docs_url, "quote": "Public apps must pass app review before customers can install them"},
                        {"text": "Review is free.", "status": "verified", "source": docs_url, "quote": "There is no fee for review of any kind whatsoever"},
                        {"text": "From an unfetched site.", "status": "verified", "source": "https://elsewhere.example/x", "quote": "minimum scopes it needs here"},
                        {"text": "Unsure thing.", "status": "unverified", "note": "unknown"}],
                    "verification": {"unverified": ["Real timeline"]}})
            out = json.dumps({"candidates": [{"content": {"parts": [{"text": text}]}}]}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out)

    gem, gem_base = serve(Gem)
    os.environ["GEMINI_BASE_URL"] = gem_base

    def a_validate():
        g = {"id": "a", "name": "A", "website": "https://a.com", "summary": "s", "difficulty": {"score": 2, "label": "Easy", "why": "w"},
             "tracks": [{"name": "t", "setup_time": "1", "approval_wait": "x", "approval_wait_basis": "published", "effort": "e", "needs_approval": False}],
             "requirements": [], "steps": [{"title": "s", "who": "human", "detail": "d"}], "blockers": [], "agent_can": [], "human_must": [],
             "claims": [{"text": "c", "status": "verified"}], "sources": [], "verification": {"tested": [], "unverified": []}}
        assert any("verified but has no source" in e for e in validate_guide(g))

    def a_norm():
        assert norm("It\u2019s  \u201cFine\u201d, OK.") == "it s fine ok"

    def a_endpoints():
        c = find_endpoint_candidates(["Go to https://provider.test/oauth/authorize?x=1 then https://provider.test/oauth/token and https://{host}/oauth/token"])
        assert any("/oauth/authorize" in u for u in c) and not any("{host}" in u for u in c), c

    def a_ssrf():
        os.environ["ALLOW_PRIVATE_FETCH"] = "0"
        try:
            for bad, msg in (("https://127.0.0.1/x", "private"), ("https://169.254.169.254/latest", "private"), ("http://example.com/", "https"), ("https://[::1]/", "private")):
                try:
                    assert_public_url(bad)
                    raise AssertionError("not blocked: " + bad)
                except ValueError as e:
                    assert msg in str(e), (bad, str(e))
            assert fetch_page("https://localhost/")["ok"] is False
        finally:
            os.environ["ALLOW_PRIVATE_FETCH"] = "1"

    def a_catalog():
        e = parse_catalog(catalog_md)
        assert [(x["slug"], x["managed"]) for x in e] == [("ASANA", True), ("ACME", False), ("ACME_PRO_MCP", False)], e
        ex, rel = match_toolkits(e, ["Acme"])
        assert [x["slug"] for x in ex] == ["ACME"] and [x["slug"] for x in rel] == ["ACME_PRO_MCP"]
        assert composio_managed(["asana"])["managed_oauth"] == "yes"
        assert composio_managed(["acme"])["managed_oauth"] == "no"
        assert composio_managed(["nothing-here"])["managed_oauth"] == "unknown"

    events, box = [], {}

    def a_run():
        g = box["g"] = generate_guide("Acme", lambda k, x: events.append((k, x)))
        assert g["id"] == "acme" and g["mode"] == "live"
        assert validate_guide(g) == [], validate_guide(g)
        assert any("Probe:" in x for _, x in events), "probes were run and reported"
        assert g["composio"]["managed_oauth"] == "no", g["composio"]

    def a_claims():
        by = {c["text"]: c["status"] for c in box["g"]["claims"]}
        assert by["Public apps need review."] == "verified"
        assert by["Review is free."] == "unverified" and by["From an unfetched site."] == "unverified"
        assert len(box["g"]["verification"]["corrected"]) >= 3

    def a_timeline():
        by = {x["name"]: x["approval_wait_basis"] for x in box["g"]["tracks"]}
        assert by["Public"] == "published" and by["Fabricated"] != "published"

    def a_sources():
        g = box["g"]
        assert "source" not in g["steps"][1] and all(s["url"] == docs_url for s in g["sources"])

    def a_metadata():
        assert any("169.254.169.254" in x and "Skipped" in x for _, x in events)

    def a_follow():
        assert any("Following 1 link" in x for _, x in events), [x for _, x in events if "ollow" in x]
        assert any("app-review-process" in x and "Read" in x for _, x in events)
        assert not any("logo.png" in x for _, x in events)

    def a_trim():
        txt = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon"
        g = {"claims": [{"text": "c", "status": "verified", "source": "https://x.test/a", "quote": txt},
                        {"text": "d", "status": "unverified", "quote": txt}], "tracks": [], "steps": []}
        verify_evidence(g, {"https://x.test/a": {"text": "intro " + txt + " outro", "title": "t"}})
        assert g["claims"][0]["status"] == "verified" and word_count(g["claims"][0]["quote"]) < 15 and word_count(g["claims"][1]["quote"]) < 15

    def a_labels():
        g = {"tracks": [{"setup_time": "1-2 hours", "approval_wait_basis": "unknown", "needs_approval": False, "limits_until_approved": "Rate limits apply."},
                        {"setup_time": "Estimate: 1 day", "approval_wait_basis": "published", "needs_approval": True}]}
        finalize_labels(g)
        t0, t1 = g["tracks"]
        assert t0["setup_time"] == "Estimate: 1-2 hours" and t0["limits_until_approved"].startswith("Whether approval is required was not confirmed")
        assert t1["setup_time"] == "Estimate: 1 day" and "limits_until_approved" not in t1

    def a_figures():
        pages = {"https://x.test/a": {"text": "Apps registered after November 8, 2020 need review. The limit is 1,500 requests per minute. Review takes 10 business days.", "title": "t"}}
        g = {"summary": "Takes 3 weeks.", "difficulty": {"why": "ok"},
             "tracks": [{"name": "Public", "approval_wait": "10 business days", "limits_until_approved": "Apps created after November 30, 2020 are limited to 1,500 requests."}]}
        bad = flag_unsupported_figures(g, pages)
        assert len(bad) == 2 and any("November 30, 2020" in b for b in bad) and any("3 weeks" in b for b in bad), bad
        assert "November 30, 2020 [not found in the pages read]" in g["tracks"][0]["limits_until_approved"]
        assert "10 business days [" not in g["tracks"][0]["approval_wait"] and "1,500 requests [" not in g["tracks"][0]["limits_until_approved"]

    def a_search_model():
        calls.clear()
        os.environ["GEMINI_MODEL"], os.environ["GEMINI_SEARCH_MODEL"] = "w-model", "s-model"
        try:
            generate_guide("Acme", lambda k, x: None)
        finally:
            os.environ.pop("GEMINI_MODEL", None); os.environ.pop("GEMINI_SEARCH_MODEL", None)
        assert ("s-model", True) in calls and ("w-model", False) in calls and ("w-model", True) not in calls, calls

    def a_no_wait_on_hard_quota():
        behave.clear(); behave["all_429"] = True
        os.environ["GEMINI_MODEL"], os.environ["GEMINI_RETRY_DELAY"] = "q1", "30"
        t0 = time.time()
        try:
            gemini("x")
            raise AssertionError("should fail")
        except GeminiError:
            assert time.time() - t0 < 5, "a quota error with no retry hint must not sleep"
        finally:
            os.environ.pop("GEMINI_MODEL", None); os.environ["GEMINI_RETRY_DELAY"] = "0"; behave.clear()

    def a_guess_docs():
        behave.clear(); behave["bad_urls"] = True
        os.environ["DOCS_GUESS_TEMPLATES"] = docs_base + "/docs/{k}"
        try:
            ev = []
            g = generate_guide("Acme", lambda k, x: ev.append(x))
            assert any("likely developer-docs" in x for x in ev) and validate_guide(g) == []
            os.environ["DOCS_GUESS_TEMPLATES"] = ""
            try:
                generate_guide("Acme", lambda k, x: None)
                raise AssertionError("should fail")
            except AgentError as e:
                assert "None of the documentation pages could be read (" in str(e) and "HTTP 404" in str(e), str(e)
        finally:
            os.environ.pop("DOCS_GUESS_TEMPLATES", None); behave.clear()
        assert guess_docs_urls("intercom.com", "intercom")[0] == "https://developers.intercom.com"
        assert guess_docs_urls(None, "my-app")[2] == "https://docs.myapp.com"

    def a_noise_links():
        r = [{"ok": True, "final_url": "https://d.example.com/docs/x", "links": [
            "https://d.example.com/docs/publish-to-the-app-store/review-publish-your-app",
            "https://d.example.com/docs/references/canvas-kit/actioncomponents/submit-action",
            "https://d.example.com/help/en/articles/123-how-to-publish-articles"]}]
        assert pick_links(r, set()) == ["https://d.example.com/docs/publish-to-the-app-store/review-publish-your-app"]

    def a_quality_loop():
        assert any("Quality check:" in x and "verified claim" in x for _, x in events), [x for _, x in events if "uality" in x]
        assert any("Investigating further" in x for _, x in events) and any("oauth-scopes" in x and "Read" in x for _, x in events)

    def a_gaps():
        assert coverage_gaps({"claims": [], "tracks": [], "steps": [], "blockers": []}) == ["only 0 verified claim(s)", "nothing about whether review or approval is required", "fewer than 4 steps", "no blockers listed"]
        full = {"claims": [{"status": "verified", "text": "Public apps need review"}] * 4, "tracks": [], "steps": [1, 2, 3, 4], "blockers": [1]}
        assert coverage_gaps(full) == []

    def a_dev_links():
        r = [{"ok": True, "final_url": "https://example.com/", "links": ["https://example.com/developers", "https://developers.example.com/", "https://example.com/pricing", "https://other.com/developers", "https://example.com/logo.png"]}]
        assert sorted(pick_dev_links(r, set())) == ["https://developers.example.com", "https://example.com/developers"], pick_dev_links(r, set())
        behave.clear(); behave["bad_urls"] = True
        os.environ["DOCS_GUESS_TEMPLATES"] = docs_base + "/home"
        try:
            ev = []
            g = generate_guide("Acme", lambda k, x: ev.append(x))
            assert any("front pages" in x for x in ev) and any("/developers" in x and x.startswith("Read") for x in ev), ev
            assert validate_guide(g) == []
        finally:
            os.environ.pop("DOCS_GUESS_TEMPLATES", None); behave.clear()

    def a_rank():
        pages = {f"https://x.test/blog/post-{i}": {"text": "marketing words " * 200, "title": "t"} for i in range(12)}
        pages["https://x.test/docs/publish-to-the-app-store/review-your-app"] = {"text": "Your OAuth app needs review before it can be published to the marketplace. " * 20, "title": "t"}
        r = rank_pages(pages)
        assert len(r) == 8 and next(iter(r)) == "https://x.test/docs/publish-to-the-app-store/review-your-app", list(r)[:2]

    def a_cancel():
        ev = threading.Event(); ev.set()
        try:
            generate_guide("Acme", lambda k, x: None, cancel=ev)
            raise AssertionError("should have stopped")
        except AgentError as e:
            assert "Stopped" in str(e)

    def a_search_fallback():
        behave.clear(); behave["search_429"] = True
        ev = []
        g = generate_guide("Acme", lambda k, x: ev.append(x))
        assert any("Google Search tool unavailable" in x for x in ev) and validate_guide(g) == []
        behave.clear()

    def a_model_fallback():
        behave.clear(); behave["missing_model"] = "no-such-model"
        os.environ["GEMINI_MODEL"] = "no-such-model,good-model"
        try:
            assert gemini("hi")  # served by the second model
            generate_guide("Acme", lambda k, x: None)
        finally:
            os.environ.pop("GEMINI_MODEL", None); behave.clear()

    def a_retry_delay():
        assert _retry_delay('{"details":[{"retryDelay":"27s"}]}') == 27.0 and _retry_delay("{}") is None

    def a_real_error_shown():
        behave.clear(); behave["all_429"] = True
        os.environ["GEMINI_MODEL"] = "m1,m2"
        try:
            generate_guide("Acme", lambda k, x: None)
            raise AssertionError("should fail")
        except GeminiError as e:
            assert e.code == 429 and "429" in str(e) and "m2" in str(e) and "simulated" in str(e), str(e)
        finally:
            os.environ.pop("GEMINI_MODEL", None); behave.clear()

    t("validate_guide rejects a verified claim without a source", a_validate)
    t("norm ignores punctuation, case and curly quotes", a_norm)
    t("endpoint candidates are pulled from docs text (placeholders dropped)", a_endpoints)
    t("SSRF guard blocks private, link-local, loopback and http URLs", a_ssrf)
    t("Composio catalog parser + matcher (managed / bring-your-own / unknown)", a_catalog)
    t("agent runs research -> probe -> write -> verify end to end", a_run)
    t("real quote stays verified; invented quote and unfetched source are downgraded", a_claims)
    t('timeline is "published" only when its quote is on the page', a_timeline)
    t("unfetched step sources are dropped; sources list only cites fetched pages", a_sources)
    t("the metadata-service URL the model suggested was never fetched", a_metadata)
    t("agent follows review/OAuth links found on provider pages (and skips images)", a_follow)
    t("long verbatim quotes are trimmed in code, never failing validation", a_trim)
    t("unsourced setup time is labelled an estimate; unknown approval is flagged as unconfirmed", a_labels)
    t("dates and numbers in free text that no fetched page contains are flagged in place", a_figures)
    t("search step uses GEMINI_SEARCH_MODEL; writing uses GEMINI_MODEL", a_search_model)
    t("a hard quota error (no retry hint) fails over immediately instead of sleeping", a_no_wait_on_hard_quota)
    t("if suggested pages fail, the agent tries likely docs addresses; the error names why pages failed", a_guess_docs)
    t("link following prefers review/publish docs and skips help-center and API-reference noise", a_noise_links)
    t("a thin first draft triggers one more research round that reads new pages", a_quality_loop)
    t("coverage check names what a thin guide lacks", a_gaps)
    t("when model URLs fail, the agent starts from the site's front page and follows its Developers/Docs link", a_dev_links)
    t("the writer sees only the 8 most relevant pages; review/OAuth pages rank first", a_rank)
    t("a cancelled request stops the agent", a_cancel)
    t("Search tool quota error -> agent falls back to model-suggested URLs and still verifies", a_search_fallback)
    t("unavailable model (404) -> next model in GEMINI_MODEL is used", a_model_fallback)
    t("Google's retryDelay is parsed", a_retry_delay)
    t("when every model is rate limited the real status, model and reason are shown", a_real_error_shown)
    docs.shutdown(); gem.shutdown()
    print(f"\n{passed[0]} checks passed")


if __name__ == "__main__":
    load_env()
    args = sys.argv[1:]
    if args[:1] == ["--selftest"]:
        selftest()
    elif args[:1] == ["--validate"]:
        sys.exit(validate_library())
    elif args[:1] == ["--check"]:
        sys.exit(check_gemini())
    elif args[:1] == ["--doctor"]:
        sys.exit(doctor())
    elif args[:1] == ["--regress"]:
        sys.exit(regress([x.strip() for x in " ".join(args[1:]).split(",") if x.strip()]))
    elif args:
        try:
            print(json.dumps(generate_guide(" ".join(args), lambda k, x: print(f"[{k}] {x}", file=sys.stderr)), indent=2))
        except AgentError as e:
            sys.exit(f"error: {e}")
    else:
        print(__doc__)