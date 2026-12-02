"""Recommendation helpers for Larder.

Pure functions only: RSS fetching, LLM calls, prompt building, ranking.
app.py owns all state and decides what actually gets queued.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"

# Set by app.py from the Settings page (see apply_settings there). Module state
# rather than one more argument on every call: these are connection details,
# not part of what a ranking or embedding call means.
EMBED_MODEL = os.environ.get("YTDL_EMBED_MODEL", "")
API_KEY = ""


def _headers() -> dict:
    h = {"Content-Type": "application/json"}
    if API_KEY:
        h["Authorization"] = f"Bearer {API_KEY}"
    return h


def llm_warmup(base_url: str, model: str, timeout: int = 300) -> None:
    """First call after idle can include a full model load. Absorb it here
    with a generous timeout so the real calls run against a warm model."""
    llm_chat(base_url, model, [{"role": "user", "content": "Say OK."}],
             timeout=timeout, max_tokens=600)


def llm_chat(base_url: str, model: str, messages: list[dict],
             timeout: int = 240, max_tokens: int = 3000,
             force_json: bool = False) -> str:
    body = {"model": model, "messages": messages,
            "temperature": 0.4, "max_tokens": max_tokens,
            # reasoning models think for thousands of tokens on ranking tasks
            # and can exhaust the budget before writing any answer at all. Each
            # server has its own off switch and ignores the other's: llama.cpp
            # reads the template kwarg, LM Studio reads reasoning_effort
            # (on a 12B model: well under a second with it, ~20 s without)
            "chat_template_kwargs": {"enable_thinking": False},
            "reasoning_effort": "none"}
    if force_json:
        # grammar-constrain the answer to a JSON object. LM Studio rejects the
        # older {"type": "json_object"} with a 400; a json_schema holding a bare
        # object schema means the same and is accepted
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "answer", "schema": {"type": "object"}}}
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers=_headers())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["choices"][0]["message"]["content"] or ""


def extract_json(text: str):
    """LLMs wrap JSON in fences and thinking blocks; dig it out."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"<think>.*", "", text, flags=re.S)   # cut-off reasoning
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, re.S) or re.search(r"\[.*\]", text, re.S)
    if not m:
        raise ValueError(f"no JSON in model output ({len(text)} chars)")
    return json.loads(m.group(0))


def chat_turn(base_url: str, model: str, messages: list[dict],
              known_prefs: list[str], timeout: int = 120) -> dict:
    """One conversational turn for 'find me something'.

    Given the dialogue so far, the model either asks ONE short clarifying
    question (when the request is still vague) or decides it is specific enough
    and emits a search query. It also extracts any standing preferences the user
    states ('less reaction videos', 'more video essays'). Returns structured JSON."""
    sys = (
        "You help a user find videos to download. Hold a SHORT conversation. "
        "If their request is vague (e.g. just 'something sad'), ask ONE brief "
        "clarifying question and set action='ask'. If it is specific enough to "
        "search (either they were specific, or they answered your question), set "
        "action='search' and write a concise YouTube search query capturing the "
        "WHOLE conversation. Do not ask more than one or two questions total - "
        "prefer to search. Also detect any STANDING PREFERENCE the user states "
        "about their feed ('less X', 'more Y', 'stop showing Z') and return it in "
        "'prefs'; a one-off request for this search is NOT a standing preference. "
        "Reply in the user's own casual tone, one or two sentences. "
        "Respond with ONLY valid JSON: "
        '{"reply":"...","action":"ask|search","query":"...",'
        '"prefs":[{"text":"less reaction videos","polarity":"less","terms":["reaction"]}]}')
    if known_prefs:
        sys += "\n\nPreferences already saved (do not re-add): " + "; ".join(known_prefs)
    msgs = [{"role": "system", "content": sys}] + messages
    out = llm_chat(base_url, model, msgs, timeout=timeout, max_tokens=1500, force_json=True)
    data = extract_json(out)
    if not isinstance(data, dict):
        data = {}
    action = "search" if str(data.get("action")) == "search" else "ask"
    prefs = []
    for p in (data.get("prefs") or []):
        if isinstance(p, dict) and p.get("text"):
            prefs.append({"text": str(p["text"])[:200],
                          "polarity": "more" if p.get("polarity") == "more" else "less",
                          "terms": [str(t) for t in (p.get("terms") or []) if str(t).strip()][:8]})
    return {"reply": str(data.get("reply") or "").strip(),
            "action": action,
            "query": str(data.get("query") or "").strip()[:300],
            "prefs": prefs}


def embed(base_url: str, texts: list[str], timeout: int = 60) -> list[list[float]]:
    """Embeddings from a local embedding server (e.g. nomic-embed-text via Ollama on loopback).

    Raises on failure; callers fall back to the LLM-only path so a down embed
    server degrades the ranking rather than breaking it."""
    req = urllib.request.Request(
        base_url.rstrip("/") + "/embeddings",
        # Ollama refuses an embeddings call without a model name; the old
        # llama.cpp server ignored it, so it is only sent when configured
        data=json.dumps({"input": texts, **({"model": EMBED_MODEL} if EMBED_MODEL else {})}).encode(),
        headers=_headers())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)["data"]
    return [row["embedding"] for row in data]


def _cos(a: list[float], b: list[float]) -> float:
    s = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    return s / (na * nb) if na and nb else 0.0


def embed_rerank(base_url: str, candidates: list[dict], positives: list[str],
                 negatives: list[str], want: str, top_n: int,
                 saturated: set | None = None) -> list[dict]:
    """Stage one: score every candidate by embedding similarity.

    On an explicit request the request DOMINATES - taste barely factors, or
    "something sad" just returns the usual favourites tinted sad instead of new
    sad things. Taste is a light tie-break only. A novelty nudge also pushes down channels the user is
    already saturated with, so a mood request brings fresh sources. `negatives`
    carries both their rejects and their 'less X' preferences.

    nomic needs task prefixes: taste/request are 'search_query', candidates are
    'search_document'."""
    if not candidates:
        return candidates
    saturated = saturated or set()
    cand_vecs = embed(base_url, ["search_document: " + (c.get("title") or "")
                                 for c in candidates])
    pos_texts = ["search_query: " + t for t in positives[:40] if t]
    pos_centroid: list[float] = []
    if pos_texts:
        pv = embed(base_url, pos_texts)
        pos_centroid = [sum(col) / len(pv) for col in zip(*pv)]
    want_vec: list[float] = []
    if want:
        want_vec = embed(base_url, ["search_query: " + want])[0]
    neg_vecs = embed(base_url, ["search_query: " + t for t in negatives[:20] if t]) \
        if negatives else []

    scored = []
    for c, v in zip(candidates, cand_vecs):
        if want_vec:
            # the request is almost the whole score; taste is a 0.1 tie-break
            s = 0.9 * _cos(v, want_vec) + (0.1 * _cos(v, pos_centroid) if pos_centroid else 0.0)
        elif pos_centroid:
            s = _cos(v, pos_centroid)
        else:
            s = 0.0
        if neg_vecs:
            # their 'less X' preferences and rejects push candidates DOWN, hard
            s -= 0.5 * max(_cos(v, n) for n in neg_vecs)
        scored.append((s, c))
    scored.sort(key=lambda x: -x[0])

    # On a mood request, FRESH sources win outright - asking for "something sad"
    # should not bring back the channels the library is already full of (an
    # on-point title from one would otherwise out-score everything). Saturated channels only fill gaps if
    # there are not enough fresh candidates to reach top_n.
    if want_vec and saturated:
        fresh = [(sc, c) for sc, c in scored if (c.get("channel") or "") not in saturated]
        sat = [(sc, c) for sc, c in scored if (c.get("channel") or "") in saturated]
        ordered = fresh + sat
        return [c for _s, c in ordered[:top_n]]
    return [c for _s, c in scored[:top_n]]


def _parse_list(out: str, key: str) -> list:
    try:
        data = extract_json(out)
    except Exception:
        print(f"[reco] unparseable LLM output: {out[:400]!r}", flush=True)
        raise
    if isinstance(data, dict):
        data = data.get(key)
    if not isinstance(data, list):
        raise ValueError(f"model returned no list under {key!r}")
    return data


def build_profile(loved: list[tuple], fetched: list[tuple],
                  disliked: list[str], ignored: list[str],
                  cat_rates: dict | None = None) -> str:
    lines = []
    # Category finish-rates are a sharper steer than any list of titles: "the user
    # opens most of one category and none of another" tells the model where to
    # aim far better than 25 example titles do.
    if cat_rates:
        ranked = sorted(cat_rates.items(), key=lambda kv: -(kv[1][0] / max(kv[1][1], 1)))
        likes = [f"{c} ({e}/{t} opened)" for c, (e, t) in ranked if t and e / t >= 0.33]
        avoids = [f"{c} ({e}/{t})" for c, (e, t) in ranked if t and e / t < 0.15]
        if likes:
            lines.append("Categories the user ACTUALLY watches (open rate): " + ", ".join(likes))
        if avoids:
            lines.append("Categories pushed at them but the user ignores: " + ", ".join(avoids))
        if likes or avoids:
            lines.append("")
    if loved:
        lines.append("Rated UP by the user. These mark DIRECTIONS they enjoy; "
                     "serve the direction, do not fixate on any single item:")
        lines += [f"- {t}  ({ch})" for t, ch, _n in loved[:15]]
        lines.append("")
    lines.append("What they download and rewatch (fetch count = engagement):")
    lines += [f"- [{n}x] {t}  ({ch})" for t, ch, n in fetched[:25]]
    if disliked:
        lines.append("")
        lines.append("Rated DOWN by the user. Hard negative, avoid anything similar:")
        lines += [f"- {t}" for t in disliked[:15]]
    if ignored:
        lines.append("")
        lines.append("Auto-picked before but never touched (mild negative):")
        lines += [f"- {t}" for t in ignored[:10]]
    return "\n".join(lines)


def invent_queries(base_url: str, model: str, profile: str,
                   want: str = "") -> list[str]:
    """Searches to run. `want` is a free-text request from the user.

    The profile still goes in either way: a request is a steer, not a reset, so
    "something scary" should still come back shaped like things the user has liked.
    """
    if want:
        ask = (f'The user is ASKING FOR THIS RIGHT NOW: "{want}"\n'
               "Every query must serve that request. Use the profile above only to "
               "decide WHICH kind of it the user would like - channels, tone, length, "
               "format the user already rates highly. Do not drift to their usual topics if "
               "they do not match the request. Return 3 queries.")
    else:
        ask = ("Each query MUST target a different interest visible in the profile, "
               "and the LAST query must explore an adjacent area the profile does "
               "NOT yet show, to break the echo chamber.")
    out = llm_chat(base_url, model, [
        {"role": "system",
         "content": "You design short YouTube search queries that will surface "
                    "videos a specific user is likely to enjoy but has not seen. "
                    "Respond with ONLY valid JSON."},
        {"role": "user",
         "content": f"{profile}\n\nReturn a JSON object exactly like "
                    f'{{"queries": ["...", "..."]}} with 2 to 3 short YouTube '
                    f"search query strings. {ask}"},
    ], max_tokens=2500, force_json=True)
    return [str(q).strip() for q in _parse_list(out, "queries") if str(q).strip()][:3]


def _dur(c: dict) -> str:
    d = c.get("duration")
    return f", {int(d)//60}min" if d else ""


def _pick_list(out: str, candidates: list[dict], top_n: int) -> list[dict]:
    """The ranker's {"picks": [{"i", "reason", "confidence"}]} mapped back onto
    the candidates, in its order, without repeats or out-of-range numbers."""
    picks, seen = [], set()
    for p in _parse_list(out, "picks"):
        try:
            i = int(p.get("i"))
        except (TypeError, ValueError, AttributeError):
            continue
        if 0 <= i < len(candidates) and i not in seen:
            seen.add(i)
            picks.append({**candidates[i],
                          "reason": str(p.get("reason", "")).strip()[:200],
                          "confidence": str(p.get("confidence", "normal")).lower()})
        if len(picks) >= top_n:
            break
    return picks


def rank(base_url: str, model: str, profile: str,
         candidates: list[dict], top_n: int, want: str = "",
         avoid: list[str] | None = None) -> list[dict]:
    def _age(c):
        pos = c.get("pos")
        if pos is None:
            return "from search"
        return "latest upload" if pos == 0 else f"upload #{pos + 1}"
    menu = "\n".join(f'{i}. "{c["title"]}" ({c["channel"]}, {_age(c)}{_dur(c)})'
                     for i, c in enumerate(candidates))
    # Without this the ranker only ever sees the taste profile, so a request for
    # "something sad" came back as the library's usual genres, each one
    # justified with "you enjoyed the narrative campaigns in <game>". The request has to be
    # the filter and the profile the tie-breaker, not the other way round.
    steer = ("" if not want else
             f'\n\nTHE USER HAS ASKED FOR: "{want}"\n'
             "That request is the FILTER. Reject any candidate that does not match "
             "it, even one that fits the profile perfectly. Do NOT pick a video just "
             "because it is from a channel the user likes - their usual favourites are only "
             "valid if they genuinely match the request, and prefer creators NOT "
             "already all over their profile so the user discovers new things. If fewer than "
             "the requested number match, return fewer. Each reason must say how the "
             "pick matches the request.")
    if avoid:
        steer += ("\n\nHARD AVOID (standing user preferences - never pick these): "
                  + "; ".join(avoid))
    out = llm_chat(base_url, model, [
        {"role": "system",
         "content": "You pick which YouTube videos a specific user will most "
                    "enjoy, from their download history. Hard rules: spread the "
                    "picks across DIFFERENT channels and themes; never pick two "
                    "videos about the same thing; at most one pick may closely "
                    "echo any single rated item. Prefer recent uploads and fresh "
                    "finds; pick an older or search-sourced video ONLY when you "
                    "are confident the user will definitely like it, and then "
                    "mark it confidence high. Respond with ONLY valid JSON."},
        {"role": "user",
         "content": f"{profile}{steer}\n\nCANDIDATES:\n{menu}\n\n"
                    f'Pick the {top_n} best. Return a JSON object exactly like '
                    f'{{"picks": [{{"i": <candidate number>, "reason": "<one short '
                    f'sentence addressed to the user>", "confidence": "high" or '
                    f'"normal"}}]}}, best first, at most {top_n} picks. Reserve '
                    f'"high" for sure hits only.'},
    ], force_json=True)
    return _pick_list(out, candidates, top_n)


# --------------------------------------------------------------- learning ---
# A second lane with a taste of its own. The fun ranker asks "will the user enjoy
# it"; this one asks "will the user come out of it able to build something". They
# never share a profile: a finished 70-part course would otherwise turn the
# fun picks into tutorials, and a fun highlight clip that slipped into this
# lane would read as "the user learns from highlight clips".
def build_learn_profile(topics: list[str], style: list[str], avoid: list[str],
                        done: list[tuple], disliked: list[str],
                        ignored: list[str], built: list[tuple] | None = None) -> str:
    """`built` = (title, channel, what the user built): a video the user turned into
    something by hand says far more than one the user sat through."""
    lines = []
    if topics:
        lines.append("The user wants to LEARN these topics (tonight's focus first):")
        lines += [f"- {t}" for t in topics]
        lines.append("")
    if style:
        lines.append("They learn best from creators like these. Aim for that STYLE, a "
                     "builder who makes the thing on screen and explains how and why "
                     "as they go, not only these channels:")
        lines.append(", ".join(style))
        lines.append("")
    if built:
        lines.append("They BUILT something by hand from these, the strongest signal "
                     "there is. Find more that teach this way:")
        lines += [f"- {t}  ({ch}) -> built: {w}" for t, ch, w in built[:12]]
        lines.append("")
    if done:
        lines.append("Learning videos they finished or rated up:")
        lines += [f"- {t}  ({ch})" for t, ch in done[:20]]
        lines.append("")
    if disliked:
        lines.append("Rated DOWN as learning material, avoid anything similar:")
        lines += [f"- {t}" for t in disliked[:12]]
        lines.append("")
    if ignored:
        lines.append("Picked to learn from before but never opened (mild negative):")
        lines += [f"- {t}" for t in ignored[:10]]
        lines.append("")
    if avoid:
        lines.append("NEVER pick anything about: " + "; ".join(avoid))
    return "\n".join(lines).strip()


def invent_learn_queries(base_url: str, model: str, profile: str, n: int = 3) -> list[str]:
    out = llm_chat(base_url, model, [
        {"role": "system",
         "content": "You design short YouTube search queries that find videos a "
                    "specific user will LEARN from: hands-on builds, from-scratch "
                    "implementations, clear explanations of how something works. "
                    "Respond with ONLY valid JSON."},
        {"role": "user",
         "content": f"{profile}\n\nReturn a JSON object exactly like "
                    f'{{"queries": ["...", "..."]}} with {n} short YouTube search '
                    "queries. Each one targets a DIFFERENT topic from the list, "
                    "starting with the first. Word them the way builders title "
                    'their videos ("I built", "from scratch", "coding", "how X '
                    'works"), never as course, career or news searches.'},
    ], max_tokens=2000, force_json=True)
    return [str(q).strip() for q in _parse_list(out, "queries") if str(q).strip()][:n]


def rank_learn(base_url: str, model: str, profile: str,
               candidates: list[dict], top_n: int, topics: list[str] | None = None,
               timeout: int = 480) -> list[dict]:
    """`timeout` is long on purpose: this runs in the background, and in the
    daytime a shared LLM server is often busy (a short answer can take minutes
    when it is, while the same model ranks in well under a minute when idle).
    Each pick also names the topic it serves, so its card can say so."""
    topics = topics or []
    menu = "\n".join(f'{i}. "{c["title"]}" ({c["channel"]}{_dur(c)})'
                     for i, c in enumerate(candidates))
    tmenu = "\n".join(f"{k}. {t}" for k, t in enumerate(topics))
    out = llm_chat(base_url, model, [
        {"role": "system",
         "content": "You pick YouTube videos that will TEACH a specific user something "
                    "real, from a candidate list. Every pick must serve one of the "
                    "user's listed topics; a fine build video on anything else is a "
                    "reject. Good picks: someone builds, codes, trains or wires the "
                    "thing on screen and explains why it works, or one idea explained "
                    "clearly and in depth. Reject news, hype, reactions, podcasts and "
                    "interviews, 'top 10' lists, career or course advice, trailers, "
                    "and entertainment that teaches nothing. Spread the picks across "
                    "different topics and channels; never two videos about the same "
                    "thing. Age does not matter if the content still holds. If fewer "
                    "than asked are good, return fewer. Respond with ONLY valid JSON."},
        {"role": "user",
         "content": f"{profile}\n\n"
                    + (f"TOPIC NUMBERS:\n{tmenu}\n\n" if topics else "")
                    + f"CANDIDATES:\n{menu}\n\n"
                    f"Pick at most {top_n}. Return a JSON object exactly like "
                    f'{{"picks": [{{"i": <candidate number>, "t": <topic number it serves>, '
                    f'"reason": "<one short sentence telling the user what they will '
                    f'learn or see built>", "confidence": "high" or "normal"}}]}}, best first.'},
    ], timeout=timeout, force_json=True)
    picks = _pick_list(out, candidates, top_n)
    by_vid = {p["video_id"]: p for p in picks}
    for p in _parse_list(out, "picks"):
        try:
            i, k = int(p.get("i")), int(p.get("t"))
        except (TypeError, ValueError, AttributeError):
            continue
        if 0 <= i < len(candidates) and 0 <= k < len(topics):
            hit = by_vid.get(candidates[i]["video_id"])
            if hit:
                hit["topic"] = topics[k]       # the ranker's call beats the query it came from
    return picks


def suggest_build(base_url: str, model: str, title: str, transcript: str,
                  timeout: int = 300) -> str:
    """One small thing to build by hand from one video, read from what it
    actually says. A suggestion only: the user writes their own line, or takes this."""
    out = llm_chat(base_url, model, [
        {"role": "system",
         "content": "You turn one tutorial video into ONE small build the viewer can "
                    "do by hand in an evening, from memory, to prove they understood "
                    "it. The build uses the video's MAIN idea end to end: a small "
                    "working program, model or device that does something, never a "
                    "single setup step like loading data. Respond with ONLY valid JSON."},
        {"role": "user",
         "content": f'VIDEO: "{title}"\n\n'
                    + (f"WHAT IT SAYS (captions excerpt):\n{transcript}\n\n" if transcript else "")
                    + 'Return {"build": "<one line, at most 14 words, starting with a '
                    'verb, naming the concrete thing to build>"}. Use only what the video '
                    "covers. Code or hardware, no paid services, never \"watch\" or \"read\"."},
    ], timeout=timeout, max_tokens=400, force_json=True)
    data = extract_json(out)
    line = str((data or {}).get("build") or "").strip().strip('"').rstrip(".")
    return re.sub(r"\s+", " ", line)[:120]


# ------------------------------------------------------------ classifying ---
# Broad categories that cover a typical YouTube library.
# mood/genre for music only; drives the auto "Moods" groups on the Music tab
MUSIC_TAGS = ["nightcore", "lofi", "ost", "pop", "rock", "metal", "rap",
              "electronic", "classical", "instrumental", "ambient", "other"]
CATEGORIES = ["comedy", "gaming", "horror", "internet", "stories",
              "music", "tech", "news", "other"]


def classify(base_url: str, model: str, items: list[dict],
             timeout: int = 240) -> dict:
    """Tag a batch with one category each, plus a LISTENABLE flag.

    listenable is deliberately a separate axis from genre. A video essay and a
    gameplay clip can both be "gaming", but only one of them survives having the
    screen off, and that distinction is the entire point of the feature: it is
    what "audio only vids" actually means.
    """
    lines = [f'{i + 1}. "{it.get("title") or ""}" - channel: {it.get("channel_name") or "?"}'
             for i, it in enumerate(items)]
    # A yes/no "listenable" field came back TRUE for 14 of 14 on the first live run,
    # including city-builder gameplay and a flight-sim reaction video. Booleans invite
    # that bias. A three-way enum, with the visual option named first and worked
    # examples attached, forces an actual decision.
    prompt = (
        "Classify each video. Reply with JSON only, no prose:\n"
        '{"items":[{"n":1,"category":"comedy","watch":"audio_ok","music_tag":null}]}\n\n'
        f"category: exactly one of {', '.join(CATEGORIES)}\n"
        "  horror   = scary stories, true crime, unsettling documentary\n"
        "  stories  = narrated stories, lore, video essays, documentary\n"
        "  gaming   = gameplay, game news, game reviews\n"
        "  internet = drama, reactions, commentary on other people's content\n"
        "  comedy   = stand-up, sketches\n"
        "  music    = songs, performances, mixes\n"
        "  tech / news / other = as named\n\n"
        "watch: one of needs_screen, mixed, audio_ok\n"
        "  needs_screen = the picture carries the meaning and it is useless without it: "
        "gameplay, sports, cockpit or camera footage, visual tutorials, "
        "reaction-to-footage, anything built around what is on screen\n"
        "  mixed        = mostly talking, but you would miss things\n"
        "  audio_ok     = a narrator or speaker carries it end to end and nothing is "
        "lost with the screen off: scary stories, read stories, stand-up, podcasts, "
        "music, pure narration\n\n"
        "Examples:\n"
        '  "I built a city so big it broke the game" -> gaming, needs_screen\n'
        '  "Flying with a real pilot in a flight sim (REACTION)" -> gaming, needs_screen\n'
        '  "3 True Isolated Mansion Horror Stories Vol. 2" -> horror, audio_ok\n'
        '  "The Long Road Home | Part 3 | Stand-Up Special" -> comedy, audio_ok\n'
        '  "The 13 seconds that ended a YouTuber\'s career" -> internet, mixed\n\n'
        "Most gameplay is needs_screen. Do not mark everything audio_ok.\n\n"
        f"music_tag: ONLY when category is music, one of {', '.join(MUSIC_TAGS)}; "
        "otherwise null. nightcore = sped-up/pitched remixes titled Nightcore; "
        "ost = game/film soundtrack; lofi = chill beats; instrumental = no vocals.\n\n"
        + "\n".join(lines))
    out = llm_chat(base_url, model, [{"role": "user", "content": prompt}],
                   timeout=timeout, max_tokens=2000, force_json=True)
    data = extract_json(out)
    rows = data.get("items") if isinstance(data, dict) else data
    res: dict[str, dict] = {}
    for row in (rows or []):
        try:
            idx = int(row["n"]) - 1
        except (KeyError, ValueError, TypeError):
            continue
        if not (0 <= idx < len(items)):
            continue
        cat = str(row.get("category") or "other").lower().strip()
        watch = str(row.get("watch") or "").lower().strip()
        mt = str(row.get("music_tag") or "").lower().strip()
        res[items[idx]["id"]] = {
            "music_tag": (mt if mt in MUSIC_TAGS else "other") if cat == "music" else None,
            "category": cat if cat in CATEGORIES else "other",
            # stored in the 0/1 column: only a clean audio_ok counts
            "listenable": 1 if watch == "audio_ok" else 0,
            "watch": watch if watch in ("needs_screen", "mixed", "audio_ok") else "mixed",
        }
    return res
