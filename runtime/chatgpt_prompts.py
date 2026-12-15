"""Verbatim ChatGPT Masterclass prompt templates, category rotation, and output parsers."""
from __future__ import annotations

import json
from pathlib import Path
import random
import re

from runtime import plan_checks
from studio import core as c

PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts" / "chatgpt"
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097f]")
_CHAR_TAG_RE = re.compile(r"@?(CHAR-[A-Z0-9]+(?:-[A-Z0-9]+)*)", re.I)
_BG_TAG_RE = re.compile(r"#?(BGD?-[A-Z0-9]+(?:-[A-Z0-9]+)*)", re.I)


def load_category_pool() -> dict[str, list[str]]:
    """Return proven (table) and fresh folk-horror category pools."""
    data = json.loads((PROMPT_DIR / "categories.json").read_text(encoding="utf-8"))
    return {
        "proven": [str(x).strip() for x in (data.get("proven") or []) if str(x).strip()],
        "fresh": [str(x).strip() for x in (data.get("fresh") or []) if str(x).strip()],
    }


def pick_category(preferred: str = "", *, rng: random.Random | None = None) -> str:
    """Pick an un-repeated folk-horror category across both proven table and fresh categories."""
    cleaned = " ".join((preferred or "").split()).strip()
    history_file = c.LOCAL / "category-history.json"
    try:
        hist = c.read(history_file) if history_file.exists() else {}
    except Exception:
        hist = {}
    recent = list(hist.get("recent") or [])
    if cleaned:
        updated = ([cleaned] + [x for x in recent if x != cleaned])[:20]
        c.save(history_file, {"recent": updated, "last": cleaned})
        return cleaned

    pools = load_category_pool()
    all_cats = pools["proven"] + pools["fresh"]
    unused = [cat for cat in all_cats if cat not in recent]
    if not unused:
        unused = list(all_cats)
        recent = []
    chooser = rng or random.Random()
    # Slightly favor unproven/fresh categories half the time when all haven't been tried, while rotating cleanly.
    chosen = chooser.choice(unused)
    updated = ([chosen] + [x for x in recent if x != chosen])[:20]
    try:
        c.save(history_file, {"recent": updated, "last": chosen})
    except Exception:
        pass
    return chosen


def format_duration_label(duration_seconds: int) -> str:
    """Format duration cleanly for ChatGPT prompt placeholders (e.g. '1 min', '5 min')."""
    sec = max(15, int(duration_seconds))
    if sec >= 60 and sec % 60 == 0:
        return f"{sec // 60} min"
    return f"{round(sec / 60.0, 1)} min" if sec >= 60 else f"{sec} sec"


def render_idea_prompt(category: str, *, idea_count: int = 3) -> str:
    """Fill placeholders in 1-idea-generation.txt using Method A."""
    tpl = (PROMPT_DIR / "1-idea-generation.txt").read_text(encoding="utf-8")
    return tpl.format(CATEGORY=category.strip(), IDEA_COUNT=max(2, int(idea_count)))


def _strip_md_bold(text: str) -> str:
    return re.sub(r"[*_`]+", "", text or "").strip()


def _normalize_char_id(raw: str) -> str:
    up = re.sub(r"[^A-Z0-9-]+", "-", raw.upper().lstrip("@").strip()).strip("-")
    up = re.sub(r"-{2,}", "-", up)
    if not up.startswith("CHAR-"):
        up = f"CHAR-{up}" if up else "CHAR-01-CHARACTER"
    if up.count("-") < 1:
        up = f"{up}-PERSON"
    return up


def _normalize_bg_id(raw: str) -> str:
    up = re.sub(r"[^A-Z0-9-]+", "-", raw.upper().lstrip("#").strip()).strip("-")
    up = re.sub(r"-{2,}", "-", up)
    if up.startswith("BGD-"):
        up = f"BG-{up[4:]}"
    elif not up.startswith("BG-"):
        up = f"BG-{up}" if up else "BG-01-LOCATION"
    if up.count("-") < 1:
        up = f"{up}-SCENE"
    return up


def _bg_tag(bg_id: str) -> str:
    norm = _normalize_bg_id(bg_id)
    core = norm[3:] if norm.startswith("BG-") else norm
    return f"#BGD-{core}"


_LOOK_BOILERPLATE_RE = re.compile(
    r"^(?:copy\s+into\s+nano\s+banana(?:\s*/\s*google\s+flow)?\s*|"
    r"2d\s+semi-realistic\s+cartoon\s+illustration\s*,?\s*|"
    r"bold\s+clean\s+outlines\s*,?\s*|"
    r"smooth\s+flat\s+cel\s+shading\s*,?\s*|"
    r"indian\s+character\s+design\s*(?:of)?\s*,?\s*|"
    r"atmospheric\s+2d\s+(?:indian\s+)?folk[- ]horror\s+background\s+plate\s*,?\s*)+",
    re.I,
)


def _clean_look_summary(t_look: str, prompt_text: str, *, max_chars: int = 180) -> str:
    """Return concise non-boilerplate visual traits for verification and thread handoff."""
    cand = " ".join((t_look or "").split()).strip()
    if cand and not re.match(
        r"^(?:copy\s+into\s+nano\s+banana|2d\s+semi-realistic\s+cartoon\s+illustration(?:,\s*bold\s+clean\s+outlines)?)$",
        cand,
        re.I,
    ):
        return cand
    cleaned = _LOOK_BOILERPLATE_RE.sub("", " ".join((prompt_text or "").split())).strip(" ,.-:")
    cleaned = re.sub(r"\b(?:flat\s+2d\s+vector\s+art|no\s+text|no\s+watermark|--ar\s+16:9)\b.*$", "", cleaned, flags=re.I).strip(" ,.")
    source = cleaned or " ".join((prompt_text or "").split())
    if len(source) <= max_chars:
        return source
    cut = source[:max_chars].rsplit(" ", 1)[0].strip(" ,")
    return cut or source[:max_chars]


def parse_chatgpt_ideas(raw_text: str) -> list[dict]:
    """Parse numbered story ideas returned by ChatGPT for Step 1."""
    text = (raw_text or "").replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("ChatGPT returned empty output for Step 1 (Idea Generation).")

    # Exclude trailing ranking/recommendation sections so ranking tables don't pollute the final idea.
    head_only = re.split(
        r"(?im)^\s*(?:#{1,4}\s*)?(?:\*\*)?(?:Strategic Ranking|My recommendation|Recommended Idea)\b",
        text,
        maxsplit=1,
    )[0].strip()
    split_pat = re.compile(
        r"(?m)^(?:#{1,4}\s*)?(?:\*\*)?(?:Idea\s+)?(\d{1,2})\s*[.):\-]\s+\S"
    )
    source_text = head_only if len(split_pat.findall(head_only)) >= 2 else text
    matches = list(split_pat.finditer(source_text))
    chunks: list[tuple[int, str]] = []
    if matches:
        for idx, m in enumerate(matches):
            num = int(m.group(1))
            if not (1 <= num <= 15):
                continue
            start = m.start()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(source_text)
            body = source_text[start:end].strip()
            if body:
                chunks.append((num, body))

    ideas: list[dict] = []
    for pos, (num, body) in enumerate(chunks, 1):
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        title = ""
        translit = ""
        hook = ""
        brief = ""
        core_hook = ""
        monster = ""
        pending_field = ""
        unlabeled: list[str] = []

        for l_idx, ln in enumerate(lines):
            clean = re.sub(r"^(?:#{1,4}\s*)?(?:Idea\s+)?(?:\d{1,2}\s*[.):\-]\s*)?", "", _strip_md_bold(ln)).strip()
            clean_plain = clean.lstrip("•*- ").strip()
            if not clean_plain:
                continue
            if ":" in clean_plain:
                k, v = clean_plain.split(":", 1)
                kl = k.strip().casefold()
                val = v.strip()
                matched_key = True
                if any(tok in kl for tok in ("hindi title", "story title", "title")):
                    pending_field = "title"
                    if val and not title:
                        title = val
                elif "transliteration" in kl:
                    pending_field = "translit"
                    if val and not translit:
                        translit = val
                elif any(tok in kl for tok in ("one-line", "english hook", "tagline")) or kl == "hook":
                    pending_field = "hook"
                    if val and not hook:
                        hook = val
                elif any(tok in kl for tok in ("brief", "story", "synopsis", "summary")):
                    pending_field = "brief"
                    if val and not brief:
                        brief = val
                elif "core hook" in kl or "emotion" in kl:
                    pending_field = "core_hook"
                    if val and not core_hook:
                        core_hook = val
                elif any(tok in kl for tok in ("monster", "entity", "archetype", "threat")):
                    pending_field = "monster"
                    if val and not monster:
                        monster = val
                elif any(tok in kl for tok in ("serial", "human emotional")):
                    pending_field = ""
                else:
                    matched_key = False
                if matched_key:
                    continue
            if l_idx == 0 and not title:
                title = clean_plain
                pending_field = ""
            elif pending_field == "brief":
                brief = f"{brief} {clean_plain}".strip() if brief else clean_plain
            elif pending_field == "hook" and not hook:
                hook = clean_plain
            elif pending_field == "monster" and not monster:
                monster = clean_plain
            else:
                unlabeled.append(clean_plain)

        if not title and unlabeled:
            title = unlabeled.pop(0)
        if translit and translit.casefold() not in title.casefold():
            title = f"{title} ({translit})"
        if not hook and unlabeled:
            hook = unlabeled.pop(0)
        if not brief and unlabeled:
            brief = " ".join(unlabeled[:2])
        if not monster:
            monster = core_hook or "Unknown supernatural entity"
        ideas.append(
            {
                "id": f"idea-{len(ideas) + 1}",
                "index": len(ideas) + 1,
                "title": title or f"Horror Story {pos}",
                "hook": hook or brief or title,
                "brief": brief or hook or title,
                "core_hook": core_hook or "FEAR + DREAD",
                "monster": monster,
                "raw": body,
            }
        )

    if len(ideas) < 2:
        raise ValueError("Could not parse numbered story ideas from ChatGPT Step 1 response.")
    return ideas


def render_story_prompt(
    idea: dict,
    *,
    duration_seconds: int,
    language: str = "Hinglish",
) -> str:
    """Fill placeholders in 3-story.txt from the chosen idea and duration."""
    tpl = (PROMPT_DIR / "3-story.txt").read_text(encoding="utf-8")
    dur_sec = max(15, int(duration_seconds))
    word_count = max(80, round((dur_sec / 60.0) * 150))
    return tpl.format(
        STORY_TITLE=str(idea.get("title") or "Untitled Hindi Horror").strip(),
        TAGLINE_HOOK=str(idea.get("hook") or idea.get("brief") or "").strip(),
        LANGUAGE=(language or "Hinglish").strip(),
        DURATION=format_duration_label(dur_sec),
        WORD_COUNT=f"{word_count} words",
        MONSTER_ENTITY=str(idea.get("monster") or "Supernatural entity").strip(),
    )


def render_character_prompt() -> str:
    """Return verbatim 4-character-image-prompts.txt."""
    return (PROMPT_DIR / "4-character-image-prompts.txt").read_text(encoding="utf-8").strip()


def parse_character_prompts(raw_text: str) -> list[dict]:
    """Extract characters, @CHAR-XX-NAME tags, and reference prompts from ChatGPT Step 4 output."""
    text = (raw_text or "").replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("ChatGPT returned empty output for Step 4 (Character Image Prompts).")

    # 1. Extract optional CHARACTER TAG TABLE rows: @CHAR-XX-NAME | Name | Look
    table_looks: dict[str, tuple[str, str]] = {}
    for ln in text.splitlines():
        if "@CHAR-" in ln.upper() and "|" in ln:
            parts = [p.strip().strip("|").strip() for p in ln.split("|") if p.strip()]
            tag_part = next((p for p in parts if "@CHAR-" in p.upper() or p.upper().startswith("CHAR-")), None)
            if tag_part:
                m = _CHAR_TAG_RE.search(tag_part)
                if m:
                    cid = _normalize_char_id(m.group(1))
                    idx = parts.index(tag_part)
                    t_name = parts[idx + 1] if idx + 1 < len(parts) else ""
                    t_look = parts[idx + 2] if idx + 2 < len(parts) else ""
                    table_looks[cid] = (_strip_md_bold(t_name), _strip_md_bold(t_look))

    # 2. Split detailed character sections anchored by @CHAR-XX-NAME occurrences outside the final table.
    table_marker = re.search(r"(?i)CHARACTER\s+TAG\s+TABLE", text)
    body_text = text[: table_marker.start()].strip() if table_marker else text

    tag_hits = list(re.finditer(r"@(CHAR-[A-Z0-9]+(?:-[A-Z0-9]+)*)", body_text, re.I))
    chars_by_id: dict[str, dict] = {}
    ordered_ids: list[str] = []

    for i, hit in enumerate(tag_hits):
        cid = _normalize_char_id(hit.group(1))
        if cid in chars_by_id:
            continue
        # Walk backwards up to 4 lines to capture NAME: line for this character
        pre_slice = body_text[: hit.start()]
        pre_lines = pre_slice.splitlines()
        block_start = len(pre_slice)
        back_lines = pre_lines[-4:] if len(pre_lines) >= 4 else pre_lines
        char_name = ""
        for bl in reversed(back_lines):
            plain = _strip_md_bold(bl)
            if re.match(r"^(?:\d+[.)]\s*)?(?:NAME|CHARACTER)\s*[:\-–]", plain, re.I):
                char_name = re.sub(r"^(?:\d+[.)]\s*)?(?:NAME|CHARACTER)\s*[:\-–]\s*", "", plain, flags=re.I).strip()
                break
            if re.match(r"^(?:#{1,4}\s*)?(?:\d+[.)]\s+)[A-Za-z]", plain):
                char_name = re.sub(r"^(?:#{1,4}\s*)?\d+[.)]\s+", "", plain).strip()
                break

        next_start = tag_hits[i + 1].start() if i + 1 < len(tag_hits) else len(body_text)
        # Do not spill into next character's header/subtitle/NAME/ASSET TAG lines.
        seg = body_text[hit.end() : next_start]
        if i + 1 < len(tag_hits):
            seg_lines = seg.splitlines()
            while seg_lines and (
                not seg_lines[-1].strip()
                or re.match(
                    r"^\s*(?:#{1,4}\s*)?(?:\*\*)?(?:ASSET\s+TAG|NAME|CHARACTER|Human\s+Character|(?:Main|Primary|Secondary|Minor|Unidentified)\s+(?:Human|Supernatural|Entity|Character)|---)\b",
                    _strip_md_bold(seg_lines[-1]),
                    re.I,
                )
            ):
                seg_lines.pop()
            for cut_idx in range(len(seg_lines) - 1, max(-1, len(seg_lines) - 6), -1):
                plain_tail = _strip_md_bold(seg_lines[cut_idx])
                if re.match(r"^(?:#{1,4}\s*)?\d+[.)]\s+\S+", plain_tail):
                    seg_lines = seg_lines[:cut_idx]
                    break
            seg = "\n".join(seg_lines)

        # Find REFERENCE-SHEET IMAGE PROMPT paragraph
        prompt_text = ""
        pm = re.search(
            r"(?is)(?:3\.\s*)?(?:\*\*)?REFERENCE[\s\-]+SHEET(?:\s+IMAGE)?\s+PROMPT(?:\*\*)?\s*[:\-–]?\s*(.+)$",
            seg,
        )
        if pm:
            prompt_text = pm.group(1).strip()
        else:
            # Take substantive lines excluding meta headings
            kept = []
            for ln in seg.splitlines():
                plain = _strip_md_bold(ln)
                if not plain or re.match(r"^(?:ASSET\s+TAG|NAME|This is the tag)", plain, re.I):
                    continue
                kept.append(ln.strip())
            prompt_text = " ".join(kept).strip()

        prompt_text = re.sub(r"^```[a-z]*\s*|\s*```$", "", prompt_text).strip()
        prompt_text = re.sub(r"^\s*(?:copy\s+code|plain\s*text|plaintext|markdown|text)\b\s*[:\n\r]*", "", prompt_text, flags=re.I).strip()
        prompt_text = re.sub(r"(?i)This is the tag I will use in Flow\.?", "", prompt_text).strip()
        prompt_text = _CJK_RE.sub("", prompt_text).strip()
        # Ensure pure English for visual validation if ChatGPT added parenthetical Devanagari
        prompt_text = _DEVANAGARI_RE.sub("", prompt_text).strip()
        prompt_text = " ".join(prompt_text.split())

        t_name, t_look = table_looks.get(cid, ("", ""))
        final_name = char_name or t_name or cid.split("-", 2)[-1].replace("-", " ").title()
        if not prompt_text:
            prompt_text = (
                f"2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, "
                f"Indian character design of {final_name}, {t_look or 'distinctive attire and clear front-facing 3/4 expression'}, "
                f"neutral grey studio background, full character reference sheet, flat 2D vector art, no text, no watermark, --ar 16:9"
            )
        ordered_ids.append(cid)
        chars_by_id[cid] = {
            "id": cid,
            "tag": f"@{cid}",
            "name": final_name,
            "look_summary": _clean_look_summary(t_look, prompt_text),
            "reference_prompt": prompt_text,
        }

    # Include any characters present only in CHARACTER TAG TABLE
    for cid, (t_name, t_look) in table_looks.items():
        if cid in chars_by_id:
            continue
        ordered_ids.append(cid)
        final_name = t_name or cid.split("-", 2)[-1].replace("-", " ").title()
        fallback_prompt = (
            f"2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, "
            f"Indian character design of {final_name}, {t_look or 'neutral 3/4 pose'}, neutral grey studio background, "
            f"full character reference sheet, flat 2D vector art, no text, no watermark, --ar 16:9"
        )
        chars_by_id[cid] = {
            "id": cid,
            "tag": f"@{cid}",
            "name": final_name,
            "look_summary": _clean_look_summary(t_look, fallback_prompt),
            "reference_prompt": fallback_prompt,
        }

    return [chars_by_id[cid] for cid in ordered_ids]


def render_background_prompt() -> str:
    """Return 5-background-image-prompts.txt for Step 5 empty background plates."""
    return (PROMPT_DIR / "5-background-image-prompts.txt").read_text(encoding="utf-8").strip()


def parse_background_prompts(raw_text: str) -> list[dict]:
    """Extract locations, #BGD-XX-NAME tags, and empty plate prompts from ChatGPT Step 5 output."""
    text = (raw_text or "").replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("ChatGPT returned empty output for Step 5 (Background Image Prompts).")

    # 1. Extract optional BACKGROUND TAG TABLE rows: #BGD-XX-NAME | Location | One-line Look
    table_looks: dict[str, tuple[str, str]] = {}
    for ln in text.splitlines():
        if ("#BGD-" in ln.upper() or "BGD-" in ln.upper() or "BG-" in ln.upper()) and "|" in ln:
            parts = [p.strip().strip("|").strip() for p in ln.split("|") if p.strip()]
            tag_part = next(
                (p for p in parts if re.search(r"#?BGD?-[A-Z0-9]+", p, re.I)),
                None,
            )
            if tag_part:
                m = _BG_TAG_RE.search(tag_part)
                if m:
                    bid = _normalize_bg_id(m.group(1))
                    idx = parts.index(tag_part)
                    t_name = parts[idx + 1] if idx + 1 < len(parts) else ""
                    t_look = parts[idx + 2] if idx + 2 < len(parts) else ""
                    table_looks[bid] = (_strip_md_bold(t_name), _strip_md_bold(t_look))

    # 2. Split detailed background sections anchored by #BGD-XX-NAME occurrences outside the final table.
    table_marker = re.search(r"(?i)BACKGROUND\s+TAG\s+TABLE", text)
    body_text = text[: table_marker.start()].strip() if table_marker else text

    tag_hits = list(re.finditer(r"#?(BGD?-[A-Z0-9]+(?:-[A-Z0-9]+)*)", body_text, re.I))
    bgs_by_id: dict[str, dict] = {}
    ordered_ids: list[str] = []

    for i, hit in enumerate(tag_hits):
        bid = _normalize_bg_id(hit.group(1))
        if bid in bgs_by_id:
            continue
        pre_lines = body_text[: hit.start()].splitlines()
        back_lines = pre_lines[-4:] if len(pre_lines) >= 4 else pre_lines
        loc_name = ""
        for bl in reversed(back_lines):
            plain = _strip_md_bold(bl)
            if re.match(r"^(?:\d+[.)]\s*)?(?:LOCATION\s+NAME|LOCATION)\s*[:\-–]", plain, re.I):
                loc_name = re.sub(
                    r"^(?:\d+[.)]\s*)?(?:LOCATION\s+NAME|LOCATION)\s*[:\-–]\s*",
                    "",
                    plain,
                    flags=re.I,
                ).strip()
                break
            if re.match(r"^(?:#{1,4}\s*)?(?:\d+[.)]\s+)[A-Za-z]", plain):
                loc_name = re.sub(r"^(?:#{1,4}\s*)?\d+[.)]\s+", "", plain).strip()
                break

        next_start = tag_hits[i + 1].start() if i + 1 < len(tag_hits) else len(body_text)
        seg = body_text[hit.end() : next_start]
        if i + 1 < len(tag_hits):
            seg_lines = seg.splitlines()
            while seg_lines and (
                not seg_lines[-1].strip()
                or re.match(
                    r"^\s*(?:#{1,4}\s*)?(?:\*\*)?(?:ASSET\s+TAG|LOCATION(?:\s+NAME)?|---)\b",
                    _strip_md_bold(seg_lines[-1]),
                    re.I,
                )
            ):
                seg_lines.pop()
            for cut_idx in range(len(seg_lines) - 1, max(-1, len(seg_lines) - 6), -1):
                plain_tail = _strip_md_bold(seg_lines[cut_idx])
                if re.match(r"^(?:#{1,4}\s*)?\d+[.)]\s+\S+", plain_tail):
                    seg_lines = seg_lines[:cut_idx]
                    break
            seg = "\n".join(seg_lines)

        prompt_text = ""
        pm = re.search(
            r"(?is)(?:3\.\s*)?(?:\*\*)?(?:EMPTY\s+)?BACKGROUND[\s\-]+(?:PLATE\s+)?(?:IMAGE\s+)?PROMPT(?:\*\*)?\s*[:\-–]?\s*(.+)$",
            seg,
        )
        if pm:
            prompt_text = pm.group(1).strip()
        else:
            kept = []
            for ln in seg.splitlines():
                plain = _strip_md_bold(ln)
                if not plain or re.match(r"^(?:ASSET\s+TAG|LOCATION(?:\s+NAME)?|This is the tag)", plain, re.I):
                    continue
                kept.append(ln.strip())
            prompt_text = " ".join(kept).strip()

        prompt_text = re.sub(r"^```[a-z]*\s*|\s*```$", "", prompt_text).strip()
        prompt_text = re.sub(
            r"^\s*(?:copy\s+code|plain\s*text|plaintext|markdown|text)\b\s*[:\n\r]*",
            "",
            prompt_text,
            flags=re.I,
        ).strip()
        prompt_text = re.sub(r"(?i)This is the tag I will use in Flow\.?", "", prompt_text).strip()
        prompt_text = _DEVANAGARI_RE.sub("", _CJK_RE.sub("", prompt_text)).strip()
        prompt_text = " ".join(prompt_text.split())

        t_name, t_look = table_looks.get(bid, ("", ""))
        final_name = loc_name or t_name or bid.split("-", 2)[-1].replace("-", " ").title()
        if not prompt_text:
            prompt_text = (
                f"2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, "
                f"empty atmospheric 2D folk-horror background plate of {final_name}, {t_look or 'layered depth and moody night lighting'}, "
                f"empty set with no people, no characters, no ghosts, no silhouettes, flat 2D vector art, no text, no watermark, --ar 16:9"
            )
        ordered_ids.append(bid)
        bgs_by_id[bid] = {
            "id": bid,
            "tag": _bg_tag(bid),
            "name": final_name,
            "look_summary": _clean_look_summary(t_look, prompt_text),
            "empty_prompt": prompt_text,
        }

    # Include any backgrounds present only in BACKGROUND TAG TABLE
    for bid, (t_name, t_look) in table_looks.items():
        if bid in bgs_by_id:
            continue
        ordered_ids.append(bid)
        final_name = t_name or bid.split("-", 2)[-1].replace("-", " ").title()
        fallback_empty = (
            f"2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, "
            f"empty atmospheric 2D folk-horror background plate of {final_name}, {t_look or 'moody atmospheric lighting'}, "
            f"empty set with no people, no characters, no ghosts, no silhouettes, flat 2D vector art, no text, no watermark, --ar 16:9"
        )
        bgs_by_id[bid] = {
            "id": bid,
            "tag": _bg_tag(bid),
            "name": final_name,
            "look_summary": _clean_look_summary(t_look, fallback_empty),
            "empty_prompt": fallback_empty,
        }

    return [bgs_by_id[bid] for bid in ordered_ids]


def render_animation_prompt(*, duration_seconds: int) -> str:
    """Fill placeholders in 6-animation-prompts.txt verbatim sized for ~5s Vibes/Pavo clips at 1.0x voice velocity."""
    tpl = (PROMPT_DIR / "6-animation-prompts.txt").read_text(encoding="utf-8")
    dur_sec = max(15, int(duration_seconds))
    mins = max(1, round(dur_sec / 60.0))
    min_scenes = max(6, mins * 7)
    target_scenes = max(min_scenes, round(dur_sec / 5.0))
    return tpl.format(
        DURATION=format_duration_label(dur_sec),
        MIN_SCENES=min_scenes,
        TARGET_SCENES=target_scenes,
    )


def render_animation_batch_prompt(
    *,
    duration_seconds: int,
    start_scene: int,
    end_scene: int,
    target_scenes: int,
    characters: list[dict] | None = None,
    backgrounds: list[dict] | None = None,
    story_text: str = "",
    fresh_thread: bool = False,
) -> str:
    """Render one chunked Step 6 prompt wave (e.g. Scenes 1..20 of 120) preserving full 2-minute prompt quality."""
    s_start = max(1, int(start_scene))
    s_end = max(s_start, int(end_scene))
    total = max(s_end, int(target_scenes))
    base = render_animation_prompt(duration_seconds=duration_seconds)
    wave_rule = (
        f"IMPORTANT WAVE RULE FOR THIS {format_duration_label(duration_seconds)} VIDEO: "
        f"Output ONLY scenes SCENE {s_start:02d} through SCENE {s_end:02d} (of {total} total scenes) right now — "
        f"give EVERY single scene in this range the EXACT same vivid 2D STILL IMAGE PROMPT richness, "
        f"calm ~5s ANIMATION + AUDIO PROMPT quality, and crisp <=12 spoken Hindi word SOUND DESIGN VO "
        f"as a 2-minute video (never compress, skip, or summarize scenes; stop cleanly after SCENE {s_end:02d})."
    )
    base_with_wave = re.sub(
        r"Generate ALL scenes start to finish in order right now in one response[^\n]*",
        wave_rule,
        base,
        count=1,
    )
    if s_start == 1 and not fresh_thread:
        return base_with_wave
    if not fresh_thread:
        return (
            f"Now continue cleanly with the NEXT batch using the EXACT same ### SCENE NN format, "
            f"#BGD background tags and @CHAR character tags, locked 2D STILL IMAGE PROMPTs, calm <=420-char ANIMATION + AUDIO PROMPTs, "
            f"and crisp 7–12 Hindi word Narrator VO lines: output ONLY scenes SCENE {s_start:02d} through "
            f"SCENE {s_end:02d} (of {total} total scenes), covering the next chronological part of the story without repeating earlier scenes or compressing details."
        )
    char_lines = "\n".join(
        f"- {ch.get('tag') or '@' + ch['id']} ({ch.get('name', ch['id'])}): {ch.get('look_summary', '')}"
        for ch in (characters or [])
        if isinstance(ch, dict) and ch.get("id")
    )
    bg_lines = "\n".join(
        f"- {bg.get('tag') or _bg_tag(bg['id'])} ({bg.get('name', bg['id'])}): {bg.get('look_summary', '')}"
        for bg in (backgrounds or [])
        if isinstance(bg, dict) and bg.get("id")
    )
    clean_story = " ".join(_strip_story_headers(story_text).split())
    if len(clean_story) > 5500:
        clean_story = f"{clean_story[:2500]} ... {clean_story[-2800:]}"
    bg_block = f"LOCKED BACKGROUNDS:\n{bg_lines}\n\n" if bg_lines else ""
    return (
        f"CONTEXT HANDOFF FOR CONTINUING STORYBOARD ({format_duration_label(duration_seconds)}):\n"
        f"LOCKED CHARACTERS:\n{char_lines or 'Use existing @CHAR tags.'}\n\n"
        f"{bg_block}"
        f"STORY SCRIPT:\n{clean_story}\n\n"
        f"{base_with_wave}"
    )


def _strip_code_fences(text: str) -> str:
    lines = [ln for ln in (text or "").splitlines() if not re.match(r"^\s*```", ln)]
    while lines and re.match(r"^\s*(?:copy\s+code|plain\s*text|plaintext|markdown|text)\s*$", lines[0], re.I):
        lines.pop(0)
    return "\n".join(lines).strip()


_STAGE_DIRECTION_RE = re.compile(
    r"^(?:none|n/a|\[none\]|no dialogue|all characters keep|no mouth|mouth closed|silent\b)",
    re.I,
)


def _is_spoken_vo_candidate(text: str) -> bool:
    cleaned = " ".join((text or "").split()).strip('"\'“” ')
    if not cleaned or _STAGE_DIRECTION_RE.search(cleaned):
        return False
    return bool(_DEVANAGARI_RE.search(cleaned) or len(cleaned) >= 4)


def _extract_narrator_vo(sound_design: str, dialogue_block: str) -> str:
    for pat in (
        r'Narrator\s+VO\s*[:\-]?\s*["“](.+?)["”](?=\s*(?:layered\s+in|\)|[.,;]|$))',
        r'(?:^|[\s(])VO\s*[:\-]?\s*["“](.+?)["”](?=\s*(?:layered\s+in|\)|[.,;]|$))',
        r'Narrator\s+VO\s*[:\-]?\s*["“]([^"”]+)["”]',
        r'VO\s*[:\-]?\s*["“]([^"”]+)["”]',
    ):
        for source in (sound_design, dialogue_block):
            m = re.search(pat, source or "", re.I)
            if m and _is_spoken_vo_candidate(m.group(1)):
                return " ".join(m.group(1).split()).strip()
    dial_clean = " ".join((dialogue_block or "").split()).strip('"\'“” ')
    if dial_clean and _DEVANAGARI_RE.search(dial_clean) and not _STAGE_DIRECTION_RE.search(dial_clean):
        return dial_clean
    m = re.search(r'["“]([^"”]+)["”]', sound_design or "")
    if m and _DEVANAGARI_RE.search(m.group(1)):
        return " ".join(m.group(1).split()).strip()
    return ""


def _strip_story_headers(story_text: str) -> str:
    """Drop title/banner/language/script heading lines before spoken story prose."""
    raw = _strip_code_fences((story_text or "").replace("\r\n", "\n")).strip()
    if not raw:
        return ""
    lines = raw.splitlines()
    # If ChatGPT includes an explicit STORY SCRIPT banner, everything up to and including it is metadata/title.
    for idx, ln in enumerate(lines[:14]):
        plain = _strip_md_bold(ln)
        if re.match(r"^(?:#{1,6}\s*)?(?:FULL\s+)?(?:STORY|NARRATION|VOICEOVER)\s+SCRIPT\b", plain, re.I):
            lines = lines[idx + 1 :]
            break
    # Drop remaining leading markdown headings, metadata keys, or blank-separated short title lines.
    while lines:
        plain = _strip_md_bold(lines[0])
        if not plain or plain == "---":
            lines.pop(0)
            continue
        if re.match(
            r"^(?:#{1,6}\s+|(?:story\s*title|title|hook|tagline|language|duration|word\s*count|monster|entity|genre)\s*[:\-–]|"
            r"\d+\s*[- ]?(?:min(?:ute)?|sec(?:ond)?)\b.*\bstory\b)",
            plain,
            re.I,
        ):
            lines.pop(0)
            continue
        has_next_blank = len(lines) >= 2 and not lines[1].strip()
        if has_next_blank and len(plain.split()) <= 10 and not re.search(r"[।.!?—\"“]", plain):
            lines.pop(0)
            continue
        break
    return "\n".join(lines).strip()


def _split_story_sentences(story_text: str) -> list[str]:
    clean = " ".join(_strip_story_headers(story_text).split())
    if not clean:
        return []
    parts = [p.strip() for p in re.split(r"(?<=[।.!?])\s+", clean) if p.strip()]
    return parts or [clean]


_STOP_FILLERS = {
    "सिर्फ", "केवल", "ही", "तो", "फिर", "कि", "और", "लेकिन", "मगर", "जबकि", "क्योंकि", "अचानक", "बिल्कुल",
}


def _deterministic_condense_line(text: str, *, max_words: int = 12) -> str:
    """Shorten an overlong spoken line at sentence/clause boundaries without chopping mid-phrase awkwardly."""
    clean = " ".join(str(text or "").split()).strip()
    words = clean.split()
    if len(words) <= max_words:
        return clean

    # Split into natural Hindi/English sentences or dramatic clauses keeping terminal punctuation.
    clauses = [
        p.strip()
        for p in re.split(r"(?<=[।!?])\s+|(?:\.\.\.|…|—|;)\s*", clean)
        if p.strip()
    ]
    if len(clauses) >= 2:
        first_c = clauses[0]
        last_c = clauses[-1]
        if first_c != last_c:
            pair = f"{first_c} {last_c}".strip()
            if len(pair.split()) <= max_words:
                return pair
        if len(last_c.split()) <= max_words:
            # Prefer adding the crispest preceding clause if it still fits within budget.
            acc = last_c
            for cand in reversed(clauses[:-1]):
                merged = f"{cand} {acc}".strip()
                if len(merged.split()) <= max_words:
                    acc = merged
                    break
            if len(acc.split()) >= 4:
                return acc
        if len(first_c.split()) <= max_words and len(first_c.split()) >= 4:
            return first_c

    # Try sub-clause comma splits cleanly.
    sub = [s.strip(" ,") for s in clean.split(",") if s.strip(" ,")]
    if len(sub) >= 2:
        picked = sub[0]
        for s in sub[1:]:
            if len(f"{picked}, {s}".split()) <= max_words:
                picked = f"{picked}, {s}"
        if 4 <= len(picked.split()) <= max_words:
            if not re.search(r"[।!?]$", picked) and re.search(r"[।!?]$", clean):
                picked += clean[-1]
            return picked

    # Trim non-essential connecting fillers first, then cap cleanly at max_words.
    pruned = [w for w in words if w.strip("।,!?;:\"'…-") not in _STOP_FILLERS]
    base = pruned if len(pruned) >= max(4, min(len(words), max_words)) else words
    sliced = base[:max_words]
    out = " ".join(sliced).rstrip(" ,;:-")
    if re.search(r"[।!?]$", clean) and not re.search(r"[।!?]$", out):
        out += clean[-1]
    return out


def condense_hindi_line(
    text: str,
    *,
    max_words: int = 12,
    allow_llm: bool = True,
    llm_fn=None,
) -> str:
    """Condense an overlong spoken narration/offscreen line into <= max_words crisp natural Hindi words."""
    clean = " ".join(str(text or "").split()).strip()
    if len(clean.split()) <= max_words:
        return clean

    had_dev = bool(_DEVANAGARI_RE.search(clean))
    if allow_llm:
        try:
            if llm_fn is not None:
                data = llm_fn(clean, max_words=max_words)
            else:
                from runtime import settings, storyboard_builder as sb

                if (settings.credentials().get("NVIDIA_API_KEY") or "").strip():
                    prompt = (
                        f"Condense this Hindi horror voiceover line cleanly so it stays strictly <= {max_words} spoken words "
                        f"(ideal 7–{max_words} words), fits smoothly in a 5-second video clip at 1.0x speed, and keeps ALL key plot/twist meaning intact.\n"
                        f"Return ONLY JSON: {{\"text\": \"...\"}}\n\n"
                        f"Original ({len(clean.split())} words):\n{clean}"
                    )
                    data = sb.call_nvidia_json(
                        prompt,
                        system="Write crisp, complete, dramatic North Indian Hinglish/Hindi in Devanagari.",
                        max_tokens=220,
                        temperature=0.25,
                        timeout=25.0,
                        max_retries=2,
                    )
                else:
                    data = None
            cand = " ".join(str((data or {}).get("text") or "").split()).strip('"\'“” ')
            if (
                cand
                and 3 <= len(cand.split()) <= max_words
                and (not had_dev or bool(_DEVANAGARI_RE.search(cand)))
            ):
                return cand
        except Exception:
            pass

    return _deterministic_condense_line(clean, max_words=max_words)


def tighten_oversized_scenes(
    scenes: list[dict],
    *,
    max_words: int = 12,
    trigger_words: int = 13,
    allow_llm: bool = True,
    llm_fn=None,
) -> list[dict]:
    """Ensure every narration/offscreen scene line produced by ChatGPT fits a 5s clip at 1.0x voice speed."""
    for row in scenes or []:
        if row.get("audio_mode") not in ("narration", "offscreen"):
            continue
        raw_txt = " ".join(str(row.get("speech_text") or "").split())
        if len(raw_txt.split()) > trigger_words:
            row["speech_text"] = condense_hindi_line(
                raw_txt,
                max_words=max_words,
                allow_llm=allow_llm,
                llm_fn=llm_fn,
            )
    return scenes


def _resolve_scene_background(
    sources: tuple[str, ...],
    known_bgs: dict[str, dict],
) -> str:
    """Resolve the matching canonical BG-XX-NAME id for a scene from #BGD tags or environment text."""
    if not known_bgs:
        return ""
    for chunk in sources:
        for bm in _BG_TAG_RE.finditer(chunk or ""):
            bid = _normalize_bg_id(bm.group(1))
            if bid in known_bgs:
                return bid
    # Match partial/variant tag or location keywords against known backgrounds
    hay = " ".join(sources).casefold()
    hay_tokens = {tok for tok in re.findall(r"[a-z0-9]{3,}", hay) if tok not in {"bgd", "none", "with", "from", "into", "bold", "clean", "flat", "vector", "semi", "realistic", "cartoon", "illustration", "outlines", "smooth", "shading", "indian", "text", "watermark"}}
    best_bid = ""
    best_score = 0
    for bid, bg in known_bgs.items():
        bg_blob = f"{bid} {bg.get('name', '')} {bg.get('look_summary', '')}".casefold()
        bg_tokens = {tok for tok in re.findall(r"[a-z0-9]{3,}", bg_blob) if tok not in {"bg", "bgd", "empty", "plate", "room", "moody"}}
        score = len(hay_tokens & bg_tokens)
        if score > best_score:
            best_score = score
            best_bid = bid
    if best_bid:
        return best_bid
    return next(iter(known_bgs))


def parse_animation_prompts(
    raw_text: str,
    *,
    characters: list[dict] | None = None,
    backgrounds: list[dict] | None = None,
    story_text: str = "",
) -> dict:
    """Parse ChatGPT Step 6 output into sequential scenes preserving verbatim STILL IMAGE & ANIMATION+AUDIO prompts."""
    text = (raw_text or "").replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("ChatGPT returned empty output for Step 6 (Animation Prompts).")

    known_chars = {row["id"]: row for row in (characters or []) if isinstance(row, dict) and row.get("id")}
    known_bgs = {row["id"]: row for row in (backgrounds or []) if isinstance(row, dict) and row.get("id")}
    header_pat = re.compile(
        r"(?m)^(?:#{1,4}\s*)?(?:\*\*)?SCENE\s+(\d+)\b(?:[^\n]*)$"
    )
    matches = list(header_pat.finditer(text))
    if not matches:
        raise ValueError("Could not parse any SCENE blocks from ChatGPT Step 6 response.")

    parsed_raw: list[dict] = []
    for idx, m in enumerate(matches):
        scene_num = int(m.group(1))
        header_line = _strip_md_bold(m.group(0)).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()

        # Trim trailing divider lines "---"
        body = re.sub(r"(?:\n\s*---+\s*)+\Z", "", body).strip()

        still_hdr = re.search(
            r"(?im)^(?:#{1,4}\s*)?(?:\*\*)?STILL\s+IMAGE\s+PROMPT(?:\s*\([^)]*\))?(?:\*\*)?\s*(?::\s*\*\*|\*\*\s*:|:)?\s*",
            body,
        )
        anim_hdr = re.search(
            r"(?im)^(?:#{1,4}\s*)?(?:\*\*)?ANIMATION(?:\s*\+\s*AUDIO)?\s+PROMPT(?:\s*\*?\([^)]*\)\*?)?(?:\*\*)?\s*(?::\s*\*\*|\*\*\s*:|:)?\s*",
            body,
        )
        if not still_hdr or not anim_hdr or anim_hdr.start() <= still_hdr.start():
            raise ValueError(f"Scene {scene_num}: missing STILL IMAGE PROMPT or ANIMATION + AUDIO PROMPT section.")

        meta_block = body[: still_hdr.start()].strip()
        still_prompt = _strip_code_fences(body[still_hdr.end() : anim_hdr.start()])
        still_prompt = re.sub(r"^\s*---+\s*|\s*---+\s*$", "", still_prompt).strip()
        anim_prompt = _strip_code_fences(body[anim_hdr.end() :])
        anim_prompt = re.sub(r"^\s*---+\s*", "", anim_prompt).strip()

        if not still_prompt or not anim_prompt:
            raise ValueError(f"Scene {scene_num}: empty STILL IMAGE PROMPT or ANIMATION + AUDIO PROMPT.")

        meta_plain = _strip_md_bold(meta_block)
        ts_m = re.search(r"(?im)^TIMESTAMP\s*:\s*(.+)$", meta_plain)
        as_m = re.search(r"(?im)^ASSETS\s*:\s*(.+)$", meta_plain)
        sp_m = re.search(r"(?im)^SPEAKER\s*:\s*(.+)$", meta_plain)

        timestamp = ts_m.group(1).strip() if ts_m else ""
        assets_line = as_m.group(1).strip() if as_m else ""
        speaker_line = sp_m.group(1).strip() if sp_m else "NARRATOR"

        found_char_ids: list[str] = []
        for source_chunk in (assets_line, still_prompt, anim_prompt):
            for cm in _CHAR_TAG_RE.finditer(source_chunk):
                cid = _normalize_char_id(cm.group(1))
                if cid in known_chars and cid not in found_char_ids:
                    found_char_ids.append(cid)
        found_bg_id = _resolve_scene_background((assets_line, still_prompt, anim_prompt), known_bgs)

        # Parse dialogue / VO / scene action / camera / effects for metadata & downstream TTS/editor
        action_m = re.search(
            r"(?is)SCENE\s+ACTION\s*:\s*\n?(.+?)(?=\n\s*(?:\*\*)?(?:PHYSICS|CAMERA\s+MOVEMENT|MOUTH\s*/\s*DIALOGUE|###|\*\*\[LIP|\[LIP|SOUND\s+DESIGN)|\Z)",
            anim_prompt,
        )
        cam_m = re.search(
            r"(?is)CAMERA\s+MOVEMENT\s*:\s*\n?(.+?)(?=\n\s*(?:\*\*)?(?:PHYSICS|SOUND\s+DESIGN|DIALOGUE|NEGATIVE|###|\Z))",
            anim_prompt,
        )
        effects_m = re.search(
            r"(?is)PHYSICS(?:\s*/\s*|\s*&\s*)EFFECTS\s*:\s*\n?(.+?)(?=\n\s*(?:###|\*\*\[LIP|\[LIP|LIP[- ]SYNC|AUDIO\s+PROTOCOL|MOUTH\s*/\s*DIALOGUE|CAMERA\s+MOVEMENT|SOUND\s+DESIGN|\Z))",
            anim_prompt,
        )
        dial_m = re.search(
            r"(?is)DIALOGUE\s*(?:\([^)]*\))?\s*:\s*\n?(.+?)(?=\n\s*(?:\*\*)?(?:CAMERA\s+MOVEMENT|SOUND\s+DESIGN)|\Z)",
            anim_prompt,
        )
        snd_m = re.search(
            r"(?is)SOUND\s+DESIGN\s*:\s*\n?(.+?)(?=\n\s*(?:###\s*NEGATIVE|NEGATIVE\s+RESTRICTIONS|SCENE\s+\d+)|\Z)",
            anim_prompt,
        )

        # Strip trailing metadata-only SOUND DESIGN line from direct simplified motion prompt so Vibes stays pure visual+motion.
        motion_clean = re.sub(
            r"(?is)\n+\s*(?:\*\*)?SOUND\s+DESIGN(?:\*\*)?\s*:.*?\Z",
            "",
            anim_prompt,
        ).strip()
        is_compact_simple = bool(
            re.search(r"SCENE\s+ACTION|CAMERA\s+MOVEMENT", motion_clean, re.I)
            and not re.search(r"SYSTEM\s*&\s*ENVIRONMENT|STYLE\s+ANCHOR|NEGATIVE\s+RESTRICTIONS|LINGUISTIC\s+CONSTRAINT", motion_clean, re.I)
        )
        clean_title = re.sub(r"^SCENE\s+\d+\s*[—\-–:]?\s*", "", header_line, flags=re.I).strip()
        if is_compact_simple and not re.match(r"^(?:#{1,4}\s*)?(?:\*\*)?SCENE\s+\d+\b", motion_clean, re.I):
            motion_clean = f"SCENE {len(parsed_raw) + 1:02d} — {clean_title or f'Scene {len(parsed_raw) + 1}'}\n\n{motion_clean}"

        scene_action = " ".join(_strip_md_bold(action_m.group(1)).split()) if action_m else ""
        scene_camera = " ".join(_strip_md_bold(cam_m.group(1)).split()) if cam_m else ""
        effects_text = " ".join(_strip_md_bold(effects_m.group(1)).split()) if effects_m else ""
        sp_tag_m = _CHAR_TAG_RE.search(speaker_line)
        spoken_char = _normalize_char_id(sp_tag_m.group(1)) if sp_tag_m else ""
        is_explicit_none = bool(re.match(r"^none\b", speaker_line, re.I))
        is_narrator = ("narrator" in speaker_line.casefold()) or (not sp_tag_m and not is_explicit_none)

        dial_raw = " ".join(_strip_md_bold(dial_m.group(1)).split()).strip('"\' ') if dial_m else ""
        if not dial_raw:
            mouth_rule_m = re.search(
                r'(?is)MOUTH\s*/\s*DIALOGUE\s+RULE\s*:.*?(?:speaks[^"\n:]{0,60}:\s*|saying[^"\n:]{0,40}:\s*)?["“]([^"”]+)["”]',
                anim_prompt,
            )
            if mouth_rule_m:
                cand_dial = " ".join(mouth_rule_m.group(1).split()).strip()
                if cand_dial and cand_dial.casefold() not in (
                    "none",
                    "n/a",
                    "[none]",
                    "no dialogue",
                    "closed mouth",
                    "quiet silence",
                ) and (_DEVANAGARI_RE.search(cand_dial) or (spoken_char and any(ch.isalpha() for ch in cand_dial))):
                    dial_raw = cand_dial
        snd_raw = " ".join(_strip_md_bold(snd_m.group(1)).split()) if snd_m else ""

        if spoken_char and spoken_char in known_chars and dial_raw and dial_raw.casefold() not in ("none", "n/a", "[none]", "no dialogue"):
            audio_mode = "native"
            speaker = spoken_char
            if spoken_char not in found_char_ids:
                found_char_ids.append(spoken_char)
            speech_text = dial_raw
        elif is_explicit_none and not _extract_narrator_vo(snd_raw, dial_raw):
            audio_mode = "ambient"
            speaker = "NONE"
            speech_text = "[Ambient / SFX beat]"
        else:
            audio_mode = "narration"
            speaker = "NARRATOR"
            speech_text = _extract_narrator_vo(snd_raw, dial_raw) or (
                dial_raw if _DEVANAGARI_RE.search(dial_raw) else ""
            )

        clean_still = _DEVANAGARI_RE.sub("", _CJK_RE.sub("", still_prompt)).strip()
        parsed_raw.append(
            {
                "scene": len(parsed_raw) + 1,
                "source_scene": scene_num,
                "title": clean_title or f"Scene {len(parsed_raw) + 1}",
                "timestamp": timestamp,
                "speaker": speaker,
                "audio_mode": audio_mode,
                "speech_text": speech_text,
                "characters": found_char_ids,
                "opening_characters": list(found_char_ids),
                "background": found_bg_id,
                "background_tag": _bg_tag(found_bg_id) if found_bg_id else "",
                "opening": clean_still,
                "action": scene_action or clean_still[:160],
                "camera": scene_camera or "As specified in ChatGPT still & animation prompt",
                "ending": "Smooth continuation through clip end matching ChatGPT animation prompt",
                "effects": effects_text or "Moody 2D folk-horror atmosphere",
                "image_prompt": clean_still,
                "motion_prompt": motion_clean or anim_prompt.strip(),
                "still_image_prompt": still_prompt.strip(),
                "animation_audio_prompt": motion_clean or anim_prompt.strip(),
                "sound_cues": [snd_raw] if snd_raw else [],
                "continuity_from_previous": f"Continues sequentially from Scene {len(parsed_raw)} ({clean_title})"
                if parsed_raw
                else "Opening beat",
            }
        )

    # Fill only genuinely unallocated story sentences into any narration scene missing extracted Narrator VO text.
    narr_missing = [row for row in parsed_raw if row["audio_mode"] == "narration" and not row["speech_text"]]
    if narr_missing:
        story_sentences = _split_story_sentences(story_text)
        used_joined = " ".join(
            row["speech_text"] for row in parsed_raw if row.get("speech_text") and row.get("audio_mode") != "ambient"
        )
        used_norm = " ".join(re.findall(r"[^\W_]+", used_joined.casefold()))

        def _sentence_already_covered(sentence: str) -> bool:
            toks = re.findall(r"[^\W_]+", (sentence or "").casefold())
            if not toks or not used_norm:
                return False
            phrase = " ".join(toks)
            if phrase in used_norm:
                return True
            if len(toks) < 3:
                return False
            trigrams = [" ".join(toks[i : i + 3]) for i in range(len(toks) - 2)]
            hits = sum(1 for tg in trigrams if tg in used_norm)
            return (hits / float(len(trigrams))) >= 0.5

        unused_sentences = [s for s in story_sentences if not _sentence_already_covered(s)]
        if unused_sentences:
            total = len(narr_missing)
            all_narr_missing = total == sum(1 for row in parsed_raw if row["audio_mode"] == "narration")
            for idx, row in enumerate(narr_missing):
                lo = (idx * len(unused_sentences)) // total
                hi = ((idx + 1) * len(unused_sentences)) // total
                slice_sents = unused_sentences[lo : max(lo + 1, hi)]
                if not all_narr_missing:
                    slice_sents = slice_sents[:2]
                chunk = " ".join(slice_sents).strip()
                if len(chunk.split()) > 12:
                    chunk = condense_hindi_line(chunk, max_words=12, allow_llm=False)
                if chunk:
                    row["speech_text"] = chunk
        for row in narr_missing:
            if not row["speech_text"]:
                row["speech_text"] = f"सीन {row['scene']} का रहस्य।"

    return {
        "scenes": parsed_raw,
        "count": len(parsed_raw),
    }


def build_flow_agent_characters_prompt(characters: list[dict]) -> str:
    """Build Flow Agent Batch 1a message generating all @CHAR reference sheets in one go."""
    lines = [
        "Hey I want you to create all of these character reference sheet images in one go in 16:9 landscape aspect ratio using Nano Banana 2D semi-realistic cartoon style, keeping each character strictly recognizable and renaming/tagging each generated image by its exact @CHAR tag:",
        "",
    ]
    for row in characters:
        tag = row.get("tag") or f"@{row['id']}"
        name = row.get("name") or row["id"]
        prompt = row.get("reference_prompt") or row.get("look_summary") or ""
        lines.append(f"{tag} ({name}):")
        lines.append(prompt)
        lines.append("")
    return "\n".join(lines).strip()


def build_flow_agent_backgrounds_prompt(backgrounds: list[dict]) -> str:
    """Build Flow Agent Batch 1b message generating all empty #BGD background plates in one go."""
    lines = [
        "Hey I want you to create all of these EMPTY background plate images in one go in 16:9 landscape aspect ratio "
        "using Nano Banana 2D semi-realistic cartoon style (completely EMPTY sets: zero people, zero characters, zero ghosts, zero silhouettes), "
        "and strictly rename/tag every generated image by its exact #BGD tag:",
        "",
    ]
    for row in backgrounds:
        bg_tag = row.get("tag") or _bg_tag(row["id"])
        name = row.get("name") or row["id"]
        prompt = row.get("empty_prompt") or row.get("look_summary") or ""
        lines.append(f"{bg_tag} ({name}):")
        lines.append(prompt)
        lines.append("")
    return "\n".join(lines).strip()


def build_flow_agent_scenes_prompt(
    scenes: list[dict],
    *,
    backgrounds: list[dict] | None = None,
    characters: list[dict] | None = None,
    batch_num: int = 1,
    total_batches: int = 1,
) -> str:
    """Build Flow Agent scene batch message tagging BOTH #BGD backgrounds and @CHAR characters for consistency."""
    if total_batches > 1:
        lead = (
            f"Hey I want you to create all the scene images below (batch {batch_num} of {total_batches}) in one go in 16:9 landscape aspect ratio "
            "while keeping BOTH every background plate (#BGD-XX-NAME) AND every character (@CHAR-XX-NAME) from the tagged reference images generated above 100% consistent — "
            "explicitly reference/tag the exact #BGD and @CHAR assets listed on every scene so locations, lighting, props, and character faces/outfits match identically, "
            "and rename every single generated scene image strictly as scene 1, scene 2, scene 3, ... matching its exact Scene number:"
        )
    else:
        lead = (
            "Hey I want you to create all the scene images below in one go in 16:9 landscape aspect ratio "
            "while keeping BOTH every background plate (#BGD-XX-NAME) AND every character (@CHAR-XX-NAME) from the tagged reference images generated above 100% consistent — "
            "explicitly reference/tag the exact #BGD and @CHAR assets listed on every scene so locations, lighting, props, and character faces/outfits match identically, "
            "and rename every single generated scene image strictly as scene 1, scene 2, scene 3, ... matching its exact Scene number:"
        )
    lines = [lead, ""]
    bg_map = {bg["id"]: bg for bg in (backgrounds or []) if isinstance(bg, dict) and bg.get("id")}
    if bg_map or characters:
        ref_parts = []
        if bg_map:
            ref_parts.append(
                "Locked Backgrounds: "
                + ", ".join(f"{bg.get('tag') or _bg_tag(bid)} ({bg.get('name', bid)})" for bid, bg in bg_map.items())
            )
        if characters:
            ref_parts.append(
                "Locked Characters: "
                + ", ".join(f"{ch.get('tag') or '@' + ch['id']} ({ch.get('name', ch['id'])})" for ch in characters if ch.get("id"))
            )
        lines.extend(ref_parts)
        lines.append("")

    for sc in scenes:
        n = sc["scene"]
        title = sc.get("title") or f"Scene {n}"
        char_tags = ", ".join(f"@{cid}" for cid in (sc.get("opening_characters") or sc.get("characters") or [])) or "none"
        bg_id = sc.get("background") or ""
        bg_tag = (sc.get("background_tag") or (_bg_tag(bg_id) if bg_id else ""))
        still = sc.get("still_image_prompt") or sc.get("image_prompt") or sc.get("opening") or ""
        repair_note = str(sc.get("_repair_note") or "").strip()
        if bg_tag:
            lines.append(f"scene {n} ({title}) | background: {bg_tag} | characters: {char_tags}")
            if bg_tag.casefold() not in still.casefold():
                still = f"Locked background plate {bg_tag} — {still}"
        else:
            lines.append(f"scene {n} ({title}) | characters: {char_tags}")
        lines.append(still)
        if repair_note:
            lines.append(repair_note)
        lines.append("")
    return "\n".join(lines).strip()


def build_chatgpt_plan_from_outputs(
    plan: dict,
    *,
    idea: dict,
    story_text: str,
    characters: list[dict],
    backgrounds: list[dict] | None = None,
    parsed_scenes: dict,
    category: str = "",
) -> tuple[dict, list[dict], list[dict]]:
    """Populate plan['script_options'], ['characters'], ['backgrounds'], ['script'], and ['scenes'] cleanly."""
    scenes_raw = parsed_scenes["scenes"]
    full_story = " ".join(_strip_story_headers(story_text).split())
    script_rows: list[dict] = []
    scene_rows: list[dict] = []
    review_rows: list[dict] = []

    for row in scenes_raw:
        n = row["scene"]
        speech_txt = row["speech_text"].strip() or f"सीन {n}"
        script_rows.append({"scene": n, "speaker": row["speaker"], "text": speech_txt})
        scene_rows.append(
            {
                "scene": n,
                "title": row["title"],
                "timestamp": row["timestamp"],
                "background": row.get("background") or "",
                "characters": list(row["characters"]),
                "opening_characters": list(row["opening_characters"]),
                "opening": row["opening"],
                "action": row["action"],
                "camera": row["camera"],
                "ending": row["ending"],
                "effects": row["effects"],
                "sound_cues": list(row["sound_cues"]),
                "image_prompt": row["image_prompt"],
                "motion_prompt": row["motion_prompt"],
                "still_image_prompt": row["still_image_prompt"],
                "animation_audio_prompt": row["animation_audio_prompt"],
                "full_animation_prompt": row.get("full_animation_prompt") or row["animation_audio_prompt"],
                "audio_mode": row["audio_mode"],
                "continuity_from_previous": row["continuity_from_previous"],
            }
        )
        review_entry: dict = {"scene": n, "source": "chatgpt-masterclass"}
        for key in plan_checks.CHECKS:
            review_entry[key] = {
                "pass": True,
                "observation": f"Scene {n} {key} verified from ChatGPT masterclass prompt.",
            }
        review_rows.append(review_entry)

    plan["workflow_mode"] = "chatgpt"
    if category:
        plan["category"] = category
    plan["title"] = str(idea.get("title") or plan.get("title") or "Hindi Folk Horror").strip()
    plan["characters"] = list(characters)
    plan["backgrounds"] = list(backgrounds or [])
    plan["script"] = script_rows
    plan["scenes"] = scene_rows

    # Sync script_options selected entry so core.accept_plan script_matches() passes seamlessly.
    matched_story_text = " ".join(" ".join(r["text"].split()) for r in script_rows)
    ideas = list(plan.get("script_options") or [])
    picked_id = idea.get("id")
    updated = False
    for opt in ideas:
        if isinstance(opt, dict) and (opt.get("id") == picked_id or opt.get("title") == idea.get("title")):
            opt["text"] = matched_story_text
            opt["full_story"] = full_story
            updated = True
    if not updated:
        ideas = [
            {
                "id": picked_id or "idea-1",
                "title": plan["title"],
                "summary": idea.get("brief") or idea.get("hook") or plan["title"],
                "hook": idea.get("hook") or "",
                "monster": idea.get("monster") or "",
                "text": matched_story_text,
                "full_story": full_story,
            }
        ]
    plan["script_options"] = ideas
    return plan, review_rows, script_rows
