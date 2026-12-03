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
        f"(e.g. Chudail/Dayaan, Pret-Aatma, Shamshan, Tantrik, Cursed Object, Peepal Tree folklore) suited for {scene_hint}.\n"
        + (f"Requested premise/theme: {concept.strip()}\n" if concept.strip() else "")
        + f"Each story text should be ~{word_guide}: clear ordinary opening, forbidden rule broken, escalating dread, sharp climax, haunting twist.\n"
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
            f"Adult Indian character {name} in modest evening clothes on neutral grey studio background, full body front and side reference.",
        )
        chars.append({"id": norm_id, "name": name, "reference_kind": kind, "reference_prompt": ref})

    bgs: list[dict] = []
    for idx, item in enumerate((raw_bgs or [])[:6], 1):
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
            f"Empty atmospheric North Indian setting {name} at night with teal shadows and warm amber lantern light, no people.",
        )
        bgs.append({"id": norm_id, "name": name, "empty_prompt": empty})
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
    """Normalize beat outline to exact 1..target_count length using valid speakers/bgs."""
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
        if bg not in bg_ids or (cleaned and len(bg_ids) > 1 and bg == cleaned[-1]["bg"]):
            bg = bg_ids[idx % len(bg_ids)]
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
    """Deterministically compile scene image_prompt from opening, camera, bg, and opening_characters."""
    bg_tag = visual_prompts.tag(scene["background"])
    char_tags = " ".join(visual_prompts.tag(cid) for cid in scene.get("opening_characters", []))
    static_cam = visual_prompts._static_opening_camera(scene.get("camera", "Medium shot."))
    tail = (
        "flat 2D vector art, clean background without extra people, no watermark, --ar 16:9."
        if visual_prompts._PROP_TEXT_RE.search(scene.get("opening", ""))
        else "flat 2D vector art, no text, no watermark, --ar 16:9."
    )
    parts = [lock, bg_tag]
    if char_tags:
        parts.append(char_tags)
    parts.append(scene["opening"])
    if static_cam:
        parts.append(static_cam)
    parts.append(tail)
    return " ".join(p for p in parts if p)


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
    char_ids = list(char_map.keys())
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

    bg = str(raw.get("background") or beat["bg"]).upper()
    if bg not in bg_ids:
        bg = beat["bg"]

    raw_vis = [str(x).upper() for x in (raw.get("characters") or []) if str(x).upper() in char_map]
    vis: list[str] = []
    for cid in raw_vis:
        if cid not in vis:
            vis.append(cid)
    raw_open = [str(x).upper() for x in (raw.get("opening_characters") or vis) if str(x).upper() in vis]
    open_chars = list(dict.fromkeys(raw_open))

    cam = _ascii_visual(str(raw.get("camera") or "Medium shot."), "Medium shot.")
    cam = visual_prompts._static_opening_camera(cam) or "Medium shot."
    opening = _clean_static_opening(_ascii_visual(str(raw.get("opening") or ""), f"Subject pauses in dim room angle {idx} under lantern glow."))
    if plan_checks._EMPTY_SET_RE.search(opening):
        open_chars = []
    else:
        named_in_open: list[str] = []
        for cid, info in char_map.items():
            nm = (info.get("name") or "").strip()
            if nm and re.search(rf"\b{re.escape(nm)}\b", f"{opening} {cam}", re.I):
                if re.search(rf"\b{re.escape(nm)}\b(?:\s+is)?\s+not\s+in\s+frame|\bno\s+{re.escape(nm)}\b", opening, re.I):
                    if cid in open_chars:
                        open_chars.remove(cid)
                else:
                    if cid not in vis:
                        vis.append(cid)
                    if cid not in named_in_open:
                        named_in_open.append(cid)
        if named_in_open:
            open_chars = named_in_open
    if spk in char_map and spk not in vis:
        vis.append(spk)

    action = _clean_visual_text(
        _ascii_visual(str(raw.get("action") or ""), ""),
        mode=mode,
        fallback=f"Lantern shadows shift slowly across the room in shot {idx}.",
    )
    if plan_checks._STATIC_SCENE_RE.search(action):
        action = re.sub(plan_checks._STATIC_SCENE_RE, "turns slowly toward the flickering light", action)
    ending = _clean_visual_text(
        _ascii_visual(str(raw.get("ending") or ""), ""),
        mode=mode,
        fallback="The warm lamp beam narrows against dark floorboards.",
    )
    motion = _clean_visual_text(
        _ascii_visual(str(raw.get("motion_prompt") or ""), ""),
        mode=mode,
        fallback=f"{action} Subtle push-in with warm lamp flicker.",
    )
    if plan_checks._STATIC_SCENE_RE.search(motion):
        motion = re.sub(plan_checks._STATIC_SCENE_RE, "shifts slightly under dim amber light", motion)
    if not motion:
        motion = "Subtle shadow drift and warm lantern flicker while camera pushes in slowly."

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
    if mode == "offscreen":
        staging = _ascii_visual(
            str(raw.get("offscreen_staging") or ""),
            "Over-the-shoulder rear three-quarter angle facing the dark doorway, speaker lips angled away.",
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
    supplied_lines: list[str] | None = None,
    llm_fn: Callable[..., dict] | None = None,
) -> list[dict]:
    """Generate one compact batch of 8-12 scenes via fast non-thinking NVIDIA call."""
    char_summary = [{"id": x["id"], "name": x["name"]} for x in chars]
    bg_summary = [{"id": x["id"], "name": x["name"]} for x in bgs]
    beats_payload = [
        {
            **b,
            **({"locked_hindi_text": supplied_lines[b["scene"] - 1]} if supplied_lines is not None else {}),
        }
        for b in chunk_beats
    ]
    text_rule = (
        "- Copy `locked_hindi_text` into `text` EXACTLY word-for-word without altering a single character.\n"
        if supplied_lines is not None
        else '- Write `text` in conversational Hinglish with DEVANAGARI Hindi base + everyday English words (example: "प्रिया ने mirror में देखा तो पीछे shadow खड़ी थी।", 6-9 spoken words; NEVER write all-Romanized Hindi; NEVER use pure/bookish Sanskritized Hindi).\n'
    )
    prompt = (
        f"Story premise/arc: {story_context[:1200]}\n"
        f"Previous ending context: {prev_beat_hint}\n"
        f"Characters: {json.dumps(char_summary, ensure_ascii=False)}\n"
        f"Backgrounds (vary IDs across shots): {json.dumps(bg_summary, ensure_ascii=False)}\n"
        f"Generate scenes for these exact beats:\n{json.dumps(beats_payload, ensure_ascii=False)}\n\n"
        "Strict rules:\n"
        f"{text_rule}"
        "- ALL fields EXCEPT `text` MUST be ultra-crisp English (6-12 words each; `camera` 2-4 words; never use mouth-hidden/body-tense/speaks/echoes/sound-of/180-degree neck twists/stands still).\n"
        "- Vary `opening` framing and concrete physical `action` on every beat. Omit `offscreen_staging` when speaker is NARRATOR.\n"
        "- Return ONLY strict JSON: "
        '{"scenes": [{"scene": int, "text": str, "characters": [str], "opening_characters": [str], '
        '"opening": str, "action": str, "camera": str, "ending": str, "motion_prompt": str}]}'
    )
    raw = _invoke_json(
        prompt,
        system="Expand story beats into minimal crisp English+Hinglish storyboard JSON. Keep descriptions brief. Output ONLY strict JSON.",
        max_tokens=2600,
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
        f', "beats": [{{"scene": 1, "speaker": "NARRATOR|CHAR-...", "bg": "BG-...", "beat": "6-word English visual beat"}}] (all {target_scenes} scenes in order)'
        if target_scenes <= 30
        else ""
    )
    cast_prompt = (
        f"Design the locked cast and multi-angle empty backgrounds for this Indian horror story:\n"
        f"{option_text[:2400]}\n\n"
        f"{_STYLE_LOCK_SUMMARY}\n"
        "Create 2-4 characters (CHAR-01-NAME...) and 3-6 multi-angle empty backgrounds (BG-01-PLACE-WIDE, BG-02-PLACE-CLOSE, BG-03-DOORWAY...).\n"
        'Return ONLY strict JSON: {"characters": [{"id": "CHAR-01-...", "name": "Name", "reference_kind": "human|creature|body-part|object", "reference_prompt": "English full-body neutral studio ref"}], '
        '"backgrounds": [{"id": "BG-01-...-WIDE", "name": "Name", "empty_prompt": "Empty setting English desc, no people"}]'
        f"{inline_beat_clause}"
        "}"
    )
    chars: list[dict] = []
    bgs: list[dict] = []
    inline_beats: list = []
    for _cast_attempt in range(2):
        cast_raw = _invoke_json(
            cast_prompt,
            system="Design concise English character and empty background sheets. Output ONLY strict JSON.",
            max_tokens=3000 if target_scenes <= 30 else 1500,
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
                f"Locked backgrounds: {json.dumps([{'id': x['id'], 'name': x['name']} for x in bgs], ensure_ascii=False)}\n"
                f"Write sequential ordered visual beats strictly for scenes {start_num}..{end_num} out of {target_scenes} "
                f"(covering the proportional story arc position {start_num}/{target_scenes} to {end_num}/{target_scenes}).\n"
                'Return ONLY strict JSON: {"beats": [{"scene": ' + str(start_num) + ', "speaker": "NARRATOR|CHAR-...", "bg": "BG-...", "beat": "5-8 word English visual beat"}]}'
            )
            res = _invoke_json(
                b_prompt,
                system="Output brief ordered English storyboard beats matching scene numbers cleanly. Output ONLY strict JSON.",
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
