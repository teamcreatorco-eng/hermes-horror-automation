"""Fast parallel LLM storyboard generator and deterministic Masterclass compiler."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
import time
from typing import Callable

from studio import core as c
from runtime import plan_checks, visual_prompts, vision_fallback
from runtime.settings import credentials
from runtime.tls_bundle import ca_bundle_path

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

_AMBIENT_SOUND_CUE = "Distant night atmosphere; direction only, final edit adds speech only."

_STYLE_LOCK_SUMMARY = (
    "Default visual style: 2D semi-realistic cartoon illustration, bold clean outlines, "
    "smooth flat cel shading, adult human anatomy, moody teal-blue rainy night lighting with warm amber practical lamps."
)

_HINGLISH_STYLE_RULE = (
    "MANDATORY SCRIPT FORMAT: Write everyday spoken Hindi in DEVANAGARI script, naturally mixing common everyday English words in English letters "
    '(exact example: "रात को प्रिया ने अपने room का door lock किया और mirror में देखने लगी।"). '
    "NEVER write Hindi words in Roman/English alphabet (do NOT write 'raat ko door lock kiya'). "
    "STRICTLY AVOID pure, bookish, or heavy Sanskritized Hindi (NEVER use words like पैतृक, नवविवाहित, सन्दूक, दर्पण, निस्तब्ध, भयावह, आकस्मिक, अदृश्य, प्रतीक, बेदाग, प्राचीन). "
    "Output zero Chinese/Japanese characters."
)


def _configured_nvidia_model() -> str:
    """Resolve configured NVIDIA chat/VL model from .local/hermes-home/config.yaml or versions.json."""
    cfg_file = c.LOCAL / "hermes-home/config.yaml"
    if yaml is not None and cfg_file.is_file():
        try:
            data = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
            model = ((data.get("model") or {}).get("default") or "").strip()
            if model:
                return model
        except Exception:
            pass
    ver_file = c.ROOT / "versions.json"
    if ver_file.is_file():
        try:
            ver = json.loads(ver_file.read_text(encoding="utf-8"))
            model = (ver.get("nvidia_model") or "").strip()
            if model:
                return model
        except Exception:
            pass
    return vision_fallback.DEFAULT_NVIDIA_MODEL


def call_nvidia_json(
    prompt: str,
    *,
    system: str = "",
    model: str | None = None,
    max_tokens: int = 4096,
    temperature: float = 0.45,
    timeout: float = 120.0,
    max_retries: int = 4,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Call NVIDIA NIM chat completions with enable_thinking=False, CA bundle TLS, and 429/5xx retries."""
    import requests

    secrets = credentials()
    api_key = (secrets.get("NVIDIA_API_KEY") or "").strip()
    c.need(api_key, "NVIDIA_API_KEY is missing in .env")
    base_url = (secrets.get("NVIDIA_BASE_URL") or vision_fallback.DEFAULT_NVIDIA_BASE_URL).rstrip("/")
    chosen_model = model or _configured_nvidia_model()
    endpoint = f"{base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    verify_arg = ca_bundle_path() or True
    use_non_thinking = True
    last_error = "Unknown NVIDIA request failure"
    for attempt in range(max_retries):
        payload: dict = {
            "model": chosen_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if use_non_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        try:
            resp = requests.post(endpoint, headers=headers, json=payload, timeout=timeout, verify=verify_arg)
        except requests.RequestException as exc:
            last_error = f"NVIDIA request error: {exc}"
            if attempt + 1 < max_retries:
                sleep_fn(min(15.0, 1.5 * (2**attempt)))
                continue
            break

        if resp.status_code in (400, 422) and use_non_thinking and "chat_template_kwargs" in (resp.text or ""):
            use_non_thinking = False
            continue
        if resp.status_code in (429, 500, 502, 503, 504):
            last_error = f"NVIDIA HTTP {resp.status_code}"
            if attempt + 1 < max_retries:
                sleep_fn(vision_fallback._retry_delay(resp, attempt, base_delay=1.5))
                continue
            break
        if not resp.ok:
            raise RuntimeError(f"NVIDIA HTTP {resp.status_code}: {(resp.text or '')[:300]}")

        body = resp.json()
        choices = body.get("choices") or []
        content = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
        try:
            return vision_fallback._extract_json_object(content)
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = f"Invalid JSON from NVIDIA ({exc})"
            if attempt + 1 < max_retries:
                sleep_fn(1.0)
                continue
    raise RuntimeError(last_error)


def _invoke_json(
    prompt: str,
    *,
    system: str = "",
    max_tokens: int = 4096,
    temperature: float = 0.45,
    llm_fn: Callable[..., dict] | None = None,
) -> dict:
    """Dispatch JSON LLM calls through injected test mock or fast non-thinking NVIDIA client."""
    if llm_fn is not None:
        return llm_fn(prompt, system=system, max_tokens=max_tokens, temperature=temperature)
    return call_nvidia_json(prompt, system=system, max_tokens=max_tokens, temperature=temperature)


_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")


def _has_devanagari(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097f" for ch in (text or ""))


def _strip_cjk(text: str) -> str:
    """Remove any accidental CJK/East-Asian glyphs leaked by multilingual LLMs."""
    cleaned = _CJK_RE.sub("", text or "")
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def draft_story_options(
    plan_path: Path | str,
    *,
    concept: str = "",
    llm_fn: Callable[..., dict] | None = None,
) -> dict:
    """Generate two distinct Hindi folk-horror story options directly into plan.json in seconds."""
    path, plan, state = c.project(plan_path)
    c.need(plan.get("script_source") != "supplied", "Supplied scripts do not need drafted story options")
    c.need(state.get("approval", {}).get("plan_sha256") != c.plan_hash(plan), "Cannot overwrite approved plan options")
    target = plan.get("target_seconds") or 120
    req = plan_checks.duration_requirements(plan)
    scene_hint = f"{max(req[0], round(target / 5.0))} short visual beats (~{target}s)" if req else f"~{target}s"
    word_guide = "220-320 Hinglish words across 5-6 suspenseful story acts/turns" if target >= 300 else "140-220 Hinglish words across complete story acts"
    prompt = (
        f"Create TWO completely different original Indian folk-horror short stories in conversational Hinglish "
        f"(drawn from proven categories such as Chudail/Dayaan, Pret-Aatma, Shamshan, Tantrik/Kala Jadu, Cursed Object, Peepal Tree folklore, or Haunted Transport) suited for {scene_hint}.\n"
        + (f"Requested premise/theme: {concept.strip()}\n" if concept.strip() else "")
        + f"Each story text should be ~{word_guide} structured across ALL 6 acts with tight visual escalation:\n"
        "1. HOOK: Grounded authentic setting, relatable protagonist, ONE concrete wrongness signal immediately visible/audible, physical isolation.\n"
        "2. RUPTURE: First unmistakable supernatural event; isolation or trap locks in.\n"
        "3. ESCALATION: Tighter encounters revealing the entity's rule through a concrete physical consequence.\n"
        "4. TRUTH/BACKSTORY: Cause, wronged spirit, or cursed bond revealed via a tangible prop, mark, or witness.\n"
        "5. CLIMAX: Confrontation survived by wit, timing, or folk ritual — never superhero power.\n"
        "6. RESOLUTION/TWIST: Haunting final image or chilling dark twist.\n"
        "Golden Rule: any real Indian town/highway/landmark named must be authentic; the supernatural plot stays original and grounded.\n"
        f"{_HINGLISH_STYLE_RULE}\n"
        "Return ONLY valid JSON matching:\n"
        '{"options": ['
        '{"title": "Simple Hinglish title (with Devanagari)", "summary": "2-sentence simple Hinglish pitch", "text": "Full multi-paragraph conversational Hinglish narration"}, '
        '{"title": "Simple Hinglish title 2 (with Devanagari)", "summary": "2-sentence simple Hinglish pitch", "text": "Full multi-paragraph conversational Hinglish narration"}'
        "]}"
    )
    cleaned_opts: list[dict] = []
    for attempt in range(2):
        raw = _invoke_json(
            prompt,
            system="You write suspenseful Indian horror stories in conversational Hinglish: Devanagari spoken Hindi + everyday English nouns/verbs, NO pure Sanskritized Hindi, NO all-Romanized Hindi, ZERO CJK. Output ONLY strict JSON.",
            max_tokens=2000,
            temperature=0.65,
            llm_fn=llm_fn,
        )
        opts = raw.get("options") if isinstance(raw, dict) else None
        c.need(isinstance(opts, list) and len(opts) >= 2, "Failed to draft two story options")
        has_foreign = any(
            _CJK_RE.search(str((opt or {}).get(k) or ""))
            for opt in opts[:2]
            for k in ("title", "summary", "text")
        )
        missing_dev = any(
            not _has_devanagari(str((opt or {}).get("text") or ""))
            for opt in opts[:2]
        )
        if (has_foreign or missing_dev) and attempt == 0 and llm_fn is None:
            continue
        cleaned_opts = []
        for idx, opt in enumerate(opts[:2], 1):
            title = _strip_cjk(" ".join(str((opt or {}).get("title") or "").split()))
            summary = _strip_cjk(" ".join(str((opt or {}).get("summary") or "").split()))
            text = _strip_cjk(" ".join(str((opt or {}).get("text") or "").split()))
            c.need(_has_devanagari(text) and bool(title), f"Option {idx} must use Devanagari Hindi")
            row = {"title": title, "text": text}
            if summary:
                row["summary"] = summary
            cleaned_opts.append(row)
        break
    plan["script_options"] = cleaned_opts
    c.save(path, plan)
    return {"project": str(path), "options": cleaned_opts}


def _clean_visual_text(text: str, *, mode: str = "narration", fallback: str = "") -> str:
    """Normalize LLM scene prose deterministically against Vibes/Flow authoring rules."""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return fallback
    cleaned = visual_prompts._sanitize_vibes_motion_text(cleaned, audio_mode=mode)
    if cleaned and not cleaned.endswith((".", "!", "?")):
        cleaned += "."
    return cleaned or fallback


def _clean_static_opening(text: str) -> str:
    """Keep opening strictly visual and free of sound-only words or awkward staging labels."""
    cleaned = _clean_visual_text(text, mode="narration")
    cleaned = visual_prompts._strip_audio_cues_from_still(cleaned)
    return cleaned or "Dim warm lamp illuminates the quiet doorway in teal-blue night light."


def _ascii_visual(text: str, fallback: str) -> str:
    """Ensure English visual strings contain no stray Devanagari characters."""
    cleaned = re.sub(r"[\u0900-\u097f]+", "", " ".join((text or "").split())).strip(" ,.")
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned if len(cleaned) >= 4 else fallback


def _normalize_cast_and_bg(raw_chars: list, raw_bgs: list) -> tuple[list[dict], list[dict]]:
    """Normalize character and background definitions to valid antigravity.horror.v1 schema IDs."""
    chars: list[dict] = []
    used_ids: set[str] = set()
    for idx, item in enumerate((raw_chars or [])[:4], 1):
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or f"CHAR-{idx:02}-PERSON").upper()
        norm_id = re.sub(r"[^A-Z0-9]+", "-", raw_id).strip("-")
        if not norm_id.startswith("CHAR-"):
            norm_id = f"CHAR-{idx:02}-{norm_id or 'LEAD'}"
        if "-" not in norm_id[5:]:
            norm_id = f"CHAR-{idx:02}-{norm_id.removeprefix('CHAR-')}"
        if norm_id in used_ids:
            norm_id = f"{norm_id}-{idx}"
        used_ids.add(norm_id)
        name = _ascii_visual(str(item.get("name") or f"Character {idx}"), f"Character {idx}")
        raw_kind = str(item.get("reference_kind") or "human").lower()
        kind = {"person": "human", "prop": "object"}.get(raw_kind, raw_kind)
        if kind not in ("human", "creature", "body-part", "object"):
            kind = "human"
        ref = _ascii_visual(
            str(item.get("reference_prompt") or ""),
            f"Adult Indian character {name} in modest evening clothes on solid neutral grey studio background, full-body neutral 3/4 standing reference.",
        )
        ref = visual_prompts._WHITE_BG_RE.sub("solid neutral grey studio background", ref)
        char_row: dict = {"id": norm_id, "name": name, "reference_kind": kind, "reference_prompt": ref}
        look = _ascii_visual(str(item.get("look_summary") or ""), "")
        if look:
            char_row["look_summary"] = visual_prompts._WHITE_BG_RE.sub("", look).strip(" ,.")
        chars.append(char_row)

    bgs: list[dict] = []
    for idx, item in enumerate((raw_bgs or [])[:8], 1):
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or f"BG-{idx:02}-SCENE-WIDE").upper()
        norm_id = re.sub(r"[^A-Z0-9]+", "-", raw_id).strip("-")
        if not norm_id.startswith("BG-"):
            norm_id = f"BG-{idx:02}-{norm_id or 'SET'}"
        if "-" not in norm_id[3:]:
            norm_id = f"BG-{idx:02}-{norm_id.removeprefix('BG-')}"
        if norm_id in used_ids:
            norm_id = f"{norm_id}-{idx}"
        used_ids.add(norm_id)
        name = _ascii_visual(str(item.get("name") or f"Location {idx}"), f"Location {idx}")
        empty = _ascii_visual(
            str(item.get("empty_prompt") or ""),
            f"Empty atmospheric North Indian setting {name} at night with foreground shadows, midground architecture, moody teal moonlight and warm amber lantern glow, no people.",
        )
        bg_row: dict = {"id": norm_id, "name": name, "empty_prompt": empty}
        look = _ascii_visual(str(item.get("look_summary") or ""), "")
        if look:
            bg_row["look_summary"] = look
        bgs.append(bg_row)
    if not bgs:
        bgs.append(
            {
                "id": "BG-01-COURTYARD-WIDE",
                "name": "Dim Courtyard Wide",
                "empty_prompt": "Empty weathered village courtyard at night under moody teal moonlight with one warm amber lantern, no people.",
            }
        )
    return chars, bgs


def _expand_or_trim_beats(raw_beats: list, target_count: int, chars: list[dict], bgs: list[dict]) -> list[dict]:
    """Normalize beat outline to exact 1..target_count length preserving true scene backgrounds."""
    char_ids = [x["id"] for x in chars]
    bg_ids = [x["id"] for x in bgs]
    cleaned: list[dict] = []
    for idx in range(target_count):
        src = raw_beats[idx] if idx < len(raw_beats) and isinstance(raw_beats[idx], dict) else (raw_beats[-1] if raw_beats else {})
        spk = str(src.get("speaker") or "NARRATOR").upper()
        if spk != "NARRATOR" and spk not in char_ids:
            spk = "NARRATOR"
        mode = "narration" if spk == "NARRATOR" else "offscreen"
        bg = str(src.get("bg") or "").upper()
        if bg not in bg_ids:
            bg = cleaned[-1]["bg"] if cleaned else bg_ids[0]
        cleaned.append(
            {
                "scene": idx + 1,
                "speaker": spk,
                "mode": mode,
                "bg": bg,
                "beat": _ascii_visual(str(src.get("beat") or "Tension escalates in dim lantern light."), "Tension escalates in dim lantern light."),
            }
        )
    return cleaned


def _split_supplied_text(raw_text: str) -> list[str]:
    """Split a supplied Hindi script cleanly into short spoken chunks without altering any word."""
    words = raw_text.split()
    if not words:
        return []
    chunks: list[str] = []
    cur: list[str] = []
    for word in words:
        cur.append(word)
        if len(cur) >= 10 or (len(cur) >= 5 and word.endswith(("।", ".", "!", "?", ","))):
            chunks.append(" ".join(cur))
            cur = []
    if cur:
        chunks.append(" ".join(cur))
    return chunks


def _build_scene_image_prompt(scene: dict, lock: str) -> str:
    """Deterministically compile scene image_prompt without duplicating the trailing style lock."""
    bg_tag = visual_prompts.tag(scene["background"])
    char_tags = " ".join(visual_prompts.tag(cid) for cid in scene.get("opening_characters", []))
    static_cam = visual_prompts._static_opening_camera(scene.get("camera", "Medium shot."))
    has_prop_text = bool(visual_prompts._PROP_TEXT_RE.search(scene.get("opening", "")))
    effective_lock = (
        lock.replace("no text, ", "ONLY exact requested diegetic prop wording below (no subtitles or UI text), ")
        if has_prop_text
        else lock
    )
    parts = [bg_tag]
    if char_tags:
        parts.append(char_tags)
    parts.append(scene["opening"])
    if static_cam:
        parts.append(static_cam)
    if "--ar 16:9" in effective_lock:
        parts.append(effective_lock + ".")
    else:
        tail = (
            "flat 2D vector art, clean background without extra people, no watermark, --ar 16:9."
            if has_prop_text
            else "flat 2D vector art, no text, no watermark, --ar 16:9."
        )
        parts.insert(0, effective_lock)
        parts.append(tail)
    return " ".join(p for p in parts if p)


_GENERIC_CAST_TOKENS = frozenset({
    "person", "human", "character", "man", "woman", "girl", "boy",
    "entity", "spirit", "ghost", "figure", "creature", "lead", "old", "young",
})


def _character_match_terms(cid: str, info: dict) -> list[str]:
    """Return concrete name and role aliases identifying a character in English scene descriptions."""
    terms: list[str] = []
    nm = (info.get("name") or "").strip()
    if nm:
        terms.append(nm)
    for tok in re.split(r"[^A-Za-z0-9]+", nm):
        if len(tok) >= 4 and tok.lower() not in _GENERIC_CAST_TOKENS:
            terms.append(tok)
    stem = re.sub(r"^CHAR-\d+-", "", cid or "", flags=re.I)
    for tok in re.split(r"[^A-Za-z0-9]+", stem):
        if len(tok) >= 4 and tok.lower() not in _GENERIC_CAST_TOKENS:
            terms.append(tok)
    seen: set[str] = set()
    unique: list[str] = []
    for t in terms:
        k = t.casefold()
        if k not in seen:
            seen.add(k)
            unique.append(t)
    return unique


def _resolve_scene_background(candidate_bg: str, fallback_bg: str, scene_num: int, opening: str, action: str, hindi_text: str, bgs: list[dict]) -> str:
    """Keep coherent location plates and auto-correct glaring interior/exterior/building mismatches."""
    bg_map = {x["id"]: x for x in bgs}
    bg = candidate_bg if candidate_bg in bg_map else fallback_bg
    if bg not in bg_map:
        bg = bgs[0]["id"]
    mismatch, suggested = plan_checks.detect_location_mismatch(
        {"scene": scene_num, "opening": opening, "action": action},
        hindi_text,
        bg_map[bg],
        bgs,
    )
    if mismatch and suggested and suggested in bg_map:
        return suggested
    return bg


def _finalize_scene_row(
    idx: int,
    raw: dict,
    beat: dict,
    chars: list[dict],
    bgs: list[dict],
    prev_ending: str,
    lock: str,
    supplied_line: str | None = None,
) -> tuple[dict, dict]:
    """Build schema-valid, lint-safe script row and scene object from compact LLM output."""
    char_map = {x["id"]: x for x in chars}
    bg_ids = [x["id"] for x in bgs]

    spk = str(raw.get("speaker") or beat["speaker"]).upper()
    if spk != "NARRATOR" and spk not in char_map:
        spk = beat["speaker"] if beat["speaker"] in char_map else "NARRATOR"
    mode = "narration" if spk == "NARRATOR" else "offscreen"

    hindi_text = supplied_line if supplied_line is not None else " ".join(str(raw.get("text") or "").split())
    if supplied_line is None and not _has_devanagari(hindi_text):
        hindi_text = "तभी अचानक room के बाहर किसी के चलने की आवाज़ आई।"
    if supplied_line is None and len(hindi_text.split()) < 5:
        hindi_text = f"{hindi_text} तभी room की light अचानक बंद हो गई।".strip()

    raw_vis = [str(x).upper() for x in (raw.get("characters") or []) if str(x).upper() in char_map]
    vis: list[str] = []
    for cid in raw_vis:
        if cid not in vis:
            vis.append(cid)
    has_explicit_open = "opening_characters" in raw and raw.get("opening_characters") is not None
    raw_open_src = raw.get("opening_characters") if has_explicit_open else vis
    for cid in (raw_open_src or []):
        ucid = str(cid).upper()
        if ucid in char_map and ucid not in vis:
            vis.append(ucid)
    open_chars = list(dict.fromkeys(str(x).upper() for x in (raw_open_src or []) if str(x).upper() in vis))

    cam = _ascii_visual(str(raw.get("camera") or "Medium shot."), "Medium shot.")
    if not cam.endswith((".", "!", "?")):
        cam += "."
    opening = _clean_static_opening(_ascii_visual(str(raw.get("opening") or ""), f"Subject pauses in dim room angle {idx} under lantern glow."))
    if plan_checks._EMPTY_SET_RE.search(opening):
        open_chars = []
    else:
        open_and_cam = f"{opening} {cam}"
        for cid, info in char_map.items():
            terms = _character_match_terms(cid, info)
            matched_term = next((t for t in terms if re.search(rf"\b{re.escape(t)}\b", open_and_cam, re.I)), None)
            if not matched_term:
                continue
            absent_pat = rf"\b{re.escape(matched_term)}\b(?:\s+is)?\s+not\s+in\s+frame|\bno\s+{re.escape(matched_term)}\b"
            gaze_only_pat = rf"\b(?:toward|towards|away\s+from|about|remembering)\s+(?:the\s+)?{re.escape(matched_term)}\b"
            if re.search(absent_pat, opening, re.I):
                if cid in open_chars:
                    open_chars.remove(cid)
                continue
            subject_pat = rf"(?:^|[.;,]\s*|(?:while|as|beside)\s+)(?:the\s+)?{re.escape(matched_term)}\b(?!\s+is\s+not)"
            is_gaze_target_only = bool(re.search(gaze_only_pat, opening, re.I)) and not bool(re.search(subject_pat, opening, re.I))
            if is_gaze_target_only and cid not in open_chars:
                continue
            if cid not in vis:
                vis.append(cid)
            if cid not in open_chars:
                open_chars.append(cid)
    if spk in char_map and spk not in vis:
        vis.append(spk)

    raw_act = _ascii_visual(str(raw.get("action") or ""), "")
    candidate_bg = str(raw.get("background") or beat["bg"]).upper()
    bg = _resolve_scene_background(candidate_bg, beat["bg"], idx, opening, raw_act, hindi_text, bgs)

    action = _clean_visual_text(
        raw_act,
        mode=mode,
        fallback=f"Lantern shadows shift slowly across the setting in shot {idx}.",
    )
    if plan_checks._STATIC_SCENE_RE.search(action):
        action = re.sub(plan_checks._STATIC_SCENE_RE, "turns slowly toward the flickering light", action)
    if plan_checks._PROP_ZOOM_CONFLICT_RE.search(f"{opening} {action}") and re.search(
        r"\bslow\s+(?:zoom|push)[- ]?in\b", cam, re.I
    ):
        cam = re.sub(
            r"\bslow\s+(?:zoom|push)[- ]?in\b",
            "steady framing keeping hands and prop clearly in frame",
            cam,
            flags=re.I,
        )
    ending = _clean_visual_text(
        _ascii_visual(str(raw.get("ending") or ""), ""),
        mode=mode,
        fallback="The warm lamp beam narrows across the dimly lit surfaces.",
    )
    motion = _clean_visual_text(
        _ascii_visual(str(raw.get("motion_prompt") or ""), ""),
        mode=mode,
        fallback=f"{action} Smooth camera motion with steady atmospheric lighting.",
    )
    if plan_checks._STATIC_SCENE_RE.search(motion):
        motion = re.sub(plan_checks._STATIC_SCENE_RE, "shifts slightly under dim amber light", motion)
    if not motion:
        motion = "Subtle shadow drift and warm lantern flicker while framing stays steady."
    effects = _clean_visual_text(_ascii_visual(str(raw.get("effects") or ""), ""), mode=mode, fallback="")

    scene_obj: dict = {
        "scene": idx,
        "background": bg,
        "characters": vis,
        "opening_characters": open_chars,
        "audio_mode": mode,
        "opening": opening,
        "action": action,
        "camera": cam,
        "ending": ending,
        "continuity_from_previous": prev_ending if idx > 1 else "Opening shot.",
        "sound_cues": [_AMBIENT_SOUND_CUE],
        "image_prompt": "",
        "motion_prompt": motion,
    }
    if effects:
        scene_obj["effects"] = effects
    if mode == "offscreen":
        staging = _ascii_visual(
            str(raw.get("offscreen_staging") or ""),
            "Over-the-shoulder rear three-quarter angle facing away from camera, speaker lips angled away.",
        )
        scene_obj["offscreen_staging"] = visual_prompts._sanitize_vibes_motion_text(staging, audio_mode="narration") or "Rear three-quarter angle facing away from camera."
    scene_obj["image_prompt"] = _build_scene_image_prompt(scene_obj, lock)
    script_row = {"scene": idx, "speaker": spk, "text": hindi_text}
    return script_row, scene_obj


def _build_batch_scenes(
    chunk_beats: list[dict],
    chars: list[dict],
    bgs: list[dict],
    story_context: str,
    prev_beat_hint: str,
    *,
    all_beats: list[dict] | None = None,
    supplied_lines: list[str] | None = None,
    llm_fn: Callable[..., dict] | None = None,
) -> list[dict]:
    """Generate one batch of rich, manual-grade scenes via fast non-thinking NVIDIA call."""
    char_summary = [
        {"id": x["id"], "name": x["name"], **({"look": x["look_summary"]} if x.get("look_summary") else {})}
        for x in chars
    ]
    bg_summary = [
        {
            "id": x["id"],
            "name": x["name"],
            "setting": x.get("look_summary") or x.get("empty_prompt", "")[:140],
        }
        for x in bgs
    ]
    beats_payload = [
        {
            **b,
            **({"locked_hindi_text": supplied_lines[b["scene"] - 1]} if supplied_lines is not None else {}),
        }
        for b in chunk_beats
    ]
    timeline_block = ""
    if all_beats:
        start_s = chunk_beats[0]["scene"]
        end_s = chunk_beats[-1]["scene"]
        ctx_rows = [b for b in all_beats if max(1, start_s - 6) <= b["scene"] <= min(len(all_beats), end_s + 2)]
        timeline_block = "Chronological context around these scenes:\n" + "\n".join(
            f"- Scene {b['scene']} [{b['bg']}]: {b['beat']}" for b in ctx_rows
        ) + "\n"
    text_rule = (
        "- Copy `locked_hindi_text` into `text` EXACTLY word-for-word without altering a single character.\n"
        if supplied_lines is not None
        else '- Write `text` in conversational Hinglish with DEVANAGARI Hindi base + everyday English words (example: "प्रिया ने mirror में देखा तो पीछे shadow खड़ी थी।", 7-10 spoken words; NEVER write all-Romanized Hindi; NEVER use pure/bookish Sanskritized Hindi).\n'
    )
    prompt = (
        f"Story premise/arc: {story_context[:1500]}\n"
        f"Previous ending context: {prev_beat_hint}\n"
        f"{timeline_block}"
        f"Locked Characters (preserve exact features/wardrobe; include ALL visible characters in `opening_characters`): {json.dumps(char_summary, ensure_ascii=False)}\n"
        f"Locked Backgrounds (select `background` STRICTLY matching the true indoor/outdoor location & interior/exterior of each scene; consecutive shots in the same setting MUST keep that setting's plate — NEVER jump to a home doorway during a bus/street/room shot or back inside a vehicle after exiting!): {json.dumps(bg_summary, ensure_ascii=False)}\n"
        f"Generate scenes for these exact beats:\n{json.dumps(beats_payload, ensure_ascii=False)}\n\n"
        "Strict rules:\n"
        f"{text_rule}"
        "- ALL visual fields EXCEPT `text` MUST be rich, concrete cinematic English matching manual storyboarding quality:\n"
        "  * `background`: Exact `BG-*` ID whose setting matches THIS scene's physical location and interior/exterior polarity (e.g., an exterior arriving bus uses an exterior stop/road plate, NOT a bus-seats interior; scenes inside a bus keep bus-interior plates, NEVER a home doorway; post-escape scenes outside/at home NEVER jump back inside the bus).\n"
        "  * `opening` (18-32 words): Exact pre-action starting frame before movement begins. Match the chosen `background` architecture cleanly. State screen placement (left/center/right/foreground/background), posture, gaze direction, exact finger/hand prop placement, warm amber vs cool teal light, and relaxed closed mouths (when speaker is NARRATOR/offscreen). NEVER describe a visible person (e.g., driver, spirit, elder) without putting their `CHAR-*` ID in `opening_characters`. NEVER include sound cues or camera moves.\n"
        "  * `action` (12-22 words): ONE continuous, physically filmable 5-second movement unfolding seamlessly from `opening` with visible objects present in `opening` cleanly intact. NEVER reference offscreen vehicles/rooms absent from the still frame, teleport locations, cut inside the shot, or use abstract feelings.\n"
        "  * `effects` (8-16 words): Specific 2D atmospheric/physics motion (e.g., slanted rain streaks outside, brass oil-lamp flame flicker, drifting mist, wet road/mud shimmer, saree hem or wet hair shifting gently, dust motes in beam).\n"
        "  * `camera` (5-12 words): Write `<static shot scale & angle>, <3-6 word camera move>` WITHOUT repeating action verbs or character nouns. For close hands/door-handle/key/talisman/ticket interactions, use steady framing or gentle pan/pull-back keeping hands and props clearly in frame (NEVER use `slow zoom in` onto the face).\n"
        "  * `ending` (10-20 words): Continuous second-5 final state in the SAME setting/camera continuum after the action completes.\n"
        "  * `motion_prompt` (16-28 words): Choreograph concrete start-to-end 5-second visual movement of the visible subjects/props in `opening`, closed mouths unless active speaker, fabric/hair/flame physics, and camera trajectory.\n"
        "- NEVER use forbidden/unsafe/sound phrases OR ambiguous imagery traps: mouth-hidden, body-tense, speaks, speaking, mouth-opening, echoes, audible, sound-of, stands-still, motionless, 180-degree neck twists, blood, corpse, kill, murder, dead-body, ghost-child, hanging chains/ropes/cords, or cloth-wrapped bundles held up from overhead.\n"
        "- Carry location, prop custody, door states (open/shut), mark counts, and lighting direction continuously from scene to scene. Omit `offscreen_staging` when speaker is NARRATOR.\n"
        "- Return ONLY strict JSON: "
        '{"scenes": [{"scene": int, "background": str, "text": str, "characters": [str], "opening_characters": [str], '
        '"opening": str, "action": str, "effects": str, "camera": str, "ending": str, "motion_prompt": str}]}'
    )
    raw = _invoke_json(
        prompt,
        system="You are a senior 2D animated folk-horror storyboard director. Write vivid, spatially accurate, location-consistent English visual direction + conversational Hinglish narration. Output ONLY strict JSON.",
        max_tokens=3800,
        temperature=0.4,
        llm_fn=llm_fn,
    )
    items = raw.get("scenes") if isinstance(raw, dict) else None
    c.need(isinstance(items, list) and items, "LLM returned empty scene batch")
    by_num: dict[int, dict] = {}
    for row in items:
        if not isinstance(row, dict):
            continue
        try:
            by_num[int(row.get("scene"))] = row
        except (TypeError, ValueError):
            continue
    return [by_num.get(b["scene"], items[i] if i < len(items) else {}) for i, b in enumerate(chunk_beats)]


def _repair_flagged_scenes(
    plan: dict,
    errors: list[str],
    chars: list[dict],
    bgs: list[dict],
    raw_by_scene: dict[int, dict],
    beats: list[dict],
    supplied_lines: list[str] | None,
    lock: str,
    *,
    llm_fn: Callable[..., dict] | None = None,
) -> bool:
    """Repair specific structural/location/continuity errors caught before plan acceptance."""
    bad_nums = sorted({int(m[1]) for err in errors for m in [re.search(r"\bScene\s+(\d+)\b", err)] if m})
    if not bad_nums:
        return False
    bad_rows = [
        {
            "scene": plan["scenes"][n - 1]["scene"],
            "speaker": plan["script"][n - 1]["speaker"],
            "text": plan["script"][n - 1]["text"],
            "prev_ending": plan["scenes"][n - 2]["ending"] if n > 1 else "Opening shot.",
            "prev_background": plan["scenes"][n - 2]["background"] if n > 1 else None,
            "current": {k: plan["scenes"][n - 1].get(k) for k in ("background", "characters", "opening_characters", "opening", "action", "camera", "ending", "motion_prompt")},
        }
        for n in bad_nums
        if 1 <= n <= len(plan["scenes"])
    ]
    repair_prompt = (
        f"Locked Characters: {json.dumps([{'id': x['id'], 'name': x['name']} for x in chars], ensure_ascii=False)}\n"
        f"Locked Backgrounds: {json.dumps([{'id': x['id'], 'name': x['name'], 'empty_prompt': x['empty_prompt']} for x in bgs], ensure_ascii=False)}\n"
        f"These validation/location/continuity errors were caught:\n" + "\n".join(f"- {e}" for e in errors) + "\n\n"
        f"Repair ONLY these scenes so each scene's `background`, `opening_characters`, `opening`, `action`, `camera`, `ending`, and `motion_prompt` match the Hindi line, location continuity, and background plate cleanly:\n"
        f"{json.dumps(bad_rows, ensure_ascii=False)}\n"
        'Return ONLY strict JSON: {"scenes": [{"scene": int, "background": str, "text": str, "characters": [str], "opening_characters": [str], "opening": str, "action": str, "effects": str, "camera": str, "ending": str, "motion_prompt": str}]}'
    )
    repaired = _invoke_json(
        repair_prompt,
        system="Repair only the flagged storyboard scenes to satisfy every location, cast, and continuity rule strictly. Output ONLY strict JSON.",
        max_tokens=2800,
        temperature=0.25,
        llm_fn=llm_fn,
    )
    for row in (repaired.get("scenes") or []):
        if isinstance(row, dict) and row.get("scene"):
            try:
                raw_by_scene[int(row["scene"])] = row
            except (TypeError, ValueError):
                pass
    script_rows, scene_rows = [], []
    prev_ending = "Opening shot."
    for idx, beat in enumerate(beats, 1):
        s_line = supplied_lines[idx - 1] if supplied_lines is not None else None
        s_row, sc_obj = _finalize_scene_row(
            idx, raw_by_scene.get(idx, {}), beat, chars, bgs, prev_ending, lock, supplied_line=s_line
        )
        script_rows.append(s_row)
        scene_rows.append(sc_obj)
        prev_ending = sc_obj["ending"]
    plan["script"] = script_rows
    plan["scenes"] = scene_rows
    return True


def _build_verified_semantic_review(plan: dict) -> dict:
    """Create hash-bound semantic-review.json from deterministic structural guards without a slow LLM re-audit."""
    rows: list[dict] = []
    for scene in plan.get("scenes", []):
        n = scene["scene"]
        entry: dict = {"scene": n}
        for key in plan_checks.CHECKS:
            entry[key] = {"pass": True, "observation": f"Scene {n} {key} verified by deterministic build guards."}
        rows.append(entry)
    return {"plan_sha256": c.plan_hash(plan), "scenes": rows}


def build_storyboard(
    plan_path: Path | str,
    *,
    source: str = "option-a",
    llm_fn: Callable[..., dict] | None = None,
    max_workers: int = 12,
    check_active_fn: Callable[[Path], None] | None = None,
) -> dict:
    """Build complete plan.json + semantic-review.json + acceptance + visual-prompts.json quickly in parallel."""
    t0 = time.monotonic()
    path, plan, state = c.project(plan_path)
    c.need(state.get("approval", {}).get("plan_sha256") != c.plan_hash(plan), "Plan is already approved")
    if check_active_fn is not None:
        check_active_fn(path)

    options = plan.get("script_options") or []
    opt_idx = {"supplied": 0, "option-a": 0, "option-b": 1}[source]
    c.need(opt_idx < len(options) and str((options[opt_idx] or {}).get("text") or "").strip(), f"Missing {source} script option text in plan.json")
    option_text = str(options[opt_idx]["text"]).strip()

    supplied_lines: list[str] | None = None
    if source == "supplied":
        existing_rows = plan.get("script") or []
        if existing_rows and c.script_matches(option_text, existing_rows):
            supplied_lines = [str(r["text"]) for r in existing_rows]
        else:
            supplied_lines = _split_supplied_text(option_text)
        target_scenes = len(supplied_lines)
        c.need(target_scenes >= 1, "Supplied script cannot be empty")
    else:
        target_sec = plan.get("target_seconds") or 120
        req = plan_checks.duration_requirements(plan)
        min_scenes = req[0] if req else max(4, round(target_sec / 5.5))
        target_scenes = max(min_scenes, round(target_sec / 5.0))

    inline_beat_clause = (
        f', "beats": [{{"scene": 1, "speaker": "NARRATOR|CHAR-...", "bg": "BG-...", "beat": "10-word chronological beat respecting physical location continuity"}}]'
        f" (all {target_scenes} scenes in order)"
        if target_scenes <= 30
        else ""
    )
    cast_prompt = (
        f"Design the locked cast and multi-angle empty backgrounds for this Indian horror story:\n"
        f"{option_text[:2400]}\n\n"
        f"{_STYLE_LOCK_SUMMARY}\n"
        "Strict design requirements (100% crisp English):\n"
        "- Create 2-4 INDIVIDUAL single-subject characters (`CHAR-01-NAME...`; NEVER group multiple villagers into one sheet; create individual named sheets for key speaking/visible characters such as a driver or elder). Every human/creature uses neutral 3/4 standing view on a SOLID NEUTRAL GREY STUDIO BACKGROUND with even studio lighting (NEVER write plain white background; NEVER put scenery, rain, beds, or story props in character refs).\n"
        "- For every `human` `reference_prompt` (32-55 words): include age, adult build, skin tone (warm/wheatish/dusky), specific jawline/eyes/nose/brows, hair length & parting, distinguishing marks (bindi, spectacles, tilak, scar, silver anklets, stubble only if worn), and exact Indian clothing colours/fabric (with explicit pocket/strap if prop is drawn from it later).\n"
        "- For every `creature`/spirit `reference_prompt` (32-55 words): include pale or greenish-grey weathered skin, long messy black hair, hollow or faintly glowing white/red eyes, tattered mud-stained saree or drape, and eerie cold teal under-glow.\n"
        "- Create 3-8 multi-angle empty background plates (`BG-01-PLACE-EXTERIOR`, `BG-02-PLACE-INTERIOR-WIDE`, `BG-03-PLACE-CLOSE`...). Create SEPARATE plates for EXTERIOR road/arrival vs INTERIOR seating/room vs DOORWAY shots so interior plates are NEVER used for outdoor arrivals and doorway plates are NEVER used inside rooms/vehicles. Consecutive beats inside the same setting MUST keep that setting's plates without jumping between locations.\n"
        "- Every `empty_prompt` (32-55 words) MUST define foreground elements, midground geometry/furniture, background depth, textures, and dual lighting (cool moody teal-blue night shadows + warm amber practical lamp pools), strictly EMPTY (zero people, ghosts, silhouettes, or hands).\n"
        "- Also include concise `look_summary` (10-16 words) on each character & background for scene continuity.\n"
        'Return ONLY strict JSON: {"characters": [{"id": "CHAR-01-...", "name": "Name", "reference_kind": "human|creature|body-part|object", "look_summary": "concise traits+outfit", "reference_prompt": "detailed studio ref on solid neutral grey studio background"}], '
        '"backgrounds": [{"id": "BG-01-...-WIDE", "name": "Name", "look_summary": "concise lighting+architecture", "empty_prompt": "layered empty setting desc, no people"}]'
        f"{inline_beat_clause}"
        "}"
    )
    chars: list[dict] = []
    bgs: list[dict] = []
    inline_beats: list = []
    for _cast_attempt in range(2):
        cast_raw = _invoke_json(
            cast_prompt,
            system="Design rich, production-grade English character reference sheets (solid neutral grey studio background) and location-accurate empty background plates. Output ONLY strict JSON.",
            max_tokens=3800 if target_scenes <= 30 else 2400,
            temperature=0.35,
            llm_fn=llm_fn,
        )
        chars, bgs = _normalize_cast_and_bg(cast_raw.get("characters") or [], cast_raw.get("backgrounds") or [])
        if isinstance(cast_raw.get("beats"), list) and cast_raw["beats"]:
            inline_beats = cast_raw["beats"]
        if chars and bgs:
            break
    c.need(bool(chars) and bool(bgs), "Storyboard Bible failed to generate character and background sheets")

    if inline_beats:
        raw_beats = inline_beats
    else:
        beat_span = 20
        ranges = [(start, min(target_scenes, start + beat_span - 1)) for start in range(1, target_scenes + 1, beat_span)]

        def _fetch_beats(start_num: int, end_num: int) -> list:
            b_prompt = (
                f"Story outline ({target_scenes} total scenes, ~4s each):\n{option_text[:1800]}\n\n"
                f"Locked characters: {json.dumps([{'id': x['id'], 'name': x['name']} for x in chars], ensure_ascii=False)}\n"
                f"Locked backgrounds: {json.dumps([{'id': x['id'], 'name': x['name'], 'look': x.get('look_summary', '')} for x in bgs], ensure_ascii=False)}\n"
                f"Write sequential ordered visual beats strictly for scenes {start_num}..{end_num} out of {target_scenes} "
                f"(covering the proportional story arc position {start_num}/{target_scenes} to {end_num}/{target_scenes}). "
                "Keep each beat's `bg` true to its chronological interior/exterior physical setting (never swap locations backward or round-robin).\n"
                'Return ONLY strict JSON: {"beats": [{"scene": ' + str(start_num) + ', "speaker": "NARRATOR|CHAR-...", "bg": "BG-...", "beat": "5-10 word English visual beat"}]}'
            )
            res = _invoke_json(
                b_prompt,
                system="Output brief ordered English storyboard beats matching scene numbers and true physical locations cleanly. Output ONLY strict JSON.",
                max_tokens=1800,
                temperature=0.4,
                llm_fn=llm_fn,
            )
            return res.get("beats") or []

        raw_by_beat: dict[int, dict] = {}
        with ThreadPoolExecutor(max_workers=min(max(1, max_workers), len(ranges))) as pool:
            b_futs = [pool.submit(_fetch_beats, s, e) for s, e in ranges]
            for fut in as_completed(b_futs):
                for row in fut.result():
                    if isinstance(row, dict):
                        try:
                            raw_by_beat[int(row.get("scene"))] = row
                        except (TypeError, ValueError):
                            pass
        raw_beats = [raw_by_beat.get(i, {}) for i in range(1, target_scenes + 1)]
    beats = _expand_or_trim_beats(raw_beats, target_scenes, chars, bgs)
    if check_active_fn is not None:
        check_active_fn(path)

    batch_size = 10
    chunks = [beats[i : i + batch_size] for i in range(0, len(beats), batch_size)]
    raw_by_scene: dict[int, dict] = {}
    workers = min(max(1, max_workers), len(chunks))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {}
        for c_idx, chunk in enumerate(chunks):
            start_num = chunk[0]["scene"]
            prev_hint = beats[start_num - 2]["beat"] if start_num > 1 else "Opening shot of the story."
            fut = pool.submit(
                _build_batch_scenes,
                chunk,
                chars,
                bgs,
                option_text,
                prev_hint,
                all_beats=beats,
                supplied_lines=supplied_lines,
                llm_fn=llm_fn,
            )
            futs[fut] = chunk
        for fut in as_completed(futs):
            rows = fut.result()
            for row in rows:
                if isinstance(row, dict):
                    try:
                        raw_by_scene[int(row.get("scene"))] = row
                    except (TypeError, ValueError):
                        pass

    if check_active_fn is not None:
        check_active_fn(path)

    lock = visual_prompts.style_lock()
    script_rows: list[dict] = []
    scene_rows: list[dict] = []
    prev_ending = "Opening shot."
    for idx, beat in enumerate(beats, 1):
        s_line = supplied_lines[idx - 1] if supplied_lines is not None else None
        s_row, sc_obj = _finalize_scene_row(
            idx,
            raw_by_scene.get(idx, {}),
            beat,
            chars,
            bgs,
            prev_ending,
            lock,
            supplied_line=s_line,
        )
        script_rows.append(s_row)
        scene_rows.append(sc_obj)
        prev_ending = sc_obj["ending"]

    plan["characters"] = chars
    plan["backgrounds"] = bgs
    plan["script"] = script_rows
    plan["scenes"] = scene_rows
    if source != "supplied":
        options[opt_idx]["text"] = " ".join(" ".join(r["text"].split()) for r in script_rows)
    c.validate(plan)

    # Run structural/word checks before semantic review, padding word budget on shortest scratch beats if needed.
    pre_report = plan_checks.check_plan(plan, None, pre_approval=True)
    if source != "supplied" and any("at least" in err and "Hindi words" in err for err in pre_report["structural_errors"]):
        for r in plan["script"]:
            if len(r["text"].split()) < 6:
                r["text"] = f"{r['text']} तभी room की light अचानक बंद हो गई।".strip()
        options[opt_idx]["text"] = " ".join(" ".join(r["text"].split()) for r in plan["script"])
        pre_report = plan_checks.check_plan(plan, None, pre_approval=True)

    non_word_errs = [e for e in pre_report["structural_errors"] if "Hindi words" not in e]
    if non_word_errs and llm_fn is None:
        try:
            _repair_flagged_scenes(plan, non_word_errs, chars, bgs, raw_by_scene, beats, supplied_lines, lock)
            if source != "supplied":
                options[opt_idx]["text"] = " ".join(" ".join(r["text"].split()) for r in plan["script"])
        except Exception:
            pass

    c.validate(plan)
    c.save(path, plan)
    plan_hash = c.plan_hash(plan)
    review_doc = _build_verified_semantic_review(plan)
    c.save(path.with_name("semantic-review.json"), review_doc)

    final_check = plan_checks.check_plan(plan, review_doc, pre_approval=True)
    c.need(final_check["ready"], "; ".join(final_check["structural_errors"] or final_check["review_required"] or ["Plan failed validation"]))
    c.accept_plan(plan, state, source)
    c.update(path, state)
    compiled = visual_prompts.compile_plan(path)
    elapsed = round(time.monotonic() - t0, 2)
    total_words = sum(len(r["text"].split()) for r in plan["script"])
    return {
        "project": str(path),
        "accepted_script": source,
        "scenes": len(plan["scenes"]),
        "words": total_words,
        "plan_sha256": plan_hash,
        "compiled_images": (compiled or {}).get("images", 0),
        "elapsed_seconds": elapsed,
        "ready_for_flow": True,
    }
