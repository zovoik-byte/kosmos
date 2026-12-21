#!/usr/bin/env python3
"""
KOSMOS news builder.

Fetches RSS/Atom feeds listed in config.json, then:
  1. cleans each article (title, summary, image, date)
  2. classifies it into the reader's interest topics (English + Greek keywords)
  3. gives it a personal relevance score (0-100)
  4. groups duplicate stories reported by several outlets
  5. (optional) asks an LLM for a short summary + "why this matters to you"
  6. writes site/data/news.json for the website

Only the Python standard library is used, so it runs anywhere (including GitHub Actions).
Optional: set GROQ_API_KEY to turn on AI summaries.
"""
import concurrent.futures as cf
import datetime as dt
import email.utils
import hashlib
import html
import json
import math
import os
import re
import ssl
import sys
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.json")
OUT_PATH = os.path.join(ROOT, "site", "data", "news.json")
STATE_PATH = os.path.join(ROOT, "cache", "state.json")

NOW = dt.datetime.now(dt.timezone.utc)
UA = "Mozilla/5.0 (compatible; KosmosNews/1.0; personal news reader)"


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- network

def ssl_context():
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    for path in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if os.path.exists(path):
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


CTX = ssl_context()


def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml, text/xml, */*"})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        raw = r.read()
    return raw


def google_news_url(query, lang):
    if lang == "el":
        return f"https://news.google.com/rss/search?q={urllib.parse.quote(query + ' when:7d')}&hl=el&gl=GR&ceid=GR:el"
    return f"https://news.google.com/rss/search?q={urllib.parse.quote(query + ' when:7d')}&hl=en-US&gl=US&ceid=US:en"


# --------------------------------------------------------------------------- text helpers

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def strip_html(s):
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = TAG_RE.sub(" ", s)
    s = html.unescape(html.unescape(s))
    return WS_RE.sub(" ", s).strip()


def norm(s):
    """lower-case, remove accents (Greek tonos too), unify final sigma."""
    s = unicodedata.normalize("NFD", s.lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return s.replace("ς", "σ")


TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def tokens(s):
    return TOKEN_RE.findall(norm(s))


def short_summary(text, limit=300):
    text = text.strip()
    if len(text) <= limit:
        return text
    # cut at a sentence end before the limit if possible
    cut = text[:limit]
    m = max(cut.rfind(". "), cut.rfind("; "), cut.rfind("! "), cut.rfind("? "))
    if m > limit * 0.5:
        return cut[: m + 1]
    return cut.rsplit(" ", 1)[0] + "…"


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = email.utils.parsedate_to_datetime(s)
        if d is not None:
            return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        pass
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


# --------------------------------------------------------------------------- feed parsing

def local(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def child_text(el, *names):
    for c in el:
        if local(c.tag) in names:
            t = "".join(c.itertext()).strip()
            if t:
                return t
    return ""


def find_image(el, desc_html):
    """Pick the largest image the feed offers (feeds often list a tiny thumbnail first)."""
    found = []  # (width, url)
    for c in el.iter():
        n = local(c.tag)
        url = c.get("url")
        if not url:
            continue
        if n in ("thumbnail", "content"):
            if n == "content" and c.get("medium") not in (None, "image") and not re.search(r"\.(jpe?g|png|webp)", url, re.I):
                continue
        elif not (n == "enclosure" and (c.get("type") or "").startswith("image")):
            continue
        try:
            width = int(c.get("width") or 0)
        except ValueError:
            width = 0
        found.append((width, url))
    if found:
        url = max(found, key=lambda f: f[0])[1]
        # BBC's image server can return any width: ask for a sharp one instead of the 240px thumbnail
        return re.sub(r"(ichef\.bbci\.co\.uk/ace/(?:standard|ws)/)\d+/", r"\g<1>800/", url)
    m = re.search(r'<img[^>]+src="([^"]+)"', desc_html or "")
    if m:
        return html.unescape(m.group(1))
    return None


def parse_feed(raw):
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        # some sites send slightly broken XML: drop control characters and bare ampersands, retry
        txt = raw.decode("utf-8", "replace")
        txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", txt)
        txt = re.sub(r"&(?!#?\w+;)", "&amp;", txt)
        root = ET.fromstring(txt.encode("utf-8"))
    items = []
    for el in root.iter():
        n = local(el.tag)
        if n not in ("item", "entry"):
            continue
        title = strip_html(child_text(el, "title"))
        link = ""
        for c in el:
            if local(c.tag) == "link":
                link = (c.get("href") if c.get("href") else (c.text or "")).strip()
                if c.get("rel") in (None, "alternate") and link:
                    break
        desc_html = child_text(el, "description", "summary", "encoded", "content")
        date = parse_date(child_text(el, "pubdate", "published", "updated", "date"))
        src_name = ""
        for c in el:
            if local(c.tag) == "source":
                src_name = (c.text or "").strip()
        items.append({
            "title": title,
            "url": link,
            "desc_html": desc_html,
            "published": date,
            "image": find_image(el, desc_html),
            "source_tag": src_name,
        })
    return items


def fetch_feed(feed, config):
    url = feed.get("url") or google_news_url(feed["google"], feed.get("glang", "en"))
    try:
        raw = http_get(url)
        items = parse_feed(raw)
    except Exception as e:
        log(f"  ! {feed.get('source')} {url[:80]} -> {e}")
        return []
    items = sorted(items, key=lambda i: i["published"] or NOW, reverse=True)[: config.get("items_per_feed", 40)]
    out = []
    for it in items:
        if not it["title"] or not it["url"]:
            continue
        source = feed["source"]
        title = it["title"]
        is_google = "google" in feed
        if is_google:
            # Google News titles look like "Headline - Outlet"
            if it["source_tag"]:
                source = it["source_tag"]
                if title.endswith(" - " + source):
                    title = title[: -len(source) - 3]
            elif " - " in title:
                title, source = title.rsplit(" - ", 1)
        source = config.get("source_alias", {}).get(source.strip(), source.strip())
        summary = strip_html(it["desc_html"])
        # journal feeds start with "Nature Genetics, Published online: 18 December 2026; doi:10.1038/..."
        summary = re.sub(r"^[^.;]{0,80}Published online:[^;]*;\s*doi:\S+\s*", "", summary)
        if is_google or norm(summary).startswith(norm(title)[:40]):
            summary = ""  # Google descriptions only repeat the headline
        quality = config["source_quality"].get(source, feed.get("quality", 0.7))
        out.append({
            "title": title.strip(),
            "url": it["url"],
            "source": source.strip(),
            "summary_raw": summary,
            "published": it["published"],
            "image": it["image"],
            "lang": "el" if len(re.findall(r"[\u0370-\u03ff]", title)) > len(title) * 0.3 else "en",
            "hint": feed.get("hint"),
            "quality": quality,
            "via_google": is_google,
        })
    log(f"  ✓ {len(out):3d}  {feed['source']}  {(feed.get('url') or feed.get('google'))[:70]}")
    return out


# --------------------------------------------------------------------------- classification

class Matcher:
    """Matches weighted keywords (English + Greek). 'genom*' = prefix match, multi-word = phrase."""

    def __init__(self, topics):
        self.topics = []
        for t in topics:
            pats = []
            for kw, w in t["keywords"].items():
                parts = [p for p in re.split(r"\s+", norm(kw).replace("-", " ")) if p]
                pats.append((kw.replace("*", ""), [(p.rstrip("*"), p.endswith("*")) for p in parts], float(w)))
            self.topics.append((t["id"], float(t.get("weight", 1)), pats))

    @staticmethod
    def _match(toks, orig, pat):
        """returns the words as written in the article, or None"""
        n = len(pat)
        for i in range(len(toks) - n + 1):
            ok = True
            for j, (word, prefix) in enumerate(pat):
                tk = toks[i + j]
                if not (tk.startswith(word) if prefix else tk == word):
                    ok = False
                    break
            if ok:
                return " ".join(orig[i:i + n])
        return None

    def classify(self, title, body, hint):
        to = TOKEN_RE.findall(title)
        bo = TOKEN_RE.findall(body)
        tt, bt = [norm(x) for x in to], [norm(x) for x in bo]
        scores, terms = {}, {}
        for tid, _w, pats in self.topics:
            raw, hits = 0.0, []
            for label, pat, w in pats:
                m = self._match(tt, to, pat)
                if m:
                    raw += w * 2.0
                    hits.append((w * 2, m))
                    continue
                m = self._match(bt, bo, pat)
                if m:
                    raw += w
                    hits.append((w, m))
            if hint == tid:
                raw += 2.5
            scores[tid] = 1 - math.exp(-raw / 3.5)
            seen, uniq = set(), []
            # keep acronyms as written (AI, NATO, ΕΝΦΙΑ), lower-case everything else
            hits = [(w, word if word.replace(" ", "").isupper() else word.lower()) for w, word in hits]
            for _, word in sorted(hits, key=lambda h: -h[0]):
                if norm(word) not in seen:
                    seen.add(norm(word))
                    uniq.append(word)
            terms[tid] = uniq[:4]
        return scores, terms


# --------------------------------------------------------------------------- duplicates

STOP = set("""a an the of to in on for and or but with by at from as is are was were be been has have had
it its this that these those after before over into about than more most new says say said will would could
can may might not no how why what who when where which amid against under up down out off just
ο η το οι τα του τησ των τον την στο στη στην στον στα στουσ και για με απο σε να θα δεν που πωσ ως
ειναι ενα μια μετα προσ κατα οτι αλλα ηδη""".split())


def title_key(title):
    toks = [t for t in tokens(title) if t not in STOP and len(t) > 2]
    return set(t[:-1] if t.endswith("s") and len(t) > 4 else t for t in toks)


def cluster(articles):
    n = len(articles)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    keys = [title_key(a["title"]) for a in articles]
    index = {}
    for i, k in enumerate(keys):
        for t in k:
            index.setdefault(t, []).append(i)
    url_seen = {}
    for i, a in enumerate(articles):
        u = a["url"].split("?")[0]
        if u in url_seen:
            parent[find(i)] = find(url_seen[u])
        else:
            url_seen[u] = i
    for i, k in enumerate(keys):
        if len(k) < 3:
            continue
        cands = set()
        for t in k:
            lst = index[t]
            if len(lst) < 60:  # skip very common words
                cands.update(j for j in lst if j > i)
        for j in cands:
            kj = keys[j]
            inter = len(k & kj)
            if inter < 3:
                continue
            jac = inter / len(k | kj)
            if jac >= 0.5 or (jac >= 0.38 and inter >= 4):
                pi, pj = articles[i]["published"], articles[j]["published"]
                if pi and pj and abs((pi - pj).total_seconds()) > 4 * 86400:
                    continue
                parent[find(j)] = find(i)
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(articles[i])
    return list(groups.values())


# --------------------------------------------------------------------------- LLM (optional)

def llm_enrich(items, config, cache):
    key = os.environ.get("GROQ_API_KEY")
    llm = config.get("llm", {})
    if not key or not llm.get("enabled"):
        log("LLM summaries: off (no GROQ_API_KEY)")
        return
    todo = [a for a in items if a["id"] not in cache][: llm.get("max_articles_per_run", 30)]
    log(f"LLM summaries: {len(todo)} new articles")
    for start in range(0, len(todo), 6):
        batch = todo[start:start + 6]
        listing = "\n\n".join(
            f"ID: {a['id']}\nSOURCE: {a['source']}\nTOPIC: {a['topic_label']}\nTITLE: {a['title']}\nTEXT: {a['summary'][:700] or '(headline only)'}"
            for a in batch)
        lang_rule = ("Write each summary in the same language as the article (Greek articles in Greek)."
                     if config.get("summary_language") == "same" else "Write everything in English.")
        prompt = (
            f"Reader: {config['reader_profile']}\n\n"
            "For each article below write:\n"
            "- summary: 1–2 plain, factual sentences (max 45 words) saying what happened. Use only facts in the text; "
            "if only a headline is given, rephrase it carefully without inventing details.\n"
            "- why: one sentence (max 25 words) addressed to the reader as 'you', saying specifically why it could matter "
            "to them given their research or interests. Be concrete, not flattering.\n"
            "- significance: 0-10, how genuinely new, surprising or consequential this is for THIS reader "
            "(10 = a field-changing discovery, a first-ever result, a law that directly affects them; 5 = solid but expected news; "
            "0-2 = routine, filler, celebrity, sport, crime).\n"
            "- flag: if significance >= 7, ONE short label such as Breakthrough, A first, Discovery, Surprising, New method, "
            "Landmark, Big shift; otherwise empty.\n"
            f"{lang_rule}\n"
            'Reply with JSON only: {"items": [{"id": "...", "summary": "...", "why": "...", "significance": 0, "flag": ""}]}\n\n' + listing)
        body = json.dumps({
            "model": llm.get("model", "llama-3.3-70b-versatile"),
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }).encode()
        req = urllib.request.Request(llm["endpoint"], data=body, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=60, context=CTX) as r:
                data = json.loads(r.read())
            content = data["choices"][0]["message"]["content"]
            for row in json.loads(content).get("items", []):
                if row.get("id") and row.get("summary"):
                    try:
                        sig = max(0.0, min(10.0, float(row.get("significance", 0))))
                    except (TypeError, ValueError):
                        sig = None
                    cache[row["id"]] = {"summary": row["summary"].strip(), "why": (row.get("why") or "").strip(),
                                        "significance": sig, "flag": (row.get("flag") or "").strip()[:24]}
        except Exception as e:
            log(f"  ! LLM batch failed: {e}")
            break


# --------------------------------------------------------------------------- main

def article_id(url, title):
    return hashlib.sha1((url.split("?")[0] or title).encode()).hexdigest()[:12]


def main():
    config = json.load(open(CONFIG_PATH, encoding="utf-8"))
    state = {"first_seen": {}, "llm": {}}
    if os.path.exists(STATE_PATH):
        try:
            state.update(json.load(open(STATE_PATH, encoding="utf-8")))
        except Exception:
            pass

    log(f"Fetching {len(config['feeds'])} feeds…")
    articles = []
    with cf.ThreadPoolExecutor(10) as ex:
        for res in ex.map(lambda f: fetch_feed(f, config), config["feeds"]):
            articles.extend(res)

    max_age = dt.timedelta(days=config.get("max_age_days", 7))
    fresh = []
    for a in articles:
        a["id"] = article_id(a["url"], a["title"])
        first = state["first_seen"].get(a["id"])
        if not first:
            first = NOW.isoformat()
            state["first_seen"][a["id"]] = first
        a["first_seen"] = first
        if a["published"] is None or a["published"] > NOW + dt.timedelta(hours=2):
            a["published"] = parse_date(first)
        if NOW - a["published"] <= max_age:
            fresh.append(a)
    log(f"{len(articles)} fetched, {len(fresh)} from the last {max_age.days} days")

    topics = config["topics"]
    tmeta = {t["id"]: t for t in topics}
    matcher = Matcher(topics)
    ngroups = [{"id": f"n{i}", "weight": 1, "keywords": g["keywords"]} for i, g in enumerate(config.get("notability", []))]
    notable_flags = {f"n{i}": g["flag"] for i, g in enumerate(config.get("notability", []))}
    notable = Matcher(ngroups)
    rgroups = [{"id": f"r{i}", "weight": 1, "keywords": g["keywords"]} for i, g in enumerate(config.get("routine", []))]
    routine_factor = {f"r{i}": g["factor"] for i, g in enumerate(config.get("routine", []))}
    routine = Matcher(rgroups)
    top_sources = set(config.get("top_sources", []))

    for a in fresh:
        a["summary"] = short_summary(a["summary_raw"])
        scores, terms = matcher.classify(a["title"], a["summary_raw"], a["hint"])
        a["topic_scores"] = {k: round(v, 3) for k, v in scores.items()}
        weighted = sorted(((tmeta[k]["weight"] * v, k) for k, v in scores.items()), reverse=True)
        best, second = weighted[0], weighted[1]
        a["topic"] = best[1]
        a["topics"] = [k for w, k in weighted if w >= 0.35][:3] or [best[1]]
        a["terms"] = terms[best[1]]
        a["interest"] = min(1.0, best[0] + 0.25 * second[0])
        # how new / surprising / important does the story sound?
        nscores, nterms = notable.classify(a["title"], a["summary_raw"], None)
        a["novelty"] = min(1.0, sum(nscores.values()))
        top_flag = max(nscores, key=nscores.get)
        a["flag"] = notable_flags[top_flag] if nscores[top_flag] >= 0.35 else None
        a["notable_terms"] = nterms[top_flag] if a["flag"] else []
        # routine filler (live blogs, celebrities, sport, local crime) — judged on the headline only
        rscores, _ = routine.classify(a["title"], "", None)
        factor = min([routine_factor[k] for k, v in rscores.items() if v > 0] or [1.0])
        if re.search(r"[–—-]\s*live\s*$", a["title"], re.I):
            factor = min(factor, 0.72)
        a["routine"] = factor

    groups = cluster(fresh)
    log(f"{len(fresh)} articles -> {len(groups)} stories after grouping duplicates")

    out = []
    for g in groups:
        # representative: best source, prefer direct feeds, prefer having a summary/image
        g.sort(key=lambda a: (a["quality"] + (0.15 if a["summary"] else 0) + (0.05 if a["image"] else 0)
                              - (0.1 if a["via_google"] else 0)), reverse=True)
        rep = dict(g[0])
        sources = []
        also = []
        for a in g:
            if a["source"] not in sources:
                sources.append(a["source"])
                if a is not g[0]:
                    also.append({"source": a["source"], "url": a["url"], "title": a["title"]})
        if not rep["image"]:
            rep["image"] = next((a["image"] for a in g if a["image"]), None)
        if not rep["summary"]:
            rep["summary"] = next((a["summary"] for a in g if a["summary"]), "")
        rep["interest"] = max(a["interest"] for a in g)
        rep["novelty"] = max(a["novelty"] for a in g)
        best_n = max(g, key=lambda a: a["novelty"])
        rep["flag"], rep["notable_terms"] = best_n["flag"], best_n["notable_terms"]
        rep["routine"] = min(a["routine"] for a in g)
        rep["n_sources"] = len(sources)
        rep["top_source"] = any(s in top_sources for s in sources)
        if rep["n_sources"] >= 4 and not rep["flag"]:
            rep["flag"] = "Widely reported"
        rep["relevance"] = score(rep)
        if rep["relevance"] < config.get("min_relevance", 38):
            continue
        rep["also"] = also
        rep["published"] = max(a["published"] for a in g).isoformat()
        rep["topic_label"] = tmeta[rep["topic"]]["label"]
        out.append(rep)

    # recency-aware ordering for the file (the website re-ranks with his personal preferences)
    def order(a):
        age_h = (NOW - dt.datetime.fromisoformat(a["published"])).total_seconds() / 3600
        return 0.7 * a["relevance"] / 100 + 0.3 * math.exp(-max(0, age_h) / 36)
    out.sort(key=order, reverse=True)
    out = out[: config.get("max_articles", 450)]

    # optional AI summaries for the most relevant stories
    llm_enrich(sorted(out, key=lambda a: a["relevance"], reverse=True), config, state["llm"])

    for a in out:
        ai = state["llm"].get(a["id"])
        if ai and ai.get("significance") is not None:
            # blend the AI's judgement of importance with the keyword signal
            a["novelty"] = 0.4 * a["novelty"] + 0.6 * ai["significance"] / 10
            a["flag"] = ai.get("flag") or (a["flag"] if ai["significance"] >= 6 else None)
            a["relevance"] = score(a)
        if ai:
            a["summary"] = ai["summary"]
            a["why"] = ai["why"] or template_why(a, tmeta)
            a["ai"] = True
        else:
            a["why"] = template_why(a, tmeta)
            a["ai"] = False
        for k in ("summary_raw", "hint", "via_google", "interest", "novelty", "routine", "n_sources", "top_source", "notable_terms", "topic_scores"):
            a.pop(k, None)

    data = {
        "generated_at": NOW.isoformat(),
        "edition": config["edition"],
        "front_page": config.get("front_page", {}),
        "topics": [{"id": t["id"], "label": t["label"], "label_gr": t.get("label_gr", ""), "short": t.get("short", t["label"]), "weight": t["weight"]} for t in topics],
        "articles": out,
    }
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    # keep the cache small: forget articles older than 21 days
    cutoff = (NOW - dt.timedelta(days=21)).isoformat()
    state["first_seen"] = {k: v for k, v in state["first_seen"].items() if v >= cutoff}
    state["llm"] = {k: v for k, v in state["llm"].items() if k in state["first_seen"]}
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    json.dump(state, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False)
    log(f"Wrote {len(out)} stories to {os.path.relpath(OUT_PATH, ROOT)}")


def score(a):
    """
    Personal relevance, 0-99.
      interest  how strongly it hits his topics (0-1, already weighted by how much he cares)
      notable   how new / surprising / important it is: notable wording, top journal, wide coverage
    95+ needs both: a core interest AND genuinely notable news. Routine filler is pushed down.
    """
    coverage = min(1.0, (a["n_sources"] - 1) / 3)
    notable = min(1.0, 0.75 * a["novelty"] + 0.2 * (1.0 if a["top_source"] else 0.0) + 0.2 * coverage)
    raw = (a["interest"] ** 0.8) * (0.80 + 0.26 * notable) * (0.93 + 0.07 * a["quality"])
    return int(round(max(1, min(99, 100 * raw * a["routine"]))))


def template_why(a, tmeta):
    t = tmeta[a["topic"]]
    terms = [x for x in a.get("terms", []) if len(x) > 1][:3]
    parts = []
    if terms:
        parts.append(f"Matches your interest in {t['label']} — mentions " + ", ".join(f"“{x}”" for x in terms) + ".")
    else:
        parts.append(f"From your {t['label']} reading list.")
    n = len(a.get("also", [])) + 1
    nt = [x for x in a.get("notable_terms", []) if len(x) > 2][:2]
    if a.get("flag") and nt:
        parts.append(f"Stands out: described as " + " and ".join(f"“{x}”" for x in nt) + ".")
    if n >= 3:
        parts.append(f"Widely reported: {n} outlets are covering it.")
    elif a["quality"] >= 0.98:
        parts.append(f"Published by {a['source']}.")
    return " ".join(parts)


if __name__ == "__main__":
    main()
