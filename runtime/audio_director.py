"""Automated Openverse-powered horror SFX + dynamic intensity soundtrack director and mixer."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from studio import core as c

AUDIO_EXTENSIONS = (".ogg", ".mp3", ".wav", ".flac", ".m4a")
MAX_BGM_GAIN_DB = -12.0
MIN_BGM_GAIN_DB = -26.0
DEFAULT_SFX_GAIN_DB = -8.0
MIN_SFX_GAIN_DB = -24.0
MAX_SFX_GAIN_DB = -1.0
MIN_SPOT_SPACING_SEC = 1.8

INTENSITY_GAIN_DB: dict[str, float] = {
    "low": -21.0,
    "mid": -18.0,
    "high": -14.5,
    "intense": -14.5,
    "climax": -14.0,
}

INTENSITY_BGM_FALLBACK: dict[str, tuple[str, str]] = {
    "low": ("bgm_dark_drone", "dark eerie horror ambient drone"),
    "mid": ("bgm_lurking_evil", "creepy suspense tension horror music"),
    "high": ("bgm_suspense_pulse", "intense horror chase dark drums thriller"),
    "intense": ("bgm_suspense_pulse", "intense horror chase dark drums thriller"),
    "climax": ("bgm_suspense_pulse", "intense scary horror climax action"),
}

_BED_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\b(?:heavy\s+rain|thunderstorm|storm|downpour|tempest|toofan)\b", re.I), "bed_rain_storm", "heavy rain thunderstorm"),
    (re.compile(r"\b(?:rain|drizzle|shower|monsoon|barish|barsaat|boondein)\b", re.I), "bed_rain_light", "steady rain loop"),
    (re.compile(r"\b(?:fire|flame|burning|burn|blaze|inferno|hearth|ember|crackl(?:e|ing)|bonfire|diya|lantern|oil[\s-]*lamp|aag|jal)\b", re.I), "bed_fire_crackle", "fire burning flames crackling"),
    (re.compile(r"\b(?:kuaan|kuan|kuen|baori|stepwell|well|water\s*drip|drip|underground|cellar|cave)\b", re.I), "bed_water_drip", "water dripping echo cave"),
    (re.compile(r"\b(?:crickets?|insects?|forest|jungle|village|gaon|field|rural)\b", re.I), "bed_night_crickets", "night crickets insects"),
    (re.compile(r"\b(?:wind|breeze|howl|hawa|mist|fog|fairground|mela|pathway|road)\b", re.I), "bed_night_wind", "night wind howling"),
    (re.compile(r"\b(?:room|inside|indoor|haveli|house|ghar|shop|dukandar|corridor|hallway|locked|attic)\b", re.I), "bed_abandoned_room", "eerie dark room ambience"),
)

_SPOT_RULES: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (re.compile(r"\b(?:thunder|lightning|bijli|garaj)\b", re.I), "sfx_thunder_crack", "thunder clap crack", "start"),
    (re.compile(r"\b(?:burn|burning|fire|flames|ignite|blaze|aag)\b", re.I), "bed_fire_crackle", "fire flames whoosh burst", "start"),
    (re.compile(r"\b(?:swing|jhoola|jhoole|hinge|rusty\s+chain)\b", re.I), "sfx_swing_creak", "rusty metal hinge creak", "mid"),
    (re.compile(r"\b(?:knock|knocking|dastak|khatkhat)\b", re.I), "sfx_door_knock", "wooden door knock", "early"),
    (re.compile(r"\b(?:slam|slams|bang|shut\s+hard)\b", re.I), "sfx_door_slam", "heavy door slam", "mid"),
    (re.compile(r"\b(?:creak(?:s|ing)?|wooden\s+door|gate|darwaza)\b", re.I), "sfx_door_creak", "wooden door creak", "early"),
    (re.compile(r"\b(?:stairs|seedhi|wood\s+floor|hallway\s+steps)\b", re.I), "sfx_footsteps_wood", "footsteps wooden floor", "start"),
    (re.compile(r"\b(?:footsteps?|walking|walked|run|running|bhag(?:a|ta)|chase|qadam)\b", re.I), "sfx_footsteps_dirt", "footsteps gravel dirt", "start"),
    (re.compile(r"\b(?:heartbeat|dhadkan|panic|pounding\s+heart)\b", re.I), "sfx_heartbeat", "heartbeat pounding fast", "mid"),
    (re.compile(r"\b(?:temple|mandir|bell|ghanti|gong|chime|toll)\b", re.I), "sfx_bell_eerie", "temple bell gong toll", "start"),
    (re.compile(r"\b(?:glass|mirror|sheesha|shatter)\b", re.I), "sfx_glass_break", "glass shatter break", "mid"),
    (re.compile(r"\b(?:splash|paani|pond|puddle)\b", re.I), "sfx_water_splash", "water splash deep", "mid"),
    (re.compile(r"\b(?:whisper|shadow|parchhai|ghost|spirit|aatma|chudail|pret|vanish|behind)\b", re.I), "sfx_ghost_whoosh", "ghost whisper eerie swoosh", "early"),
)

_BGM_KEYWORDS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:ghost|spirit|chudail|pret|aatma|whisper|stalk|behind)\b", re.I), "bgm_lurking_evil"),
    (re.compile(r"\b(?:panic|chase|run|bhag|tantrik|ritual|danger|urgent|burn|fire|intense|terror)\b", re.I), "bgm_suspense_pulse"),
    (re.compile(r"\b(?:haveli|cave|baori|stepwell|forest|ruins|cellar|mela|fair)\b", re.I), "bgm_caverns_dread"),
    (re.compile(r"\b(?:father|pita|mother|maa|child|brother|bhai|sister|loss|tragic|memory|mare\s+hue)\b", re.I), "bgm_sad_mystery"),
)

_INTENSE_SCENE_RE = re.compile(
    r"\b(?:panic|chase|run|running|bhag|attack|burn|burning|fire|flames|scream|terror|shock|reveal|behind|peeche|trap|danger|intense|monster|ghost|climax)\b",
    re.I,
)

_AT_FRACTIONS: dict[str, float] = {
    "start": 0.04,
    "early": 0.24,
    "mid": 0.50,
    "late": 0.72,
    "pre_next": 0.99,
}


def resolve_sfx_gain_db(sfx_gain_db: float | None = None, cfg: dict | None = None) -> float:
    """Resolve effective SFX gain in dB (defaulting to -8.0 dB unless explicitly overridden)."""
    raw = sfx_gain_db
    if raw is None and isinstance(cfg, dict):
        raw = (cfg.get("preferences") or {}).get("sfx_gain_db")
    if raw is None:
        return DEFAULT_SFX_GAIN_DB
    return max(MIN_SFX_GAIN_DB, min(MAX_SFX_GAIN_DB, float(raw)))


def _scan_custom_folder(folder: Path, *, kind: str, default_gain_db: float) -> list[dict[str, Any]]:
    """Discover optional user-added audio tracks under .local/audio/{bgm,sfx}."""
    if not folder.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for file in sorted(folder.iterdir()):
        if not file.is_file() or file.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        slug = re.sub(r"[^a-z0-9]+", "_", file.stem.lower()).strip("_") or "track"
        prefix = "custom_bgm_" if kind == "bgm" else "custom_sfx_"
        entries.append({
            "id": f"{prefix}{slug}",
            "file": str(file.resolve()),
            "abs_path": str(file.resolve()),
            "mood": "custom",
            "tags": [w for w in slug.split("_") if w],
            "description": f"User custom {kind} audio: {file.name}",
            "default_gain_db": default_gain_db,
            "preferred_at": "start",
            "source": "Local custom user audio",
        })
    return entries


def load_catalog(root: Path | None = None, local: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Load curated CC0 manifest plus optional user-supplied custom BGM/SFX from .local/audio."""
    base_root = Path(root or c.ROOT)
    base_local = Path(local or c.LOCAL)
    audio_root = base_root / "assets" / "audio"
    manifest_path = audio_root / "manifest.json"
    catalog: dict[str, list[dict[str, Any]]] = {"bgm": [], "beds": [], "spots": []}
    if manifest_path.is_file():
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        for group in ("bgm", "beds", "spots"):
            for item in raw.get(group) or []:
                rel = str(item.get("file") or "")
                abs_file = (audio_root / rel).resolve()
                if abs_file.is_file():
                    enriched = dict(item)
                    enriched["abs_path"] = str(abs_file)
                    catalog[group].append(enriched)
    catalog["bgm"].extend(_scan_custom_folder(base_local / "audio" / "bgm", kind="bgm", default_gain_db=-19.0))
    catalog["spots"].extend(_scan_custom_folder(base_local / "audio" / "sfx", kind="spot", default_gain_db=DEFAULT_SFX_GAIN_DB))
    return catalog


def _index_catalog(catalog: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for group in ("bgm", "beds", "spots"):
        for item in catalog.get(group) or []:
            by_id[item["id"]] = item
    return by_id


def _has_narrative_context(plan: dict) -> bool:
    for sc in plan.get("scenes") or []:
        if (sc.get("sound_cues") or []) or (sc.get("action") or "").strip():
            return True
    return False


def _scene_text_blob(plan: dict, idx: int) -> str:
    sc = (plan.get("scenes") or [])[idx]
    script_rows = plan.get("script") or []
    speech = str(script_rows[idx].get("text") or "") if idx < len(script_rows) else ""
    parts = [
        str(sc.get("title") or ""),
        " ".join(str(x) for x in (sc.get("sound_cues") or [])),
        str(sc.get("action") or ""),
        str(sc.get("effects") or ""),
        speech,
    ]
    return " ".join(p for p in parts if p).strip()


def _pick_default_bgm(plan: dict, catalog: dict[str, list[dict[str, Any]]], cfg: dict | None) -> tuple[str | None, str | None, float, bool]:
    """Return (bgm_id, pinned_abs_path, gain_db, is_pinned)."""
    bgm_list = catalog.get("bgm") or []
    by_id = {b["id"]: b for b in bgm_list}
    if not bgm_list:
        return None, None, -19.0, False
    cfg = cfg or {}
    pinned = cfg.get("bgm") or {}
    if isinstance(pinned, dict) and pinned.get("file"):
        p_raw = Path(str(pinned["file"]))
        p_abs = p_raw if p_raw.is_absolute() else (c.LOCAL / p_raw)
        if p_abs.is_file():
            gain = float(pinned.get("gain_db", -19.0))
            return str(pinned.get("id") or "custom_pinned"), str(p_abs.resolve()), max(MIN_BGM_GAIN_DB, min(MAX_BGM_GAIN_DB, gain)), True
    pref_id = str((cfg.get("preferences") or {}).get("bgm_id") or "").strip()
    if pref_id and pref_id in by_id:
        item = by_id[pref_id]
        return pref_id, item["abs_path"], float(item.get("default_gain_db", -19.0)), True

    full_text = f"{plan.get('title', '')} " + " ".join(_scene_text_blob(plan, i) for i in range(len(plan.get("scenes") or [])))
    scores = {b["id"]: 0 for b in bgm_list}
    for pat, target in _BGM_KEYWORDS:
        if target in scores:
            scores[target] += len(pat.findall(full_text)) * 2
    for b in bgm_list:
        for tag in b.get("tags") or []:
            if re.search(rf"\b{re.escape(str(tag))}\b", full_text, re.I):
                scores[b["id"]] += 1
    best = max(scores, key=lambda bid: (scores[bid], bid == "bgm_dark_drone"))
    if scores[best] == 0 and "bgm_dark_drone" in by_id:
        best = "bgm_dark_drone"
    item = by_id[best]
    return best, item["abs_path"], float(item.get("default_gain_db", -19.0)), False


def _infer_scene_bed(blob: str, valid_beds: dict[str, dict[str, Any]]) -> tuple[str | None, str | None]:
    for pat, bid, query in _BED_RULES:
        if bid in valid_beds and pat.search(blob):
            return bid, query
    return None, None


def _smooth_bed_sequence(
    beds: list[tuple[str | None, str | None]],
    valid_beds: dict[str, dict[str, Any]],
    plan: dict,
) -> list[tuple[str | None, str | None]]:
    """Avoid jarring 1-scene gaps between exterior night beds."""
    n = len(beds)
    if n == 0:
        return []
    out = list(beds)
    for i in range(1, n - 1):
        if out[i][0] is None and out[i - 1][0] and out[i - 1][0] == out[i + 1][0]:
            out[i] = out[i - 1]
    if n >= 2 and all(b[0] is None for b in out) and _has_narrative_context(plan) and "bed_night_crickets" in valid_beds:
        out = [("bed_night_crickets", "night crickets insects")] * n
    return out


def _infer_scene_spots(blob: str, valid_spots: dict[str, dict[str, Any]], valid_beds: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pat, sid, query, default_at in _SPOT_RULES:
        if (sid in valid_spots or sid in valid_beds) and sid not in seen and pat.search(blob):
            found.append({"id": sid, "query": query, "at": default_at})
            seen.add(sid)
            if len(found) >= 2:
                break
    return found


def _heuristic_bgm_arcs(
    plan: dict,
    by_id: dict[str, dict[str, Any]],
    default_bgm_id: str | None,
    is_pinned: bool,
) -> list[dict[str, Any]]:
    """Create dynamic calm -> mid -> intense BGM progression across story acts when unpinned."""
    scenes = plan.get("scenes") or []
    n = len(scenes)
    if n == 0 or not default_bgm_id or default_bgm_id not in by_id:
        return []
    if is_pinned or n < 4 or not _has_narrative_context(plan):
        return [{
            "scenes": [sc.get("scene", i + 1) for i, sc in enumerate(scenes)],
            "intensity": "mid",
            "fallback_id": default_bgm_id,
            "query": "",
        }]

    intense_flags = [bool(_INTENSE_SCENE_RE.search(_scene_text_blob(plan, i))) for i in range(n)]
    split_mid = max(1, n // 3)
    split_high = next((i for i in range(max(split_mid + 1, (n * 2) // 3), n) if intense_flags[i]), max(split_mid + 1, n - max(2, n // 4)))

    arcs: list[dict[str, Any]] = []
    early_scenes = [scenes[i].get("scene", i + 1) for i in range(0, split_mid)]
    mid_scenes = [scenes[i].get("scene", i + 1) for i in range(split_mid, split_high)]
    late_scenes = [scenes[i].get("scene", i + 1) for i in range(split_high, n)]
    if early_scenes:
        fb_low = default_bgm_id if default_bgm_id in by_id else "bgm_dark_drone"
        arcs.append({"scenes": early_scenes, "intensity": "low", "fallback_id": fb_low, "query": INTENSITY_BGM_FALLBACK["low"][1]})
    if mid_scenes:
        fb_mid = "bgm_lurking_evil" if "bgm_lurking_evil" in by_id else default_bgm_id
        arcs.append({"scenes": mid_scenes, "intensity": "mid", "fallback_id": fb_mid, "query": INTENSITY_BGM_FALLBACK["mid"][1]})
    if late_scenes:
        fb_high = "bgm_suspense_pulse" if "bgm_suspense_pulse" in by_id else default_bgm_id
        arcs.append({"scenes": late_scenes, "intensity": "high", "fallback_id": fb_high, "query": INTENSITY_BGM_FALLBACK["high"][1]})
    return arcs


def _heuristic_audio_design(
    plan: dict,
    scene_durations: list[float],
    catalog: dict[str, list[dict[str, Any]]],
    cfg: dict | None,
) -> dict[str, Any]:
    """Produce deterministic horror soundscape direction directly from plan scenes & cues."""
    by_id = _index_catalog(catalog)
    valid_beds = {b["id"]: b for b in catalog.get("beds") or []}
    valid_spots = {s["id"]: s for s in catalog.get("spots") or []}
    bgm_id, bgm_path, bgm_db, is_pinned = _pick_default_bgm(plan, catalog, cfg)

    scenes = plan.get("scenes") or []
    raw_beds: list[tuple[str | None, str | None]] = []
    scene_entries: list[dict[str, Any]] = []
    for idx, sc in enumerate(scenes):
        blob = _scene_text_blob(plan, idx)
        raw_beds.append(_infer_scene_bed(blob, valid_beds))
        spots = _infer_scene_spots(blob, valid_spots, valid_beds)
        if sc.get("audio_mode") == "native":
            spots = []
        scene_entries.append({"scene": sc.get("scene", idx + 1), "bed_id": None, "bed_query": None, "spots": spots})

    smoothed_beds = _smooth_bed_sequence(raw_beds, valid_beds, plan)
    for idx, (bed_id, bed_query) in enumerate(smoothed_beds):
        scene_entries[idx]["bed_id"] = bed_id
        scene_entries[idx]["bed_query"] = bed_query

    total_scenes = len(scenes)
    if total_scenes >= 4 and _has_narrative_context(plan):
        twist_idx = total_scenes - 1
        for idx, sc in enumerate(scenes):
            blob = _scene_text_blob(plan, idx)
            if sc.get("audio_mode") == "ambient" and idx >= 2:
                twist_idx = idx
                break
            if idx >= max(2, total_scenes - 2) and re.search(r"\b(?:sudden|shock|reveal|behind|peeche|twist|scare|face)\b", blob, re.I):
                twist_idx = idx
                break
        prev_idx = twist_idx - 1
        if (
            prev_idx >= 0
            and scenes[prev_idx].get("audio_mode") != "native"
            and scene_durations[prev_idx] >= 2.6
            and "sfx_suspense_riser" in valid_spots
        ):
            prev_spots = scene_entries[prev_idx]["spots"]
            if all(s.get("id") != "sfx_suspense_riser" for s in prev_spots):
                scene_entries[prev_idx]["spots"] = (prev_spots[:1] + [{"id": "sfx_suspense_riser", "query": "riser suspense horror", "at": "pre_next"}])
        if scenes[twist_idx].get("audio_mode") != "native" and scene_durations[twist_idx] >= 1.5:
            impact_id = "sfx_horror_boom" if "sfx_horror_boom" in valid_spots else "sfx_horror_sting"
            if impact_id in by_id:
                cur_spots = scene_entries[twist_idx]["spots"]
                if all(s.get("id") not in ("sfx_horror_boom", "sfx_horror_sting") for s in cur_spots):
                    scene_entries[twist_idx]["spots"] = [{"id": impact_id, "query": "horror hit boom atmospheric", "at": "start"}]

    arcs = _heuristic_bgm_arcs(plan, by_id, bgm_id, is_pinned)
    return {
        "source": "heuristic",
        "bgm_id": bgm_id,
        "bgm_path": bgm_path,
        "bgm_gain_db": bgm_db,
        "bgm_arcs": arcs,
        "scenes": scene_entries,
    }


def _call_llm_audio_director(
    plan: dict,
    scene_durations: list[float],
    catalog: dict[str, list[dict[str, Any]]],
    llm_fn: Callable[..., dict] | None,
) -> dict:
    from runtime import storyboard_builder as sb

    scene_briefs = []
    for idx, sc in enumerate(plan.get("scenes") or []):
        script_rows = plan.get("script") or []
        spoken = str(script_rows[idx].get("text") or "") if idx < len(script_rows) else ""
        scene_briefs.append({
            "scene": sc.get("scene", idx + 1),
            "title": sc.get("title", ""),
            "duration_sec": round(scene_durations[idx], 2),
            "audio_mode": sc.get("audio_mode", "narration"),
            "sound_cues": sc.get("sound_cues") or [],
            "action": str(sc.get("action") or "")[:180],
            "spoken_line": spoken[:140],
        })
    bgm_ids = [x["id"] for x in catalog.get("bgm") or []]
    bed_ids = [x["id"] for x in catalog.get("beds") or []]
    spot_ids = [x["id"] for x in catalog.get("spots") or []]
    prompt = (
        "You are an expert horror film sound designer sourcing real audio via the Openverse API.\n"
        "For this Hindi horror story:\n"
        "1. Divide ALL scenes continuously into 1-3 `bgm_segments` matching emotional escalation:\n"
        "   - `low`: mysterious dark setup; `mid`: creeping suspense; `high`: INTENSE horror climax, terror, panic, chase, or shock!\n"
        "   - Provide an English 2-5 word Openverse music `query` (e.g. \"intense horror thriller dark chase\") and fallback `fallback_id`.\n"
        "2. For each scene (`1..N`), design accurate situation SFX:\n"
        "   - `bed_query`: short 2-4 word English Openverse query ONLY if continuous ambient sound fits the exact location/weather (e.g., \"fire burning flames crackling\" when burning, \"night wind howling\", \"water dripping cave\" in a well, \"heavy rain storm\" in rain) or `null`.\n"
        "   - `spots`: 0-2 sharp physical or horror cues (e.g. \"fire flames burst\", \"horror riser suspense\", \"horror impact boom\", \"wooden door creak\") matching ONLY real elements present in that scene.\n"
        "   - CRITICAL ACCURACY RULE: Never invent sounds for props/objects NOT in the story (no swings/bells/doors if absent). Keep `audio_mode == \"native\"` scenes clear (`spots: []`).\n"
        "   - For major scares/twists on scene K, use `riser suspense` (`at: pre_next`) on scene K-1 and `horror boom sting` (`at: start`) on scene K.\n"
        "   - Allowed `at`: `start`, `early`, `mid`, `late`, `pre_next`.\n"
        "Return strict JSON ONLY matching:\n"
        '{"bgm_id": "...", "bgm_segments": [{"scenes": [1,2], "intensity": "low", "query": "...", "fallback_id": "..."}], '
        '"scenes": [{"scene": 1, "bed_query": "...|null", "bed_id": "...|null", "spots": [{"query": "...", "id": "...", "at": "start"}]}]}\n\n'
        f"Title: {plan.get('title', '')}\n"
        f"Fallback BGM IDs: {bgm_ids}\nFallback Bed IDs: {bed_ids}\nFallback Spot IDs: {spot_ids}\n"
        f"Scenes: {json.dumps(scene_briefs, ensure_ascii=False)}"
    )
    return sb._invoke_json(
        prompt,
        system="Return strict JSON only. Never hallucinate props absent from scenes; match Openverse audio queries precisely to the situation.",
        max_tokens=2400,
        temperature=0.25,
        llm_fn=llm_fn,
    )


def _merge_llm_design(
    raw_llm: dict,
    fallback: dict[str, Any],
    plan: dict,
    catalog: dict[str, list[dict[str, Any]]],
    cfg: dict | None,
) -> dict[str, Any]:
    """Validate and merge LLM situational picks + intensity segments against catalog/pins."""
    by_id = _index_catalog(catalog)
    valid_bgm = {b["id"]: b for b in catalog.get("bgm") or []}
    valid_beds = {b["id"]: b for b in catalog.get("beds") or []}
    valid_spots = {s["id"]: s for s in catalog.get("spots") or []}

    cfg = cfg or {}
    pinned_bgm = isinstance(cfg.get("bgm"), dict) and bool(cfg["bgm"].get("file"))
    pinned_mood = bool((cfg.get("preferences") or {}).get("bgm_id"))
    is_pinned = pinned_bgm or pinned_mood

    bgm_id = fallback["bgm_id"]
    bgm_path = fallback["bgm_path"]
    bgm_gain = fallback["bgm_gain_db"]
    if not is_pinned:
        cand_bgm = str(raw_llm.get("bgm_id") or "").strip()
        if cand_bgm in valid_bgm:
            bgm_id = cand_bgm
            bgm_path = valid_bgm[cand_bgm]["abs_path"]
        try:
            g = float(raw_llm.get("bgm_gain_db", bgm_gain))
            bgm_gain = max(MIN_BGM_GAIN_DB, min(MAX_BGM_GAIN_DB, g))
        except (TypeError, ValueError):
            pass

    bgm_arcs = list(fallback.get("bgm_arcs") or [])
    raw_segs = raw_llm.get("bgm_segments")
    if not is_pinned and isinstance(raw_segs, list) and raw_segs:
        cleaned_arcs: list[dict[str, Any]] = []
        covered: set[int] = set()
        for seg in raw_segs:
            if not isinstance(seg, dict):
                continue
            sc_list = [int(x) for x in (seg.get("scenes") or []) if isinstance(x, int) and x not in covered]
            if not sc_list:
                continue
            covered.update(sc_list)
            intensity = str(seg.get("intensity") or "mid").strip().lower()
            if intensity not in INTENSITY_GAIN_DB:
                intensity = "mid"
            fb = str(seg.get("fallback_id") or "").strip()
            if fb not in valid_bgm:
                fb = INTENSITY_BGM_FALLBACK.get(intensity, (bgm_id, ""))[0]
            if fb not in valid_bgm:
                fb = bgm_id
            cleaned_arcs.append({
                "scenes": sc_list,
                "intensity": intensity,
                "fallback_id": fb,
                "query": " ".join(str(seg.get("query") or "").split())[:90],
            })
        if cleaned_arcs:
            bgm_arcs = cleaned_arcs

    llm_rows = {
        int(row.get("scene")): row
        for row in (raw_llm.get("scenes") or [])
        if isinstance(row, dict) and isinstance(row.get("scene"), int)
    }
    scenes = plan.get("scenes") or []
    merged_scenes: list[dict[str, Any]] = []
    for idx, fb_row in enumerate(fallback["scenes"]):
        sc_num = fb_row["scene"]
        native_mode = idx < len(scenes) and scenes[idx].get("audio_mode") == "native"
        llm_row = llm_rows.get(sc_num)
        if not llm_row:
            merged_scenes.append(fb_row)
            continue

        bed_id = fb_row.get("bed_id")
        bed_query = fb_row.get("bed_query")
        has_bed_key = ("bed_id" in llm_row) or ("bed_query" in llm_row)
        if native_mode:
            bed_id, bed_query = None, None
        elif has_bed_key:
            cand_bid = llm_row.get("bed_id")
            cand_bq = llm_row.get("bed_query")
            bed_query = " ".join(str(cand_bq).split())[:80] if isinstance(cand_bq, str) and cand_bq.strip() else None
            bed_id = cand_bid if (isinstance(cand_bid, str) and cand_bid in valid_beds) else (fb_row.get("bed_id") if bed_query else None)

        clean_spots: list[dict[str, Any]] = []
        if not native_mode:
            for sp in llm_row.get("spots") or []:
                if not isinstance(sp, dict):
                    continue
                sid = str(sp.get("id") or "").strip()
                s_query = " ".join(str(sp.get("query") or "").split())[:80]
                at = str(sp.get("at") or by_id.get(sid, {}).get("preferred_at") or "start").strip().lower()
                valid_sid = sid if (sid in valid_spots or sid in valid_beds) else ""
                if valid_sid or s_query:
                    clean_spots.append({
                        "id": valid_sid or None,
                        "query": s_query,
                        "at": at if at in _AT_FRACTIONS else "start",
                    })
                if len(clean_spots) >= 2:
                    break

        merged_scenes.append({
            "scene": sc_num,
            "bed_id": bed_id,
            "bed_query": bed_query,
            "spots": clean_spots,
        })

    return {
        "source": "nvidia-llm",
        "bgm_id": bgm_id,
        "bgm_path": bgm_path,
        "bgm_gain_db": bgm_gain,
        "bgm_arcs": bgm_arcs,
        "scenes": merged_scenes,
    }


def _resolve_openverse_cues(
    chosen: dict[str, Any],
    *,
    ff_fn: Any = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    """Fetch and cache unique Openverse audio clips for every situational query."""
    from runtime.openverse_audio import fetch_and_prepare_openverse_asset

    needed: dict[tuple[str, str], dict[str, Any] | None] = {}
    for seg in chosen.get("bgm_arcs") or []:
        q = (seg.get("query") or "").strip()
        if q:
            needed.setdefault(("bgm", q), None)
    for row in chosen.get("scenes") or []:
        bq = (row.get("bed_query") or "").strip()
        if bq:
            needed.setdefault(("bed", bq), None)
        for sp in row.get("spots") or []:
            sq = (sp.get("query") or "").strip()
            if sq:
                needed.setdefault(("spot", sq), None)

    resolved: dict[str, dict[str, Any]] = {}
    credits: list[dict[str, str]] = []
    for (kind, q) in needed:
        meta = fetch_and_prepare_openverse_asset(q, kind=kind, ff_fn=ff_fn)
        if meta and Path(meta.get("abs_path") or "").is_file():
            resolved[f"{kind}:{q}"] = meta
            credits.append({
                "kind": kind,
                "query": q,
                "title": str(meta.get("title") or ""),
                "creator": str(meta.get("creator") or ""),
                "license": str(meta.get("license") or ""),
                "source": str(meta.get("source") or ""),
                "source_url": str(meta.get("source_url") or ""),
            })
    return resolved, credits


def _compile_bgm_segments(
    chosen: dict[str, Any],
    plan: dict,
    scene_durations: list[float],
    by_id: dict[str, dict[str, Any]],
    ov_resolved: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert intensity BGM arcs into contiguous timeline segments."""
    arcs = chosen.get("bgm_arcs") or []
    scenes = plan.get("scenes") or []
    if not arcs:
        total_d = sum(max(0.0, float(d)) for d in scene_durations)
        p = chosen.get("bgm_path")
        if total_d > 0 and p:
            return [{
                "start_sec": 0.0,
                "end_sec": round(total_d, 4),
                "path": p,
                "gain_db": float(chosen.get("bgm_gain_db", -19.0)),
                "intensity": "mid",
                "query": "",
                "source_id": chosen.get("bgm_id"),
            }]
        return []

    sc_times: dict[int, tuple[float, float]] = {}
    cursor = 0.0
    for idx, sc in enumerate(scenes):
        d = max(0.0, float(scene_durations[idx]))
        sc_times[sc.get("scene", idx + 1)] = (cursor, cursor + d)
        cursor += d

    compiled: list[dict[str, Any]] = []
    for arc in arcs:
        sc_nums = [n for n in (arc.get("scenes") or []) if n in sc_times]
        if not sc_nums:
            continue
        start_s = min(sc_times[n][0] for n in sc_nums)
        end_s = max(sc_times[n][1] for n in sc_nums)
        if end_s - start_s < 0.15:
            continue
        q = (arc.get("query") or "").strip()
        ov_hit = ov_resolved.get(f"bgm:{q}") if q else None
        fb_id = arc.get("fallback_id") or chosen.get("bgm_id")
        fb_item = by_id.get(fb_id or "")
        path = (ov_hit or {}).get("abs_path") or (fb_item or {}).get("abs_path") or chosen.get("bgm_path")
        if not path:
            continue
        intensity = str(arc.get("intensity") or "mid").lower()
        gain = INTENSITY_GAIN_DB.get(intensity, float(chosen.get("bgm_gain_db", -18.5)))
        if compiled and compiled[-1]["path"] == path and compiled[-1]["intensity"] == intensity and abs(compiled[-1]["end_sec"] - start_s) < 0.05:
            compiled[-1]["end_sec"] = round(end_s, 4)
            compiled[-1]["scenes"].extend(sc_nums)
        else:
            compiled.append({
                "start_sec": round(start_s, 4),
                "end_sec": round(end_s, 4),
                "path": path,
                "gain_db": round(gain, 2),
                "intensity": intensity,
                "query": q,
                "source_id": (ov_hit or {}).get("id") or fb_id,
                "title": (ov_hit or {}).get("title") or fb_id,
                "scenes": sc_nums,
            })
    return compiled


def design_soundtrack(
    plan: dict,
    *,
    scene_durations: list[float],
    allow_live_llm: bool = True,
    allow_openverse: bool | None = None,
    llm_fn: Callable[..., dict] | None = None,
    cfg: dict | None = None,
    catalog: dict[str, list[dict[str, Any]]] | None = None,
    sfx_gain_db: float | None = None,
    ff_fn: Any = None,
) -> dict[str, Any]:
    """Compute timeline-aligned dynamic BGM, situational Openverse ambient beds, and spot SFX."""
    cat = catalog or load_catalog()
    fallback = _heuristic_audio_design(plan, scene_durations, cat, cfg)
    has_creds = llm_fn is not None
    if not has_creds and allow_live_llm:
        from runtime.settings import credentials

        has_creds = bool((credentials().get("NVIDIA_API_KEY") or "").strip())

    chosen = fallback
    if allow_live_llm and has_creds and _has_narrative_context(plan):
        try:
            raw_llm = _call_llm_audio_director(plan, scene_durations, cat, llm_fn)
            if isinstance(raw_llm, dict) and raw_llm.get("scenes"):
                chosen = _merge_llm_design(raw_llm, fallback, plan, cat, cfg)
        except Exception:
            chosen = fallback

    use_openverse = (bool(allow_live_llm and llm_fn is None and _has_narrative_context(plan)) if allow_openverse is None else bool(allow_openverse))
    ov_resolved: dict[str, dict[str, Any]] = {}
    credits: list[dict[str, str]] = []
    if use_openverse:
        try:
            ov_resolved, credits = _resolve_openverse_cues(chosen, ff_fn=ff_fn)
        except Exception:
            ov_resolved, credits = {}, []

    active_sfx_db = resolve_sfx_gain_db(sfx_gain_db, cfg)
    by_id = _index_catalog(cat)
    bgm_segments = _compile_bgm_segments(chosen, plan, scene_durations, by_id, ov_resolved)
    bed_spans = _compile_bed_spans(chosen["scenes"], scene_durations, by_id, plan, ov_resolved, active_sfx_db)
    spot_events = _compile_spot_events(chosen["scenes"], scene_durations, by_id, ov_resolved, active_sfx_db)
    chosen["sfx_gain_db"] = active_sfx_db
    chosen["openverse_enabled"] = use_openverse
    chosen["openverse_credits"] = credits
    chosen["bgm_segments"] = bgm_segments
    chosen["bed_spans"] = bed_spans
    chosen["spot_events"] = spot_events
    return chosen


def _compile_bed_spans(
    scene_entries: list[dict[str, Any]],
    scene_durations: list[float],
    by_id: dict[str, dict[str, Any]],
    plan: dict,
    ov_resolved: dict[str, dict[str, Any]],
    sfx_gain_db: float,
) -> list[dict[str, Any]]:
    """Group consecutive scenes sharing the same ambient bed into seamless runs."""
    spans: list[dict[str, Any]] = []
    scenes = plan.get("scenes") or []
    t = 0.0
    for idx, entry in enumerate(scene_entries):
        dur = max(0.0, float(scene_durations[idx]))
        bq = (entry.get("bed_query") or "").strip()
        ov_hit = ov_resolved.get(f"bed:{bq}") if bq else None
        bed_id = entry.get("bed_id")
        item = ov_hit or by_id.get(bed_id or "")
        if item and Path(item.get("abs_path") or "").is_file():
            key_id = (ov_hit or {}).get("id") or bed_id or bq
            native_duck = -6.0 if (idx < len(scenes) and scenes[idx].get("audio_mode") == "native") else 0.0
            gain = round(sfx_gain_db + native_duck, 2)
            if spans and spans[-1]["bed_id"] == key_id and abs(spans[-1]["end_sec"] - t) < 0.02:
                spans[-1]["end_sec"] = round(t + dur, 4)
                spans[-1]["scenes"].append(entry["scene"])
            else:
                spans.append({
                    "bed_id": key_id,
                    "query": bq or bed_id,
                    "title": item.get("title") or key_id,
                    "path": item["abs_path"],
                    "start_sec": round(t, 4),
                    "end_sec": round(t + dur, 4),
                    "gain_db": gain,
                    "scenes": [entry["scene"]],
                })
        t += dur
    return [sp for sp in spans if (sp["end_sec"] - sp["start_sec"]) >= 0.45]


def _compile_spot_events(
    scene_entries: list[dict[str, Any]],
    scene_durations: list[float],
    by_id: dict[str, dict[str, Any]],
    ov_resolved: dict[str, dict[str, Any]],
    sfx_gain_db: float,
) -> list[dict[str, Any]]:
    """Convert scene-relative spot tags/queries into collision-free timeline offsets at sfx_gain_db."""
    total_dur = sum(max(0.0, float(d)) for d in scene_durations)
    events: list[dict[str, Any]] = []
    last_start = -MIN_SPOT_SPACING_SEC
    t = 0.0
    for idx, entry in enumerate(scene_entries):
        dur = max(0.0, float(scene_durations[idx]))
        if dur >= 0.75:
            for sp in entry.get("spots") or []:
                sq = (sp.get("query") or "").strip()
                ov_hit = ov_resolved.get(f"spot:{sq}") if sq else None
                sid = sp.get("id")
                item = ov_hit or by_id.get(sid or "")
                if not item or not Path(item.get("abs_path") or "").is_file():
                    continue
                sfx_dur = float(item.get("duration_seconds") or 2.0)
                at = str(sp.get("at") or "start").lower()
                if at == "pre_next":
                    offset = max(t, (t + dur) - min(sfx_dur, max(1.2, dur * 0.85)))
                else:
                    frac = _AT_FRACTIONS.get(at, 0.04)
                    offset = t + min(max(0.05, dur * frac), max(0.05, dur - 0.55))
                if offset - last_start < MIN_SPOT_SPACING_SEC or offset >= max(0.2, total_dur - 0.35):
                    continue
                avail = total_dur - offset
                if sfx_dur > avail * 1.4 and avail < 0.8:
                    continue
                events.append({
                    "id": (ov_hit or {}).get("id") or sid or sq,
                    "query": sq or sid,
                    "title": item.get("title") or sid or sq,
                    "scene": entry["scene"],
                    "path": item["abs_path"],
                    "offset_sec": round(offset, 3),
                    "clip_dur": round(min(sfx_dur, avail), 3),
                    "gain_db": round(sfx_gain_db, 2),
                })
                last_start = offset
        t += dur
    return events


def mix_story_soundtrack(
    ff_fn: Callable[[list[Any]], Any],
    voice_wav: Path,
    out_wav: Path,
    design: dict[str, Any],
    *,
    story_duration: float,
    add_music: bool = True,
    add_sfx: bool = True,
) -> dict[str, Any]:
    """Render 3-layer dynamic-intensity BGM + Openverse ambient beds + spot SFX mix beneath narration."""
    total_samples = max(1, round(float(story_duration) * 48000))
    raw_segments = [seg for seg in (design.get("bgm_segments") or []) if Path(seg.get("path") or "").is_file()] if add_music else []
    if not raw_segments and add_music:
        raw_bgm = design.get("bgm_path")
        if raw_bgm and Path(raw_bgm).is_file() and story_duration > 0:
            raw_segments = [{
                "start_sec": 0.0,
                "end_sec": story_duration,
                "path": raw_bgm,
                "gain_db": float(design.get("bgm_gain_db", -19.0)),
                "intensity": "mid",
            }]
    bed_spans = [sp for sp in (design.get("bed_spans") or []) if Path(sp.get("path") or "").is_file()] if add_sfx else []
    spot_events = [ev for ev in (design.get("spot_events") or []) if Path(ev.get("path") or "").is_file()] if add_sfx else []

    if not raw_segments and not bed_spans and not spot_events:
        ff_fn([
            "-v", "error", "-i", str(voice_wav),
            "-af", f"aresample=48000,aformat=channel_layouts=stereo,apad,atrim=end_sample={total_samples}",
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(out_wav),
        ])
        return {"applied": False, "music": False, "beds": 0, "spots": 0, "sfx_gain_db": design.get("sfx_gain_db", DEFAULT_SFX_GAIN_DB)}

    inputs: list[Any] = ["-i", str(voice_wav)]
    input_count = 1
    filters: list[str] = []
    sc_branches = 1 + int(bool(raw_segments)) + int(bool(bed_spans)) + int(bool(spot_events))
    sc_labels = [f"[vo{i}]" for i in range(sc_branches)]
    filters.append(
        f"[0:a]aresample=48000,aformat=channel_layouts=stereo,apad,atrim=end_sample={total_samples},asetpts=PTS-STARTPTS,"
        f"asplit={sc_branches}" + "".join(sc_labels)
    )
    sc_idx = 1
    mix_labels = ["[vo0]"]

    if raw_segments:
        bgm_labels: list[str] = []
        has_intense = any(str(s.get("intensity") or "").lower() in ("high", "intense", "climax") for s in raw_segments)
        for idx, seg in enumerate(raw_segments):
            in_idx = input_count
            input_count += 1
            ov_head = 0.55 if idx > 0 else 0.0
            ov_tail = 0.55 if (idx + 1) < len(raw_segments) else 0.0
            s_start = max(0.0, float(seg["start_sec"]) - ov_head)
            s_end = min(story_duration, float(seg["end_sec"]) + ov_tail)
            seg_dur = max(0.15, s_end - s_start)
            seg_samples = max(1, round(seg_dur * 48000))
            delay_ms = max(0, round(s_start * 1000))
            fi = min(1.10 if idx > 0 else 0.55, seg_dur * 0.35)
            fo = min(1.10 if (idx + 1) < len(raw_segments) else 1.40, seg_dur * 0.35)
            fst = max(0.0, seg_dur - fo)
            inputs.extend(["-stream_loop", "-1", "-i", seg["path"]])
            lbl = f"[bgm_{idx}]"
            filters.append(
                f"[{in_idx}:a]aresample=48000,aformat=channel_layouts=stereo,atrim=end_sample={seg_samples},asetpts=PTS-STARTPTS,"
                f"volume={float(seg['gain_db']):.2f}dB,afade=t=in:st=0:d={fi:.3f},afade=t=out:st={fst:.3f}:d={fo:.3f},"
                f"adelay={delay_ms}|{delay_ms},apad,atrim=end_sample={total_samples}{lbl}"
            )
            bgm_labels.append(lbl)
        if len(bgm_labels) == 1:
            filters.append(f"{bgm_labels[0]}anull[bgm_raw]")
        else:
            filters.append("".join(bgm_labels) + f"amix=inputs={len(bgm_labels)}:duration=longest:dropout_transition=0:normalize=0[bgm_raw]")
        bgm_ratio = 3.8 if has_intense else 5.2
        filters.append(
            f"[bgm_raw]{sc_labels[sc_idx]}sidechaincompress=threshold=0.020:ratio={bgm_ratio:.1f}:attack=35:release=380:makeup=1[bgm_duck]"
        )
        sc_idx += 1
        mix_labels.append("[bgm_duck]")

    if bed_spans:
        bed_labels: list[str] = []
        for idx, sp in enumerate(bed_spans):
            in_idx = input_count
            input_count += 1
            span_dur = max(0.2, float(sp["end_sec"]) - float(sp["start_sec"]))
            span_samples = max(1, round(span_dur * 48000))
            delay_ms = max(0, round(float(sp["start_sec"]) * 1000))
            fi = min(0.55, span_dur * 0.25)
            fo = min(0.65, span_dur * 0.30)
            fst = max(0.0, span_dur - fo)
            inputs.extend(["-stream_loop", "-1", "-i", sp["path"]])
            lbl = f"[bed_{idx}]"
            filters.append(
                f"[{in_idx}:a]aresample=48000,aformat=channel_layouts=stereo,atrim=end_sample={span_samples},asetpts=PTS-STARTPTS,"
                f"volume={float(sp['gain_db']):.2f}dB,afade=t=in:st=0:d={fi:.3f},afade=t=out:st={fst:.3f}:d={fo:.3f},"
                f"adelay={delay_ms}|{delay_ms},apad,atrim=end_sample={total_samples}{lbl}"
            )
            bed_labels.append(lbl)
        if bed_labels:
            if len(bed_labels) == 1:
                filters.append(f"{bed_labels[0]}anull[beds_sum]")
            else:
                filters.append("".join(bed_labels) + f"amix=inputs={len(bed_labels)}:duration=longest:dropout_transition=0:normalize=0[beds_sum]")
            filters.append(
                f"[beds_sum]{sc_labels[sc_idx]}sidechaincompress=threshold=0.025:ratio=2.8:attack=35:release=320:makeup=1[beds_duck]"
            )
            sc_idx += 1
            mix_labels.append("[beds_duck]")

    if spot_events:
        spot_labels: list[str] = []
        for idx, ev in enumerate(spot_events):
            in_idx = input_count
            input_count += 1
            clip_dur = max(0.2, float(ev["clip_dur"]))
            clip_samples = max(1, round(clip_dur * 48000))
            delay_ms = max(0, round(float(ev["offset_sec"]) * 1000))
            fo = min(0.28, clip_dur * 0.25)
            fst = max(0.0, clip_dur - fo)
            inputs.extend(["-i", ev["path"]])
            lbl = f"[spot_{idx}]"
            filters.append(
                f"[{in_idx}:a]aresample=48000,aformat=channel_layouts=stereo,atrim=end_sample={clip_samples},asetpts=PTS-STARTPTS,"
                f"volume={float(ev['gain_db']):.2f}dB,afade=t=out:st={fst:.3f}:d={fo:.3f},"
                f"adelay={delay_ms}|{delay_ms},apad,atrim=end_sample={total_samples}{lbl}"
            )
            spot_labels.append(lbl)
        if spot_labels:
            if len(spot_labels) == 1:
                filters.append(f"{spot_labels[0]}anull[spots_sum]")
            else:
                filters.append("".join(spot_labels) + f"amix=inputs={len(spot_labels)}:duration=longest:dropout_transition=0:normalize=0[spots_sum]")
            filters.append(
                f"[spots_sum]{sc_labels[sc_idx]}sidechaincompress=threshold=0.045:ratio=2.0:attack=20:release=220:makeup=1[spots_duck]"
            )
            sc_idx += 1
            mix_labels.append("[spots_duck]")

    filters.append(
        "".join(mix_labels)
        + f"amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0:normalize=0,"
        + f"alimiter=limit=0.95,atrim=end_sample={total_samples},asetpts=PTS-STARTPTS[out]"
    )
    ff_fn([
        "-v", "error",
        *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "[out]",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(out_wav),
    ])
    return {
        "applied": len(mix_labels) > 1,
        "music": bool(raw_segments),
        "bgm_id": design.get("bgm_id") if raw_segments else None,
        "bgm_segments": len(raw_segments),
        "beds": len(bed_spans),
        "spots": len(spot_events),
        "sfx_gain_db": design.get("sfx_gain_db", DEFAULT_SFX_GAIN_DB),
        "openverse_credits": len(design.get("openverse_credits") or []),
    }
