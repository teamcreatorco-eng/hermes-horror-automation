"""Structural validation and explicit, hash-bound AI shot review (not NLP inference)."""
import argparse
import json
import re
from studio import core as c
from runtime.visual_prompts import _validate_opening_cast_references

CHECKS = ('line_action', 'pre_action', 'continuity', 'visible_references', 'prop_custody')
_AWKWARD_FRAMING_RE = re.compile(r'\b(?:mouth\s+hidden|body\s+tense)\b', re.I)
_NON_NATIVE_SPEECH_RE = re.compile(
    r'\b(?:mouth\s+open(?:ing|s)?(?:\s+wide)?|opens?\s+(?:her|his|their)\s+mouth(?:\s+(?:wide|to\s+speak))?|speaks?|speaking)\b',
    re.I,
)
_IMPOSSIBLE_ANATOMY_RE = re.compile(
    r'\b(?:180|360)[- ]?(?:degree|deg|°)s?\b[^.\n]{0,40}\b(?:neck|head|spine)\b'
    r'|\b(?:neck|head|spine)\b[^.\n]{0,40}\b(?:turns?|twists?|rotates?|spins?)\s+(?:180|360)\b',
    re.I,
)
_MOTION_UNSAFE_RE = re.compile(r'\b(?:murder(?:ed|s)?|kill(?:ed|s|ing)?|corpse|dead\s+body|suicide|dies|blood)\b', re.I)
_SOUND_VISUAL_RE = re.compile(r'\b(?:echo(?:es|ed|ing)?|audible|sound\s+of|knocking\s+(?:comes|echoes))\b', re.I)
_EMPTY_SET_RE = re.compile(r'\b(?:no\s+people|no\s+characters?|empty\s+(?:set|scene))\b', re.I)
_STATIC_SCENE_RE = re.compile(r'\bstands\s+(?:still|motionless|frozen|rigid)\b', re.I)

_BUS_MENTION_RE = re.compile(r'\b(?:bus|minibus|coach)\b|बस', re.I)
_VEHICLE_INTERIOR_RE = re.compile(
    r'\b(?:bus\s+seat|bus\s+aisle|bus\s+interior|bus\s+door|bus\s+window|bus\s+threshold|'
    r'inside\s+(?:the\s+)?(?:bus|vehicle|van|train|car)|steering\s+wheel|dashboard|'
    r'driver\'?s?\s+seat|second\s+row|rear\s+seat|dim\s+bus)\b|बस\s+में\s+चढ़ी|सीट\s+पर',
    re.I,
)
_VEHICLE_EXTERIOR_ACTION_RE = re.compile(
    r'\b(?:vintage|old|dark|empty)?\s*(?:bus|train|van|car)\s+(?:occupies|approaches|arrives|pulls\s+up|comes\s+to\s+a\s+halt|stops|drives)|'
    r'\bbus\s+at\s+(?:the\s+)?bus\s+stop|\bleaps\s+from\s+(?:the\s+)?bus|\bsprints\s+(?:toward|across|down)\b',
    re.I,
)
_VEHICLE_EXIT_RE = re.compile(
    r'\b(?:leaps|steps|gets|jumps)\s+(?:down\s+)?(?:out\s+of|from)\s+(?:the\s+)?bus\b|'
    r'\b(?:bus|vehicle)\s+(?:behind\s+her|behind\s+him|drives\s+away)\b|बस\s+(?:से\s+)?बाहर\s+निकली',
    re.I,
)
_VEHICLE_BOARD_RE = re.compile(
    r'\b(?:steps?\s+(?:back\s+)?into|boards?|re-?enters?)\s+(?:the\s+)?bus\b|बस\s+में\s+चढ़ी',
    re.I,
)
_HOME_DOOR_SCENE_RE = re.compile(
    r'\b(?:traditional\s+indian\s+home|(?:her|his|the)\s+home\s+doorway|house\s+doorway|front\s+door\s+of\s+(?:the\s+)?house|home\s+threshold)\b',
    re.I,
)
_PROP_ZOOM_CONFLICT_RE = re.compile(
    r'\b(?:rattles?|pulls?|grips?|turns?|unlocks?|waves?|lifts?|holds?)\b[^.]{0,60}\b(?:handle|latch|key|talisman|ticket|lock|cup|phone|lantern)\b',
    re.I,
)


def _bg_profile(bg_asset: dict) -> dict[str, bool]:
    """Classify a background plate's domain and interior/exterior polarity."""
    hay = f"{bg_asset.get('id', '')} {bg_asset.get('name', '')} {bg_asset.get('look_summary', '')} {bg_asset.get('empty_prompt', '')}"
    has_bus = bool(re.search(r'\b(?:bus|coach|minibus)\b', hay, re.I)) and not bool(re.search(r'\bbus\s+stop\b', hay, re.I) and not re.search(r'\bbus\s+(?:interior|seats?|aisle|cab|driver|exterior|outside)\b', hay, re.I))
    has_bus_stop = bool(re.search(r'\bbus[- ]?stop\b', hay, re.I))
    is_interior = bool(re.search(r'\b(?:interior|inside|hallway|room|bedroom|kitchen|seats|aisle|dashboard|steering\s+wheel)\b', hay, re.I))
    is_home = bool(re.search(r'\b(?:home|house|veranda|porch|haveli|cottage|courtyard)\b', hay, re.I)) and not has_bus
    is_exterior = bool(re.search(r'\b(?:exterior|outside|bus[- ]?stop|fields?|road|street|highway|lane|path)\b', hay, re.I)) and not (is_interior and 'interior' in hay.lower())
    return {
        'has_bus': has_bus,
        'has_bus_stop': has_bus_stop,
        'is_interior': is_interior,
        'is_home': is_home,
        'is_exterior': is_exterior,
    }


def detect_location_mismatch(
    scene: dict,
    line_text: str,
    bg_asset: dict,
    all_bgs: list[dict],
) -> tuple[str | None, str | None]:
    """Return (error_message, suggested_bg_id) when opening/script setting contradicts the background plate."""
    if not isinstance(bg_asset, dict) or len(all_bgs or []) <= 1:
        return None, None
    opening = f"{scene.get('opening', '')} {scene.get('action', '')}"
    combined = f"{opening} {line_text or ''}"
    prof = _bg_profile(bg_asset)

    def _pick_bg(pred) -> str | None:
        for cand in all_bgs:
            if cand.get('id') != bg_asset.get('id') and pred(_bg_profile(cand)):
                return cand.get('id')
        return None

    # Case 1: Vehicle interior action (steering wheel / bus seat / aisle) assigned to a home/house plate.
    if _VEHICLE_INTERIOR_RE.search(combined) and prof['is_home'] and not prof['has_bus']:
        suggested = _pick_bg(lambda cp: cp['has_bus'] and cp['is_interior']) or _pick_bg(lambda cp: cp['has_bus'])
        return (
            f"Scene {scene['scene']}: opening/script takes place inside a vehicle, contradicting home/building background "
            f"{bg_asset.get('id')} ({bg_asset.get('name', '')}).",
            suggested,
        )

    # Case 2: Exterior arriving/departing bus or roadside sprint assigned to a bus interior seats plate.
    if _VEHICLE_EXTERIOR_ACTION_RE.search(scene.get('opening', '')) and prof['is_interior'] and prof['has_bus']:
        suggested = _pick_bg(lambda cp: cp['is_exterior'] and (cp['has_bus_stop'] or not cp['is_interior']))
        if suggested:
            return (
                f"Scene {scene['scene']}: opening describes an exterior road/bus arrival, contradicting interior plate "
                f"{bg_asset.get('id')} ({bg_asset.get('name', '')}).",
                suggested,
            )

    # Case 3: Home doorway/veranda opening assigned to a bus/bus-stop plate when a home plate exists.
    if _HOME_DOOR_SCENE_RE.search(scene.get('opening', '')) and (prof['has_bus'] or prof['has_bus_stop']) and not prof['is_home']:
        suggested = _pick_bg(lambda cp: cp['is_home'])
        if suggested:
            return (
                f"Scene {scene['scene']}: opening takes place at a home doorway, contradicting {bg_asset.get('id')}.",
                suggested,
            )

    return None, None


def duration_requirements(plan: dict) -> tuple[int, int] | None:
    """Return (min_scenes, min_words) for scratch plans so ~5s Vibes clips cover target_seconds."""
    if plan.get('script_source') != 'scratch':
        return None
    target = plan.get('target_seconds')
    if not isinstance(target, int) or target < 45:
        return None
    min_scenes = max(4, round(target / 5.5))
    min_words = max(20, round(min_scenes * 5.0))
    return min_scenes, min_words


def check_plan(plan: dict, semantic_review: dict | None = None, *, pre_approval: bool = True) -> dict:
    errors, issues, pending, warnings = [], [], [], []
    try:
        c.validate(plan)
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        errors.append(str(error))
    else:
        characters = {x['id']: x for x in plan.get('characters', [])}
        all_bgs = list(plan.get('backgrounds', []))
        backgrounds = {x['id']: x for x in all_bgs}
        script_by_scene = {r.get('scene'): (r.get('text') or '') for r in plan.get('script', []) if isinstance(r, dict)}
        static_scenes = []
        prev_opening = None
        exited_vehicle = False
        for scene in plan.get('scenes', []):
            number = scene['scene']
            bg_asset = backgrounds.get(scene.get('background'), {})
            line_text = script_by_scene.get(number, '')
            loc_err, _ = detect_location_mismatch(scene, line_text, bg_asset, all_bgs)
            if loc_err:
                (errors if pre_approval else warnings).append(loc_err)
            combined_scene = f"{scene.get('opening', '')} {scene.get('action', '')} {scene.get('ending', '')} {line_text}"
            if _VEHICLE_BOARD_RE.search(combined_scene):
                exited_vehicle = False
            elif exited_vehicle and _bg_profile(bg_asset).get('has_bus') and _bg_profile(bg_asset).get('is_interior'):
                (errors if pre_approval else warnings).append(
                    f"Scene {number}: re-enters a bus interior plate ({scene.get('background')}) after an earlier exit/escape with no boarding shot."
                )
            if _VEHICLE_EXIT_RE.search(combined_scene):
                exited_vehicle = True
            if _PROP_ZOOM_CONFLICT_RE.search(f"{scene.get('opening', '')} {scene.get('action', '')}") and re.search(
                r'\bslow\s+(?:zoom|push)[- ]?in\b', scene.get('camera', ''), re.I
            ):
                warnings.append(
                    f"Scene {number}: camera 'slow zoom/push-in' risks cropping active hands/prop out of frame; hold steady or pull back gently."
                )
            if any(_AWKWARD_FRAMING_RE.search(scene.get(k, '')) for k in ('opening', 'image_prompt', 'action', 'effects', 'ending', 'motion_prompt')):
                errors.append(
                    f"Scene {number}: replace 'mouth hidden'/'body tense' with natural camera framing "
                    "(over-the-shoulder, rear 3/4 view, prop close-up, silhouette) and calm physical motion."
                )
            if scene.get('audio_mode') != 'native' and any(
                _NON_NATIVE_SPEECH_RE.search(scene.get(k, '')) for k in ('action', 'effects', 'ending', 'motion_prompt')
            ):
                msg = (
                    f"Scene {number}: audio_mode={scene.get('audio_mode')} uses separate narration/TTS (mouths stay closed); "
                    "remove speaking/mouth-opening verbs from action/ending/motion_prompt "
                    "(stage offscreen dialogue via rear-3/4/silhouette/insert in offscreen_staging)."
                )
                (errors if pre_approval else warnings).append(msg)
            if any(_IMPOSSIBLE_ANATOMY_RE.search(scene.get(k, '')) for k in ('action', 'effects', 'ending', 'motion_prompt')):
                msg = (
                    f"Scene {number}: replace physically impossible 180°/360° neck/head rotation with filmable motion "
                    "(slow eerie over-the-shoulder head turn, eyes widening, or moving shadow)."
                )
                (errors if pre_approval else warnings).append(msg)
            unsafe_fields = ('action', 'effects', 'ending', 'motion_prompt') if pre_approval else ('motion_prompt',)
            if scene.get('audio_mode') != 'native' and any(_MOTION_UNSAFE_RE.search(scene.get(k, '')) for k in unsafe_fields):
                errors.append(
                    f"Scene {number}: rewrite motion_prompt without moderation-risky plot/violence keywords; "
                    "describe concrete physical motion, camera move, and lighting changes only."
                )
            try:
                _validate_opening_cast_references(scene, characters)
            except ValueError as err:
                errors.append(str(err))
            opening_text = f"{scene.get('opening', '')} {scene.get('image_prompt', '')}"
            if scene.get('opening_characters'):
                if _EMPTY_SET_RE.search(opening_text):
                    errors.append(f"Scene {number}: opening describes no people/characters, so opening_characters must be [].")
                else:
                    for key in scene['opening_characters']:
                        name = (characters.get(key, {}).get('name') or '').strip()
                        if name and re.search(rf'\b{re.escape(name)}\b(?:\s+is)?\s+not\s+in\s+frame|\bno\s+{re.escape(name)}\b', opening_text, re.I):
                            errors.append(f"Scene {number}: {name} is absent from frame, so remove {key} from opening_characters.")
            if _STATIC_SCENE_RE.search(f"{scene.get('action', '')} {scene.get('motion_prompt', '')}"):
                static_scenes.append(number)
            if scene.get('audio_mode') != 'native' and any(
                _SOUND_VISUAL_RE.search(scene.get(k, '')) for k in ('opening', 'motion_prompt')
            ):
                warnings.append(
                    f"Scene {number}: replace sound-only phrasing (echoes/audible/sound of) in opening/motion_prompt "
                    "with visible cues (door trembling, flickering flame, startled glance)."
                )
            norm_open = ' '.join((scene.get('opening') or '').split()).casefold()
            if prev_opening and norm_open == prev_opening and len(plan.get('scenes', [])) >= 4:
                warnings.append(f"Scene {number}: opening composition repeats Scene {number - 1}; vary plate angle or physical staging.")
            prev_opening = norm_open
        if len(static_scenes) >= 3:
            errors.append(
                f"Scenes {static_scenes}: too many static 'stands still/motionless' shots; give each beat concrete physical movement."
            )
        req = duration_requirements(plan)
        if req:
            min_scenes, min_words = req
            scene_count = len(plan.get('scenes', []))
            word_count = sum(len((row.get('text') or '').split()) for row in plan.get('script', []))
            target_sec = plan['target_seconds']
            if scene_count < min_scenes:
                msg = (
                    f"Target duration is {target_sec}s (~5s per Vibes clip), so script needs at least "
                    f"{min_scenes} scenes (got {scene_count}); add more scenes or append chunks with `studio.py append-scenes`."
                )
                (errors if pre_approval and target_sec >= 150 else warnings).append(msg)
            if word_count < min_words:
                msg = (
                    f"Target duration is {target_sec}s, so total Hindi narration needs at least "
                    f"{min_words} words (got {word_count}); expand narration cleanly per scene."
                )
                (errors if pre_approval and target_sec >= 150 else warnings).append(msg)
    report = semantic_review if isinstance(semantic_review, dict) else {}
    if report.get('plan_sha256') != c.plan_hash(plan):
        pending.append('Supply a semantic review bound to the current plan_sha256.')
    else:
        rows = report.get('scenes', [])
        expected = [s['scene'] for s in plan.get('scenes', [])]
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows) or [r.get('scene') for r in rows] != expected:
            pending.append('Review each scene exactly once, in locked order.')
        else:
            for row in rows:
                for key in CHECKS:
                    item = row.get(key, {})
                    if not isinstance(item, dict) or type(item.get('pass')) is not bool or not isinstance(item.get('observation'), str) or not item['observation'].strip():
                        pending.append(f'Scene {row["scene"]}: missing {key} observation.')
                    elif not item['pass']:
                        issues.append({'scene': row['scene'], 'check': key, 'observation': item['observation']})
    return {'schema': 'adaptive.v1', 'structural_errors': errors, 'review_required': pending,
            'semantic_issues': issues, 'quality_warnings': warnings, 'ready': not (errors or issues or pending)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--review')
    args = parser.parse_args()
    path, plan, state = c.project(args.project)
    result = check_plan(plan, c.read(args.review) if args.review else None)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result['ready'] else 1)
