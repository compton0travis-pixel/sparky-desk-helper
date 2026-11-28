"""Read text out of txt-like files, PDFs and .docx (stdlib + pypdf), pick relevant passages, guess a title,
and classify a document into a topic folder by keywords. Pure functions; no model needed."""
import os
import re
import zipfile

from .media import OpError

TEXT_EXT = {"txt", "md", "csv", "log", "json", "ini", "cfg", "rtf", "xml", "html", "htm", "yaml", "yml", "tsv"}
DOC_READ_EXT = TEXT_EXT | {"pdf", "docx"}
MAX_BYTES = 3_000_000


def ext(p):
    return os.path.splitext(p)[1].lower().lstrip(".")


def readable(p):
    return ext(p) in DOC_READ_EXT


def _pdf(path, max_pages):
    try:
        import pypdf
    except ImportError:
        raise OpError("Reading PDFs needs the 'pypdf' package. Run Run.bat once while online.")
    try:
        r = pypdf.PdfReader(path)
        if r.is_encrypted:
            try:
                r.decrypt("")
            except Exception:
                raise OpError("That PDF is password protected.")
        n = len(r.pages)
        txt = []
        for i in range(min(n, max_pages)):
            try:
                txt.append(r.pages[i].extract_text() or "")
            except Exception:
                pass
        title = ""
        try:
            title = (r.metadata.title or "") if r.metadata else ""
        except Exception:
            pass
        return "\n".join(txt), {"pages": n, "title": title}
    except OpError:
        raise
    except Exception as e:
        raise OpError(f"Couldn't read that PDF ({type(e).__name__}).")


def _docx(path):
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
    except Exception:
        raise OpError("Couldn't open that Word file (is it a real .docx?).")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    import html
    return html.unescape(xml), {}


def extract(path, max_pages=40, max_chars=60000):
    """-> (text, meta). Raises OpError if unreadable/unsupported."""
    e = ext(path)
    if e not in DOC_READ_EXT:
        raise OpError(f"I can read PDF, Word (.docx) and text files, not .{e or 'this type'}.")
    if os.path.getsize(path) > 200_000_000:
        raise OpError("That file is too big to read here.")
    if e == "pdf":
        t, meta = _pdf(path, max_pages)
    elif e == "docx":
        t, meta = _docx(path)
    else:
        with open(path, "rb") as f:
            raw = f.read(MAX_BYTES)
        t = raw.decode("utf-8", "ignore") if b"\x00" not in raw[:2000] else ""
        if e in ("html", "htm", "xml"):
            t = re.sub(r"<[^>]+>", " ", t)
        meta = {}
    t = re.sub(r"[ \t]+", " ", t).replace("\r", "")
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t[:max_chars], meta


_STOP = set("the a an and or of to in on for with is are was were be it this that at by from as your you i my me we our can how what when where who why which do does did about into than then have has had not but if so".split())


def words(s):
    return [w for w in re.findall(r"[a-z0-9']{2,}", s.lower()) if w not in _STOP]


def passages(text, question, n=3, size=500):
    """Best-matching paragraphs for a question (keyword overlap, no model)."""
    q = set(words(question))
    paras = [p.strip() for p in re.split(r"\n\s*\n|(?<=[.!?])\s{2,}", text) if p.strip()]
    chunks = []
    for p in paras:
        while len(p) > size * 1.6:
            cut = p.rfind(". ", 0, size)
            cut = cut if cut > size // 2 else size
            chunks.append(p[:cut + 1].strip())
            p = p[cut + 1:].strip()
        chunks.append(p)
    scored = []
    for i, c in enumerate(chunks):
        w = words(c)
        if not w:
            continue
        s = sum(1 for x in w if x in q) / (len(w) ** 0.5)
        scored.append((s, -i, c))
    scored.sort(reverse=True)
    best = [c for s, _, c in scored[:n] if s > 0]
    return best


def guess_title(text, path="", meta=None):
    """A short descriptive name from the document: PDF title, else first meaningful line."""
    cand = (meta or {}).get("title", "").strip()
    if not cand or len(cand) < 4 or re.fullmatch(r"(untitled|microsoft word.*|document\d*|scan.*)", cand, re.I):
        cand = ""
        for ln in text.splitlines()[:25]:
            ln = ln.strip(" \t-_=*#|.")
            if 4 <= len(ln) <= 90 and re.search(r"[A-Za-z]{3}", ln) and not re.fullmatch(r"[\d\W]+", ln) \
                    and not re.search(r"https?://|@\w+\.\w+|page \d+", ln, re.I):
                cand = ln
                break
    cand = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", " ", cand)
    cand = re.sub(r"\s+", " ", cand).strip(" .")
    if len(cand) > 60:
        cand = cand[:60].rsplit(" ", 1)[0]
    return cand


# ---- topic classification (deterministic keyword scoring) ----
TOPICS = {
    "Finance & Taxes": "tax taxes irs w-2 w2 1099 return refund deduction bank statement account balance deposit withdrawal credit debit loan mortgage interest budget payroll paycheck 401k invest investment dividend",
    "Invoices & Receipts": "invoice receipt order total subtotal amount due paid payment purchase qty quantity shipping billed bill transaction confirmation",
    "Contracts & Legal": "agreement contract hereby party parties terms conditions liability clause lease landlord tenant warranty notary signature signed legal court attorney license",
    "Jobs & Resumes": "resume curriculum vitae cv cover letter experience employment employer skills references interview position applicant hiring salary",
    "School & Study": "assignment homework essay lecture syllabus semester course professor exam quiz chapter student university college thesis lab report study notes",
    "Manuals & Guides": "manual instructions guide setup install installation troubleshooting specifications warranty user guide quick start how to step",
    "Medical & Health": "patient doctor clinic prescription diagnosis medical insurance claim symptoms health dental vaccine lab results appointment",
    "Travel": "flight itinerary booking reservation hotel boarding passport airline departure arrival trip travel visa",
    "Recipes & Food": "recipe ingredients tablespoon teaspoon cup bake preheat oven simmer serves minutes cook cooking",
    "Games & Mods": "game mod mods patch gameplay playthrough walkthrough save loadout controller cheats server minecraft steam skyrim ps2 pcsx2 emulator",
    "Code & Technical": "function def class import return variable compile script python javascript json api config error exception stack traceback server http",
    "Notes & Journal": "todo to-do notes reminder journal diary meeting agenda ideas list thoughts",
    "Letters & Mail": "dear sincerely regards yours truly letter hello thank you for",
    "Home & Property": "property mortgage hoa utility electric water gas internet provider repair home insurance appliance",
}
_TOPIC_W = {k: set(v.split()) for k, v in TOPICS.items()}


def classify(text, name=""):
    """-> (topic or None, score). Needs a clear winner (>=3 distinct keyword hits and a margin)."""
    blob = (name.replace("_", " ").replace("-", " ") + " " + text[:6000]).lower()
    ws = set(re.findall(r"[a-z0-9\-']{2,}", blob))
    nm = set(re.findall(r"[a-z0-9\-']{2,}", name.lower().replace("_", " ")))
    scores = []
    for t, kw in _TOPIC_W.items():
        hits = len(ws & kw) + len(nm & kw)
        scores.append((hits, t))
    scores.sort(reverse=True)
    top = scores[0]
    second = scores[1][0] if len(scores) > 1 else 0
    if top[0] >= 3 and top[0] > second:
        return top[1], top[0]
    return None, top[0]
