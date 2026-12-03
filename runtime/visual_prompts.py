"""Compile locked plan fields into original-style stills and separate motion prompts."""
import argparse
import json
from pathlib import Path
import re
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from studio import core as c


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
    r',?\s*(?:with\s+)?(?:a\s+)?(?:slight|slow|subtle|gentle|smooth|gradual)?\s*(?:pan(?:ning)?|tilt(?:ing)?|zoom(?:ing)?|dolly(?:ing)?|push[- ]?in|pull[- ]?back|track(?:ing)?|camera\s+move)\b.*$',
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
    r",?\s*\b2D\s+(?:semi-realistic|flat)\s+cartoon\s+illustration\b[^.]*?(?:--ar\s+16:9\.?|watermark\.?|art\.?)",
    re.I,
)
_MOTION_SANITIZE_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bmouth\s+hidden\b", re.I), "mouth calmly closed"),
    (re.compile(r"\bbody\s+tense\b", re.I), "posture still"),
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
    (re.compile(r"\bblood\b", re.I), "crimson stain"),
)
_SILENT_AUDIO_PHRASE_RE = re.compile(
    r",?\s*(?:\bas\b|\bwhile\b|\bwith\b)?\s*(?:the\s+)?(?:faint|loud|distant|sudden|eerie|heavy|soft)?\s*"
    r"(?:knock(?:ing|s)?\s+(?:comes|echoes)(?:\s+(?:loudly|faintly|softly|repeatedly|outside|inside|again))*"
    r"(?:\s+(?:from|across|through|outside|inside|behind)\s+[^,.;]*?(?=,|\.|;|\b(?:while|as)\b|$))?|"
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
    """Remove duplicate style-lock clauses anywhere in ref/BG prompts so style_lock appears once."""
    cleaned = _STYLE_PREFIX_RE.sub("", (text or "").strip())
    cleaned = re.sub(r"--ar\s+16:9", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s{2,}", " ", re.sub(r"\s+,", ",", cleaned)).strip(" ,.")
    if cleaned and not cleaned.endswith((".", "!", "?")):
        cleaned += "."
    return cleaned or (text or "").strip()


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
    cleaned = re.sub(r"--ar\s+16:9", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\bno\s+(?:speech|mouths?|cuts?|text)\b[.,;]*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+,", ",", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.")
    return re.sub(r"^(?:while|as|and)\s+", "", cleaned, flags=re.I).strip(" ,.")


def _clause_repeats_prior(candidate: str, priors: list[str]) -> bool:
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
    return len(cand_words & prior_words) / len(cand_words) >= 0.72


def build_motion_prompt(scene: dict, audio_mode: str) -> str:
    """Compile a concise, manual-style Vibes.ai animation prompt focused purely on visual motion."""
    action = _sanitize_vibes_motion_text(scene.get("action", ""), audio_mode=audio_mode)
    camera = " ".join((scene.get("camera") or "").split()).strip()
    ending = _sanitize_vibes_motion_text(scene.get("ending", ""), audio_mode=audio_mode)
    motion = _sanitize_vibes_motion_text(scene.get("motion_prompt", ""), audio_mode=audio_mode)

    parts = [
        "2D semi-realistic cartoon illustration, flat 2D cel shading. "
        "Animate the attached starting image in one continuous 5-second shot preserving exact characters, wardrobe, and lighting."
    ]
    if action:
        parts.append(f"ACTION: {action}.")
    if camera:
        parts.append(f"CAMERA: {camera}")
    if ending and not _clause_repeats_prior(ending, [action]):
        parts.append(f"ENDING: {ending}.")
    if motion and not _clause_repeats_prior(motion, [action, ending]):
        parts.append(f"MOTION DETAILS: {motion}.")
    if not action and not ending and not motion:
        parts.append("ACTION: Subtle ambient shadow movement and gentle warm lamp flicker across the scene.")

    if audio_mode != "native":
        parts.append(
            "Keep exact character design, wardrobe, prop count, and lighting steady; "
            "one continuous shot with smooth motion, no cuts, no text or watermarks, and all characters' mouths calmly closed with no speech."
        )
    else:
        parts.append(
            "Keep exact character design, wardrobe, prop count, and lighting steady; "
            "one continuous shot with no cuts, native voice only for the active speaker while others stay silent."
        )
    return "\n".join(parts)


def _validate_opening_cast_references(scene: dict, characters: dict[str, dict]) -> None:
    """Ensure every visible named character in opening/camera is attached in opening_characters."""
    opening_text = f"{scene.get('opening', '')} {scene.get('camera', '')}"
    if scene.get('audio_mode') == 'offscreen' or re.search(r'\boff[- ]?(?:screen|frame|camera)\b', opening_text, re.I):
        return
    attached = set(scene.get('opening_characters', []))
    for key in scene.get('characters', []):
        if key in attached or key not in characters:
            continue
        name = (characters[key].get('name') or '').strip()
        if name and re.search(rf'\b{re.escape(name)}\b(?:\s+is)?\s+not\s+in\s+frame|\bno\s+{re.escape(name)}\b', opening_text, re.I):
            continue
        if (len(name) >= 3 and re.search(rf'\b{re.escape(name)}\b', opening_text, re.I)) or re.search(
            rf'\b{re.escape(key)}\b', opening_text, re.I
        ):
            raise ValueError(
                f"Scene {scene['scene']}: {name or key} ({key}) appears in opening/camera but is missing from opening_characters. "
                f"Add {key} to opening_characters so Flow attaches {tag(key)}."
            )


def compile_plan(project):
    path,plan,state=c.project(project)
    from runtime.run_lifecycle import require_active
    require_active(path)
    c.approved(plan,state)
    lock=style_lock();images={};motions={}
    characters={x['id']:x for x in plan['characters']}
    backgrounds={x['id']:x for x in plan['backgrounds']}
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
        clean_ref=_strip_style_prefix(asset['reference_prompt'])
        images[asset['id']]={'kind':'character','tag':tag(asset['id']),'references':[],
            'prompt':f"{char_lock}\nCHARACTER REFERENCE: {asset['name']}. {clean_ref}\n"
                     +anatomy+'One isolated subject only; no scene action. '+negative
                     +'\nREFERENCE STUDIO OVERRIDE: Keep even studio illumination and a solid neutral grey backdrop. '
                     'No street, room, scenery, rain or story props.',
            'reference_kind':kind}
    for asset in plan['backgrounds']:
        clean_empty=_strip_style_prefix(asset['empty_prompt'])
        images[asset['id']]={'kind':'background','tag':tag(asset['id']),'references':[],
            'prompt':f"{lock}\nEMPTY BACKGROUND PLATE: {asset['name']}. {clean_empty}\n"
                     'Empty set: no people, ghosts, faces, silhouettes or disembodied hands. '
                     'Preserve the locked room geometry, camera-side orientation, fixed furniture and prop placement. '+negative}
    for scene in plan['scenes']:
        number=scene['scene'];opening=f'opening-{number:03}'
        _validate_opening_cast_references(scene, characters)
        refs=[scene['background'],*scene['opening_characters']]
        cast = (
            " | ".join(
                f"{tag(key)} ({characters[key]['name']}: exact saved look/wardrobe)"
                for key in scene['opening_characters']
            )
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
                f"BACKGROUND: {tag(scene['background'])} ({backgrounds[scene['background']]['name']}; preserve plate geometry and lighting).\n"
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
    result={'format':'hermes.original-style-prompts.v1','plan_sha256':c.plan_hash(plan),'style_lock':lock,
            'images':images,'motions':motions,'source_manifest':'prompts/original/SOURCE.json'}
    c.save(path.parent/'visual-prompts.json',result)
    return {'compiled':True,'file':str(path.parent/'visual-prompts.json'),'images':len(images),'scenes':len(motions)}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--project',required=True)
    try:print(json.dumps(compile_plan(parser.parse_args().project),ensure_ascii=False,indent=2))
    except (ValueError,KeyError,OSError) as error:
        print('PROMPTS: '+str(error),file=sys.stderr);sys.exit(1)
