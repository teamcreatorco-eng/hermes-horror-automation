import datetime as dt
import hashlib
import json
import math
import os
import re
from pathlib import Path
import shutil
import subprocess
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / '.local'
PROJECTS = ROOT / 'projects'
PROVIDERS = ('google-ai-studio', 'elevenlabs')
VIDEO_PROVIDERS = ('vibes', 'muse')
DOMAINS = {'flow': ('flow.google', 'flow.google.com', 'labs.google'), 'vibes': ('vibes.ai',),
           'muse': ('muse.ai', 'auth.muse.ai'),
           'chatgpt': ('chatgpt.com', 'chat.openai.com'),
           'google-ai-studio': ('aistudio.google.com',), 'elevenlabs': ('elevenlabs.io',)}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def digest(file):
    h = hashlib.sha256()
    with Path(file).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def plan_hash(plan):
    return hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def need(value, message):
    if not value:
        raise ValueError(message)


def text(value, label):
    need(isinstance(value, str) and value.strip(), f'{label} must be nonempty text')
    need(not any(marker in value for marker in ('{{', 'PASTE_', 'TODO:')), f'{label} contains an unfinished placeholder')
    return value


def execute(args):
    r = subprocess.run([str(a) for a in args], capture_output=True, text=True, encoding='utf-8', errors='replace')
    need(r.returncode == 0, (r.stderr or r.stdout or 'Command failed')[-6000:])
    return r


def _is_windows():
    return os.name == 'nt'


def binary(name):
    # Read only the two documented executable settings, never export arbitrary .env values.
    settings = {}
    file = ROOT / '.env'
    if file.exists():
        for line in file.read_text(encoding='utf-8-sig').splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                k, v = line.split('=', 1)
                settings[k.strip()] = v.strip().strip('"').strip("'")
    key = name.upper() + '_BIN'
    found = os.environ.get(key) or settings.get(key) or shutil.which(name)
    if not found and not _is_windows():
        found = shutil.which(name, path='/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin')
    if not found and _is_windows():
        exe_name = name if name.lower().endswith('.exe') else f'{name}.exe'
        candidates = [LOCAL / 'tools/ffmpeg/bin' / exe_name]
        local_app = os.environ.get('LOCALAPPDATA') or ''
        if local_app:
            la = Path(local_app)
            candidates.append(la / 'Microsoft/WinGet/Links' / exe_name)
            wg_pkgs = la / 'Microsoft/WinGet/Packages'
            if wg_pkgs.is_dir():
                for pkg_dir in sorted(wg_pkgs.glob('Gyan.FFmpeg*')):
                    candidates.extend(sorted(pkg_dir.glob(f'*/bin/{exe_name}')))
        for cand in candidates:
            if cand.is_file():
                found = str(cand)
                break
    return found


def probe(file):
    tool = binary('ffprobe')
    need(tool, 'FFprobe missing. Run onboarding/setup.')
    return json.loads(execute([tool, '-v', 'error', '-show_streams', '-show_format', '-of', 'json', file]).stdout)


def media(file, kind):
    info = probe(file)
    streams = [s for s in info['streams'] if s['codec_type'] == kind]
    need(len(streams) == 1, f'{file}: expected exactly one {kind} stream')
    stream = streams[0]
    duration = float(stream.get('duration') or info['format'].get('duration', 0))
    need(math.isfinite(duration) and duration > 0, f'{file}: invalid duration')
    return info, stream, duration


def probe_image(file):
    """Return decoded image stream metadata (requires non-zero width and height; still images need no duration)."""
    info = probe(file)
    stream = next((s for s in info.get('streams', []) if s.get('codec_type') == 'video' and int(s.get('width') or 0) > 0 and int(s.get('height') or 0) > 0), None)
    need(stream is not None, f'{file}: missing valid image stream')
    return stream


def config():
    return read(LOCAL / 'config.json') if (LOCAL / 'config.json').exists() else {'browser': {}, 'voices': {}}


def recent(timestamp):
    try:
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(timestamp)
        return dt.timedelta(minutes=-5) <= age <= dt.timedelta(days=7)
    except (TypeError, ValueError):
        return False


def touch_session(service, *, url=None, evidence=None, voice_id=None):
    """Best-effort refresh of live-verified Chrome/voice timestamps in .local/config.json after authenticated execution."""
    cfg_file = LOCAL / 'config.json'
    if not cfg_file.exists():
        return
    try:
        cfg = config()
        ts = now()
        entry = cfg.setdefault('browser', {}).setdefault(service, {})
        if url:
            entry.setdefault('url', url)
        entry['evidence'] = evidence or entry.get('evidence') or f'Verified live {service} session in persistent Chrome profile'
        entry['observed_at'] = ts
        if service in PROVIDERS:
            voices_entry = cfg.setdefault('voices', {}).setdefault(
                service,
                {
                    'provider': service,
                    'account_scope': 'selected-chrome-profile',
                    'partial': True,
                    'voices': [],
                },
            )
            voices_entry['observed_at'] = ts
            if voice_id and not any(item.get('id') == voice_id for item in voices_entry.get('voices', [])):
                voices_entry.setdefault('voices', []).append({'id': voice_id, 'name': voice_id})
        save(cfg_file, cfg)
    except Exception:
        pass


def valid_url(url, service):
    parsed = urlparse(url)
    need(parsed.scheme == 'https' and not parsed.username and not parsed.password, 'Use an HTTPS provider URL without credentials')
    host = parsed.hostname or ''
    need(any(host == d or host.endswith('.' + d) for d in DOMAINS[service]), f'URL is not on {service}')


def project(file):
    from .handoff import resolve_project_path
    path = resolve_project_path(file,root=ROOT,projects=PROJECTS)
    state_path = path.parent / 'state.json'
    return path, read(path), read(state_path) if state_path.exists() else {}


def update(path, state):
    save(path.parent / 'state.json', state)


def _require_english_visual(value, label):
    text(value, label)
    need(
        not any('\u0900' <= ch <= '\u097f' for ch in value),
        f'{label} must be written in English for Flow/Vibes generation; keep Devanagari Hindi in script[].text only',
    )
    return value


def validate(plan):
    need(isinstance(plan, dict) and plan.get('format') == 'antigravity.horror.v1', 'Wrong plan format')
    text(plan.get('title'), 'title')
    video_provider = plan.get('video_provider', 'vibes')
    need(video_provider in VIDEO_PROVIDERS, f'video_provider must be one of {VIDEO_PROVIDERS}')
    is_chatgpt = plan.get('workflow_mode') == 'chatgpt'
    duration = plan.get('target_seconds')
    need((duration is None and plan.get('script_source') == 'supplied') or
         (type(duration) is int and 15 <= duration <= 3600), 'Provide a duration for a scratch story; supplied scripts can use automatic media timing')
    script, scenes = plan.get('script'), plan.get('scenes')
    need(isinstance(script, list) and script and isinstance(scenes, list) and len(script) == len(scenes), 'One scene is required per script row')
    options = plan.get('script_options')
    need(isinstance(options, list) and ((1 <= len(options) <= 3) if is_chatgpt else len(options) in (1, 2)), 'Provide one supplied script or two original full script options')
    for option in options:
        text(option.get('title'), 'option title')
        text(option.get('text'), 'complete option script')
    chars, bgs = plan.get('characters', []), plan.get('backgrounds', [])
    need(isinstance(chars, list) and isinstance(bgs, list) and (is_chatgpt or bgs), 'Provide reference lists and at least one background')
    ids = set()
    for items, prompt_key, prefix in ((chars, 'reference_prompt', 'CHAR-'), (bgs, 'empty_prompt', 'BG-')):
        for asset in items:
            key = text(asset.get('id'), 'reference id')
            need(key.startswith(prefix) and re.fullmatch(r'[A-Z0-9]+(?:-[A-Z0-9]+)+', key) and key not in ids, 'Duplicate or invalid reference id; use uppercase letters, numbers and hyphens')
            ids.add(key)
            text(asset.get('name'), 'reference name')
            _require_english_visual(asset.get(prompt_key), prompt_key)
    char_ids = {c['id'] for c in chars}
    bg_ids = {b['id'] for b in bgs}
    allowed_modes = ('narration', 'offscreen', 'native', 'ambient') if is_chatgpt else ('narration', 'offscreen', 'native')
    for number, (line, scene) in enumerate(zip(script, scenes), 1):
        need(type(line.get('scene')) is int and line['scene'] == number and scene.get('scene') == number, 'Scene order must be consecutive, starting at 1')
        speech = text(line.get('text'), f'scene {number} Hindi text')
        if plan.get('script_source') != 'supplied' and not (is_chatgpt and scene.get('audio_mode') == 'ambient'):
            need(any('\u0900' <= c <= '\u097f' for c in speech) or is_chatgpt, f'Scene {number}: scratch Hindi speech must include Devanagari')
        speaker = line.get('speaker')
        need(speaker == 'NARRATOR' or (is_chatgpt and speaker == 'NONE') or speaker in char_ids, f'Scene {number}: unknown speaker')
        need((is_chatgpt and not scene.get('background')) or scene.get('background') in bg_ids, f'Scene {number}: missing background reference')
        visible, opening = scene.get('characters'), scene.get('opening_characters')
        need(isinstance(visible, list) and isinstance(opening, list) and len(set(visible)) == len(visible), 'Provide unique character reference lists')
        need(set(opening) <= set(visible) <= char_ids, f'Scene {number}: invalid visible/opening cast')
        mode = scene.get('audio_mode')
        need(mode in allowed_modes, 'audio_mode must be narration, offscreen or native')
        if mode == 'ambient':
            need(speaker == 'NONE', f'Scene {number}: ambient SFX beat must use speaker NONE')
        else:
            need((speaker == 'NARRATOR') == (mode == 'narration'), f'Scene {number}: speaker/audio mode mismatch')
        if mode == 'native':
            need(speaker in visible, f'Scene {number}: native speaker must be visible')
        if mode == 'offscreen':
            text(scene.get('offscreen_staging'), 'offscreen mouth-hidden staging')
        for key in ('opening', 'action', 'camera', 'ending', 'image_prompt'):
            _require_english_visual(scene.get(key), f'Scene {number} {key}')
        text(scene.get('continuity_from_previous'), f'Scene {number} continuity_from_previous')
        if mode == 'native' or is_chatgpt:
            text(scene.get('motion_prompt'), f'Scene {number} motion_prompt')
        else:
            _require_english_visual(scene.get('motion_prompt'), f'Scene {number} motion_prompt')
        need(isinstance(scene.get('sound_cues'), list), 'sound_cues must be a list')
    return True


def script_matches(original, rows):
    return ' '.join(original.split()) == ' '.join(' '.join(row['text'].split()) for row in rows)


def visual_hash(plan):
    keys=('scene','background','characters','opening_characters','opening','image_prompt')
    return plan_hash({'characters':plan['characters'],'backgrounds':plan['backgrounds'],
                      'scenes':[{k:s[k] for k in keys} for s in plan['scenes']]})


def accept_plan(plan, state, source):
    validate(plan)
    is_chatgpt = plan.get('workflow_mode') == 'chatgpt'
    need((source=='supplied') == (plan.get('script_source')=='supplied'), 'Selection must match supplied/scratch intake')
    if is_chatgpt:
        need(1 <= len(plan['script_options']) <= 3, 'Provide one to three ChatGPT script options')
        index = next((idx for idx, o in enumerate(plan['script_options']) if isinstance(o, dict) and o.get('id') == source), None)
        if index is None:
            index = {'option-b': 1, 'idea-2': 1, 'idea-3': 2}.get(source, 0)
            index = min(index, len(plan['script_options']) - 1)
    else:
        need(len(plan['script_options'])==(1 if source=='supplied' else 2), 'Use one supplied script or two complete scratch options')
        index=1 if source=='option-b' else 0
    need(script_matches(plan['script_options'][index]['text'],plan['script']),
         'Script must preserve the whole supplied/selected text in order, without omitted, repeated or rewritten words')
    old=state.get('approval',{});current=plan_hash(plan)
    visual=visual_hash(plan);speech=plan_hash(plan['script'])
    # Direction-only repairs keep exact displayed images and speech, but not take reviews.
    if old.get('visual_sha256')==visual:
        for asset in state.get('assets',{}).values():
            if asset.get('plan_sha256')==old.get('plan_sha256'):asset['plan_sha256']=current
    if old.get('speech_sha256')==speech:
        for voice in state.get('voices',{}).values():
            if voice.get('plan_sha256')==old.get('plan_sha256'):voice['plan_sha256']=current
        for audio in state.get('audio',{}).values():
            if audio.get('plan_sha256')==old.get('plan_sha256'):
                audio['plan_sha256']=current
                if audio.get('voice'):audio['voice']['plan_sha256']=current
        for blk in state.get('audio_blocks',[]):
            if isinstance(blk, dict) and blk.get('plan_sha256')==old.get('plan_sha256'):
                blk['plan_sha256']=current
                if blk.get('voice'):blk['voice']['plan_sha256']=current
    state['approval']={'by':'script-intake','source':source,'plan_sha256':current,
                       'visual_sha256':visual,'speech_sha256':speech,'at':now()}


def retime_scene_text(path, plan, state, scene_number, new_text):
    """Trim an overlong non-supplied narrator/offscreen line while keeping verified visuals/videos intact."""
    path = Path(path)
    approved(plan, state)
    need(plan.get('script_source') != 'supplied', 'Supplied user script cannot be shortened or modified; use longer video clips instead')
    num = int(scene_number)
    line, scene = line_for(plan, num)
    need(scene.get('audio_mode') in ('narration', 'offscreen'), 'Only narration/offscreen scenes can be trimmed without regenerating native lip-sync video')
    cleaned = ' '.join(str(new_text or '').split())
    text(cleaned, f'scene {num} trimmed Hindi text')
    if plan.get('workflow_mode') != 'chatgpt':
        need(any('\u0900' <= ch <= '\u097f' for ch in cleaned), f'Scene {num}: scratch Hindi speech must include Devanagari')

    old_text = ' '.join(str(line.get('text') or '').split())
    if old_text == cleaned:
        return {
            'scene': num,
            'changed': False,
            'old_words': len(old_text.split()),
            'new_words': len(cleaned.split()),
            'plan_sha256': plan_hash(plan),
            'text': cleaned,
        }

    old_approval = dict(state.get('approval') or {})
    old_hash = old_approval.get('plan_sha256')
    source = old_approval.get('source') or ('idea-1' if plan.get('workflow_mode') == 'chatgpt' else 'option-a')

    plan['script'][num - 1]['text'] = cleaned
    is_chatgpt = plan.get('workflow_mode') == 'chatgpt'
    options = plan.get('script_options') or []
    if is_chatgpt:
        opt_idx = next((idx for idx, o in enumerate(options) if isinstance(o, dict) and o.get('id') == source), None)
        if opt_idx is None:
            opt_idx = min({'option-b': 1, 'idea-2': 1, 'idea-3': 2}.get(source, 0), max(0, len(options) - 1))
    else:
        opt_idx = 1 if source == 'option-b' else 0
    if 0 <= opt_idx < len(options) and isinstance(options[opt_idx], dict):
        options[opt_idx]['text'] = ' '.join(' '.join(str(r.get('text') or '').split()) for r in plan['script'])
        if isinstance(options[opt_idx].get('lines'), list) and len(options[opt_idx]['lines']) == len(plan['script']):
            options[opt_idx]['lines'][num - 1] = dict(plan['script'][num - 1])

    validate(plan)
    new_hash = plan_hash(plan)
    accept_plan(plan, state, source)

    for sc_key, batches in (state.get('reviews') or {}).items():
        if not isinstance(batches, dict):
            continue
        for batch_takes in batches.values():
            if not isinstance(batch_takes, dict):
                continue
            for take in batch_takes.values():
                if isinstance(take, dict) and take.get('plan_sha256') == old_hash:
                    take['plan_sha256'] = new_hash

    for sc_key, choice in (state.get('selections') or {}).items():
        if not isinstance(choice, dict) or choice.get('plan_sha256') != old_hash:
            continue
        choice['plan_sha256'] = new_hash
        take = ((state.get('reviews') or {}).get(str(sc_key), {}).get(choice.get('batch'), {}) or {}).get(str(choice.get('take')))
        if isinstance(take, dict):
            choice['review_sha256'] = plan_hash(take)

    for voice in (state.get('voices') or {}).values():
        if isinstance(voice, dict) and voice.get('plan_sha256') == old_hash:
            voice['plan_sha256'] = new_hash

    audio_map = state.get('audio') or {}
    audio_map.pop(str(num), None)
    for aud in audio_map.values():
        if isinstance(aud, dict) and aud.get('plan_sha256') == old_hash:
            aud['plan_sha256'] = new_hash
            if isinstance(aud.get('voice'), dict) and aud['voice'].get('plan_sha256') == old_hash:
                aud['voice']['plan_sha256'] = new_hash

    kept_blocks = []
    for blk in (state.get('audio_blocks') or []):
        if not isinstance(blk, dict):
            continue
        if num in (blk.get('scenes') or []):
            continue
        if blk.get('plan_sha256') == old_hash:
            blk['plan_sha256'] = new_hash
            if isinstance(blk.get('voice'), dict) and blk['voice'].get('plan_sha256') == old_hash:
                blk['voice']['plan_sha256'] = new_hash
        kept_blocks.append(blk)
    if 'audio_blocks' in state:
        state['audio_blocks'] = kept_blocks

    sem_file = path.parent / 'semantic-review.json'
    if sem_file.is_file():
        try:
            sem = read(sem_file)
            if isinstance(sem, dict) and sem.get('plan_sha256') == old_hash:
                sem['plan_sha256'] = new_hash
                save(sem_file, sem)
        except (OSError, ValueError):
            pass

    for qf in list(path.parent.glob('submission-queue*.json')) + [path.parent / 'checkpoint.json']:
        if not qf.is_file():
            continue
        try:
            qdata = read(qf)
            jobs = qdata.get('jobs') if isinstance(qdata, dict) else None
            if isinstance(jobs, dict) and not any(isinstance(j, dict) and j.get('status') in ('reserved', 'submitting') for j in jobs.values()):
                changed_q = False
                for j in jobs.values():
                    if isinstance(j, dict) and j.get('plan_sha256') == old_hash:
                        j['plan_sha256'] = new_hash
                        changed_q = True
                if changed_q:
                    save(qf, qdata)
        except (OSError, ValueError):
            pass

    save(path, plan)
    update(path, state)

    compiled_file = path.parent / 'visual-prompts.json'
    if compiled_file.is_file():
        from runtime import visual_prompts
        visual_prompts.compile_plan(path)

    return {
        'scene': num,
        'changed': True,
        'old_words': len(old_text.split()),
        'new_words': len(cleaned.split()),
        'old_plan_sha256': old_hash,
        'plan_sha256': new_hash,
        'text': cleaned,
    }


def approved(plan, state):
    validate(plan)
    need(state.get('approval', {}).get('plan_sha256') == plan_hash(plan), 'Current plan is not approved, or changed after approval')


def line_for(plan, number):
    need(1 <= number <= len(plan['script']), 'Scene number out of range')
    return plan['script'][number - 1], plan['scenes'][number - 1]


def import_file(path, source, subfolder, name):
    src = Path(source).expanduser().resolve()
    need(src.is_file(), f'File missing: {src}')
    target_dir = path.parent / subfolder
    target_dir.mkdir(parents=True, exist_ok=True)
    sha = digest(src)
    target = target_dir / f'{name}-{sha[:12]}{src.suffix.lower()}'
    if not target.exists():
        shutil.copy2(src, target)
    return {'file': target.relative_to(path.parent).as_posix(), 'sha256': sha}


def checked_file(path, item):
    need(isinstance(item, dict), 'Artifact record missing')
    target = (path.parent / item['file']).resolve()
    need(target.is_relative_to(path.parent), 'Artifact escapes its project')
    need(target.is_file() and digest(target) == item.get('sha256'), f'Missing or changed artifact: {target.name}')
    return target


def checked_asset(path, asset_id, item, current_plan_hash):
    """Verify an asset record: in-provider Flow reference proof for CHAR-/BG- when not downloaded, else file integrity."""
    need(isinstance(item, dict) and item.get('plan_sha256') == current_plan_hash, f'Missing/stale asset: {asset_id}')
    proof = item.get('provenance') or {}
    if asset_id.startswith(('CHAR-', 'BG-')) and proof.get('status') == 'verified-reference':
        need(
            re.fullmatch(r'[0-9a-f]{64}', str(item.get('sha256', '')))
            and proof.get('sha256') == item.get('sha256')
            and bool(item.get('provider_asset_id'))
            and proof.get('provider_media_id') == item.get('provider_asset_id')
            and bool(proof.get('provider_project_id'))
            and bool(proof.get('submission_receipt')),
            f'Invalid Flow reference proof for {asset_id}',
        )
        return None
    return checked_file(path, item)


def input_fingerprint(path, plan, state, number):
    """Bind a take to the exact opening/background/character assets it was reviewed against."""
    _, scene = line_for(plan, number)
    current = plan_hash(plan)
    keys = ([scene['background']] if scene.get('background') else []) + [*scene['characters'], f'opening-{number:03}']
    hashes = {}
    for key in keys:
        item = state.get('assets', {}).get(key, {})
        checked_asset(path, key, item, current)
        hashes[key] = item['sha256']
    return plan_hash(hashes)


def onboarding_errors(video_provider=None):
    cfg = config()
    errors = []
    for tool in ('ffmpeg', 'ffprobe'):
        if not binary(tool): errors.append(f'{tool} missing')
    skip_intro = cfg.get('preferences', {}).get('skip_intro') is True
    skip_logo = cfg.get('preferences', {}).get('skip_logo')
    if not skip_intro:
        intro = cfg.get('intro', {})
        try:
            file = LOCAL / intro['file']
            need(file.resolve().is_relative_to(LOCAL.resolve()), 'Invalid intro location')
            need(file.is_file() and digest(file) == intro['sha256'], 'Intro missing/changed')
        except (KeyError, ValueError): errors.append('Valid 5–6s intro with audio missing')
    if skip_logo is not True and (skip_logo is False or not skip_intro or bool(cfg.get('logo'))):
        logo = cfg.get('logo', {})
        try:
            lfile = LOCAL / logo['file']
            need(lfile.resolve().is_relative_to(LOCAL.resolve()), 'Invalid logo location')
            need(lfile.is_file() and digest(lfile) == logo['sha256'], 'Logo missing/changed')
        except (KeyError, ValueError): errors.append('Valid channel logo image missing')
    if not recent(cfg.get('browser', {}).get('flow', {}).get('observed_at')):
        errors.append('flow browser session needs verification')
    target_vp = video_provider if video_provider in VIDEO_PROVIDERS else None
    if target_vp:
        if not recent(cfg.get('browser', {}).get(target_vp, {}).get('observed_at')):
            errors.append(f'{target_vp} browser session needs verification')
    elif not any(recent(cfg.get('browser', {}).get(p, {}).get('observed_at')) for p in VIDEO_PROVIDERS):
        errors.append('vibes browser session needs verification')
    providers = [p for p in PROVIDERS if recent(cfg.get('browser', {}).get(p, {}).get('observed_at')) and recent(cfg.get('voices', {}).get(p, {}).get('observed_at'))]
    if not providers: errors.append('At least one audio provider session and recent voice inventory required')
    return errors


def _validate_batch_reviews(scene_key, reviews, current_plan_hash, expected_inputs, expected_slots):
    """Verify expected take slots are accounted for cleanly with distinct URLs across generated takes."""
    slot_set = set(expected_slots)
    label = 'four takes' if len(slot_set) == 4 else 'take'
    need(isinstance(reviews, dict) and set(reviews) == slot_set,
         f'Scene {scene_key}: review {label} before selection')
    need(all(r.get('plan_sha256') == current_plan_hash and r.get('input_sha256') == expected_inputs for r in reviews.values()),
         f'Scene {scene_key}: take reviews are stale after a plan/input image change')
    generated_urls = []
    for slot, row in reviews.items():
        url = (row.get('url') or '').strip()
        if not url:
            need(row.get('verdict') == 'reject', f'Scene {scene_key}: missing URL for passing take {slot}')
        else:
            generated_urls.append(url)
    need(generated_urls and len(set(generated_urls)) == len(generated_urls),
         f'Scene {scene_key}: reviews must identify distinct generated takes')
    return generated_urls


def validate_vibes_batch_reviews(scene_key, reviews, current_plan_hash, expected_inputs):
    """Verify all 4 take slots are accounted for cleanly with distinct URLs across generated takes."""
    return _validate_batch_reviews(scene_key, reviews, current_plan_hash, expected_inputs, ('1', '2', '3', '4'))


def selection_provider(plan, choice, scene_reviews=None):
    """Return effective video provider ('vibes' or 'muse') for a selected scene clip."""
    explicit = choice.get('provider')
    if explicit is not None:
        return explicit
    url = (choice.get('source_url') or '').strip()
    if url:
        host = (urlparse(url).hostname or '').lower()
        for prov in VIDEO_PROVIDERS:
            if any(host == d or host.endswith('.' + d) for d in DOMAINS[prov]):
                return prov
    batch_id = choice.get('batch')
    if isinstance(scene_reviews, dict) and batch_id in scene_reviews:
        if set(scene_reviews[batch_id]) == {'1', '2', '3', '4'}:
            return 'vibes'
    return plan.get('video_provider') or 'vibes'


def ready(path, plan, state):
    approved(plan, state)
    from .gallery import require_continue
    require_continue(path, plan, state)
    active_vp = plan.get('video_provider') or 'vibes'
    need(active_vp in VIDEO_PROVIDERS, f'Unsupported video_provider: {active_vp}')
    selections = state.get('selections', {})
    selected_vps = {
        selection_provider(plan, selections.get(str(s['scene']), {}), state.get('reviews', {}).get(str(s['scene'])))
        for s in plan['scenes']
        if str(s['scene']) in selections
    }
    check_vps = sorted(vp for vp in selected_vps if vp in VIDEO_PROVIDERS) if len(selections) >= len(plan['scenes']) and selected_vps else [active_vp]
    for vp_check in check_vps:
        need(not onboarding_errors(vp_check), '; '.join(onboarding_errors(vp_check)))
    current = plan_hash(plan)
    required = [a['id'] for a in plan['characters'] + plan['backgrounds']] + [f'opening-{s["scene"]:03}' for s in plan['scenes']]
    for asset_id in required:
        item = state.get('assets', {}).get(asset_id, {})
        checked_asset(path, asset_id, item, current)
    for line, scene in zip(plan['script'], plan['scenes']):
        key = str(scene['scene'])
        choice = state.get('selections', {}).get(key, {})
        need(choice.get('plan_sha256') == current, f'Scene {key}: no current selected take')
        clip_provider = selection_provider(plan, choice, state.get('reviews', {}).get(key))
        need(clip_provider in VIDEO_PROVIDERS, f'Scene {key}: unknown video provider {clip_provider}')
        file = checked_file(path, choice)
        vid_info, v, _ = media(file, 'video')
        batch = state.get('reviews', {}).get(key, {}).get(choice.get('batch'), {})
        inputs = input_fingerprint(path, plan, state, scene['scene'])
        if clip_provider == 'muse':
            need(bool(choice.get('source_url')), f'Scene {key}: missing Muse source URL')
            valid_url(choice['source_url'], 'muse')
            take = batch.get(str(choice.get('take') or '1'), {})
            need(
                take.get('plan_sha256') == current
                and take.get('input_sha256') == inputs
                and take.get('verdict') == 'pass',
                f'Scene {key}: Muse clip review missing or stale',
            )
            need(
                choice.get('source_url') == take.get('url') and choice.get('review_sha256') == plan_hash(take),
                f'Scene {key}: selected Muse clip belongs to an outdated/different review',
            )
            need(int(v['width']) > int(v['height']) and int(v['width']) >= 640, f'Scene {key}: expected landscape Muse clip')
        else:
            validate_vibes_batch_reviews(key, batch, current, inputs)
            take = batch.get(str(choice.get('take')), {})
            need(take.get('plan_sha256') == current and take.get('verdict') == 'pass', f'Scene {key}: selected take no longer passes')
            need(choice.get('source_url') == take.get('url') and choice.get('review_sha256') == plan_hash(take), f'Scene {key}: selected file belongs to an outdated/different take review')
            need(int(v['width']) == 1280 and int(v['height']) == 720, f'Scene {key}: expected Vibes 720p landscape')
        need_tts = scene['audio_mode'] not in ('native', 'ambient')
        if scene['audio_mode'] == 'native':
            has_vid_audio = any(s.get('codec_type') == 'audio' for s in (vid_info or {}).get('streams', []))
            if has_vid_audio:
                media(file, 'audio')
                need(take.get('native_sync_verified') is True, f'Scene {key}: native dialogue/sync not reviewed')
                need(take.get('speech_only_verified') is True, f'Scene {key}: native track needs listening review for unwanted music/SFX')
            else:
                need(bool(state.get('audio', {}).get(key)), f'Scene {key}: video clip has no audio stream; run studio.py tts to supply fallback speech')
                need_tts = True
        elif scene['audio_mode'] == 'ambient':
            has_vid_audio = any(s.get('codec_type') == 'audio' for s in (vid_info or {}).get('streams', []))
            if has_vid_audio:
                media(file, 'audio')
        if need_tts:
            voice = state.get('voices', {}).get(line['speaker'], {})
            need(voice.get('plan_sha256') == current, f'Scene {key}: choose voice for {line["speaker"]}')
            audio = state.get('audio', {}).get(key, {})
            need(audio.get('plan_sha256') == current and audio.get('voice') == voice, f'Scene {key}: missing/stale speech or changed voice')
            need(audio.get('text_sha256') == hashlib.sha256(line['text'].encode()).hexdigest(), f'Scene {key}: speech text mismatch')
            _, _, speech_dur = media(checked_file(path, audio), 'audio')
            need(speech_dur >= 0.25, f'Scene {key}: truncated/empty narration audio ({speech_dur:.2f}s); rerun studio.py tts')
    return True
