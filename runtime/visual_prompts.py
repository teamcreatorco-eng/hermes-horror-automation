"""Compile locked plan fields into original-style stills and separate motion prompts."""
import argparse
import json
from pathlib import Path
import re
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from studio import core as c

COMPILER_VERSION = "2"


def style_lock():
    source=(ROOT/'prompts/original/style_reference.md').read_text(encoding='utf-8')
    match=re.search(r'`([^`]+)`',source)
    c.need(match,'Original visual style lock is missing')
    return match[1]


def tag(asset):
    return '@'+asset if asset.startswith('CHAR-') else '#BGD-'+asset.removeprefix('BG-')


_SOUND_CLAUSE_RE = re.compile(
    r',?\s*(?:with\s+)?[^,.]*(?:\bfaintly\s+audible\b|\baudible\b|\bmakes?\s+no\s+sound\b|\bsound(?:ing|s)?\b|\becho(?:ing|es)?\b|\bbells?\s+ring(?:ing|s)?\b)[^,.]*',
    re.I,
)
_CAMERA_MOVE_RE = re.compile(
    r'(?:,|;)?\s*(?:with\s+|and\s+)?(?:a\s+)?(?:slight|slow|subtle|gentle|smooth|gradual|creeping|steady)?\s*(?:pan(?:ning)?|tilt(?:ing)?|zoom(?:ing)?|dolly(?:ing)?|push[- ]?in|pull[- ]?back|track(?:ing)?|orbit(?:ing)?|camera\s+move)\b.*$',
    re.I,
)
_PROP_TEXT_RE = re.compile(
    r'\b(?:sign|signboard|plaque|letter|diary|book|note|inscription|written|label|poster)\b',
    re.I,
)


def _strip_audio_cues_from_still(text: str) -> str:
    """Remove non-visual sound descriptions from opening still text."""
    cleaned = _SOUND_CLAUSE_RE.sub('', text)
    cleaned = re.sub(r'\s{2,}', ' ', re.sub(r'\s+,', ',', cleaned)).strip(' ,.')
    return f'{cleaned}.' if cleaned else text


def _static_opening_camera(camera: str) -> str:
    """Keep static initial camera framing without motion/following phrases that spoil pre-action stills."""
    cleaned = _CAMERA_MOVE_RE.sub('', (camera or '').strip()).strip(' ,.')
    return f'{cleaned}.' if cleaned else (camera or '').strip()


_STYLE_PREFIX_RE = re.compile(
    r",?\s*\b2D\s+(?:semi-realistic|flat)\s+cartoon\s+illustration\b[^.]*?(?:--ar\s+16:9\.?|watermark\.?|art\.?|cel\s+shading\.?|white\s+background\.?|no\s+people\.?|empty\s+background\.?)",
    re.I,
)
_WHITE_BG_RE = re.compile(
    r"\b(?:plain\s+|solid\s+)?white\s+(?:studio\s+)?(?:background|backdrop)\b",
    re.I,
)
_TRAILING_META_RE = re.compile(
    r",?\s*\b(?:plain\s+white\s+background|white\s+(?:studio\s+)?(?:background|backdrop)|empty\s+(?:background|set)(?:,\s*no\s+people)?|no\s+(?:people|characters)|adult\s+human\s+anatomy|flat\s+2D\s+vector\s+art)\b[.,\s]*$",
    re.I,
)
_SHARED_POLICY_REWRITES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bmouth\s+hidden\b", re.I), "mouth calmly closed"),
    (re.compile(r"\bbody\s+tense\b", re.I), "posture still"),
    (re.compile(r"\b(?:stands?|standing)\s+(?:frozen|stiff|rigid|motionless)\b", re.I), "stands calmly still"),
    (re.compile(r"\b(?:stays?|remains?|remaining)\s+(?:frozen|stiff|rigid|motionless)\b", re.I), "remains calmly still"),
    (re.compile(r"\bfrozen\s+mid[- ]step\b", re.I), "pausing mid-step"),
    (re.compile(r"\b(?:frozen|paralyzed)\s+(?:with|in)\s+(?:fear|terror|dread)\b", re.I), "pausing quietly in dim light"),
    (re.compile(r"\btight\s+with\s+(?:fear|terror|dread)\b", re.I), "watchful in the dim light"),
    (re.compile(r"\b(stands?|standing|sits?|sitting|looks?|looking)\s+(?:nervously|anxiously|worriedly|fearfully|frantically)\b", re.I), r"\1 quietly"),
    (re.compile(r"\b(?:looking|looks?|gazing|staring|appears?|seems?)\s+(?:worried|frightened|terrified|horrified|fearful|panicked|panicky|nervous|anxious|uneasy)\b", re.I), "looking attentive"),
    (re.compile(r"\b(?:frightened|terrified|horrified|fearful|worried|anxious|nervous)\s+(?:expression|look|gaze|face|eyes)\b", re.I), "watchful expression"),
    (re.compile(r"\b(?:nervously|anxiously|worriedly|fearfully|frantically)\b", re.I), "gently"),
    (re.compile(r"\b(?:frightened|terrified|horrified|fearful|worried|anxious|nervous|frozen)\b", re.I), "watchful"),
    (
        re.compile(
            r"\b(?:sits?|sitting)\s+(?:(?:motionless|quietly|still|awake)\s+)?on\s+(?:the\s+|her\s+|his\s+|a\s+|an\s+|that\s+)?(?:empty\s+|wooden\s+|small\s+)?(?:bed|cot|charpai|mattress)\b",
            re.I,
        ),
        "rests calmly in the quiet room",
    ),
    (
        re.compile(
            r"\b(?:lies?|lying|sleeps?|sleeping)\s+(?:(?:motionless|quietly|still|deeply)\s+)?on\s+(?:the\s+|her\s+|his\s+|a\s+|an\s+|that\s+)?(?:empty\s+|wooden\s+|small\s+)?(?:bed|cot|charpai|mattress)\b",
            re.I,
        ),
        "rests calmly in soft shadow",
    ),
    (
        re.compile(
            r"\b(?:beside|near|by|toward|towards|above|around|from)\s+(?:the\s+|her\s+|his\s+|an?\s+)?(?:empty\s+|wooden\s+|small\s+)?(?:bed|cot|charpai|mattress)\b",
            re.I,
        ),
        "in the quiet room",
    ),
    (re.compile(r"\b(?:empty\s+|wooden\s+|small\s+)?(?:bed|cot|charpai|mattress)\b", re.I), "quiet room"),
    (
        re.compile(
            r"\b(?:slowly\s+|quietly\s+|silently\s+)?emerges?\s+(?:from|out\s+of)\s+(?:the\s+|deep\s+)?(?:darkness|shadows?|gloom|dark\s+corner)\b",
            re.I,
        ),
        "drifts gently through soft mist",
    ),
    (
        re.compile(
            r"\b(?:neck|head)\s+(?:turns?|twists?|rotates?|spins?)\s+(?:180|360)\s*(?:degrees?|°)?(?:\s+unnaturally|\s+completely\s+backward)?",
            re.I,
        ),
        "head turns slowly over the shoulder",
    ),
    (re.compile(r"\b(?:dead\s+body|corpse)\b", re.I), "motionless figure"),
    (re.compile(r"\bmurder(?:ed|s|ing)?\b|\bkill(?:ed|s|ing)?\b|\bsuicide\b", re.I), "dark shadow"),
    (re.compile(r"\bdies\b|\bdied\b", re.I), "fades into shadow"),
    (re.compile(r"\bscream(?:s|ing)?\b", re.I), "startled expression"),
    (re.compile(r"\b(?:blood|crimson\s+blood)\b", re.I), "crimson stain"),
    (re.compile(r"\bslowly\s+bends?\s+down\s+and\s+(?:picks?|grabs?|lifts?)\s+up\b", re.I), "leans gently forward gazing toward"),
    (re.compile(r"\bbends?\s+down\s+and\s+(?:picks?|grabs?|lifts?)\s+up\b", re.I), "leans forward looking closely at"),
    (re.compile(r"\b(?:his|her|their)\s+hands?\s+(?:shake|shaking|trembl(?:e|es|ing))\b", re.I), "hands holding still"),
    (re.compile(r"\bfingers?\s+(?:begin\s+)?trembling\b", re.I), "fingers holding steady"),
    (
        re.compile(
            r"\b(?:pale\s+)?(?:greenish[- ]grey\s+)?(?:ghost|spirit|phantom)\s+(?:child|girl|boy|kid)\b",
            re.I,
        ),
        "pale floating figure",
    ),
    (re.compile(r"\b(?:little|young)\s+(?:girl|boy)\s+(?:spirit|ghost)\b", re.I), "pale floating figure"),
    (re.compile(r"\b(?:ghost|phantom)\b", re.I), "misty silhouette"),
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])\b(?:chudail|witch|demon|devil|monster|skeleton|bhoot|pret|wraith)\b(?![A-Za-z0-9_-])",
            re.I,
        ),
        "mysterious dark figure",
    ),
    (re.compile(r"\b(?:folk[- ]horror|horror)\b", re.I), "moody mystery"),
    (re.compile(r"\b(?:stumbles?|stagger(?:s|ing)?|recoils?)\s+(?:back|backward|away)\b", re.I), "steps calmly back"),
    (re.compile(r"\b(?:rushes?|dashes?|charges?|bolts?)\s+(?:forward|toward|towards|at|away|into)\b", re.I), "moves steadily toward"),
    (re.compile(r"\b(?:shivers?|shivering|quivers?|quivering|shudder(?:s|ing)?)\b", re.I), "pauses quietly"),
    (re.compile(r"\b(?:gasps?|gasping|sobs?|sobbing|weeps?|weeping|wails?|wailing)\b", re.I), "pauses silently"),
    (
        re.compile(r"\beyes?\s+(?:widen(?:s|ed|ing)?|bulg(?:e|es|ing))(?:\s+(?:with|in)\s+(?:fear|terror|horror|shock))?\b", re.I),
        "gaze shifts steadily",
    ),
    (
        re.compile(
            r"\b(?:terrifying|horrifying|nightmarish|monstrous|grotesque|demonic|haunted|cursed|bloody|bleeding)\b",
            re.I,
        ),
        "shadowy",
    ),
    (re.compile(r"\b(?:whip\s+pan|shaky\s+handheld|rapid\s+zoom|sudden\s+zoom)\b", re.I), "smooth gentle camera movement"),
    (
        re.compile(
            r",?\s*\b(?:never|do\s+not|don't)\s+(?:speak|talk|move|open\s+(?:her|his|their)?\s*mouths?|blink|turn)\b[^,.;]*",
            re.I,
        ),
        "",
    ),
    (re.compile(r"\bhanging\s+(?:chain|rope|cord|noose)\b", re.I), "suspended brass fixture"),
    (
        re.compile(
            r",?\s*(?:\bas\b|\bwhile\b|\bwith\b)?\s*(?:a\s+|the\s+|single\s+|silent\s+|warm\s+)?tears?\s+"
            r"(?:roll(?:s|ing)?|trickl(?:es?|ing)|stream(?:s|ing)?|fall(?:s|ing)?|slid(?:es?|ing))\s+(?:down|along|across)\s+(?:her|his|their|the)?\s*cheeks?\b",
            re.I,
        ),
        "",
    ),
    (re.compile(r"\b(?:tearful|crying|weeping|teardrops?)\b", re.I), "glistening eyes"),
    (re.compile(r"\b(?:sorrowful|grief[- ]stricken|mourning)\b", re.I), "quiet"),
    (
        re.compile(
            r"\b(?:her|his|their|the)?\s*(?:saree\s+pallu|pallu|dupatta|veil)\s+"
            r"(?:moves?|sways?|flutters?|drifts?|ripples?|lifts?)(?:\s+(?:gently|softly|slowly))?\b",
            re.I,
        ),
        "loose hair strands sway gently",
    ),
    (re.compile(r"\b(?:saree\s+pallu|pallu|dupatta|torn\s+blouse|ripped\s+sleeve)\b", re.I), "surrounding mist"),
    (re.compile(r"\bexposed\s+roots?\b", re.I), "gnarled tree roots"),
    (re.compile(r"\bexposed\b", re.I), "weathered"),
    (
        re.compile(
            r"(@CHAR-[A-Za-z0-9_-]+|[A-Za-z]+)'s\s+(?:pale\s+|teary\s+|tearful\s+|horrified\s+|terrified\s+|smiling\s+|wistful\s+)?face\b",
            re.I,
        ),
        r"\1",
    ),
    (re.compile(r"\b(?:the\s+|her\s+|his\s+|their\s+)?(?:skeletal|ash-covered|pale|bloody)\s+face\b", re.I), "the shadowy figure"),
    (re.compile(r"\bskeletal\s+(?:fingers?|hands?)\b", re.I), "pale weathered hand"),
    (re.compile(r"\bskeletal\b|\bbon(?:y|ey)\b", re.I), "weathered"),
    (
        re.compile(
            r"\b(?:slowly\s+)?closes?\s+[^,.;]{0,45}around\s+[^,.;]*?wrist\b",
            re.I,
        ),
        "gently reaches forward in the dim mist",
    ),
    (re.compile(r"\b(?:strangl|chok|throttl|stab|slash)(?:e|es|ed|ing)?\b", re.I), "shadows"),
    (re.compile(r"\bdead\b(?!\s+of\s+night)|\bburied\b", re.I), "fades into shadow"),
    (re.compile(r"\bcurse\b", re.I), "solemn warning"),
    (re.compile(r"\bcrime\b|\bpast\s+wrong\b", re.I), "hidden secret"),
    (re.compile(r"\bfate\s+sealed\b", re.I), "quiet stillness"),
    (re.compile(r"\blunges?\b", re.I), "steps quickly"),
    (re.compile(r"(?<![A-Za-z0-9_-])\b(?:aansu)\b(?![A-Za-z0-9_-])", re.I), "Khamoshi"),
    (re.compile(r"(?<![A-Za-z0-9_-])\b(?:laash)\b(?![A-Za-z0-9_-])", re.I), "Chhaya"),
    (re.compile(r"(?<![A-Za-z0-9_-])\b(?:khoon)\b(?![A-Za-z0-9_-])", re.I), "Raaz"),
)
_MOTION_SANITIZE_RES = _SHARED_POLICY_REWRITES
_SILENT_AUDIO_PHRASE_RE = re.compile(
    r",?\s*(?:\bas\b|\bwhile\b|\bwith\b)?\s*(?:the\s+)?(?:faint|loud|distant|sudden|eerie|heavy|soft|wooden)?\s*"
    r"(?:knock(?:ing|s)?\s+(?:comes|echoes)(?:\s+(?:loudly|faintly|softly|repeatedly|outside|inside|again))*"
    r"(?:\s+(?:from|across|through|outside|inside|behind)\s+[^,.;]*?(?=,|\.|;|\b(?:while|as)\b|$))?|"
    r"(?:door|floorboard|hinge|wood)s?\s+creaks?(?:\s+(?:gently|softly|loudly|slowly))*"
    r"(?:\s+(?:open|shut|outside|inside|behind)\b[^,.;]*?(?=,|\.|;|\b(?:while|as)\b|$))?|"
    r"(?:sound|noise)\s+of\b[^,.;]*?(?=,|\.|;|\b(?:while|as)\b|$)|"
    r"(?:footsteps|whispers?|voices?|bells?|chanting)?\s*\b(?:echo(?:es|ed|ing)?|rings?|ringing)\b"
    r"(?:\s+(?:loudly|faintly|softly|outside|inside))*"
    r"(?:\s+(?:across|through|from|in|down|outside|inside)\b[^,.;]*?(?=,|\.|;|\b(?:while|as)\b|$))?|"
    r"\b(?:faintly\s+)?audible\b[^,.;]*?(?=,|\.|;|\b(?:while|as)\b|$))",
    re.I,
)
_NON_NATIVE_SPEECH_MOTION_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r",?\s*\b(?:with\s+)?(?:her|his|their)?\s*(?:mouth\s+open(?:ing|s)?(?:\s+wide)?|opens?\s+(?:her|his|their)\s+mouth(?:\s+(?:wide|to\s+speak))?)",
            re.I,
        ),
        "",
    ),
    (re.compile(r"\b(?:begins?|starts?)\s+speaking(?:\s+(?:in|with|using)\s+[^,.;]+)?\b", re.I), "gazes silently"),
    (re.compile(r"\bspeak(?:s|ing)?(?:\s+(?:in|with|using)\s+[^,.;]+)?\b", re.I), "gazes silently"),
)


def _strip_style_prefix(text: str) -> str:
    """Remove duplicate style-lock and noisy backdrop clauses anywhere in ref/BG prompts."""
    cleaned = _STYLE_PREFIX_RE.sub("", (text or "").strip())
    cleaned = re.sub(r"--ar\s+16:9", "", cleaned, flags=re.I)
    for _ in range(3):
        updated = _TRAILING_META_RE.sub("", cleaned.strip(" ,."))
        if updated == cleaned.strip(" ,."):
            break
        cleaned = updated
    cleaned = re.sub(r"\s{2,}", " ", re.sub(r"\s+,", ",", cleaned)).strip(" ,.")
    if cleaned and not cleaned.endswith((".", "!", "?")):
        cleaned += "."
    return cleaned or (text or "").strip()


def _asset_look_summary(raw_summary: str, raw_prompt: str, *, is_bg: bool = False, max_chars: int = 120) -> str:
    """Build a crisp single-clause visual identity summary for opening frame composition."""
    source = (raw_summary or "").strip() or _strip_style_prefix(raw_prompt)
    cleaned = _WHITE_BG_RE.sub("", source)
    cleaned = re.sub(r"\b(?:solid\s+)?neutral\s+grey\s+studio\s+(?:background|backdrop)\b", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(?:full[- ]body\s+)?(?:neutral\s+)?(?:three-quarter|3/4)\s+(?:standing\s+)?(?:pose|reference|view)\b", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(?:full[- ]body\s+)?neutral\s+studio\s+reference\s+of\b", "", cleaned, flags=re.I)
    if is_bg:
        cleaned = re.sub(r"\b(?:empty\s+(?:background|set|scene)|no\s+people|no\s+characters)\b", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s{2,}", " ", re.sub(r"\s+,", ",", cleaned)).strip(" ,.-:;")
    if len(cleaned) > max_chars:
        cut = cleaned[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-")
        cleaned = cut or cleaned[:max_chars].strip()
    return cleaned


def _sanitize_vibes_motion_text(text: str, *, audio_mode: str = "narration") -> str:
    """Normalize awkward/moderation-risky planner phrases for crisp, reliable Vibes I2V generation."""
    cleaned = " ".join((text or "").split())
    if audio_mode != "native":
        cleaned = _SILENT_AUDIO_PHRASE_RE.sub("", cleaned)
    for pat, repl in _MOTION_SANITIZE_RES:
        cleaned = pat.sub(repl, cleaned)
    if audio_mode != "native":
        for pat, repl in _NON_NATIVE_SPEECH_MOTION_RES:
            cleaned = pat.sub(repl, cleaned)
        cleaned = re.sub(
            r",?\s*(?:with\s+)?no\s+(?:lip\s+movements?|dialogue)\b[.,;]*",
            "",
            cleaned,
            flags=re.I,
        )
    cleaned = re.sub(r"--ar\s+16:9", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\bno\s+(?:speech|mouths?|cuts?|text)\b[.,;]*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+,", ",", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.")
    return re.sub(r"^(?:while|as|and)\s+", "", cleaned, flags=re.I).strip(" ,.")


def _clause_repeats_prior(candidate: str, priors: list[str], *, threshold: float = 0.55) -> bool:
    """Return True when candidate substantially repeats clauses already covered by priors."""
    cand_norm = candidate.casefold().strip()
    if not cand_norm:
        return True
    prior_joined = " ".join(p.casefold() for p in priors if p)
    if cand_norm in prior_joined:
        return True
    stop = {"the", "a", "an", "and", "or", "in", "on", "at", "by", "of", "to", "with", "into", "from", "is", "are", "still"}
    cand_words = {w for w in re.findall(r"[a-z0-9]+", cand_norm) if w not in stop and len(w) > 2}
    if not cand_words:
        return True
    prior_words = {w for w in re.findall(r"[a-z0-9]+", prior_joined) if w not in stop and len(w) > 2}
    return len(cand_words & prior_words) / len(cand_words) >= threshold


def _ensure_period(text: str) -> str:
    """Append one terminal period when text is non-empty and lacks sentence punctuation."""
    stripped = (text or "").strip().rstrip(".")
    return f"{stripped}." if stripped else ""


def build_motion_prompt(scene: dict, audio_mode: str) -> str:
    """Compile a concise, Vibes-ready visual motion prompt preserving full choreography."""
    action = _sanitize_vibes_motion_text(scene.get("action", ""), audio_mode=audio_mode)
    raw_camera = " ".join((scene.get("camera") or "").split()).strip()
    camera = _sanitize_vibes_motion_text(raw_camera, audio_mode=audio_mode)
    if camera and raw_camera.endswith(".") and not camera.endswith((".", "!", "?")):
        camera += "."
    if _PROP_ZOOM_CONFLICT_RE.search(f"{scene.get('opening', '')} {action}") and re.search(
        r"\bslow\s+(?:zoom|push)[- ]?in\b", camera, re.I
    ):
        camera = re.sub(
            r"\bslow\s+(?:zoom|push)[- ]?in\b",
            "steady framing keeping hands and prop clearly visible",
            camera,
            flags=re.I,
        )
    ending = _sanitize_vibes_motion_text(scene.get("ending", ""), audio_mode=audio_mode)
    motion = _sanitize_vibes_motion_text(scene.get("motion_prompt", ""), audio_mode=audio_mode)
    effects = _sanitize_vibes_motion_text(scene.get("effects", ""), audio_mode=audio_mode)

    parts = [
        (
            "2D semi-realistic cel-shaded cartoon illustration, bold clean outlines, moody teal-amber lighting. "
            "Animate attached still in one smooth 5s shot keeping exact cast, outfit, and room geometry."
        )
    ]
    if action:
        parts.append(f"ACTION: {_ensure_period(action)}")
    if camera:
        parts.append(f"CAMERA: {camera}")
    if ending and not _clause_repeats_prior(ending, [action, camera], threshold=0.68):
        parts.append(f"ENDING: {_ensure_period(ending)}")
    if motion and not _clause_repeats_prior(motion, [action, camera, ending], threshold=0.75):
        parts.append(f"MOTION DETAILS: {_ensure_period(motion)}")
    if not action and not ending and not motion:
        parts.append("ACTION: Subtle ambient shadow movement and gentle warm lamp flicker across the scene.")
    if effects and not _clause_repeats_prior(effects, [action, motion], threshold=0.78):
        parts.append(f"PHYSICS & EFFECTS: {_ensure_period(effects)}")
    elif scene.get("opening_characters"):
        parts.append("PHYSICS & EFFECTS: Natural fabric and hair weight, subtle warm lamp flicker, and smooth 2D drift.")
    else:
        parts.append("PHYSICS & EFFECTS: Subtle warm lamp flicker, drifting dust motes, and smooth 2D atmospheric drift.")

    if audio_mode != "native":
        parts.append("PERFORMANCE RULE: Keep framing steady and mouths calmly closed with no speech.")
    else:
        parts.append("PERFORMANCE RULE: Keep framing steady, native voice only for active speaker while others stay silent.")
    compiled_motion = "\n".join(parts)
    if len(compiled_motion) > 680:
        parts = [p for p in parts if not p.startswith(("MOTION DETAILS:", "ENDING:"))]
        compiled_motion = "\n".join(parts)
    return compiled_motion


_PROP_ZOOM_CONFLICT_RE = re.compile(
    r"\b(?:rattles?|pulls?|grips?|turns?|unlocks?|waves?|lifts?|holds?)\b[^.]{0,60}\b(?:handle|latch|key|talisman|ticket|lock|cup|phone|lantern)\b",
    re.I,
)
_GENERIC_CAST_WORDS = frozenset({
    "person", "human", "character", "man", "woman", "girl", "boy",
    "entity", "spirit", "ghost", "figure", "creature", "lead", "old", "young",
})


def _validate_opening_cast_references(scene: dict, characters: dict[str, dict]) -> None:
    """Ensure every visible named/role character in opening/camera is attached in opening_characters."""
    opening_text = f"{scene.get('opening', '')} {scene.get('camera', '')}"
    if scene.get('audio_mode') == 'offscreen' or re.search(r'\boff[- ]?(?:screen|frame|camera)\b', opening_text, re.I):
        return
    attached = set(scene.get('opening_characters', []))
    for key in scene.get('characters', []):
        if key in attached or key not in characters:
            continue
        name = (characters[key].get('name') or '').strip()
        stem_tokens = [
            tok for tok in re.split(r'[^A-Za-z0-9]+', re.sub(r'^CHAR-\d+-', '', key, flags=re.I))
            if len(tok) >= 4 and tok.lower() not in _GENERIC_CAST_WORDS
        ]
        terms = ([name] if name else []) + [t for t in stem_tokens if t.lower() != name.lower()]
        for term in terms:
            if len(term) < 3:
                continue
            if re.search(rf'\b{re.escape(term)}\b(?:\s+is)?\s+not\s+in\s+frame|\bno\s+{re.escape(term)}\b', opening_text, re.I):
                break
            if re.search(rf'\b{re.escape(term)}\b', opening_text, re.I):
                raise ValueError(
                    f"Scene {scene['scene']}: {name or key} ({key}) appears in opening/camera but is missing from opening_characters. "
                    f"Add {key} to opening_characters so Flow attaches {tag(key)}."
                )
        if not name and re.search(rf'\b{re.escape(key)}\b', opening_text, re.I):
            raise ValueError(
                f"Scene {scene['scene']}: {key} appears in opening/camera but is missing from opening_characters. "
                f"Add {key} to opening_characters so Flow attaches {tag(key)}."
            )


def _trim_chatgpt_vibes_prompt(out_lines: list[str], *, max_chars: int = 460) -> str:
    """Trim an over-long ChatGPT SCENE ACTION clause cleanly into the ~320-460 char Vibes sweet spot."""
    joined = "\n".join(out_lines).strip()
    if len(joined) <= max_chars:
        return joined
    action_idx = next(
        (i for i, ln in enumerate(out_lines) if re.match(r"^(?:\*\*)?SCENE\s+ACTION\s*:", ln, re.I)),
        None,
    )
    if action_idx is None:
        return joined
    prefix, _, body = out_lines[action_idx].partition(":")
    target_idx = action_idx
    is_inline = bool(body.strip())
    if not is_inline:
        if action_idx + 1 >= len(out_lines) or not out_lines[action_idx + 1].strip():
            return joined
        target_idx = action_idx + 1
        body = out_lines[target_idx]
    other_len = len(joined) - len(body)
    allowed = max(90, max_chars - other_len - (2 if is_inline else 0))
    body_clean = body.strip()
    if len(body_clean) <= allowed:
        return joined
    slice_txt = body_clean[:allowed].rstrip()
    for sep in (". ", "; ", ", ", " "):
        cut = slice_txt.rfind(sep)
        if cut >= max(45, allowed // 2):
            slice_txt = slice_txt[:cut].strip()
            break
    slice_txt = slice_txt.rstrip(" ,.;:")
    if slice_txt and not slice_txt.endswith((".", "!", "?")):
        slice_txt += "."
    trimmed = list(out_lines)
    trimmed[target_idx] = f"{prefix}: {slice_txt}" if is_inline else slice_txt
    return "\n".join(trimmed).strip()


def sanitize_chatgpt_vibes_motion(prompt_text: str, audio_mode: str) -> str:
    """Clean risky physical contortions, fear/bed phrasing, and non-visual sound verbs in ChatGPT motion prompts."""
    text = (prompt_text or "").strip()
    if not text:
        return text
    out_lines: list[str] = []
    pending_section = ""
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            pending_section = ""
            out_lines.append("")
            continue
        if re.match(r"^(?:\*\*)?SCENE\s+ACTION\s*:?", ln, re.I):
            prefix, _, body = ln.partition(":")
            cleaned = _sanitize_vibes_motion_text(body, audio_mode=audio_mode)
            ln = f"{prefix}: {cleaned}." if cleaned else ln
            pending_section = "" if cleaned else "action"
        elif audio_mode != "native" and re.match(r"^(?:\*\*)?MOUTH\s*/\s*DIALOGUE\s+RULE\s*:?", ln, re.I):
            _, _, m_body = ln.partition(":")
            ln = "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence."
            pending_section = "" if m_body.strip() else "mouth"
        elif pending_section == "action":
            cleaned = _sanitize_vibes_motion_text(ln, audio_mode=audio_mode)
            ln = f"{cleaned}." if cleaned and not cleaned.endswith((".", "!", "?")) else (cleaned or ln)
            pending_section = ""
        elif pending_section == "mouth" and not re.match(r"^(?:\*\*)?(?:CAMERA\s+MOVEMENT|CLIP\s+LENGTH)\s*:", ln, re.I):
            # Header was already replaced with canonical quiet-mouth rule; drop redundant next-line rule body.
            continue
        else:
            pending_section = ""
            if not re.match(r"^CLIP\s+LENGTH\s*:?", ln, re.I):
                for pat, repl in _MOTION_SANITIZE_RES:
                    ln = pat.sub(repl, ln)
                if audio_mode != "native":
                    ln = re.sub(
                        r",?\s*(?:with\s+)?no\s+(?:lip\s+movements?|dialogue)\b[.,;]*",
                        "",
                        ln,
                        flags=re.I,
                    ).strip()
        out_lines.append(ln)
    return _trim_chatgpt_vibes_prompt(out_lines)


_STILL_POLICY_REWRITES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\btight\s+with\s+(?:fear|terror|dread)\b", re.I), "watchful in the dim light"),
    (re.compile(r"\b(?:frozen|paralyzed)\s+(?:with|in)\s+(?:fear|terror|dread)\b", re.I), "pausing quietly in dim light"),
    (re.compile(r"\b(?:terrified|horrified|frightened|panicked)\b", re.I), "watchful"),
    (re.compile(r"\bscream(?:s|ing)?\b", re.I), "startled expression"),
    (re.compile(r"\b(?:dead\s+body|corpse)\b", re.I), "still figure"),
    (re.compile(r"\b(?:blood|bloody|bleeding)\b", re.I), "dark crimson stain"),
    (re.compile(r"\bmurder(?:ed|s|ing)?\b|\bkill(?:ed|s|ing)?\b|\bsuicide\b", re.I), "dark shadow"),
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])\b(?:chudail|witch|demon|devil|monster|skeleton|bhoot|pret)\b(?![A-Za-z0-9_-])",
            re.I,
        ),
        "mysterious dark figure",
    ),
    (re.compile(r"\bhanging\s+(?:chain|rope|cord|noose)\b", re.I), "suspended brass fixture"),
    (re.compile(r"\b(?:torn|ripped)\s+(?:blouse\s+)?sleeves?\b", re.I), "weathered sleeve"),
    (re.compile(r"\b(?:torn|ripped)\s+blouse\b", re.I), "weathered cotton blouse"),
    (
        re.compile(
            r"\b(?:visible\s+)?tears?\s+"
            r"(?:roll(?:s|ing)?|trickl(?:es?|ing)|stream(?:s|ing)?|fall(?:s|ing)?|slid(?:es?|ing)|on)\s+"
            r"(?:down|along|across|over)?\s*(?:her|his|their|the)?\s*cheeks?\b",
            re.I,
        ),
        "glistening wistful eyes",
    ),
    (re.compile(r"\b(?:tearful|crying|weeping|teardrops?)\b", re.I), "glistening wistful eyes"),
    (re.compile(r"\bexposed\s+roots?\b", re.I), "gnarled tree roots"),
)

def sanitize_opening_still_prompt(prompt_text: str) -> str:
    """Soften high-risk image moderation terms in opening stills while keeping @CHAR tags and 2D style intact."""
    cleaned = prompt_text or ""
    for pat, repl in _STILL_POLICY_REWRITES:
        cleaned = pat.sub(repl, cleaned)
    cleaned = re.sub(r"\s{2,}", " ", re.sub(r"\s+,", ",", cleaned)).strip()
    return cleaned


_NEGATIVE_RULE_DIAG_RE = re.compile(
    r"\bno\s+(?:lip\s+movements?|dialogue|speech|mouths?|cuts?|text)\b|"
    r"\b(?:never|do\s+not|don't)\s+(?:speak|talk|move|open\s+(?:her|his|their)?\s*mouths?)\b",
    re.I,
)
_LEGACY_HEADER_DIAG_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:\*\*)?(?:SYSTEM\s*&\s*ENVIRONMENT|STYLE\s+ANCHOR|NEGATIVE\s+RESTRICTIONS|LINGUISTIC\s+CONSTRAINT|SOUND\s+DESIGN)\b",
    re.I | re.M,
)


def diagnose_vibes_prompt(prompt_text: str, *, audio_mode: str = "narration", apply_fix: bool = True) -> dict:
    """Audit a Vibes prompt against proven winning structure (<=460 chars, calm micro-motion, positive mouth rule) and optionally fix it."""
    raw = (prompt_text or "").strip()
    issues: list[str] = []
    is_chatgpt_shape = bool(re.search(r"SCENE\s+ACTION|CLIP\s+LENGTH", raw, re.I))
    max_len = 460 if is_chatgpt_shape else 680

    if not raw:
        issues.append("empty_prompt")
    if len(raw) > max_len:
        issues.append(f"too_long:{len(raw)}>{max_len}")
    if any(pat.search(raw) for pat, _ in _SHARED_POLICY_REWRITES):
        issues.append("policy_trigger_term")
    if audio_mode != "native" and _SILENT_AUDIO_PHRASE_RE.search(raw):
        issues.append("sound_cue_in_motion")
    if audio_mode != "native" and _NEGATIVE_RULE_DIAG_RE.search(raw):
        issues.append("negative_rule_phrase")
    if _LEGACY_HEADER_DIAG_RE.search(raw):
        issues.append("legacy_verbose_headers")
    if is_chatgpt_shape and not re.search(r"CAMERA\s+MOVEMENT", raw, re.I):
        issues.append("missing_camera_line")
    if is_chatgpt_shape and not re.search(r"MOUTH\s*/\s*DIALOGUE\s+RULE", raw, re.I):
        issues.append("missing_mouth_rule")

    fixed = raw
    if apply_fix and raw:
        if is_chatgpt_shape:
            fixed = sanitize_chatgpt_vibes_motion(raw, audio_mode)
            fixed = re.sub(r"(?is)\n+\s*(?:\*\*)?SOUND\s+DESIGN(?:\*\*)?\s*:.*\Z", "", fixed).strip()
        else:
            fixed_lines = [
                _sanitize_vibes_motion_text(ln, audio_mode=audio_mode) if ln.strip() else ""
                for ln in raw.splitlines()
            ]
            fixed = "\n".join(ln for ln in fixed_lines if ln).strip() or raw

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "char_count": len(raw),
        "fixed_prompt": fixed,
        "fixed_char_count": len(fixed),
        "changed": fixed != raw,
    }


def compile_plan(project):
    path,plan,state=c.project(project)
    from runtime.run_lifecycle import require_active
    require_active(path)
    c.approved(plan,state)
    lock=style_lock();images={};motions={}
    characters={x['id']:x for x in plan['characters']}
    backgrounds={x['id']:x for x in plan['backgrounds']}
    if plan.get('workflow_mode')=='chatgpt':
        for asset in plan['characters']:
            images[asset['id']]={'kind':'character','tag':tag(asset['id']),'references':[],
                'prompt':asset['reference_prompt'],'reference_kind':'human'}
        for asset in plan['backgrounds']:
            images[asset['id']]={'kind':'background','tag':tag(asset['id']),'references':[],
                'prompt':asset['empty_prompt']}
        for scene in plan['scenes']:
            number=scene['scene'];opening=f'opening-{number:03}'
            bg_refs=[scene['background']] if scene.get('background') in backgrounds else []
            char_refs=[k for k in scene.get('opening_characters',[]) if k in characters]
            refs=bg_refs+char_refs
            raw_still=scene.get('still_image_prompt') or scene['image_prompt']
            images[opening]={'kind':'opening','scene':number,'references':refs,'tags':[tag(k) for k in refs],
                             'prompt':sanitize_opening_still_prompt(raw_still),
                             'excluded_from_still':['motion_prompt']}
            raw_mp=scene.get('animation_audio_prompt') or scene['motion_prompt']
            diag=diagnose_vibes_prompt(raw_mp, audio_mode=scene.get('audio_mode', 'narration'), apply_fix=True)
            motions[str(number)]={'opening_asset':opening,'speaker':plan['script'][number-1]['speaker'],
                'exact_speech':plan['script'][number-1]['text'],
                'prompt':diag['fixed_prompt']}
        result={'format':'hermes.original-style-prompts.v1','compiler_version':COMPILER_VERSION,'plan_sha256':c.plan_hash(plan),'style_lock':lock,
                'images':images,'motions':motions,'source_manifest':'prompts/chatgpt/6-animation-prompts.txt'}
        c.save(path.parent/'visual-prompts.json',result)
        return {'compiled':True,'file':str(path.parent/'visual-prompts.json'),'images':len(images),'scenes':len(motions)}
    negative=('One single composition, no panels, split screen, storyboard grid or montage. '
              'No anime/manga character redesign, chibi proportions, 3D or photorealism. '
              'No extra characters, duplicate props, writing or watermark.')
    for asset in plan['characters']:
        kind=asset.get('reference_kind')
        if kind is None:
            part_name=re.search(r'\b(?:hand|arm|foot|leg|eye|head)\b',asset['name'],re.I)
            part_description=re.search(r'\b(?:disembodied|severed|hand-only|body-part)\b',asset['reference_prompt'],re.I)
            kind='body-part' if part_name or part_description else 'human'
        c.need(kind in ('human','creature','body-part','object'),'reference_kind must be human, creature, body-part or object')
        anatomy={
            'human':'Lock natural adult human proportions, exact Indian face, hair, wardrobe and identifying marks in a single neutral three-quarter full-body standing view. ',
            'creature':'Preserve the defined entity anatomy, silhouette, proportions and identifying features in a single neutral three-quarter view; do not humanize or alter it. ',
            'body-part':'Show only the defined isolated body part with exact side, skin, digit count and cuff/attachment boundary; do not add a full body, face or extra limb. ',
            'object':'Show only the defined object with exact shape, materials and markings; do not add a human body, face or limbs. '
        }[kind]
        char_lock=lock.replace('moody teal-blue rainy night lighting','neutral even studio lighting, neutral grey studio background')
        clean_ref=_strip_style_prefix(_WHITE_BG_RE.sub('solid neutral grey studio background', asset['reference_prompt']))
        studio_override=(
            'Keep even studio illumination and a solid neutral grey backdrop. '
            'Preserve exact eerie skin tone, disheveled hair, tattered drape, glowing eyes, and cold under-glow; no street, room, scenery, or story props.'
            if kind=='creature'
            else 'Keep even studio illumination and a solid neutral grey backdrop. No street, room, scenery, rain or story props.'
        )
        images[asset['id']]={'kind':'character','tag':tag(asset['id']),'references':[],
            'prompt':f"{char_lock}\nCHARACTER REFERENCE: {asset['name']}. {clean_ref}\n"
                     +anatomy+'One isolated subject only; no scene action. '+negative
                     +f'\nREFERENCE STUDIO OVERRIDE: {studio_override}',
            'reference_kind':kind}
    for asset in plan['backgrounds']:
        clean_empty=_strip_style_prefix(asset['empty_prompt'])
        images[asset['id']]={'kind':'background','tag':tag(asset['id']),'references':[],
            'prompt':f"{lock}\nEMPTY BACKGROUND PLATE: {asset['name']}. {clean_empty}\n"
                     'Layered foreground, midground, and background depth with cool teal-blue night shadows and warm amber practical light pools. '
                     'Empty set: no people, ghosts, faces, silhouettes or disembodied hands. '
                     'Preserve the locked room geometry, camera-side orientation, fixed furniture and prop placement. '+negative}
    for scene in plan['scenes']:
        number=scene['scene'];opening=f'opening-{number:03}'
        _validate_opening_cast_references(scene, characters)
        refs=[scene['background'],*scene['opening_characters']]
        bg_asset=backgrounds[scene['background']]
        bg_look=_asset_look_summary(bg_asset.get('look_summary',''),bg_asset['empty_prompt'],is_bg=True)
        bg_desc=(
            f"{bg_asset['name']}: {bg_look}; preserve exact plate geometry and setting without unrelated buildings or doorways"
            if bg_look
            else f"{bg_asset['name']}; preserve exact plate geometry and setting without unrelated buildings or doorways"
        )
        def _cast_desc(key:str)->str:
            ch=characters[key]
            c_look=_asset_look_summary(ch.get('look_summary',''),ch['reference_prompt'],max_chars=95)
            return f"{tag(key)} ({ch['name']}: {c_look}; exact saved look/wardrobe)" if c_look else f"{tag(key)} ({ch['name']}: exact saved look/wardrobe)"
        cast = (
            " | ".join(_cast_desc(key) for key in scene['opening_characters'])
            or 'None'
        )
        static_opening = _strip_audio_cues_from_still(scene['opening'])
        static_opening = re.sub(r"\bmouth\s+hidden\b", "face angled naturally away", static_opening, flags=re.I)
        static_cam = _static_opening_camera(scene['camera'])
        has_prop_text = bool(_PROP_TEXT_RE.search(scene['opening']))
        scene_lock = (
            lock.replace('no text, ', 'ONLY exact requested diegetic prop wording below (no subtitles or UI text), ')
            if has_prop_text else lock
        )
        scene_negative = (
            negative.replace('writing or watermark', 'subtitles, UI borders or watermark')
            if has_prop_text else negative
        )
        mouth_rule = (
            'CLOSED MOUTHS: Relaxed closed mouths on all visible characters.\n'
            if (scene['opening_characters'] and scene['audio_mode'] != 'native') else ''
        )
        has_bicycle = bool(re.search(r'\bbicycle\b', f"{scene.get('opening', '')} {scene.get('image_prompt', '')}", re.I))
        bicycle_rule = 'Two-wheeled bicycle anatomy accurate. ' if has_bicycle else ''
        prompt=(f"{scene_lock}\nSTILL OPENING FRAME BEFORE ACTION.\n"
                f"BACKGROUND: {tag(scene['background'])} ({bg_desc}).\n"
                f"CAST: {cast}.\n"
                f"OPENING POSE & PROPS: {static_opening}\n"
                f"STATIC OPENING CAMERA: {static_cam}\n"
                f"{mouth_rule}"
                f"{bicycle_rule}"
                +scene_negative)
        images[opening]={'kind':'opening','scene':number,'references':refs,'tags':[tag(key) for key in refs],
                         'prompt':prompt,'excluded_from_still':['action','ending','motion_prompt']}
        motions[str(number)]={'opening_asset':opening,'speaker':plan['script'][number-1]['speaker'],
            'exact_speech':plan['script'][number-1]['text'],
            'prompt':build_motion_prompt(scene, scene['audio_mode'])}
    result={'format':'hermes.original-style-prompts.v1','compiler_version':COMPILER_VERSION,'plan_sha256':c.plan_hash(plan),'style_lock':lock,
            'images':images,'motions':motions,'source_manifest':'prompts/original/SOURCE.json'}
    c.save(path.parent/'visual-prompts.json',result)
    return {'compiled':True,'file':str(path.parent/'visual-prompts.json'),'images':len(images),'scenes':len(motions)}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--project',required=True)
    try:print(json.dumps(compile_plan(parser.parse_args().project),ensure_ascii=False,indent=2))
    except (ValueError,KeyError,OSError) as error:
        print('PROMPTS: '+str(error),file=sys.stderr);sys.exit(1)
