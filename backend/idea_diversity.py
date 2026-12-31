"""Keeps Trending Ideas from collapsing onto one topic.

A model asked for 5 ideas in one go tends to latch onto the first
topic it likes and write 5 variants of it. These helpers let the research agent:

  1. pick several research signals that are about DIFFERENT topics (select_seeds),
  2. write one idea per signal, and
  3. reject an idea whose title covers the same topic as one already kept
     (is_duplicate / topic_signature).

Pure Python, no model or network calls, so it is unit-tested offline.
"""
from __future__ import annotations

import html
import re
from collections import Counter

# Words that say nothing about WHICH topic a title is about.
GENERIC_WORDS = {
    # function words
    "a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "for", "with", "from", "about",
    "at", "by", "as", "if", "so", "not", "no", "into", "over", "than", "then", "too", "very",
    "how", "why", "what", "when", "who", "which", "where", "whom", "whose",
    "i", "me", "my", "we", "our", "you", "your", "he", "she", "his", "her", "him", "they", "them",
    "their", "it", "its", "this", "that", "these", "those", "there", "here",
    "is", "are", "was", "were", "be", "been", "being", "am", "do", "does", "did", "done",
    "can", "could", "will", "would", "should", "may", "might", "must", "has", "have", "had",
    "get", "gets", "got", "make", "makes", "made", "use", "uses", "using", "let", "lets",
    "just", "like", "all", "any", "some", "every", "each", "most", "more", "much", "many",
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "first",
    # YouTube / clickbait filler
    "really", "actually", "real", "truth", "true", "secret", "secrets", "secretly", "sign", "signs",
    "way", "ways", "thing", "things", "tip", "tips", "trick", "tricks", "simple", "plain", "english",
    "video", "videos", "guide", "fact", "facts", "everyone", "everybody", "new", "right", "now",
    "today", "year", "years", "week", "weeks", "day", "days", "viral", "trend", "trends", "trending",
    "tiktok", "instagram", "reel", "reels", "youtube", "short", "shorts", "explained", "explain",
    "explains", "reveal", "reveals", "revealed", "hidden", "need", "needs", "know", "knows",
    "nobody", "anyone", "someone", "people", "person", "behind", "inside", "science", "study",
    "studies", "research", "expert", "experts", "say", "says", "said", "tell", "tells", "talk",
    "talking", "mean", "means", "work", "works", "happen", "happens", "stop", "start", "best",
    "worst", "top", "ultimate", "ever", "never", "always", "still", "even", "only", "why",
    "advice", "help", "lesson", "lessons", "part", "fyp", "explore", "explorepage", "pdf",
    # verbs/nouns that appear in any angle and say nothing about the topic
    "trigger", "triggers", "triggered", "cause", "causes", "reason", "reasons", "matter",
    "matters", "often", "small", "big", "quick", "explainer", "breakdown", "version",
    "shortened", "second", "seconds", "minute", "minutes", "show", "shows", "look",
    "think", "thinks", "want", "wants", "feel", "feels", "deep", "dive",
}

_IRREGULAR = {"men": "man", "women": "woman", "children": "child", "wives": "wife",
              "lives": "life", "feet": "foot", "teeth": "tooth"}

# Research results that are page furniture, not a topic someone could make a video about.
_JUNK_TITLE_PATTERNS = (
    "prove your humanity", "something went wrong", "forum", "substack", "for debate",
    "research topics", "latest news", "linkedin", "go viral on", "how to go viral",
    "sign in", "log in", "access denied", "page not found", "404", "just a moment",
    "search results", "#", "hashtag",
)


def _normalise(text: str) -> str:
    text = (text or "").lower().replace("’", "'").replace("‘", "'")
    return re.sub(r"&#?\w+;", " ", text)  # stray HTML entities like &#39; &amp;


def _stem(word: str) -> str:
    if word.endswith("'s"):
        word = word[:-2]
    word = word.strip("'")
    if word in _IRREGULAR:
        return _IRREGULAR[word]
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    # ghosting / ghosted / ghosts -> ghost, dating / date -> dat, loving / love -> lov
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
    elif len(word) > 5 and word.endswith("ed"):
        word = word[:-2]
    if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "ls":
        word = word[:-1]                                # getting -> gett -> get
    if len(word) > 3 and word.endswith("e"):
        word = word[:-1]
    return word


def words(text: str) -> list[str]:
    """Content words of text, in order, stemmed, generic words removed."""
    out = []
    for raw in re.findall(r"[a-z]+(?:'[a-z]+)?", _normalise(text)):
        if raw in GENERIC_WORDS or len(raw) < 3:
            continue
        w = _stem(raw)
        if w and w not in GENERIC_WORDS and len(w) >= 3:
            out.append(w)
    return out


def niche_terms(niche: str, keywords: list | None = None) -> set[str]:
    """Words that describe the whole channel. Every idea shares them, so they
    must not count when deciding whether two ideas are the same topic."""
    terms = set(words(niche))
    for kw in keywords or []:
        terms |= set(words(str(kw)))
    return terms


def topic_signature(title: str, niche: set[str]) -> tuple[set[str], set[tuple[str, str]]]:
    """(content words, adjacent word pairs) of a title with the channel's niche words removed
    from the word set. Pairs made only of niche words are dropped too."""
    seq = words(title)
    sig = {w for w in seq if w not in niche}
    if not sig:                       # title is nothing but niche words: compare on those
        sig = set(seq)
    pairs = {(a, b) for a, b in zip(seq, seq[1:]) if not (a in niche and b in niche) and a != b}
    return sig, pairs


def is_duplicate(title_a: str, title_b: str, niche: set[str]) -> bool:
    """True when two titles are about the same topic (e.g. both about 'body language')."""
    a, pa = topic_signature(title_a, niche)
    b, pb = topic_signature(title_b, niche)
    if not a or not b:
        return False
    if pa & pb:                       # share a specific phrase, e.g. "body language"
        return True
    shared = a & b
    if not shared:
        return False
    overlap = len(shared) / min(len(a), len(b))
    if len(shared) >= 2 and overlap >= 0.5:
        return True
    return len(shared) == 1 and min(len(a), len(b)) == 1


def _mostly_latin(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    return sum(1 for c in letters if c.isascii()) / len(letters) >= 0.7


def clean_seed_title(title: str) -> str:
    """Strip tags like '[Trending]' and trailing '| Site Name' / '#hashtags' from a source title."""
    t = re.sub(r"^\s*\[[^\]]*\]\s*", "", title or "")
    t = re.sub(r"^\s*title\s*:\s*", "", t, flags=re.I)
    t = re.sub(r"\s#\S+", "", t)
    t = html.unescape(t)                         # &#39; &amp; &quot;
    t = re.split(r"\s+[|—]\s+", t)[0]          # "Title | Site" / "Title — Author"
    return t.strip(" -:|")


# A scraped social post ("Kelly McKinney on X: ...", "EMPIST on Facebook: ...") or a
# "Swipe to ..." carousel caption: someone's post text, not a topic with a video in it.
_SOCIAL_POST = re.compile(
    r"\bon (x|twitter|facebook|instagram|threads|linkedin|tiktok|bluesky|reddit)\s*[:\"“]"
    r"|^swipe\b|^(posted|shared) by\b"
    r"|\bai[- ](video|generated|art|animation|clip)\b"
    r"|^(instagram|tiktok|youtube|twitter|x|facebook|reddit|google) search\b", re.I)


# Function words of other Latin-script languages: a Spanish headline is Latin script but
# the model then mixes its words into English titles ('the iPhone Plegable Duo').
_FOREIGN_WORDS = {
    "el", "la", "los", "las", "y", "su", "sus", "se", "le", "que", "del", "una", "para", "con", "por",
    "les", "des", "du", "et", "est", "une", "pour", "avec", "und", "der", "die", "das", "mit", "ist",
    "ein", "eine", "nicht", "com", "na", "não", "uma", "os", "ao", "il", "di", "che", "per", "sono",
    "meu", "minha", "veja", "yang", "dan", "ini", "itu", "untuk", "dengan", "paling", "murah",
    "mahal", "hp", "beli", "baru", "cara", "kamu", "aku", "bisa", "sama", "atau",
    "como", "sua", "seu", "vida", "nada", "si", "te", "tu", "mi", "es", "lo", "al", "mas", "muy",
    "ala", "dari", "rahasia", "hidup", "adalah", "kaisar",
}


def _looks_english(text: str) -> bool:
    """False for Spanish/Portuguese/Indonesian/... and Hinglish titles ('Team Ke Phone Number
    Leak Kar Diye'): two or more of their function words, letters English never uses
    (ã õ ñ ç), or 3+ letters of a non-Latin script mixed in. English words like 'to', 'me',
    'do' that are also in the Hinglish list are not counted."""
    text = text or ""
    if re.search(r"[ãõñçÃÕÑÇ¿¡]", text):
        return False
    if sum(1 for c in text if c.isalpha() and ord(c) > 0x024F) >= 3:
        return False
    toks = re.findall(r"[a-zà-ÿ]+", text.lower())
    foreign = sum(1 for t in toks if t in _FOREIGN_WORDS or t in _HINDI_ONLY)
    # an accented vowel next to a foreign word ('COMO MORREU MARCO AURÉLIO?'), while
    # 'Pokémon' alone in an English title is fine
    if re.search(r"[áéíóúâêôàèìòùÁÉÍÓÚÂÊÔÀÈÌÒÙ]", text):
        foreign += 1
    return foreign < 2


def is_usable_seed(source: dict) -> bool:
    title = source.get("title", "") or ""
    url = source.get("url", "") or ""
    if not url.startswith("http") or len(title) < 15 or not _mostly_latin(title):
        return False
    if not _looks_english(title):
        return False
    if source.get("_own_channel"):
        return False                  # the channel's own upload is not a new idea
    if "://" in title or title.lower().startswith("www."):
        return False                  # a bare URL used as the title
    if url.lower().split("?")[0].endswith(".pdf") or "(pdf)" in title.lower() or "[pdf]" in title.lower():
        return False                  # papers and documents: nothing viral about them
    if _SOCIAL_POST.search(title):
        return False
    low = _normalise(title)
    if any(p in low for p in _JUNK_TITLE_PATTERNS if p != "#") or "search volume" in low:
        return False
    return len(words(clean_seed_title(title))) >= 2


# ── Proof that a topic is actually viral ─────────────────────────────────────
# YouTube results carry real numbers (added by the research step): views, days
# since upload and the uploader's subscriber count. A video with many more views
# than its channel has subscribers is an "outlier": the TOPIC pulled the views,
# not the channel's audience. That is the best evidence of a viral topic we have.

MIN_VIRAL_VIEWS = 20_000


def outlier_ratio(views: int, subscribers: int) -> float:
    return views / max(subscribers or 0, 1_000)


def evidence_points(source: dict, min_views: int = MIN_VIRAL_VIEWS, target_avg: int = 0) -> int | None:
    """Score bonus for proven performance. None = has numbers but is NOT viral (drop it).
    min_views scales with the channel: 50K views is a hit for a small channel and noise
    next to a channel that averages 5M."""
    views = source.get("_views")
    if views is None:
        return 0                      # no numbers (Reddit, news...): neutral
    if views < max(min_views, MIN_VIRAL_VIEWS):
        return None
    if source.get("_short"):
        return 0                      # a Short's views prove a meme travelled, not a video topic
    ratio = outlier_ratio(views, source.get("_subs") or 0)
    days = max(source.get("_age_days") or 1, 1)
    pts = 2                           # it has real views
    if target_avg:
        # Would this topic pull views at the analysed channel's own scale? 9M views on
        # "Is Motorola... Back?" matters to a 5M-average channel; a 1M video that beat a
        # tiny channel's subscribers 100x matters less.
        scale = views / target_avg
        pts += (2 if scale >= 0.25 else 0) + (2 if scale >= 1 else 0) + (1 if scale >= 2 else 0)
        pts += (2 if ratio >= 1 else 0) + (1 if ratio >= 5 else 0)
    else:
        pts += (3 if ratio >= 1 else 0) + (2 if ratio >= 3 else 0) + (1 if ratio >= 10 else 0)
    if views / days >= 50_000:
        pts += 1 if target_avg else 2
    return pts


def _short_count(n: float) -> str:
    n = float(n or 0)
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            v = n / div
            return (f"{v:.1f}".rstrip("0").rstrip(".")) + suffix
    return str(int(n))


def is_proven(source: dict) -> bool:
    """Real view numbers on a long-form video (Shorts do not count as proof)."""
    return source.get("_views") is not None and not source.get("_short")


def evidence_text(source: dict) -> str:
    """'2.1M views in 9 days, 6× the channel's 340K subscribers' (empty if no numbers)."""
    views = source.get("_views")
    if views is None:
        return ""
    days = max(int(round(source.get("_age_days") or 1)), 1)
    text = f"{_short_count(views)} views in {days} day{'s' if days != 1 else ''}"
    subs = source.get("_subs") or 0
    if subs:
        ratio = outlier_ratio(views, subs)
        if ratio >= 1.5:
            text += f", {ratio:.0f}× its channel's {_short_count(subs)} subscribers"
        else:
            text += f" on a {_short_count(subs)}-subscriber channel"
    return text


# YouTube categories that hold almost anything (People & Blogs, Entertainment, Education,
# News). A category match there is not enough on its own to call a video on-topic.
BROAD_CATEGORIES = {"22", "24", "27", "25"}

_STEP_BONUS = {"TikTok/Instagram Reels": 2, "YouTube": 1, "Reddit": 1, "Google/Bing News": 1,
               "Google Trends": 1}
_STEP_CAP = {"TikTok/Instagram Reels": 4}

# A title that names a concept ("Bird theory", "the Chair Theory", "door slam effect")
# is a far better video seed than a vague question.
_NAMED_CONCEPT = re.compile(
    r"['\"‘“][^'\"’”]{3,40}['\"’”]"
    r"|\b(theory|effect|syndrome|rule|test|challenge|trend|method|style|phenomenon|paradox|"
    r"principle|bias|hack|questions)\b", re.I)
_VAGUE_OPENERS = ("has ", "have ", "looking for", "does anyone", "anyone ", "what are your",
                  "what is your", "is it ", "help ", "question")


def _seed_score(title: str, snippet: str, step: str, niche: set[str],
                themes: set[str] | None = None, source: dict | None = None,
                min_views: int = MIN_VIRAL_VIEWS, target_avg: int = 0) -> int | None:
    title_words = set(words(title))
    body = set(words(title + " " + (snippet or "")[:300]))
    relevance = len(body & niche)
    theme_title = len(title_words & themes) if themes else 0
    theme_body = len((body - title_words) & themes) if themes else 0
    category_penalty = 0
    if (source or {}).get("_category_match"):
        # A YouTube video found by searching the channel's own terms, in a category the
        # channel publishes in: on-topic even if its title uses other words
        # ('Is Motorola... Back?' for a phone channel). In a broad category (Education,
        # Entertainment) a video that shares none of the channel's words is kept only if
        # YouTube's own search for a channel term found it ('science explained' found
        # "NASA's Voyager Broke Out Of Our Solar System's Shield"), and ranks lower.
        weak_match = source.get("_category") in BROAD_CATEGORIES and not (theme_title or theme_body or relevance)
        if weak_match and not source.get("_query"):
            return None
        category_penalty = 2 if weak_match else 0
    elif themes:
        # Must touch what THIS channel actually makes videos about: a channel theme in
        # the title, or a niche word in the title plus a theme in the snippet.
        if not (theme_title or (title_words & niche and theme_body)):
            return None
    elif relevance == 0:
        return None                   # off-niche (e.g. "how to go viral on LinkedIn")
    specificity = len(title_words - niche)
    if specificity == 0:
        return None                   # e.g. "Relationship Psychology" — nothing to make a video about
    proof = evidence_points(source or {}, min_views, target_avg)
    if proof is None:
        return None                   # real numbers say it did not take off
    proof -= category_penalty
    score = (min(relevance, 2) + min(specificity, 3) + 2 * min(theme_title, 2)
             + _STEP_BONUS.get(step, 0) + proof)
    if _NAMED_CONCEPT.search(title):
        score += 2
    if _normalise(title).startswith(_VAGUE_OPENERS):
        score -= 2
    return score


def select_seeds(sources: list[dict], niche: set[str], k: int = 8, per_step: int = 3,
                 themes: set[str] | None = None, background: set[str] | None = None,
                 avoid_titles: list[str] | None = None, min_views: int = MIN_VIRAL_VIEWS,
                 proven_enough: int = 6, categories: set[str] | None = None,
                 target_avg: int = 0) -> list[dict]:
    """Pick up to k research sources that fit the channel, are specific, and are about
    different topics.

    Score = relevance to the niche + how often it hits the channel's own themes + how
    specific the title is + a bonus for titles that name a concept and for the platforms
    the agent trusts most. Then walk the list best-first and keep a source only if its
    topic is not a duplicate of one already kept (and its step has room left).
    """
    scored = []
    for s in sources:
        if not is_usable_seed(s):
            continue
        cat = s.get("_category")
        if categories and cat:
            if cat not in categories:
                continue              # e.g. a Sports video on a tech channel
            s = {**s, "_category_match": True}
        title = clean_seed_title(s.get("title", ""))
        score = _seed_score(title, s.get("snippet", ""), s.get("_step", ""), niche, themes, s,
                            min_views, target_avg)
        if score is not None:
            scored.append((score, title, s))

    # Enough signals with real view numbers that cleared the bar? Then use only those:
    # an unproven page ('Cache I Phon Trend Winter 2026') is not a viral topic.
    proven = [x for x in scored if is_proven(x[2])]
    if len(proven) >= proven_enough:
        scored = proven

    # Proven performers (real view numbers that cleared the bar) go first; signals
    # without numbers only fill the slots that are left. Stable: ties keep research order.
    scored.sort(key=lambda x: (is_proven(x[2]), x[0]), reverse=True)
    chosen, used_steps = [], {}
    for _, title, s in scored:
        step = s.get("_step", "")
        # The per-platform cap mixes sources; it does not apply to proven videos, or a
        # run could never use more than 3 YouTube videos even when they are the only proof.
        if not is_proven(s) and used_steps.get(step, 0) >= _STEP_CAP.get(step, per_step):
            continue
        # background: words too broad to tell topics apart ('tech'); defaults to the niche
        bg = niche if background is None else background
        if any(is_duplicate(title, c["_seed_title"], bg) for c in chosen):
            continue
        # a topic the channel itself covered recently is not a new idea for it
        if any(is_duplicate(title, t, bg) for t in avoid_titles or []):
            continue
        seed = dict(s)
        seed["_seed_title"] = title
        chosen.append(seed)
        used_steps[step] = used_steps.get(step, 0) + 1
        if len(chosen) >= k:
            break
    return chosen


# ── Channel profile: what the channel talks about and how it writes titles ───

def channel_profile(titles: list[str], niche: set[str], pillars: list | None = None) -> dict:
    """Read the channel's own recent titles.

    themes     — words in 2+ of its titles (plus its content pillars): what it covers.
    background — words in so many titles that every idea will share them (e.g. 'woman'
                 on a dating channel); ignored when deciding if two ideas are the same topic.
    style      — plain-English notes on how its titles are written, for the prompt.
    examples   — cleaned titles to show the model.
    """
    clean = [html.unescape(t).strip() for t in titles or [] if t and t.strip()]
    counts = Counter()
    for t in clean:
        counts.update(set(words(t)))
    if len(clean) >= 4:
        themes = {w for w, c in counts.items() if c >= 2}
    else:
        themes = set(counts)
    for p in pillars or []:
        themes |= set(words(str(p)))
    bg_min = max(3, round(len(clean) * 0.2))
    background = set(niche) | {w for w, c in counts.items() if c >= bg_min}

    style = []
    if clean:
        n = len(clean)
        share = lambda pred: sum(1 for t in clean if pred(t)) / n
        avg = round(sum(len(t) for t in clean) / n)
        style.append(f"titles are about {avg} characters long")
        if share(lambda t: re.search(r"\d", t)) >= 0.25:
            style.append("often lead with a number or percentage (e.g. '5 ...', '99% of ...')")
        if share(lambda t: re.search(r"\b[A-Z]{3,}\b", t)) >= 0.12:
            style.append("put 1-2 key words in CAPS for emphasis")
        if share(lambda t: any(ord(c) > 0x2190 and not c.isalnum() for c in t)) >= 0.25:
            style.append("often end with an emoji")
        if share(lambda t: re.search(r"\byou(r|'re|’re)?\b", t, re.I)) >= 0.2:
            style.append("talk straight to the viewer as 'you'")
        if share(lambda t: re.search(r"\b(I|I'll|I’ll|I'm|my|me)\b", t)) >= 0.1:
            style.append("sometimes speak as the creator ('I', 'my')")
        if share(lambda t: re.search(r"\b(truth|honest|brutal|rare|wrong|worse|ruin|never)\w*", t, re.I)) >= 0.2:
            style.append("bold, blunt, slightly provocative claims")
    return {"themes": themes, "background": background,
            "style": "; ".join(style), "examples": clean}


def idea_words(idea: dict) -> set[str]:
    kws = idea.get("seo_keywords") or []
    text = " ".join([str(idea.get("title", "")), str(idea.get("core_angle", "")),
                     " ".join(str(k) for k in kws if isinstance(k, str))])
    return set(words(text))


def channel_fit(idea: dict, niche: set[str], themes: set[str]) -> int:
    """How many of the channel's niche/theme words the idea touches (0 = off-channel)."""
    return len(idea_words(idea) & (set(niche) | set(themes)))


def is_same_idea(a: dict, b: dict, background: set[str]) -> bool:
    """Same topic by title, OR one idea's title topic is what the other's core angle is
    about (e.g. 'Why Women Who Challenge Men Are Attractive' vs an idea whose angle is
    'challenge, not compliments')."""
    ta, tb = str(a.get("title", "")), str(b.get("title", ""))
    if is_duplicate(ta, tb, background):
        return True
    full = lambda i: set(words(str(i.get("title", "")) + " " + str(i.get("core_angle", "")))) - background
    for title, other in ((ta, b), (tb, a)):
        core, _ = topic_signature(title, background)
        core -= background
        if core and len(core & full(other)) / len(core) >= 0.5:
            return True
    return False


def grounded(sentence: str, seed_title: str, seed_snippet: str = "", niche: set[str] = frozenset(),
             min_shared: int = 1) -> bool:
    """Does a 'why trending' sentence actually talk about the signal it came from?"""
    sig = set(words(sentence)) - set(niche)
    src = set(words(seed_title + " " + (seed_snippet or "")[:400])) - set(niche)
    return len(sig & src) >= min_shared


_TITLE_JUNK = re.compile(
    r"\s*[\[(](?:[^\])]*\b(?:version|seconds?|sec|minutes?|explained|short|shorts|psychology of "
    r"attraction|part \d+|full|official|hd|4k|deep dive)\b[^\])]*)[\])]\s*", re.I)


def strip_title_junk(title: str) -> str:
    """Drop bracketed filler the model adds: '[Shortened Version]', '[30 Seconds]', '(Explained)'."""
    t = _TITLE_JUNK.sub(" ", title or "")
    t = re.sub(r"\s*\|\s*$", "", re.sub(r"\s{2,}", " ", t)).strip(" -:|")
    return t or (title or "").strip()


def shares_subject(title: str, source_title: str) -> bool:
    """Does a title keep the concrete subject of the signal it came from? Matches word
    roots ('endure' ~ 'endurance', 'motorola' ~ 'Motorola'), so a paraphrase passes but a
    drift ('motorola unboxing' -> 'iPhone 8 vs iPhone 7') does not."""
    a, b = set(words(title)), set(words(source_title))
    for x in a:
        for y in b:
            n = min(len(x), len(y), 5)
            if n >= 4 and x[:n] == y[:n]:
                return True
    return False


def overlap(title: str, other: str) -> float:
    """Share of content words two titles have in common (0..1, Jaccard)."""
    a, b = set(words(title)), set(words(other))
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def copies(title: str, other: str) -> bool:
    """True when title is (nearly) word-for-word another title — e.g. the source video's."""
    return overlap(title, other) >= 0.7


# ── Content distribution (Channel Analyzer) ──────────────────────────────────

# Hindi/Hinglish filler words (romanised), common on Indian YouTube titles
_HINGLISH_STOP = {
    "ke", "ko", "ki", "ka", "ye", "yeh", "wo", "woh", "vo", "hai", "hain", "ho", "hoga", "tum",
    "tumhe", "tumhara", "tumhare", "tumhari", "aap", "apko", "aapke", "aapko", "karo", "kar",
    "karne", "kare", "karega", "karenge", "karte", "nahi", "nhi", "na", "mat", "se", "me", "mein",
    "par", "bhi", "to", "toh", "jab", "ab", "phir", "fir", "kya", "kyun", "kaise", "sab", "bas",
    "kuch", "jo", "aur", "ya", "hi", "ek", "uske", "unhe", "raha", "rahe", "rahi", "gaya", "jaoge",
    "samjho", "dekho", "dekhne", "baad", "pehle", "agar", "khud", "sirf", "jaise", "kab", "tabhi",
    "liye", "hamesha", "din", "baat", "bata", "kiya", "diya", "lo", "do", "de", "le", "aaye",
    "aayega", "jayega", "jaayega", "wala", "wali", "apna", "apni", "tumko", "isko", "usko",
}


def _topic_tokens(text: str, exclude: set[str] = frozenset()) -> list[str]:
    """Lower-case topic tokens that keep 2-letter words like 'ex' and skip
    English and Hinglish filler words."""
    out = []
    for raw in re.findall(r"[a-z]+", _normalise(html.unescape(text or ""))):
        if len(raw) < 2 or raw in GENERIC_WORDS or raw in _HINGLISH_STOP or raw in exclude:
            continue
        out.append(_stem(raw) if len(raw) > 3 else raw)
    return out


def keyword_clusters(titles: list[str], k: int = 5, exclude: set[str] = frozenset()) -> dict[str, int]:
    """No-model fallback: group titles by their most common topic words.
    Each title goes to the first (most common) word it contains; the rest are 'Other'.
    exclude: words to ignore, e.g. the channel's own name ('Baba', 'KSR')."""
    clean = [t for t in titles if t]
    counts = Counter()
    for t in clean:
        counts.update(set(_topic_tokens(t, exclude)))
    top = [w for w, c in counts.most_common() if c >= 2][:k]
    groups = Counter()
    for t in clean:
        tw = set(_topic_tokens(t, exclude))
        hit = next((w for w in top if w in tw), None)
        groups[(hit.upper() if len(hit) <= 2 else hit.title()) if hit else "Other"] += 1
    return dict(groups)


# Words that describe the FORMAT of a video, not what it is about ("I bought ...",
# "I tested ..."). They recur on many channels but make useless search queries.
_FORMAT_WORDS = {
    "bought", "buy", "buying", "tested", "testing", "tried", "trying", "spent", "spending",
    "built", "build", "building", "ranked", "ranking", "rated", "reacting", "reaction",
    "unboxing", "comeback", "world", "everything", "anything", "nothing", "something",
    "thing", "stuff", "bigger", "deal", "messier", "unhinged", "wrong", "dark", "side",
    "last", "needs", "explaining", "scared", "years", "times", "minute", "hour", "hours",
    "watch", "watching", "full", "episode", "official", "trailer", "live", "stream",
}


# Everyday words that recur on many channels but name no topic on their own. Searching
# YouTube for "life" returned "Squid Game Island in Real Life" for a Stoicism channel.
BROAD_WORDS = {
    "life", "lives", "living", "love", "time", "man", "men", "woman", "women", "people", "person",
    "home", "house", "family", "kid", "kids", "friend", "friends", "story", "stories", "money",
    "everyday", "daily", "good", "bad", "great", "little", "big", "better", "change", "changed",
    "happy", "real", "work", "job", "game", "world", "thing", "power", "mind",
}


def channel_search_terms(titles: list[str], k: int = 6) -> list[str]:
    """What a channel makes videos about, read straight from its own titles: phrases
    and words that recur across several titles ('iphone duo', 'futuristic tech', 'iphone').

    A small model asked to summarise a channel latches onto one unusual video (a
    phone-review channel became 'Tech Fails' from a single title); counting what
    recurs across 50 titles does not. Returns lowercase search terms, best first."""
    docs = []
    for t in titles or []:
        toks = [w for w in re.findall(r"[a-z]+", _normalise(html.unescape(t or "")))
                if len(w) >= 2 and w not in GENERIC_WORDS and w not in _HINGLISH_STOP
                and w not in _FORMAT_WORDS]
        if toks:
            docs.append(toks)
    if not docs:
        return []
    # unigram document frequency, merged by stem; keep the most common surface form
    df, forms = Counter(), {}
    bigram_df = Counter()
    for toks in docs:
        stems = {}
        for w in toks:
            stems.setdefault(_stem(w), w)
        df.update(stems.keys())
        for st, w in stems.items():
            forms.setdefault(st, Counter())[w] += 1
        bigram_df.update({(a, b) for a, b in zip(toks, toks[1:]) if a != b})
    n = len(docs)
    min_uni = 3 if n >= 12 else 2
    terms = []
    for (a, b), c in bigram_df.most_common():
        if c < 2:
            break
        if a in BROAD_WORDS and b in BROAD_WORDS:
            continue                    # "everyday life": still nothing to search for
        terms.append(f"{a} {b}")
    unigrams = [forms[st].most_common(1)[0][0] for st, c in df.most_common()
                if c >= min_uni and forms[st].most_common(1)[0][0] not in BROAD_WORDS]
    # interleave: strongest phrase, strongest word, ... so one theme does not take every slot
    out, seen_stems = [], set()
    for pair in zip(terms + [None] * len(unigrams), unigrams + [None] * len(terms)):
        for term in pair:
            if not term:
                continue
            key = " ".join(_stem(w) for w in term.split())
            if key in seen_stems:
                continue
            seen_stems.add(key)
            out.append(term)
            if len(out) >= k:
                return out
    return out


def specific_topic_words(terms: list[str]) -> set[str]:
    """Stems that name a SPECIFIC topic inside a channel's terms ('duo' in 'iphone duo',
    'futurist' in 'futuristic tech'), as opposed to its broad words ('tech', 'iphone').
    These must still tell ideas apart: five iPhone Duo ideas are one topic, not five."""
    broad = {s for t in terms if " " not in t for s in words(t)}
    return {s for t in terms if " " in t for s in words(t)} - broad


# Words that make a title vague or meta instead of a concrete promise
_VAGUE_TITLE = re.compile(
    r"\b(something|somethings|things?|stuff|anything|everything|link between|in common|"
    r"what it means|here'?s what|this is why|trending|viral|the truth about|you need to know)\b", re.I)
_HOOK_PATTERN = re.compile(
    r"^(\d|\$|i |i'|my |why |how |the (?:only|real|cheapest|smallest|thinnest|best|worst)\b)"
    r"|\bvs\.?\b|\$\d|\d+ (?:years|days|hours|phones|ways)|\?$", re.I)


def title_quality(title: str, seed_title: str = "") -> int:
    """Rank title options: keeps the concrete subject of the signal, reads like a real
    YouTube title (a clear hook pattern, 35-70 chars), and is not vague or meta."""
    score = 0
    n = len(title)
    score += 2 if 35 <= n <= 70 else (0 if 25 <= n <= 85 else -2)
    if _HOOK_PATTERN.search(title):
        score += 2
    if _VAGUE_TITLE.search(title):
        score -= 3
    if seed_title:
        shared = set(words(title)) & set(words(seed_title))
        score += 2 if shared else -2          # keeps the concrete subject (e.g. 'iPhone Duo')
    if title.count("?") > 1 or title.count(":") > 1:
        score -= 1
    return score


def restore_case(term: str, titles: list[str]) -> str:
    """'iphone duo' -> 'iPhone Duo', using how the channel itself writes each word
    (ALL-CAPS emphasis like 'THINNEST' is ignored)."""
    out = []
    for w in term.split():
        seen = Counter(m for t in titles or []
                       for m in re.findall(rf"\b{re.escape(w)}\b", html.unescape(t or ""), re.I)
                       if not (m.isupper() and len(m) > 2))
        out.append(seen.most_common(1)[0][0] if seen else w)
    return " ".join(out)


def agrees_with(text: str, terms: list[str]) -> bool:
    """Does a model-made keyword/pillar talk about the same things as the channel's own titles?"""
    term_stems = {s for t in terms for s in words(t)}
    return bool(set(words(text)) & term_stems)


def _keyword_hit(keyword: str, title_low: str) -> bool:
    kw = _normalise(keyword).strip()
    if not kw:
        return False
    if not kw.isascii():
        return kw in title_low                       # Devanagari etc.: plain substring
    return re.search(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])", title_low) is not None


def assign_by_keywords(titles: list[str], themes: list[dict]) -> dict[str, int]:
    """Count titles per theme. Each theme is {'name', 'keywords'}; a title goes to the
    theme whose keywords it contains most (ties: the earlier theme), else 'Other'."""
    counts = Counter()
    for t in titles:
        low = _normalise(html.unescape(t or ""))
        best, best_hits = None, 0
        for th in themes:
            hits = sum(1 for kw in th.get("keywords", []) if _keyword_hit(str(kw), low))
            if hits > best_hits:
                best, best_hits = th["name"], hits
        counts[best or "Other"] += 1
    return dict(counts)


def to_distribution(counts: dict[str, int], colors: list[str]) -> list[dict]:
    """{'Dating Advice': 12, ...} -> [{'name','value'(%),'count','color'}], largest first,
    percentages summing to exactly 100, 'Other' always last."""
    items = [(n, c) for n, c in counts.items() if c > 0]
    total = sum(c for _, c in items)
    if not total:
        return []
    items.sort(key=lambda x: (x[0] == "Other", -x[1]))
    dist = [{"name": n, "count": c, "value": round(c * 100 / total)} for n, c in items]
    drift = 100 - sum(d["value"] for d in dist)
    dist[0]["value"] += drift
    for i, d in enumerate(dist):
        d["color"] = colors[i % len(colors)]
    return dist


def platform_of(url: str, fallback: str = "Web") -> str:
    u = (url or "").lower()
    for needle, name in (("tiktok.com", "TikTok"), ("instagram.com", "Instagram"),
                         ("youtube.com", "YouTube"), ("youtu.be", "YouTube"),
                         ("reddit.com", "Reddit"), ("x.com/", "X"), ("twitter.com", "X"),
                         ("trends.google", "Google Trends"), ("quora.com", "Quora")):
        if needle in u:
            return name
    return fallback or "Web"


def broad_stems() -> set[str]:
    """BROAD_WORDS as stems, to take them out of a channel's themes."""
    return {_stem(w) for w in BROAD_WORDS} | BROAD_WORDS


# Hinglish words that are never English, for _looks_english
_HINDI_ONLY = _HINGLISH_STOP - {
    "to", "me", "do", "par", "hi", "na", "lo", "de", "le", "ho", "ab", "bas", "mat", "se", "ya",
    "jo", "din", "ye", "wo", "vo", "fir", "tum", "ek",
}


_NUMBER = re.compile(r"\$?\d[\d,.]*")


def invented_numbers(title: str, facts: str) -> bool:
    """Does a title state a price or figure the signal never mentioned ('The $400 Phone
    That Beats the iPhone')? Small list counts ('5 Reasons ...') and years are fine."""
    known = {n.strip("$,.").replace(",", "") for n in _NUMBER.findall(html.unescape(facts or ""))}
    for raw in _NUMBER.findall(title or ""):
        n = raw.strip("$,.").replace(",", "")
        if n in known or re.fullmatch(r"20[2-3]\d", n):
            continue
        if raw.startswith("$") or not n.isdigit() or int(n) > 12:
            return True
    return False


def clean_tags(tags: list, max_chars: int = 500) -> list[str]:
    """Drop repeats and stop at YouTube's limit of 500 characters for all tags together."""
    out, seen, used = [], set(), 0
    for t in tags or []:
        t = re.sub(r"\s+", " ", re.sub(r"[<>#]", "", str(t))).strip(" \"'")
        cost = len(t) + (2 if " " in t else 0) + (1 if out else 0)
        if not 2 <= len(t) <= 100 or t.lower() in seen:
            continue
        if used + cost > max_chars:
            break
        seen.add(t.lower()); out.append(t); used += cost
    return out
