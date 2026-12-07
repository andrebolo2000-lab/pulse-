"""Pulse: legge le fonti, sceglie le notizie che contano e scrive data/feed.json.

Gira ogni ora su GitHub Actions. Tutti i file stanno nella cartella principale del repository. Senza GEMINI_API_KEY funziona lo stesso,
con post più semplici (titolo e sommario della fonte).
"""
import hashlib
import html
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests

ROOT = Path(__file__).resolve().parent
DATA = ROOT
FEED = DATA / "feed.json"
SEEN = DATA / "seen.json"
STATUS = DATA / "sources_status.json"
SOURCES = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))

UA = "Mozilla/5.0 (compatible; PulseNewsReader/1.0; +https://github.com/Dago30/pulse)"
NOW = datetime.now(timezone.utc)
MAX_AGE_H = {"ufficiale": 96, "testata": 36, "esperto": 96, "community": 30}
KEEP_DAYS = 4
MAX_POSTS = 220
NEW_PER_RUN = int(os.environ.get("PULSE_NEW_PER_RUN", "12"))
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
MODELS = [m for m in [os.environ.get("GEMINI_MODEL", "").strip(), "gemini-2.5-flash", "gemini-2.0-flash", "gemini-flash-latest"] if m]
THEMES = ["macro", "mercati", "fisco", "legale", "patrimonio", "mondo"]
THEME_WORD = {"macro": "Macro", "mercati": "Mercati", "fisco": "Fisco", "legale": "Diritto", "patrimonio": "Patrimonio", "mondo": "Mondo"}

KEYWORDS = {
    "macro": ["bce", "ecb", "fed", "tassi", "rates", "inflazione", "inflation", "pil", "gdp", "recessione", "recession", "occupazione", "jobs", "spread", "lagarde", "powell", "banca centrale", "central bank", "debito pubblico", "deficit"],
    "mercati": ["borsa", "borse", "stocks", "azioni", "bond", "btp", "bund", "treasury", "rendimenti", "yields", "oro", "gold", "petrolio", "oil", "dollaro", "euro", "bitcoin", "etf", "s&p", "nasdaq", "ftse", "dax", "ipo", "dividend"],
    "fisco": ["fisco", "fiscale", "imposta", "imposte", "tasse", "tax", "irpef", "iva", "agenzia delle entrate", "circolare", "interpello", "risoluzione", "manovra", "legge di bilancio", "cedolare", "flat tax", "detrazione", "superbollo", "redditi"],
    "legale": ["cassazione", "sentenza", "decreto", "gazzetta ufficiale", "consob", "esma", "normativa", "regolamento", "direttiva", "corte", "legge", "riforma"],
    "patrimonio": ["successione", "successioni", "eredità", "eredi", "donazione", "donazioni", "trust", "family office", "passaggio generazionale", "patti di famiglia", "testamento", "patrimonio", "wealth", "inheritance", "estate", "holding", "immobili", "polizza", "previdenza", "risparmio"],
    "mondo": ["cina", "china", "usa", "dazi", "tariffs", "ocse", "oecd", "fmi", "imf", "g7", "g20", "ue ", "eu ", "commissione europea", "geopolit", "trade"],
}
TIER_W = {"ufficiale": 4, "testata": 2, "esperto": 2, "community": 0}


def log(*a):
    print(*a, flush=True)


def clean(s, n=500):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n]


def clean_par(s, n=2000):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    paras = [re.sub(r"\s+", " ", x).strip() for x in re.split(r"\n\s*\n|\\n\\n", s)]
    out = "\n\n".join(x for x in paras if x)
    return out[:n].rsplit(" ", 1)[0] if len(out) > n else out


JUNK = re.compile(r"cookie|abbonat|subscribe|newsletter|iscriviti|accedi|sign up|log in|all rights reserved|riproduzione riservata|pubblicit", re.I)


def article_text(url, limit=3500):
    if not url or "news.google.com" in url or "reddit.com" in url:
        return ""
    try:
        r = requests.get(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "it-IT,it;q=0.9,en;q=0.8"}, timeout=12)
        if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            return ""
        doc = re.sub(r"(?is)<(script|style|noscript|nav|footer|header|aside|form)[^>]*>.*?</\1>", " ", r.text)
        paras = []
        for m in re.finditer(r"(?is)<p[^>]*>(.*?)</p>", doc):
            t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
            if len(t) >= 70 and not JUNK.search(t[:120]):
                paras.append(t)
        text = "\n".join(dict.fromkeys(paras))
        return text[:limit]
    except Exception:
        return ""


def tokens(s):
    s = re.sub(r"[^a-z0-9àèéìòù ]", " ", (s or "").lower())
    stop = {"il", "lo", "la", "i", "gli", "le", "di", "a", "da", "in", "con", "su", "per", "tra", "fra", "e", "che", "un", "una", "del", "della", "dei", "delle", "al", "alla", "the", "of", "to", "and", "in", "on", "for", "a", "an", "is", "as", "at", "by", "with", "its", "è", "non", "più"}
    return {w for w in s.split() if len(w) > 2 and w not in stop}


def jacc(a, b):
    return len(a & b) / max(1, len(a | b))


def h(s):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:16]


def load(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def get(url, reddit=False):
    headers = {"User-Agent": UA if reddit else BROWSER_UA, "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
               "Accept-Language": "it-IT,it;q=0.9,en;q=0.8"}
    for attempt in range(3):
        r = requests.get(url, headers=headers, timeout=25)
        if r.status_code == 429 and attempt < 2:
            time.sleep(8 * (attempt + 1))
            continue
        r.raise_for_status()
        return r


def fetch(src):
    t0 = time.time()
    try:
        r = get(src["url"], reddit="reddit.com" in src["url"])
        fp = feedparser.parse(r.content)
        items = []
        max_age = timedelta(hours=MAX_AGE_H[src["tier"]])
        for i, e in enumerate(fp.entries[:40]):
            tp = e.get("published_parsed") or e.get("updated_parsed")
            dt = datetime(*tp[:6], tzinfo=timezone.utc) if tp else None
            if dt and NOW - dt > max_age:
                continue
            if not dt and i >= 6:
                continue
            title = clean(e.get("title"), 220)
            link = e.get("link", "")
            if not title or not link:
                continue
            name = src["name"]
            if src.get("aggregator"):
                pub = (e.get("source") or {}).get("title") if isinstance(e.get("source"), dict) else None
                if pub:
                    name = pub
                    title = re.sub(r"\s+-\s+" + re.escape(pub) + r"$", "", title)
            items.append({
                "direct": not src.get("aggregator"),
                "src_id": src["id"], "source": name, "tier": src["tier"], "theme_hint": src["theme"],
                "title": title, "summary": clean(e.get("summary") or e.get("description"), 600),
                "link": link, "time": (dt or NOW).isoformat(),
            })
        return src["id"], items, {"ok": True, "items": len(items), "entries": len(fp.entries), "ms": int((time.time() - t0) * 1000)}
    except Exception as ex:
        return src["id"], [], {"ok": False, "error": str(ex)[:200]}


TRUSTED = ["sole 24 ore", "ansa", "corriere", "repubblica", "stampa", "milano finanza", "milanofinanza", "il post", "reuters", "bloomberg", "financial times", "ft.com",
           "wall street journal", "economist", "cnbc", "bbc", "guardian", "new york times", "agenzia", "banca d'italia", "bce", "european central bank", "imf",
           "fmi", "ocse", "oecd", "consob", "esma", "altalex", "fiscoetasse", "fiscal focus", "fiscooggi", "ipsoa", "notariato", "we wealth", "advisoronline",
           "bluerating", "focusrisparmio", "morningstar", "citywire", "step", "campden", "politico", "euronews", "nikkei", "money.it", "informazione fiscale",
           "commercialista telematico", "italia oggi", "italiaoggi", "huffpost", "messaggero", "giornale", "avvenire", "fanpage", "today.it", "sky tg24", "rai",
           "forbes", "fortune", "barron", "marketwatch", "associated press", "ap news", "afp", "dow jones", "investing.com", "teleborsa", "radiocor"]


def trusted(it):
    return any(t in it["source"].lower() for t in TRUSTED)


def score(it, n_src):
    text = (it["title"] + " " + it["summary"]).lower()
    kw = sum(1 for words in KEYWORDS.values() for w in words if w in text)
    age_h = (NOW - datetime.fromisoformat(it["time"])).total_seconds() / 3600
    pen = 0 if it.get("direct") or trusted(it) else 4
    return kw * 2 + TIER_W[it["tier"]] + (n_src - 1) * 3 - age_h / 12 - pen


def guess_theme(it):
    text = (it["title"] + " " + it["summary"]).lower()
    best = max(THEMES, key=lambda t: sum(1 for w in KEYWORDS[t] if w in text))
    return best if any(w in text for w in KEYWORDS[best]) else it["theme_hint"]


def cluster(items):
    groups = []
    for it in sorted(items, key=lambda x: TIER_W[x["tier"]], reverse=True):
        tk = tokens(it["title"])
        for g in groups:
            if jacc(tk, g["tk"]) >= 0.42:
                g["items"].append(it)
                break
        else:
            groups.append({"tk": tk, "items": [it]})
    return groups


AI_LOG = []


def pick_models():
    try:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params={"key": GEMINI_KEY, "pageSize": 200}, timeout=30)
        if r.status_code != 200:
            AI_LOG.append(f"lista modelli: {r.status_code} {r.text[:200]}")
            return MODELS
        names = [m["name"].split("/")[-1] for m in r.json().get("models", []) if "generateContent" in m.get("supportedGenerationMethods", [])]
        flash = [n for n in names if "flash" in n and "image" not in n and "tts" not in n and "live" not in n and "audio" not in n]
        def ver(n):
            m = re.search(r"gemini-([\d.]+)-flash", n)
            return tuple(int(x) for x in m.group(1).split(".")) if m else (0,)
        env = os.environ.get("GEMINI_MODEL", "").strip()
        main = sorted([n for n in names if re.fullmatch(r"gemini-[\d.]+-flash", n)], key=ver, reverse=True)
        lite = sorted([n for n in names if re.fullmatch(r"gemini-[\d.]+-flash-lite", n)], key=ver, reverse=True)
        out = []
        for n in ([env] if env in names else []) + main[:2] + ["gemini-flash-latest"] + lite[:1] + ["gemini-flash-lite-latest"]:
            if n in names and n not in out:
                out.append(n)
        AI_LOG.append("modelli scelti: " + ", ".join(out))
        return out or MODELS
    except Exception as ex:
        AI_LOG.append(f"lista modelli errore: {str(ex)[:150]}")
        return MODELS


def parse_json(txt):
    txt = re.sub(r"^```(json)?|```$", "", txt.strip()).strip()
    a, b = txt.find("{"), txt.rfind("}")
    if a >= 0 and b > a:
        txt = txt[a:b + 1]
    try:
        return json.loads(txt)
    except Exception:
        fixed = re.sub(r",\s*([}\]])", r"\1", txt)
        fixed = fixed.replace("\u201c", '"').replace("\u201d", '"')
        return json.loads(fixed, strict=False)


MODELS_CACHE = []
EXHAUSTED = set()


def gemini(prompt, schema=None, parts=None, extra_cfg=None, timeout=240, max_models=None):
    if not GEMINI_KEY:
        return None
    if not MODELS_CACHE:
        MODELS_CACHE.extend(pick_models())
    for model in [m for m in MODELS_CACHE if m not in EXHAUSTED][:max_models]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        cfg = {"temperature": 0.3, "responseMimeType": "application/json", "maxOutputTokens": 24000}
        if schema:
            cfg["responseSchema"] = schema
        if extra_cfg:
            cfg.update(extra_cfg)
        if "2.5" in model:
            cfg["thinkingConfig"] = {"thinkingBudget": 0}
        parse_fail = 0
        for attempt in range(3):
            try:
                r = requests.post(url, params={"key": GEMINI_KEY}, json={"contents": [{"role": "user", "parts": (parts or []) + [{"text": prompt}]}], "generationConfig": cfg}, timeout=timeout)
                if r.status_code == 400 and "mediaResolution" in cfg and "media" in r.text.lower():
                    cfg.pop("mediaResolution")
                    continue
                if r.status_code == 400 and "thinking" in r.text.lower() and "thinkingConfig" in cfg:
                    cfg.pop("thinkingConfig")
                    continue
                if r.status_code == 400 and "responseSchema" in cfg and ("schema" in r.text.lower() or "response_schema" in r.text.lower()):
                    cfg.pop("responseSchema")
                    continue
                if r.status_code == 429:
                    AI_LOG.append(f"{model}: quota esaurita, passo al modello successivo")
                    EXHAUSTED.add(model)
                    break
                if r.status_code in (500, 503) and attempt < 1:
                    AI_LOG.append(f"{model}: {r.status_code}, riprovo")
                    time.sleep(20)
                    continue
                if r.status_code != 200:
                    AI_LOG.append(f"{model}: {r.status_code} {r.text[:300]}")
                    break
                data = r.json()
                cand = (data.get("candidates") or [{}])[0]
                parts = (cand.get("content") or {}).get("parts") or []
                txt = "".join(pt.get("text", "") for pt in parts if not pt.get("thought"))
                if not txt:
                    AI_LOG.append(f"{model}: risposta vuota, finishReason={cand.get('finishReason')}")
                    break
                try:
                    out = parse_json(txt)
                except Exception as ex:
                    parse_fail += 1
                    AI_LOG.append(f"{model}: JSON non valido ({str(ex)[:80]})")
                    if parse_fail < 2:
                        cfg["temperature"] = 0
                        continue
                    break
                AI_LOG.append(f"AI ok con {model}")
                log(AI_LOG[-1])
                return out
            except Exception as ex:
                AI_LOG.append(f"{model}: errore {str(ex)[:200]}")
                break
    for l in AI_LOG:
        log(l)
    return None


S_STR = {"type": "STRING"}
SCHEMA_NEWS = {"type": "OBJECT", "properties": {
    "posts": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "idx": {"type": "INTEGER"}, "theme": S_STR, "big": S_STR, "kick": S_STR, "title": S_STR, "punti": {"type": "ARRAY", "items": S_STR},
        "sunto": S_STR, "concetto": {"type": "OBJECT", "properties": {"termine": S_STR, "spiegazione": S_STR}}, "impatto": S_STR},
        "required": ["idx", "theme", "big", "kick", "title", "punti", "sunto"]}},
    "quiz": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"domanda": S_STR, "opzioni": {"type": "ARRAY", "items": S_STR},
                                                                       "corretta": {"type": "INTEGER"}, "spiegazione": S_STR},
                                       "required": ["domanda", "opzioni", "corretta", "spiegazione"]}},
    "pillola": {"type": "OBJECT", "properties": {"titolo": S_STR, "testo": S_STR, "termine": S_STR}}},
    "required": ["posts"]}
SCHEMA_CRESCI = {"type": "OBJECT", "properties": {"scelti": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
    "idx": {"type": "INTEGER"}, "titolo": S_STR, "idea": S_STR, "sunto": S_STR, "livello": S_STR},
    "required": ["idx", "titolo", "idea", "sunto", "livello"]}}}, "required": ["scelti"]}
SCHEMA_VIDEO = {"type": "OBJECT", "properties": {"idea": S_STR, "sunto": S_STR}, "required": ["idea", "sunto"]}


EDITOR = """Sei il caporedattore di "Pulse", un feed personale per un family office manager italiano esperto (trust, successioni, fiscalità patrimoniale, mercati, macroeconomia).
Ricevi notizie appena uscite. Ogni notizia ha: idx, fonti (quante testate diverse la riportano), affidabilità (ufficiale, testata, esperto, community), titolo, sommario e, quando disponibile, "testo" (estratto dell'articolo).

COMPITO
1. Scegli al massimo {n} notizie davvero interessanti e utili. Priorità: decisioni di banche centrali e dati macro, mosse di mercato rilevanti (non il rumore quotidiano), novità fiscali, legali e normative italiane ed europee, temi di patrimonio, successioni, trust, family business, grandi tendenze mondiali. Scarta: cronaca, gossip, singole aziende senza impatto generale, clickbait, pubblicità, doppioni. A parità di interesse preferisci le notizie con "testo", perché permettono un sunto completo.
2. Le voci "esperto" sono analisi e opinioni di società finanziarie, centri studi ed economisti: scegline 2 o 3 tra le più utili e attribuiscile sempre all'autore ("Secondo BlackRock...", "Per Lavoce.info...").
3. Le notizie "community" (Reddit) sono segnali, non fonti: al massimo 1, mai presentate come fatti verificati.

PER OGNI NOTIZIA SCELTA, in ITALIANO:
- "big": il dato chiave (max 10 caratteri) preso dal testo, per esempio "2,25%", "+3,1%", "1 mld €"; se non c'è un numero, una parola chiave breve.
- "kick": etichetta del dato (max 40 car.), per esempio "Tasso sui depositi".
- "title": titolo chiaro (max 90 car.).
- "punti": 3 fatti chiave della notizia, concreti e specifici (chi, cosa, quanto, quando), max 95 caratteri ciascuno. Vanno sull'immagine del post.
- "sunto": il riassunto completo della notizia, così il lettore NON deve aprire la fonte. 2 o 3 paragrafi separati da una riga vuota, in totale 700-1200 caratteri se c'è il "testo", 300-500 se c'è solo il sommario. Racconta i fatti, i numeri, il contesto, le posizioni delle parti e le conseguenze annunciate. Scrivi con parole tue, senza copiare frasi intere.
- "concetto": un termine tecnico citato nella notizia spiegato in 2 frasi (formativo, corretto in generale).
- "impatto": "alto", "medio" o "basso".

REGOLE DI AFFIDABILITÀ (fondamentali)
- Usa SOLO i fatti presenti in titolo, sommario e testo. Non aggiungere numeri, date, nomi o dettagli che non ci sono.
- Se le informazioni sono poche, il sunto è più breve: mai riempire con frasi generiche o inventate.
- Niente commenti su "perché ti interessa": solo il contenuto.

{extra}
Rispondi SOLO con JSON valido nel formato indicato dallo schema: {{"posts":[{{"idx":0,"theme":"macro|mercati|fisco|legale|patrimonio|mondo","big":"","kick":"","title":"","punti":["","",""],"sunto":"","concetto":{{"termine":"","spiegazione":""}},"impatto":""}}]{extra_schema}}}

NOTIZIE
{items}
"""

EXTRA_DAILY = """INOLTRE, perché oggi non ci sono ancora contenuti formativi:
- "quiz": 3 domande a scelta multipla (3 opzioni brevi, max 90 caratteri, una corretta) di livello AVANZATO per un professionista del settore (trust, successioni, fiscalità patrimoniale, macroeconomia, mercati): niente definizioni banali, meglio casi pratici e distinzioni tecniche. Devono essere fatti certi e stabili (regole consolidate, definizioni), non notizie del giorno. In caso di dubbio su una cifra, scegli un'altra domanda.
- "pillola": una mini lezione (max 450 caratteri) di livello avanzato su un concetto tecnico collegato ai temi del giorno, corretta e stabile nel tempo.
"""
EXTRA_SCHEMA = ',"quiz":[{"domanda":"","opzioni":["","",""],"corretta":0,"spiegazione":"max 220 car."}],"pillola":{"titolo":"","testo":"","termine":""}'


def num_from(text):
    m = re.search(r"[+-]?\d+(?:[.,]\d+)?\s?(?:%|mld|miliardi|mln|milioni|bn|bp|punti base)", text, re.I)
    return m.group(0)[:10] if m else None


def market_data():
    syms = [("FTSE MIB", "FTSEMIB.MI"), ("Euro Stoxx 50", "^STOXX50E"), ("S&P 500", "^GSPC"), ("Nasdaq", "^IXIC"),
            ("EUR/USD", "EURUSD=X"), ("Oro $/oz", "GC=F"), ("Petrolio Brent", "BZ=F"), ("Bitcoin $", "BTC-USD"), ("T-Note 10a", "^TNX")]
    out = []
    for name, s in syms:
        try:
            r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}", params={"range": "5d", "interval": "1d"},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            res = r.json()["chart"]["result"][0]
            closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
            price = res["meta"].get("regularMarketPrice") or closes[-1]
            prev = res["meta"].get("chartPreviousClose") if len(closes) < 2 else closes[-2]
            if price == closes[-1] and len(closes) >= 2:
                prev = closes[-2]
            ch = (price / prev - 1) * 100 if prev else None
            out.append({"n": name, "v": round(price, 4 if s == "EURUSD=X" else 2), "ch": round(ch, 2) if ch is not None else None})
        except Exception as ex:
            log(f"mercati {s}: {str(ex)[:120]}")
    return out



# ---------------------------------------------------------------- CRESCI
CREATORS_FILE = ROOT / "creators.json"
CRESCI_KEEP_DAYS = 14
CRESCI_MAX = 220
CRESCI_PER_RUN = int(os.environ.get("PULSE_CRESCI_PER_RUN", "10"))
CRESCI_LOG = []


def resolve_feed(c, cache):
    key = c.get("yt") or c.get("podcast") or c.get("rss")
    if c.get("rss"):
        return c["rss"], None
    hit = cache.get(key)
    if hit and hit.get("feed"):
        return hit["feed"], None
    try:
        if c.get("yt"):
            r = requests.get("https://www.youtube.com/" + c["yt"], headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.8"},
                             cookies={"CONSENT": "YES+cb", "SOCS": "CAI"}, timeout=25)
            m = (re.search(r'"externalId":"(UC[\w-]{22})"', r.text) or re.search(r'youtube\.com/channel/(UC[\w-]{22})', r.text)
                 or re.search(r'"channelId":"(UC[\w-]{22})"', r.text))
            if not m:
                q = c.get("cerca") or c["nome"]
                r2 = requests.get("https://www.youtube.com/results", params={"search_query": q, "sp": "EgIQAg%3D%3D"}, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.8"},
                                  cookies={"CONSENT": "YES+cb", "SOCS": "CAI"}, timeout=25)
                m2 = re.search(r'"channelRenderer":\{"channelId":"(UC[\w-]{22})","title":\{"simpleText":"([^"]+)"', r2.text)
                if not m2 or not (tokens(m2.group(2)) & tokens(c["nome"])):
                    return None, f"canale non trovato ({r.status_code})"
                m = m2
            feed_url = "https://www.youtube.com/feeds/videos.xml?channel_id=" + m.group(1)
        else:
            res = []
            for term in [c["podcast"], c.get("cerca") or c["nome"]]:
                r = requests.get("https://itunes.apple.com/search", params={"term": term, "media": "podcast", "entity": "podcast", "limit": 8}, timeout=25)
                res = [x for x in r.json().get("results", []) if x.get("feedUrl")]
                if res:
                    break
            want = c["podcast"].lower()
            best = next((x for x in res if x.get("collectionName", "").lower() == want), None) or \
                next((x for x in res if want in x.get("collectionName", "").lower()), None) or (res[0] if res else None)
            if not best:
                return None, "podcast non trovato"
            feed_url = best["feedUrl"]
        cache[key] = {"feed": feed_url, "t": NOW.timestamp()}
        return feed_url, None
    except Exception as ex:
        return None, str(ex)[:120]


def parse_dur(v):
    if not v:
        return None
    try:
        parts = [int(float(x)) for x in str(v).split(":")]
        sec = parts[0] if len(parts) == 1 else (parts[-3] * 3600 if len(parts) == 3 else 0) + parts[-2] * 60 + parts[-1]
        return f"{max(1, round(sec / 60))} min" if sec else None
    except Exception:
        return None


SHORTS_FOUND = []
SHORTS_KEEP_DAYS = 14
SHORTS_MAX = 150


def fetch_creator(args):
    c, cache = args
    url, err = resolve_feed(c, cache)
    name = c["nome"]
    if not url:
        return name, [], {"ok": False, "error": err}
    try:
        r = get(url)
        fp = feedparser.parse(r.content)
        out = []
        nshort = 0
        for e in fp.entries[:15]:
            link = e.get("link", "")
            tp = e.get("published_parsed") or e.get("updated_parsed")
            dt = datetime(*tp[:6], tzinfo=timezone.utc) if tp else None
            if "/shorts/" in link:
                vid = e.get("yt_videoid")
                if vid and dt and NOW - dt <= timedelta(days=SHORTS_KEEP_DAYS) and nshort < 3:
                    SHORTS_FOUND.append({"id": "y" + vid, "vid": vid, "creator": name, "cat": c["cat"], "lingua": c.get("lingua", "en"),
                                         "title": clean(e.get("title"), 160), "time": dt.isoformat()})
                    nshort += 1
                continue
            if len(out) >= 2:
                continue
            if not dt or NOW - dt > timedelta(days=21):
                continue
            kind = "video" if c.get("yt") else ("podcast" if c.get("podcast") else "articolo")
            audio = None
            if kind == "podcast":
                for enc in e.get("enclosures", []) or []:
                    if "audio" in (enc.get("type") or "") or (enc.get("href") or "").split("?")[0].endswith(".mp3"):
                        audio = enc.get("href")
                        break
            vid = e.get("yt_videoid")
            thumb = None
            if vid:
                thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            elif e.get("image") and isinstance(e.get("image"), dict):
                thumb = e["image"].get("href")
            desc = clean(e.get("summary") or e.get("description") or (e.get("media_description") or ""), 1500)
            out.append({"creator": name, "cat": c["cat"], "lingua": c.get("lingua", "en"), "kind": kind, "title": clean(e.get("title"), 200),
                        "desc": desc, "url": link, "vid": vid, "audio": audio, "thumb": thumb, "durata": parse_dur(e.get("itunes_duration")),
                        "time": dt.isoformat()})
        return name, out, {"ok": True, "items": len(out), "shorts": nshort}
    except Exception as ex:
        return name, [], {"ok": False, "error": str(ex)[:120]}


CRESCI_PROMPT = """Sei il curatore di "Cresci", la sezione di crescita personale e professionale di un'app per un family office manager italiano esperto.
Ricevi contenuti appena pubblicati da creator selezionati (video, podcast, articoli) con titolo e descrizione.

COMPITO
1. Scegli al massimo {n} contenuti ad ALTO VALORE: che insegnano qualcosa di concreto e duraturo su finanza, patrimonio, asset allocation, psicologia e decisioni, marketing, leadership, negoziazione, produttività, AI, geopolitica.
2. SCARTA: promozioni e sponsor, annunci, trailer, Q&A generici, motivazione vuota, reaction, gossip, clickbait senza sostanza, cronaca spicciola, contenuti per principianti assoluti.
3. Meglio pochi e ottimi che tanti e mediocri: se nessuno vale, restituisci una lista vuota.

PER OGNI CONTENUTO SCELTO, in ITALIANO:
- "titolo": titolo tradotto e reso chiaro (max 90 car.)
- "idea": la tesi centrale in una frase (max 120 car.)
- "sunto": di cosa parla nel dettaglio, ricavato da titolo e descrizione (argomenti trattati, tesi, ospiti, dati citati): 300-700 caratteri, in paragrafi separati da una riga vuota. Non inventare contenuti che non emergono dalla descrizione.
- "livello": "base", "intermedio" o "avanzato"

Rispondi SOLO con JSON: {{"scelti":[{{"idx":0,"titolo":"","idea":"","sunto":"","livello":""}}]}}

CONTENUTI
{items}
"""

VIDEO_PROMPT = """Guarda e ascolta questo video di "{creator}" intitolato "{titolo}".
Scrivi in ITALIANO il sunto completo di ciò che viene DETTO nel video, così chi legge conosce il contenuto senza guardarlo:
- "idea": la tesi centrale in una frase (max 120 caratteri).
- "sunto": 4-6 paragrafi separati da una riga vuota, 1200-2000 caratteri in totale. Segui l'ordine del video: argomenti, ragionamenti, dati e numeri citati, esempi, conclusioni e consigli pratici. Attribuisci le opinioni a chi parla. Niente frasi generiche, niente "in questo video si parla di": vai dritto ai contenuti.
Rispondi solo con JSON: {{"idea":"","sunto":""}}
"""
VIDEO_PER_RUN = int(os.environ.get("PULSE_VIDEO_PER_RUN", "2"))
VIDEO_PER_DAY = int(os.environ.get("PULSE_VIDEO_PER_DAY", "24"))


def video_summaries(items, cache):
    day = NOW.date().isoformat()
    used = cache.get("__video__", {}).get(day, 0)
    done = 0
    t0 = time.time()
    for x in items:
        if done >= VIDEO_PER_RUN or used >= VIDEO_PER_DAY or time.time() - t0 > 480:
            break
        if not x.get("vid") or x.get("fonte_sunto") == "video" or x.get("video_try", 0) >= 2:
            continue
        x["video_try"] = x.get("video_try", 0) + 1
        used += 1
        out = gemini(VIDEO_PROMPT.format(creator=x["creator"], titolo=x.get("orig") or x["titolo"]), SCHEMA_VIDEO,
                     parts=[{"fileData": {"fileUri": "https://www.youtube.com/watch?v=" + x["vid"]}}],
                     extra_cfg={"mediaResolution": "MEDIA_RESOLUTION_LOW"}, timeout=240, max_models=2)
        if out and out.get("sunto") and len(out["sunto"]) > 300:
            x["sunto"] = clean_par(out["sunto"], 2600)
            x["idea"] = clean(out.get("idea"), 160) or x.get("idea")
            x["fonte_sunto"] = "video"
            done += 1
            CRESCI_LOG.append(f"sunto video ok: {x['creator']} - {x['titolo'][:50]}")
        else:
            CRESCI_LOG.append(f"sunto video non riuscito: {x['creator']} - {x['titolo'][:50]}")
    cache["__video__"] = {day: used}


def run_cresci(feed, seen, cache):
    try:
        cfg = json.loads(CREATORS_FILE.read_text(encoding="utf-8"))
    except Exception as ex:
        CRESCI_LOG.append(f"creators.json non leggibile: {ex}")
        return {}
    feed["cresci_cat"] = cfg.get("categorie", {})
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(fetch_creator, [(c, cache) for c in cfg.get("creator", [])]))
    status = {name: st for name, _, st in res}
    old_s = {x["id"]: x for x in feed.get("shorts", []) if datetime.fromisoformat(x["time"]) > NOW - timedelta(days=SHORTS_KEEP_DAYS)}
    for x in SHORTS_FOUND:
        old_s.setdefault(x["id"], x)
    feed["shorts"] = sorted(old_s.values(), key=lambda x: x["time"], reverse=True)[:SHORTS_MAX]
    CRESCI_LOG.append(f"shorts: {len(feed['shorts'])}")
    items = [it for _, its, _ in res for it in its if "c" + h(it["url"]) not in seen]
    items.sort(key=lambda x: x["time"], reverse=True)
    cand = items[:40]
    CRESCI_LOG.append(f"creator ok {sum(1 for s in status.values() if s['ok'])}/{len(status)}, contenuti nuovi {len(items)}")
    new = []
    if cand and GEMINI_KEY:
        lines = [json.dumps({"idx": i, "tipo": it["kind"], "creator": it["creator"], "lingua": it["lingua"], "titolo": it["title"], "descrizione": it["desc"][:1200]}, ensure_ascii=False)
                 for i, it in enumerate(cand)]
        ai = gemini(CRESCI_PROMPT.format(n=CRESCI_PER_RUN, items="\n".join(lines)), SCHEMA_CRESCI)
        if ai is None:
            CRESCI_LOG.append("AI non disponibile, riprovo al prossimo giro")
            return status
        for sel in (ai.get("scelti") or [])[:CRESCI_PER_RUN]:
            try:
                it = cand[int(sel["idx"])]
            except Exception:
                continue
            new.append({"id": "c" + h(it["url"]), "cat": it["cat"], "kind": it["kind"], "creator": it["creator"], "lingua": it["lingua"],
                        "url": it["url"], "vid": it["vid"], "audio": it["audio"], "thumb": it["thumb"], "durata": it["durata"], "time": it["time"],
                        "titolo": clean(sel.get("titolo"), 120) or it["title"], "orig": it["title"], "idea": clean(sel.get("idea"), 160),
                        "sunto": clean_par(sel.get("sunto"), 1200), "fonte_sunto": "descrizione",
                        "livello": sel.get("livello") if sel.get("livello") in ("base", "intermedio", "avanzato") else "intermedio"})
    for it in cand:
        seen["c" + h(it["url"])] = NOW.timestamp()
    keep_from = NOW - timedelta(days=CRESCI_KEEP_DAYS)
    ids = {x["id"] for x in new}
    old = [x for x in feed.get("cresci", []) if x["id"] not in ids and datetime.fromisoformat(x["time"]) > keep_from]
    allc = sorted(new + old, key=lambda x: x["time"], reverse=True)[:CRESCI_MAX]
    try:
        video_summaries(allc, cache)
    except Exception as ex:
        CRESCI_LOG.append(f"errore sunti video: {str(ex)[:150]}")
    feed["cresci"] = allc
    CRESCI_LOG.append(f"cresci: {len(new)} nuovi, {len(allc)} totali")
    log(CRESCI_LOG[-1])
    return status


# ---------------------------------------------------------------- SCORRI
BOOKS_FILE = ROOT / "books.json"
SCORRI_MAX = 1000
SCORRI_PER_DAY = int(os.environ.get("PULSE_SCORRI_PER_DAY", "150"))
SCORRI_NO_REPEAT_DAYS = 45
SCORRI_LOG = []
SCHEMA_SCORRI = {"type": "OBJECT", "properties": {"cards": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
    "libro": S_STR, "tipo": S_STR, "riferimento": S_STR, "titolo": S_STR, "testo": S_STR, "citazione": S_STR,
    "passi": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"t": S_STR, "d": S_STR}}}},
    "required": ["libro", "tipo", "titolo", "testo"]}}}, "required": ["cards"]}

SCORRI_PROMPT = """Crei le card di "Scorri", una sezione da scorrere al posto dei social, per un professionista italiano colto ed esigente (family office, patrimoni, investimenti) che vuole crescere.
Libri di questo giro:
{libri}

Crea {n} card NUOVE, distribuite tra questi libri, variando i tipi. Ogni card deve essere SOSTANZIOSA: chi la legge deve imparare davvero qualcosa del libro, come se avesse letto il capitolo.

TIPI
- "idea": un principio, una legge o una tesi centrale del libro. "testo" in 2-3 paragrafi separati da una riga vuota, 650-1000 caratteri: (1) cosa sostiene esattamente l'autore e con quale ragionamento o esempio del libro; (2) come si applica oggi, con un esempio concreto (lavoro, trattative, famiglie, investimenti, leadership).
- "schema": un framework o processo del libro in 3-5 passi; "passi" con "t" (titolo breve) e "d" (spiegazione 100-170 caratteri). "testo" introduttivo 200-350 caratteri su a cosa serve e da dove viene nel libro.
- "bias": un errore di ragionamento trattato nel libro: definizione, esempio del libro o reale, come difendersi. 550-850 caratteri in 2 paragrafi.
- "modello": un modello mentale del libro, come funziona e come applicarlo a una decisione concreta. 550-850 caratteri in 2 paragrafi.
- "domanda": una domanda di riflessione potente ispirata al libro; "testo" 250-400 caratteri con il contesto dell'idea da cui nasce.
- "citazione": SOLO per i libri segnati [libero da diritti]. In "citazione" una frase che compare davvero nell'opera, in italiano; in "testo" 300-500 caratteri su cosa significa e come usarla oggi. Se non sei sicuro dell'esattezza, fai invece una card "idea".

"riferimento": dove si trova nel libro, se lo sai con certezza (per esempio "Legge 4", "Capitolo 3", "Lettera 1", "Abitudine 2"); altrimenti stringa vuota.

REGOLE
- Per i libri moderni NON riportare frasi o passaggi del libro: spiega i concetti con parole tue. Nessuna citazione testuale.
- Solo idee che il libro contiene davvero e che conosci con certezza. Se di un libro sai poco, dedica le card agli altri libri dell'elenco: meglio meno card ma giuste.
- Niente banalità, niente frasi motivazionali generiche, niente "in questo libro l'autore parla di".
- "titolo": forte e specifico, max 70 caratteri (per esempio "Legge 4: dì sempre meno del necessario", "La perdita pesa il doppio del guadagno").
- "libro": il titolo esatto come scritto nell'elenco.
- Non ripetere le card già fatte, elencate sotto ogni libro.
- Italiano corretto con TUTTI gli accenti (à, è, é, ì, ò, ù): "capacità", "volatilità", "più", "perché".

Rispondi solo con JSON: {{"cards":[{{"libro":"","tipo":"idea|schema|bias|modello|domanda|citazione","riferimento":"","titolo":"","testo":"","citazione":"","passi":[{{"t":"","d":""}}]}}]}}
"""


def run_scorri(feed, cache):
    import random
    try:
        books = json.loads(BOOKS_FILE.read_text(encoding="utf-8"))["libri"]
    except Exception as ex:
        SCORRI_LOG.append(f"books.json non leggibile: {ex}")
        return
    cards = feed.get("scorri", [])
    if not GEMINI_KEY:
        return
    reg = cache.setdefault("__scorri__", {})
    day = NOW.date().isoformat()
    if reg.get("day") != day:
        reg["day"], reg["n"] = day, 0
    titles = reg.setdefault("titles", {})
    limit_ts = (NOW - timedelta(days=SCORRI_NO_REPEAT_DAYS)).timestamp()
    for k in list(titles):
        titles[k] = [x for x in titles[k] if x[1] > limit_ts][-60:]
    count = {k: len(v) for k, v in titles.items()}
    if reg["n"] >= SCORRI_PER_DAY:
        SCORRI_LOG.append(f"scorri: obiettivo giornaliero raggiunto ({reg['n']})")
        return
    calls = 3 if len(cards) < 150 else (2 if reg["n"] < SCORRI_PER_DAY / 2 else 1)
    byname = {b["titolo"]: b for b in books}
    for _ in range(calls):
        pool = sorted(books, key=lambda b: (count.get(b["titolo"], 0), random.random()))[:12]
        pick = random.sample(pool, 5)
        desc = []
        for b in pick:
            done = [x[0] for x in titles.get(b["titolo"], [])][-40:]
            desc.append(f'- "{b["titolo"]}" di {b["autore"]}' + (" [libero da diritti]" if b.get("pd") else "")
                        + (("\n  già fatte: " + " | ".join(done)) if done else ""))
        out = gemini(SCORRI_PROMPT.format(libri="\n".join(desc), n=8), SCHEMA_SCORRI, timeout=200, max_models=4)
        if not out:
            SCORRI_LOG.append("AI non disponibile per Scorri")
            break
        added = 0
        have = {c["id"] for c in cards}
        for c in out.get("cards", []):
            b = byname.get(c.get("libro")) or next((x for x in pick if x["titolo"].lower() in str(c.get("libro", "")).lower()), None)
            if not b:
                continue
            tipo = c.get("tipo") if c.get("tipo") in ("idea", "schema", "bias", "modello", "domanda", "citazione") else "idea"
            cit = clean(c.get("citazione"), 400)
            if tipo == "citazione" and (not b.get("pd") or not cit):
                tipo, cit = "idea", ""
            if tipo != "citazione":
                cit = ""
            passi = [{"t": clean(x.get("t"), 60), "d": clean(x.get("d"), 220)} for x in (c.get("passi") or [])[:5] if isinstance(x, dict) and x.get("t")]
            if tipo == "schema" and len(passi) < 3:
                tipo, passi = "idea", []
            titolo = clean(c.get("titolo"), 90)
            cid = "s" + h(b["titolo"] + titolo.lower())
            if not titolo or cid in have:
                continue
            cards.append({"id": cid, "tipo": tipo, "libro": b["titolo"], "autore": b["autore"], "tema": b.get("tema", "crescita"),
                          "rif": clean(c.get("riferimento"), 40), "titolo": titolo, "testo": clean_par(c.get("testo"), 1400), "citazione": cit, "passi": passi if tipo == "schema" else [],
                          "time": NOW.isoformat()})
            have.add(cid)
            count[b["titolo"]] = count.get(b["titolo"], 0) + 1
            titles.setdefault(b["titolo"], []).append([titolo, NOW.timestamp()])
            added += 1
        reg["n"] += added
        SCORRI_LOG.append(f"scorri: +{added} card (oggi {reg['n']})")
    feed["scorri"] = cards[-SCORRI_MAX:]
    SCORRI_LOG.append(f"scorri totale: {len(feed['scorri'])}")
    log(SCORRI_LOG[-1])


def main():
    DATA.mkdir(exist_ok=True)
    feed = load(FEED, {"posts": [], "quiz": [], "pillole": []})
    seen = load(SEEN, {})
    ccache = seen.pop("__creators__", {}) if isinstance(seen.get("__creators__"), dict) else {}
    cutoff = (NOW - timedelta(days=7)).timestamp()
    seen = {k: v for k, v in seen.items() if v > cutoff}

    slow = [x for x in SOURCES if "news.google.com" in x["url"] or "reddit.com" in x["url"]]
    fast = [x for x in SOURCES if x not in slow]
    with ThreadPoolExecutor(max_workers=10) as ex:
        results = list(ex.map(fetch, fast))
    for x in slow:
        results.append(fetch(x))
        time.sleep(2.5)
    status = {sid: st for sid, _, st in results}
    items = [it for _, its, _ in results for it in its]
    ok = sum(1 for s in status.values() if s["ok"])
    log(f"fonti ok {ok}/{len(SOURCES)}, notizie lette {len(items)}")

    old_tokens = [tokens(p.get("orig_title", p["title"])) for p in feed["posts"]]
    fresh = [it for it in items if h(it["link"]) not in seen]
    groups = []
    for g in cluster(fresh):
        if any(jacc(g["tk"], ot) >= 0.5 for ot in old_tokens):
            for it in g["items"]:
                seen[h(it["link"])] = NOW.timestamp()
            continue
        srcs = sorted({it["source"] for it in g["items"] if it["tier"] != "community"})
        lead = g["items"][0]
        groups.append({"lead": lead, "items": g["items"], "sources": srcs, "score": score(lead, max(1, len(srcs)))})
    groups.sort(key=lambda g: g["score"], reverse=True)
    news = [g for g in groups if g["lead"]["tier"] in ("ufficiale", "testata")][:50]
    expert = [g for g in groups if g["lead"]["tier"] == "esperto"][:16]
    comm = [g for g in groups if g["lead"]["tier"] == "community"][:6]
    cand = news + expert + comm
    log(f"candidate nuove {len(cand)}")

    today = NOW.astimezone(timezone(timedelta(hours=1))).date().isoformat()
    need_daily = not any(q.get("day") == today for q in feed.get("quiz", []))

    new_posts, ai = [], None
    if cand and GEMINI_KEY:
        def best_text(g):
            for it in g["items"][:3]:
                t = article_text(it["link"])
                if len(t) > 400:
                    return t
            return ""
        top = cand[:22]
        with ThreadPoolExecutor(max_workers=10) as ex:
            texts = list(ex.map(best_text, top))
        log(f"testi completi scaricati: {sum(1 for t in texts if t)}/{len(top)}")
        lines = []
        for i, g in enumerate(cand):
            l = g["lead"]
            row = {"idx": i, "fonti": max(1, len(g["sources"])), "affidabilita": l["tier"], "fonte": l["source"],
                   "titolo": l["title"], "sommario": l["summary"][:450]}
            if i < len(texts) and texts[i]:
                row["testo"] = texts[i][:1800]
            lines.append(json.dumps(row, ensure_ascii=False))
        prompt = EDITOR.format(n=NEW_PER_RUN, items="\n".join(lines),
                               extra=EXTRA_DAILY if need_daily else "", extra_schema=EXTRA_SCHEMA if need_daily else "")
        ai = gemini(prompt, SCHEMA_NEWS, timeout=200)

    if ai and isinstance(ai.get("posts"), list):
        for p in ai["posts"][:NEW_PER_RUN]:
            try:
                g = cand[int(p["idx"])]
            except Exception:
                continue
            l = g["lead"]
            theme = p.get("theme") if p.get("theme") in THEMES else guess_theme(l)
            new_posts.append({
                "id": h(l["link"]), "t": theme, "time": l["time"], "tier": l["tier"],
                "src": l["source"], "url": l["link"], "conferme": g["sources"][:6],
                "links": [{"s": it["source"], "u": it["link"]} for it in g["items"][:5]],
                "big": clean(p.get("big"), 12) or l["source"][:10], "kick": clean(p.get("kick"), 50),
                "title": clean(p.get("title"), 110) or l["title"],
                "punti": [clean(x, 120) for x in (p.get("punti") or [])[:3] if x],
                "sunto": clean_par(p.get("sunto"), 1600),
                "cosa": clean(clean_par(p.get("sunto"), 1600).split("\n\n")[0], 400), "perche": "",
                "concetto": {"termine": clean((p.get("concetto") or {}).get("termine"), 50), "spiegazione": clean((p.get("concetto") or {}).get("spiegazione"), 300)},
                "impatto": p.get("impatto") if p.get("impatto") in ("alto", "medio", "basso") else "medio",
                "cap": "", "orig_title": l["title"], "ai": True,
            })
        if need_daily and ai.get("quiz"):
            for q in ai["quiz"][:3]:
                if isinstance(q.get("opzioni"), list) and len(q["opzioni"]) >= 2 and isinstance(q.get("corretta"), int) and 0 <= q["corretta"] < len(q["opzioni"]):
                    feed.setdefault("quiz", []).append({"id": "q" + h(q.get("domanda", "") + today), "day": today, "domanda": clean(q.get("domanda"), 200),
                                                        "opzioni": [clean(o, 160) for o in q["opzioni"][:4]], "corretta": q["corretta"], "spiegazione": clean(q.get("spiegazione"), 260)})
        if need_daily and isinstance(ai.get("pillola"), dict) and ai["pillola"].get("testo"):
            pl = ai["pillola"]
            feed.setdefault("pillole", []).append({"id": "p" + h(today), "day": today, "titolo": clean(pl.get("titolo"), 90), "testo": clean(pl.get("testo"), 520), "termine": clean(pl.get("termine"), 40)})
    elif cand and (not GEMINI_KEY or not any(p.get("ai") for p in feed["posts"])):
        log("modalità semplice (senza AI)")
        picks = [g for g in cand if g["lead"]["tier"] != "community" and (g["lead"].get("direct") or trusted(g["lead"]))][:NEW_PER_RUN]
        for g in picks:
            l = g["lead"]
            new_posts.append({
                "id": h(l["link"]), "t": guess_theme(l), "time": l["time"], "tier": l["tier"], "src": l["source"], "url": l["link"],
                "conferme": g["sources"][:6], "links": [{"s": it["source"], "u": it["link"]} for it in g["items"][:5]],
                "big": num_from(l["title"] + " " + l["summary"]) or THEME_WORD[guess_theme(l)], "kick": l["source"], "title": l["title"],
                "cosa": l["summary"][:320], "perche": "", "concetto": {"termine": "", "spiegazione": ""}, "impatto": "medio",
                "cap": "", "orig_title": l["title"], "ai": False,
            })

    if new_posts or not GEMINI_KEY:
        for g in cand:
            for it in g["items"]:
                seen[h(it["link"])] = NOW.timestamp()
    elif cand:
        log("AI non disponibile: le notizie restano in coda per il prossimo giro")

    keep_from = NOW - timedelta(days=KEEP_DAYS)
    ids = {p["id"] for p in new_posts}
    ai_ok = any(p.get("ai") for p in new_posts)
    posts = new_posts + [p for p in feed["posts"] if p["id"] not in ids and datetime.fromisoformat(p["time"]) > keep_from and (p.get("ai") or not ai_ok)]
    posts.sort(key=lambda p: p["time"], reverse=True)
    feed["posts"] = posts[:MAX_POSTS]
    feed["quiz"] = feed.get("quiz", [])[-30:]
    feed["pillole"] = feed.get("pillole", [])[-14:]
    try:
        cstatus = run_cresci(feed, seen, ccache)
    except Exception as ex:
        cstatus = {}
        CRESCI_LOG.append(f"errore cresci: {str(ex)[:200]}")
    try:
        run_scorri(feed, ccache)
    except Exception as ex:
        SCORRI_LOG.append(f"errore scorri: {str(ex)[:200]}")
    m = market_data()
    if m:
        feed["mercati"] = m
    feed["updated"] = NOW.isoformat()
    feed["fonti_attive"] = ok
    feed["fonti_totali"] = len(SOURCES)
    feed["ai"] = bool(GEMINI_KEY)
    feed["ai_log"] = AI_LOG[-8:]

    FEED.write_text(json.dumps(feed, ensure_ascii=False, indent=1), encoding="utf-8")
    seen["__creators__"] = ccache
    SEEN.write_text(json.dumps(seen), encoding="utf-8")
    STATUS.write_text(json.dumps({"updated": NOW.isoformat(), "ai_log": AI_LOG, "cresci_log": CRESCI_LOG, "scorri_log": SCORRI_LOG, "creators": cstatus, "sources": status}, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"nuovi post {len(new_posts)}, totale {len(feed['posts'])}")


if __name__ == "__main__":
    sys.exit(main())
