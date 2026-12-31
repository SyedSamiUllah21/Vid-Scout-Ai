"""Offline tests for idea_diversity (no model, no network).

Titles come from a real Trending Ideas run on a relationship-psychology channel
where the old one-shot prompt returned 5 body-language ideas.
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import itertools

import idea_diversity as d

NICHE = d.niche_terms("psychology of attraction", [
    "psychology of attraction", "how to read people", "psychology of men",
    "psychology of relationships", "psychology", "relationships"])

BODY_LANGUAGE_RUN = [
    "How to Read a Man's Body Language [Psychology]",
    "How to Attract Men With Body Language",
    "The 10 Body Language Cues Men Actually Pay Attention To",
    "The 5 Body Language Cues Men Pick Up on First",
    "Can a Man Read Your Body Language?",
]

DISTINCT = [
    "Why 'Bird Theory' Became the Internet's Favourite Relationship Test",
    "The Chair Theory: What Pulling Out a Chair Says About a Partner",
    "Why Situationships Took Over Dating Apps",
    "The 36 Questions Experiment That Makes Strangers Fall in Love",
    "Why Couples Who Plan Weekends Together Stay Closer",
]


def test_same_topic_titles_are_all_duplicates():
    for a, b in itertools.combinations(BODY_LANGUAGE_RUN, 2):
        assert d.is_duplicate(a, b, NICHE), (a, b)


def test_different_topics_are_not_duplicates():
    for a, b in itertools.combinations(DISTINCT, 2):
        assert not d.is_duplicate(a, b, NICHE), (a, b)


def test_word_forms_match():
    assert d.is_duplicate("Why Are People Ghosting Each Other on TikTok?",
                          "What Happens When Someone in a Relationship Ghosts You?", NICHE)


def test_niche_words_alone_do_not_make_a_duplicate():
    # Both are about relationships (the niche) but different topics
    assert not d.is_duplicate("The Psychology of Jealousy in Relationships",
                              "The Psychology of Forgiveness in Relationships", NICHE)


def _src(title, step, url, snippet=""):
    return {"title": title, "_step": step, "url": url, "snippet": snippet}


def test_select_seeds_skips_junk_and_repeats():
    sources = [
        _src("Relationship Trends 2026: Navigating Modern Love & Dating", "TikTok/Instagram Reels", "https://a.com/1"),
        _src("Relationship Trends 2026: Navigating Modern Love and Dating", "Google/Bing News", "https://b.com/2"),
        _src("‘Bird theory’: TikTok’s latest relationship trend explained", "TikTok/Instagram Reels", "https://c.com/3"),
        _src("Reddit - Prove your humanity", "Reddit", "https://reddit.com/x", "relationships"),
        _src("How to Go Viral on Instagram in 2026: Complete Playbook", "TikTok/Instagram Reels", "https://d.com/4"),
        _src("ЕСЛИ У ДЕВУШКИ БЫЛО МНОГО МУЖЧИН #психология", "YouTube", "https://youtube.com/5"),
        _src("Top 30 Relationship Forums in 2026", "Forums", "https://e.com/6"),
        _src("What the ‘Chair Theory’ Says About Dating and Relationships | Psychology Today", "Google Trends", "https://f.com/7"),
        _src("36 Questions Designed To Help You Fall In Love - Reddit", "Reddit", "https://g.com/8", "relationship"),
    ]
    titles = [s["_seed_title"] for s in d.select_seeds(sources, NICHE, k=8)]
    assert any("Bird theory" in t for t in titles)
    assert any("Chair Theory" in t for t in titles)
    assert any("36 Questions" in t for t in titles)
    assert sum("Relationship Trends" in t for t in titles) == 1     # near-identical pair kept once
    joined = " ".join(titles)
    for junk in ("Prove your humanity", "Go Viral", "МУЖЧИН", "Forums"):
        assert junk not in joined
    # every pair of chosen seeds is a different topic
    for a, b in itertools.combinations(titles, 2):
        assert not d.is_duplicate(a, b, NICHE), (a, b)


def test_clean_seed_title():
    assert d.clean_seed_title("[Trending] law of attraction psychology") == "law of attraction psychology"
    assert d.clean_seed_title("What the Chair Theory Says | Psychology Today Ireland") == "What the Chair Theory Says"


CHANNEL_TITLES = [
    "Give me 55 sec… I’ll make you Dangerously Motivated 😈",
    "If I was A Man , I would do this... ",
    "The Reason You’re in a Sexless Marriage/ Relationship  ",
    "How The Wrong Woman Can Ruin A Man&#39;s Life 🙂",
    "5 Brutally Honest Truths About Women 🙊💯",
    "Looks Do Matter || Psychology of Attracting Girls 😁😀",
    "Worse than Cheating 🙂 #relationship #cheating #mentalhealth",
    "How To Make Man Happy VS How To Make Woman Happy",
    "99% of EXs will COME BACK and CHASE you if you do this ONE THING ",
    "Ashish Chanchlani&#39;s Viral Controversy: Why Do Women Move On Faster?",
    "7 Rare Manipulation Tactics used by WOMEN 🙊🤐",
    "How to Talk to Girls | Never run out of things to say 😇",
    "Read My Ebook 🔖 #relationship #women #mentalhealth",
]
CH_NICHE = d.niche_terms("Psychology of Attraction", [])
PROFILE = d.channel_profile(CHANNEL_TITLES, CH_NICHE, ["dating advice", "gender dynamics"])


def test_channel_profile_reads_topics_and_style():
    assert {"woman", "man", "relationship", "girl"} <= PROFILE["themes"]
    assert {"woman", "relationship"} <= PROFILE["background"]
    style = PROFILE["style"]
    for note in ("number", "emoji", "'you'", "'I'", "CAPS", "provocative"):
        assert note in style, note
    assert "Man's Life" in PROFILE["examples"][3]          # HTML entities decoded


def _idea(title, angle="", kws=()):
    return {"title": title, "core_angle": angle, "seo_keywords": list(kws)}


def test_core_angle_catches_same_idea_with_different_titles():
    chase = _idea("How to Make Men Chase You: The Psychology of Attraction",
                  "Psychological attraction: challenge, not compliments")
    challenge = _idea("Why Women Who Challenge Men Are Attractive",
                      "If a woman challenges a man, he's not rejecting her.")
    assert d.is_same_idea(challenge, chase, PROFILE["background"])


def test_different_ideas_are_kept():
    ick = _idea("The Ick Factor: How Social Media Rewired Women's Attraction",
                "The ick is a real psychological phenomenon.")
    chase = _idea("How to Make Men Chase You: The Psychology of Attraction",
                  "Psychological attraction: challenge, not compliments")
    ex = _idea("99% of Exes Text Back After This ONE Mistake",
               "No-contact works because of loss aversion.")
    for a, b in itertools.combinations([ick, chase, ex], 2):
        assert not d.is_same_idea(a, b, PROFILE["background"]), (a["title"], b["title"])


def test_channel_fit_rejects_off_channel_idea():
    off = _idea("Why You Keep Liking the Same TikTok Trend",
                "The dopamine reward loop fuels the trend.", ["tiktok trend explainer"])
    on = _idea("Why Women Who Challenge Men Are Attractive", "", ["woman challenges men"])
    assert d.channel_fit(off, CH_NICHE, PROFILE["themes"]) == 0
    assert d.channel_fit(on, CH_NICHE, PROFILE["themes"]) > 0


def test_seed_must_touch_channel_themes():
    sources = [
        _src("Behind the Viral Challenge: The Social Psychology That Fuels Participation",
             "TikTok/Instagram Reels", "https://a.com/1", "why people join online challenges"),
        _src("Do Men Like Women Who Challenge Them? Psychology Insight",
             "TikTok/Instagram Reels", "https://b.com/2"),
    ]
    titles = [s["_seed_title"] for s in d.select_seeds(sources, CH_NICHE, themes=PROFILE["themes"])]
    assert titles == ["Do Men Like Women Who Challenge Them? Psychology Insight"]


def test_why_trending_must_come_from_the_signal():
    seed = "‘Bird theory’: TikTok’s latest relationship trend explained"
    assert d.grounded("Couples are testing each other with the bird theory on TikTok.", seed)
    assert not d.grounded("Because the brain loves it, and it's why trends keep repeating.", seed)


def test_generic_verbs_do_not_make_ideas_the_same():
    chem = _idea("What Triggers Chemistry in Women?", "Chemistry starts before the first date.")
    ick = _idea("The Ick Factor Explained", "The ick is often triggered by a small detail.")
    assert not d.is_same_idea(chem, ick, PROFILE["background"])


def test_strip_title_junk():
    assert d.strip_title_junk("The Ick Factor Explained [Shortened Version]") == "The Ick Factor Explained"
    assert d.strip_title_junk("Body Language That Says You Care [30 Seconds] (Psychology of Attraction)") \
        == "Body Language That Says You Care"
    assert d.strip_title_junk("5 Truths About Women (Part 2) 🙊") == "5 Truths About Women 🙊"


def test_copies_detects_word_for_word_titles():
    seed = "Why Do Girls Like Bad Boys? The Psychology Behind Attraction! ❤️"
    assert d.copies("Why Do Girls Like Bad Boys? The Psychology Behind Attraction", seed)
    assert not d.copies("Why NICE Guys Lose to Bad Boys (and How to Fix It) 😈", seed)


COLORS = ["#ff2a2a", "#a855f7", "#00d2ff", "#fbbf24", "#4ade80", "#f97316", "#ff5555"]


def test_to_distribution_sums_to_100_and_puts_other_last():
    dist = d.to_distribution({"Other": 5, "Dating Advice": 7, "Breakups": 3, "Empty": 0}, COLORS)
    assert [x["name"] for x in dist] == ["Dating Advice", "Breakups", "Other"]
    assert sum(x["value"] for x in dist) == 100
    assert [x["count"] for x in dist] == [7, 3, 5]
    assert all(x["color"] for x in dist)
    assert d.to_distribution({}, COLORS) == []


def test_keyword_clusters_groups_every_title():
    groups = d.keyword_clusters(CHANNEL_TITLES)
    assert sum(groups.values()) == len(CHANNEL_TITLES)
    assert "Woman" in groups                      # the channel's most common topic word


HINGLISH_TITLES = [
    "Ex Ne Block Kiya Hai? Tumhara Agla Step Sab Kuch Badal Sakta Hai!",
    "tumhara Ex Royega | Baba KSR",
    "Block hone k baad ye mat karo | Baba KSR",
    "Seen Karke Reply Nahi Kiya? Uske Dimaag Mein Kya Chal Raha Hai, Samjho",
    "Ex Ko Wapas Lana Hai? Bas 7 Din Ye Karo… Phir Dekho!",
    "LET GO Karne Ke Baad Ye 5 Kaam Zaroor Karo!",
    "Learn Art of Letting go in Next 20min",
    "Partner ke andar feelings nhi rhi, Bus ye kro !",
    "जिसे तुम चाहोगे वो तुम्हारा हो जाएगा! ❤️ प्यार पाने की ये Psychology समझ लो",
]


def test_assign_by_keywords_handles_hinglish_and_hindi():
    themes = [{"name": "Getting Your Ex Back", "keywords": ["ex", "wapas"]},
              {"name": "Blocked & Ignored", "keywords": ["block", "seen", "reply"]},
              {"name": "Letting Go", "keywords": ["let go", "letting go"]},
              {"name": "Love", "keywords": ["प्यार", "partner", "feelings"]}]
    counts = d.assign_by_keywords(HINGLISH_TITLES, themes)
    assert counts["Getting Your Ex Back"] == 3          # "ex" matched as a word, not inside "next"
    assert counts["Blocked & Ignored"] == 2
    assert counts["Letting Go"] == 2
    assert counts["Love"] == 2                           # Devanagari keyword matched
    assert "Other" not in counts


def test_keyword_fallback_skips_filler_and_channel_name():
    groups = d.keyword_clusters(HINGLISH_TITLES, exclude={"baba", "ksr"})
    assert "EX" in groups
    for filler in ("Ke", "Ye", "Karo", "Baba", "Ksr", "Hai"):
        assert filler not in groups


def test_platform_of():
    assert d.platform_of("https://www.tiktok.com/@x/video/1") == "TikTok"
    assert d.platform_of("https://www.reddit.com/r/x") == "Reddit"
    assert d.platform_of("https://example.com", "Niche Blogs") == "Niche Blogs"


# ── Viral proof + junk sources (from a real Mrwhosetheboss run) ──────────────
TECH = d.niche_terms("smartphones and tech gadgets", ["smartphone", "gadget", "iphone"])


def _yt_src(title, url="https://example.com/a", step="YouTube", **extra):
    return {"title": title, "url": url, "snippet": "", "_step": step, **extra}


def test_scraped_social_posts_and_pdfs_are_not_seeds():
    for bad in [
        _yt_src('Kelly McKinney on X: "Using a 2016 prediction about AI tech"'),
        _yt_src('EMPIST on Facebook: "There are five common myths about phones"'),
        _yt_src("Swipe to discover the real truth about common iPhone myths"),
        _yt_src("(PDF) Internet histories and computational methods"),
        _yt_src("Internet histories and smartphone methods", url="https://site.org/paper.pdf"),
        _yt_src("I Tested Every iPhone Ever Made", _own_channel=True),
    ]:
        assert not d.is_usable_seed(bad), bad["title"]
    assert d.is_usable_seed(_yt_src("I Tested Every iPhone Ever Made"))


def test_evidence_points():
    assert d.evidence_points({}) == 0                                   # no numbers: neutral
    assert d.evidence_points({"_views": 5_000, "_subs": 100}) is None   # numbers say: not viral
    small_outlier = d.evidence_points({"_views": 2_000_000, "_subs": 150_000, "_age_days": 9})
    big_channel = d.evidence_points({"_views": 2_000_000, "_subs": 20_000_000, "_age_days": 9})
    assert small_outlier > big_channel > 0


def test_evidence_text():
    assert d.evidence_text({}) == ""
    t = d.evidence_text({"_views": 2_140_000, "_subs": 340_000, "_age_days": 9.4})
    assert t == "2.1M views in 9 days, 6× its channel's 340K subscribers"
    t = d.evidence_text({"_views": 900_000, "_subs": 23_200_000, "_age_days": 1})
    assert t == "900K views in 1 day on a 23.2M-subscriber channel"


def test_proven_signals_are_picked_before_unproven_ones():
    sources = [
        _yt_src("Why every smartphone camera looks the same now", step="Google/Bing News"),
        _yt_src("I bought the cheapest gadget on Temu", url="https://youtube.com/watch?v=aaaaaaaaaaa",
             _views=3_000_000, _subs=200_000, _age_days=6),
        _yt_src("This iPhone case costs more than the phone", url="https://youtube.com/watch?v=bbbbbbbbbbb",
             _views=8_000, _subs=50_000, _age_days=6),                     # flopped: dropped
    ]
    seeds = d.select_seeds(sources, TECH, k=3)
    titles = [s["_seed_title"] for s in seeds]
    assert titles[0] == "I bought the cheapest gadget on Temu"
    assert "This iPhone case costs more than the phone" not in titles


def test_overlap():
    assert d.overlap("9 Viral Tech Gadgets Put to the Test", "9 Viral Tech Gadgets Put to the Test: Worth the Hype?") >= 0.5
    assert d.overlap("I Tested the Cheapest Phones on Amazon", "Why GTA 6 Is a Big Deal") == 0


# ── What a channel is about, from its own titles ─────────────────────────────
MRWHOSE = [
    "The MrBeast MEGA-STUDIO Tour!", "I bought every Playstation Ever.",
    "I bought the SMALLEST Tech in the world.", "I bought the most FUTURISTIC Tech in the World",
    "I bought the THINNEST Tech in the world.", "How THIS wallpaper kills your phone.",
    "I tested the most Futuristic Tech - it scared me.", "21 HORRIFIC Tech Fails they want you to forget.",
    "I spent $12,000 on the THINNEST Tech", "Why the Internet is Dying.", "The BEST Phone of 2026.",
    "The iPhone Duo’s Bizarre Comeback", "I Tested 42 Years of Phones. Everyone Was Wrong.",
    "iPhone Duo is Messier Than You Think", "Xiaomi made an iPhone Duo. It’s Unhinged.",
    "iPhone 18 Pro Review - My Last iPhone?",
]


def test_channel_search_terms_follow_what_recurs():
    terms = d.channel_search_terms(MRWHOSE)
    assert terms[:2] == ["iphone duo", "tech"]
    assert "futuristic tech" in terms and "thinnest tech" in terms
    assert not any("fail" in t for t in terms)            # one title is not a theme
    assert not any(t in ("bought", "world") for t in terms)  # format words are not topics


def test_restore_case_and_agreement():
    assert d.restore_case("iphone duo", MRWHOSE) == "iPhone Duo"
    assert d.restore_case("thinnest tech", MRWHOSE) == "thinnest Tech"   # 'THINNEST' is emphasis
    terms = d.channel_search_terms(MRWHOSE)
    assert d.agrees_with("best phones of 2026", terms)
    assert not d.agrees_with("internet myths debunked", terms)


def test_specific_topic_words_keep_ideas_apart():
    terms = ["iphone duo", "tech", "futuristic tech", "phone", "iphone"]
    specific = d.specific_topic_words(terms)
    assert "duo" in specific and "tech" not in specific and "iphon" not in specific
    background = d.niche_terms("tech", terms) - specific
    assert d.is_duplicate("Why the iPhone Duo Broke Its Own Promise",
                          "My iPhone Duo Folded on Day One", background)
    assert not d.is_duplicate("Why the iPhone Duo Broke Its Own Promise",
                              "I Tested the Cheapest Futuristic Gadgets", background)


def test_title_quality_prefers_concrete_hooks():
    seed = "iPhone Duo Fails JerryRigEverything Durability Test"
    good = "Why the iPhone Duo Broke Its Own Promise"
    vague = "What's Trending? iPhone Duo Is a Link Between Two Things"
    off = "Why Everyone Is Talking About This"
    assert d.title_quality(good, seed) > d.title_quality(vague, seed)
    assert d.title_quality(good, seed) > d.title_quality(off, seed)


def test_foreign_language_sources_are_skipped():
    assert not d.is_usable_seed(_yt_src("Apple Lanza Su Primer Iphone Plegable Duo Y Se Le Está Rompiendo"))
    assert d.is_usable_seed(_yt_src("Apple's first folding iPhone is already breaking"))


def test_topics_the_channel_just_covered_are_skipped():
    terms = ["iphone duo", "tech", "futuristic tech", "phone", "iphone"]
    bg = d.niche_terms("tech", terms) - d.specific_topic_words(terms)
    sources = [_yt_src("The iPhone Duo folding test is over"),
               _yt_src("I tried the world's thinnest phone")]
    seeds = d.select_seeds(sources, d.niche_terms("tech", terms), k=5, background=bg,
                           avoid_titles=["The iPhone Duo's Bizarre Comeback"])
    assert [s["_seed_title"] for s in seeds] == ["I tried the world's thinnest phone"]


def test_broad_words_are_not_search_terms():
    stoic = ["Marcus Aurelius on everyday life", "Stoicism for everyday life", "How to live a good life",
             "Ryan Holiday on Marcus Aurelius", "Stoic rules for life", "Marcus Aurelius: 9 stoic rules"]
    terms = d.channel_search_terms(stoic)
    assert "life" not in terms and "everyday life" not in terms
    assert "marcus aurelius" in terms


def test_viral_bar_scales_with_the_channel():
    hit_for_small = {"_views": 60_000, "_subs": 5_000, "_age_days": 5}
    assert d.evidence_points(hit_for_small) > 0                     # default bar: 20K
    assert d.evidence_points(hit_for_small, min_views=245_000) is None   # a 4.9M-avg channel


def test_only_proven_signals_when_there_are_enough():
    proven = [_yt_src(f"I tested the thinnest phone number {i} ever made",
                      url=f"https://youtube.com/watch?v=abcdefghij{i}", _views=900_000, _subs=100_000,
                      _age_days=5) for i in range(6)]
    unproven = [_yt_src("Cache phone trend winter thinnest", step="TikTok/Instagram Reels")]
    seeds = d.select_seeds(unproven + proven, d.niche_terms("phone", ["thinnest phone"]), k=10,
                           background=set())
    assert all(s.get("_views") for s in seeds)


def test_hinglish_and_search_pages_are_skipped():
    assert not d.is_usable_seed(_yt_src("Team Ke Phone Number Leak Kar Diye"))
    assert not d.is_usable_seed(_yt_src("Instagram Search: tech gadgets"))
    assert not d.is_usable_seed(_yt_src("Future Tech: The 3-in-1 Laundry Machine (Ai video)"))
    assert d.is_usable_seed(_yt_src("I Built the Most Futuristic All-in-One PC"))
    assert d.is_usable_seed(_yt_src("How to talk to me about folding phones"))   # English 'to', 'me'


def test_shorts_are_signals_but_not_proof():
    short = {"_views": 7_000_000, "_subs": 50_000, "_age_days": 3, "_short": True}
    assert d.evidence_points(short) == 0 and not d.is_proven(short)
    assert d.is_proven({"_views": 600_000, "_subs": 180_000, "_age_days": 8})


def test_channel_categories_decide_youtube_relevance():
    tech = d.niche_terms("tech", ["tech", "phone", "iphone"])
    themes = {"tech", "phon", "iphon"}
    sources = [
        _yt_src("Is Motorola... Back?", url="https://youtube.com/watch?v=aaaaaaaaaa1",
                _views=9_000_000, _subs=3_000_000, _age_days=10, _category="28"),
        _yt_src("Texas Tech Red Raiders vs. Utah Utes", url="https://youtube.com/watch?v=aaaaaaaaaa2",
                _views=1_700_000, _subs=1_500_000, _age_days=10, _category="17"),
    ]
    seeds = d.select_seeds(sources, tech, k=5, themes=themes, background=set(), categories={"28"})
    assert [s["_seed_title"] for s in seeds] == ["Is Motorola... Back?"]
    assert not d.is_usable_seed(_yt_src("MENCURI HP PALING MAHAL IPHONE KUPI Vs HP MURAH!"))


def test_more_foreign_titles_are_skipped():
    for t in ["PRINCIPIOS ESTÓICOS QUE VÃO MUDAR SUA VIDA", "COMO MORREU MARCO AURÉLIO?",
              "NADA PODRÁ QUITARTE LA PAZ SI TE ALEJAS A TIEMPO DE ESTAS 7 COSAS",
              "Rahasia Hidup Bahagia ala Kaisar Romawi: Marcus Aurellius",
              "650 కి.మీ నడిచి కృష్ణా నదిని ఈదిన పులి! Explorer Tiger Full Documentary"]:
        assert not d.is_usable_seed(_yt_src(t)), t
    for t in ["Give Me 13 Minutes And I'll Make You Dangerously Disciplined",
              "Chernobyl's Elephant's Foot Cracked. Should We Worry?", "Pokémon cards are a scam now"]:
        assert d.is_usable_seed(_yt_src(t)), t


def test_shares_subject_catches_drift():
    assert d.shares_subject("5 Opinions on the New Motorola Signature 27", "motorola signature 27 Unboxing & First Look")
    assert d.shares_subject("How Stoics Build Endurance", "Train Yourself to Endure")
    assert not d.shares_subject("Unboxing: My iPhone 8 vs iPhone 7", "motorola signature 27 First Look")
    assert not d.shares_subject("Why Are These Phases Only Running in 2027?", "NEW 2027 Best Phone Under 20000")
