import argparse
import hashlib
import json
import platform
import re
import shutil
import sys
import uuid
from pathlib import Path
from . import core as c


def parser():
    p = argparse.ArgumentParser(description='Hermes Horror Automation: project tools, scene gallery and source-preserving editing.')
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('doctor')
    setup = sub.add_parser('setup'); setup.add_argument('--install-tools', action='store_true'); setup.add_argument('--skip-intro', action='store_true'); setup.add_argument('--skip-logo', action='store_true')
    intro = sub.add_parser('intro'); intro.add_argument('--file', required=True)
    logo = sub.add_parser('logo'); logo.add_argument('--file', required=True)
    bgm = sub.add_parser('bgm'); bgm.add_argument('--file'); bgm.add_argument('--mood'); bgm.add_argument('--gain-db', type=float); bgm.add_argument('--sfx-gain-db', type=float); bgm.add_argument('--auto', action='store_true'); bgm.add_argument('--skip', action='store_true'); bgm.add_argument('--list', action='store_true')
    ov = sub.add_parser('openverse-search'); ov.add_argument('--q', required=True); ov.add_argument('--kind', choices=('spot', 'bed', 'bgm'), default='spot'); ov.add_argument('--download', action='store_true')
    browser = sub.add_parser('browser-check'); browser.add_argument('--service', choices=c.DOMAINS, required=True); browser.add_argument('--url', required=True); browser.add_argument('--evidence', required=True)
    voices = sub.add_parser('voices'); voices.add_argument('--import-file')
    sub.add_parser('onboarding-status')
    login = sub.add_parser('login'); login.add_argument('--profile-dir'); login.add_argument('--vibes-only', action='store_true'); login.add_argument('--muse-only', action='store_true'); login.add_argument('--chatgpt-only', action='store_true'); login.add_argument('--count', type=int, choices=(1, 2)); login.add_argument('--detach', action='store_true'); login.add_argument('--finish', action='store_true')
    new = sub.add_parser('new'); new.add_argument('--title', required=True); new.add_argument('--duration', type=int)
    new.add_argument('--source', choices=('supplied','scratch'), default='scratch')
    new.add_argument('--video-provider', choices=c.VIDEO_PROVIDERS, default='vibes', help='Selected video generation backend (vibes or muse, default: vibes)')
    new.add_argument('--workflow', choices=('chatgpt', 'legacy'), default='chatgpt', help='Prompt/image pipeline: chatgpt (ChatGPT + Flow Agent) or legacy (NVIDIA + tile Flow)')
    new.add_argument('--request-id')
    resume=sub.add_parser('resume');resume.add_argument('--project',required=True)
    for name in ('status', 'validate', 'preflight', 'chatgpt-ideas', 'chatgpt-build', 'draft-options', 'build-storyboard', 'accept-script', 'append-scenes', 'flow', 'flow-agent', 'gallery-prepare', 'gallery-send', 'gallery-decision', 'vibes', 'muse', 'video', 'tts-provider', 'tts', 'trim-line', 'replacement-batch', 'asset', 'choose-voice', 'review-take', 'select', 'audio', 'ready', 'edit', 'motion-prompt'):
        sp = sub.add_parser(name); sp.add_argument('--project', '--plan', help='Plan path or project directory; defaults to the saved current project')
        if name == 'chatgpt-ideas':
            sp.add_argument('--category', default='', help='Optional horror category (auto-rotates proven + fresh categories if omitted)')
            sp.add_argument('--count', type=int, default=3, help='Number of story ideas to request in ChatGPT (default: 3)')
            sp.add_argument('--no-telegram', action='store_true', help='Skip sending clickable Telegram idea picker card')
        if name == 'chatgpt-build':
            sp.add_argument('--idea', default='idea-1', help='Selected ChatGPT idea (idea-1, idea-2, idea-3, or 1/2/3)')
            sp.add_argument('--language', default='Hinglish', help='Story language placeholder for ChatGPT Step 3 (default: Hinglish)')
        if name == 'draft-options':
            sp.add_argument('--concept', default='', help='Optional premise or theme for story drafting')
        if name == 'build-storyboard':
            sp.add_argument('--source', choices=('supplied', 'option-a', 'option-b'), required=True)
        if name == 'flow':
            sp.add_argument('--no-gallery', action='store_true')
            sp.add_argument('--legacy-flow', action='store_true', help='Force legacy 3-wave tile Flow runner even on chatgpt plans')
        if name == 'flow-agent':
            sp.add_argument('--no-gallery', action='store_true')
        if name == 'vibes':
            sp.add_argument('--gap', type=float, default=95.0, help='Maximum wait seconds between Vibes submissions per account (default: 95s)')
            sp.add_argument('--in-flight', type=int, default=4, help='Maximum concurrent active Vibes batches per account (default: 4)')
            sp.add_argument('--second-profile', help='Optional secondary Chrome profile directory for 2x Vibes speed (defaults to .local/chrome-profile-2 if initialized)')
            sp.add_argument('--no-second-profile', action='store_true', help='Disable automatic secondary Chrome Vibes profile')
            sp.add_argument('--fresh-vibes', action='store_true', help='Create fresh Vibes projects in both Chrome profiles before submitting')
            sp.add_argument('--all-scenes', action='store_true', help='With --fresh-vibes, also clear prior scene video selections and re-animate all scenes cleanly')
        if name == 'muse':
            sp.add_argument('--tabs-per-account', type=int, default=4, help='Concurrent fresh Muse.ai generation tabs per Chrome profile (default: 4)')
            sp.add_argument('--gap', type=float, default=2.0, help='Minimum seconds between Muse.ai submissions per account (default: 2s)')
            sp.add_argument('--second-profile', help='Optional secondary Chrome profile directory (defaults to .local/chrome-profile-2 if initialized)')
            sp.add_argument('--no-second-profile', action='store_true', help='Disable automatic secondary Chrome Muse profile')
            sp.add_argument('--fresh-muse', action='store_true', help='Clear unfinished Muse batch tracking before submitting')
            sp.add_argument('--all-scenes', action='store_true', help='Clear prior scene video selections and regenerate all scenes cleanly in Muse.ai')
        if name == 'video':
            sp.add_argument('--provider', choices=c.VIDEO_PROVIDERS, help='Override plan video_provider (vibes or muse)')
            sp.add_argument('--gap', type=float, default=None, help='Seconds between submissions per account (defaults: 95s Vibes, 2s Muse)')
            sp.add_argument('--in-flight', type=int, default=4, help='Maximum concurrent active Vibes batches per account (when using Vibes)')
            sp.add_argument('--tabs-per-account', type=int, default=4, help='Concurrent Muse.ai tabs per account (when using Muse, default: 4)')
            sp.add_argument('--second-profile', help='Optional secondary Chrome profile directory for 2x speed')
            sp.add_argument('--no-second-profile', action='store_true', help='Disable automatic secondary Chrome profile')
            sp.add_argument('--fresh-vibes', action='store_true', help='Create fresh Vibes projects before submitting')
            sp.add_argument('--fresh-muse', action='store_true', help='Clear unfinished Muse batch tracking before submitting')
            sp.add_argument('--all-scenes', action='store_true', help='Clear prior scene video selections and re-animate all scenes cleanly')
        if name == 'tts':
            sp.add_argument('--provider', choices=c.PROVIDERS)
            sp.add_argument('--voice')
            sp.add_argument('--direction')
            sp.add_argument('--chunk-mode', choices=('full', 'scene'), default='scene', help='Generate one paced clip per scene aligned to its exact video (scene, default) or contiguous narrative blocks (full)')
            sp.add_argument('--target-seconds', type=float, help='Optional target spoken duration in seconds (default fits naturally inside selected video clips)')
            sp.add_argument('--from-audio', help='Split and align a single full-script WAV file across all non-native scenes without opening Chrome')
            sp.add_argument('--force', action='store_true', help='Archive existing narration files to _backups and regenerate cleanly')
        if name == 'edit':
            sp.add_argument('--full-scenes', action='store_true', help='Keep full Vibes clip lengths without trimming trailing pauses')
            sp.add_argument('--min-trim-excess', type=float, default=0.10, help='Minimum seconds of excess trailing silence required before trimming a video clip (default: 0.10s)')
            sp.add_argument('--no-music', action='store_true', help='Disable background music bed for this render')
            sp.add_argument('--no-sfx', action='store_true', help='Disable ambient beds and situational SFX for this render')
            sp.add_argument('--sfx-gain-db', type=float, help='Situational SFX and ambient bed gain in dB (default: -8.0)')
            sp.add_argument('--no-deliver', action='store_true', help='Skip automatic Telegram upload after saving final MP4')
            sp.add_argument('--no-open', action='store_true', help='Skip automatically opening/revealing saved MP4 on this PC')
        if name in ('status', 'validate', 'preflight'):
            sp.add_argument('--json', action='store_true', help=argparse.SUPPRESS)
        if name == 'accept-script': sp.add_argument('--source', choices=('supplied','option-a','option-b','idea-1','idea-2','idea-3'), required=True)
        if name == 'append-scenes':
            sp.add_argument('--chunk', required=True, help='JSON file with script/scenes (and optional review_scenes) chunk')
            sp.add_argument('--option', choices=('option-a', 'option-b'), help='Script option slot whose combined text should stay synced')
        if name == 'gallery-decision':
            sp.add_argument('--text', required=True); sp.add_argument('--chat-id', required=True)
        if name == 'replacement-batch':
            sp.add_argument('--scene', type=int, required=True); sp.add_argument('--batch', required=True)
        if name == 'asset':
            sp.add_argument('--id', required=True); sp.add_argument('--file', required=True); sp.add_argument('--source-url', required=True)
            sp.add_argument('--source-width',type=int); sp.add_argument('--source-height',type=int)
            sp.add_argument('--evidence',help='Original-download, job and exact-file binding JSON; no visual-quality review required')
        if name == 'choose-voice':
            sp.add_argument('--speaker', required=True); sp.add_argument('--provider', choices=c.PROVIDERS, required=True); sp.add_argument('--voice-id', required=True)
        if name in ('review-take', 'select', 'audio', 'motion-prompt', 'trim-line'): sp.add_argument('--scene', type=int, required=True)
        if name == 'trim-line': sp.add_argument('--text', required=True, help='Trimmed Hindi line (<= 12 words) for an overlong non-supplied narration/offscreen scene')
        if name in ('review-take', 'select'):
            sp.add_argument('--batch', required=True); sp.add_argument('--take', type=int, choices=range(1, 5), required=True)
        if name == 'review-take':
            sp.add_argument('--url', required=True); sp.add_argument('--verdict', choices=('pass', 'reject'), required=True)
            sp.add_argument('--reviewed-by', choices=('agent', 'user'), required=True); sp.add_argument('--observations', required=True)
            sp.add_argument('--full-playback', action='store_true'); sp.add_argument('--native-sync-verified', action='store_true')
            sp.add_argument('--speech-only-verified', action='store_true')
        if name in ('select', 'audio'): sp.add_argument('--file', required=True)
        if name == 'audio':
            sp.add_argument('--text-file', required=True); sp.add_argument('--voice-id', required=True); sp.add_argument('--provider', choices=c.PROVIDERS, required=True)
            sp.add_argument('--verified-by', choices=('agent', 'user'), required=True); sp.add_argument('--evidence', required=True)
    return p


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _append_scene_chunk(path, plan, state, chunk_path, option_id=None):
    """Append consecutive script/scene (and optional semantic-review) chunks into an unapproved plan."""
    c.need(state.get('approval', {}).get('plan_sha256') != c.plan_hash(plan), 'Cannot append scenes after plan approval')
    chunk = c.read(Path(chunk_path).expanduser().resolve())
    c.need(isinstance(chunk, dict), 'Chunk file must contain a JSON object')
    script_chunk = chunk.get('script')
    scene_chunk = chunk.get('scenes')
    c.need(
        isinstance(script_chunk, list) and isinstance(scene_chunk, list) and scene_chunk,
        'Chunk JSON must contain non-empty script and scenes lists',
    )
    c.need(len(script_chunk) == len(scene_chunk), 'Chunk script and scenes lengths must match')
    existing_script = plan.setdefault('script', [])
    existing_scenes = plan.setdefault('scenes', [])
    c.need(len(existing_script) == len(existing_scenes), 'Existing plan script and scenes counts mismatch')
    next_num = (existing_scenes[-1]['scene'] + 1) if existing_scenes else 1
    expected_nums = list(range(next_num, next_num + len(scene_chunk)))
    c.need([row.get('scene') for row in script_chunk] == expected_nums, f'Chunk script scenes must be numbered {expected_nums[0]}..{expected_nums[-1]}')
    c.need([row.get('scene') for row in scene_chunk] == expected_nums, f'Chunk scenes must be numbered {expected_nums[0]}..{expected_nums[-1]}')
    old_script_snapshot = list(existing_script)
    existing_script.extend(script_chunk)
    existing_scenes.extend(scene_chunk)
    options = plan.get('script_options') or []
    full_option_text = ' '.join(' '.join(str(row.get('text') or '').split()) for row in existing_script)
    target_opt = None
    if option_id:
        opt_index = {'option-a': 0, 'option-b': 1}.get(option_id)
        if opt_index is not None and opt_index < len(options):
            target_opt = options[opt_index]
    elif len(options) == 1:
        target_opt = options[0]
    elif options and old_script_snapshot:
        for opt in options:
            if c.script_matches(str(opt.get('text') or ''), old_script_snapshot):
                target_opt = opt
                break
    if isinstance(target_opt, dict):
        target_opt['text'] = full_option_text
    c.validate(plan)
    c.save(path, plan)
    new_hash = c.plan_hash(plan)
    review_chunk = chunk.get('review_scenes')
    if isinstance(review_chunk, list) and review_chunk:
        c.need([row.get('scene') for row in review_chunk] == expected_nums, f'Chunk review_scenes must be numbered {expected_nums[0]}..{expected_nums[-1]}')
        review_path = path.parent / 'semantic-review.json'
        review_doc = c.read(review_path) if review_path.exists() else {}
        if not isinstance(review_doc, dict):
            review_doc = {}
        prior_reviews = [r for r in (review_doc.get('scenes') or []) if isinstance(r, dict) and isinstance(r.get('scene'), int) and r['scene'] < next_num]
        prior_reviews.extend(review_chunk)
        review_doc['plan_sha256'] = new_hash
        review_doc['scenes'] = prior_reviews
        c.save(review_path, review_doc)
    from runtime.plan_checks import duration_requirements
    req = duration_requirements(plan)
    total_words = sum(len((row.get('text') or '').split()) for row in existing_script)
    return {
        'appended_scenes': len(scene_chunk),
        'total_scenes': len(existing_scenes),
        'total_words': total_words,
        'plan_sha256': new_hash,
        'duration_requirements': {'min_scenes': req[0], 'min_words': req[1]} if req else None,
    }


DEFAULT_AI_STUDIO_VOICES = [
    {'id': 'Riko', 'name': 'Riko'},
]


def _seed_default_config(cfg, *, skip_intro=False, skip_logo=False, refresh_voices=False, explicit_skip_intro=False, explicit_skip_logo=False):
    """Populate safe first-run audio/intro/logo defaults on .local/config.json without clobbering user choices unless explicitly requested."""
    prefs = cfg.setdefault('preferences', {})
    prefs.setdefault('audio_provider', 'google-ai-studio')
    prefs.setdefault('voices', {}).setdefault('NARRATOR', {'provider': 'google-ai-studio', 'id': 'Riko', 'name': 'Riko'})
    if explicit_skip_intro:
        prefs['skip_intro'] = True
    elif skip_intro and not cfg.get('intro') and 'skip_intro' not in prefs:
        prefs['skip_intro'] = True
    if explicit_skip_logo:
        prefs['skip_logo'] = True
    elif (skip_logo or skip_intro) and not cfg.get('logo') and 'skip_logo' not in prefs:
        prefs['skip_logo'] = True
    if refresh_voices:
        voices = cfg.setdefault('voices', {})
        existing = voices.get('google-ai-studio') or {}
        if not c.recent(existing.get('observed_at')):
            voices['google-ai-studio'] = {
                'provider': 'google-ai-studio',
                'observed_at': c.now(),
                'account_scope': 'selected-chrome-profile',
                'partial': True,
                'voices': list(DEFAULT_AI_STUDIO_VOICES),
            }
    return cfg


def doctor():
    import importlib.util
    from runtime.settings import credentials

    creds = credentials()
    cfg = c.config()
    prefs = cfg.get('preferences', {})
    versions = {}
    for name in ('ffmpeg', 'ffprobe'):
        tool = c.binary(name)
        versions[name] = c.execute([tool, '-version']).stdout.splitlines()[0] if tool else None
    c.LOCAL.mkdir(exist_ok=True)
    probe = c.LOCAL / '.write-probe'
    probe.write_text('ok', encoding='utf-8'); probe.unlink()
    return {
        'python': platform.python_version(),
        'python_supported': (3, 11) <= sys.version_info[:2] < (3, 14),
        'local_files_writable': True,
        'tools': versions,
        'playwright_installed': importlib.util.find_spec('playwright') is not None,
        'chrome_profile': str(c.LOCAL / 'chrome-profile'),
        'chrome_profile_ready': (c.LOCAL / 'chrome-profile').is_dir(),
        'vibes_second_profile': str(c.LOCAL / 'chrome-profile-2'),
        'vibes_second_profile_ready': ((c.LOCAL / 'chrome-profile-2' / 'Default').is_dir() or (c.LOCAL / 'chrome-profile-2' / 'Local State').is_file()),
        'env_exists': (c.ROOT / '.env').is_file(),
        'nvidia_key_configured': bool((creds.get('NVIDIA_API_KEY') or '').strip()),
        'gemini_key_configured': bool((creds.get('GEMINI_API_KEY') or '').strip()),
        'telegram_token_configured': bool((creds.get('TELEGRAM_BOT_TOKEN') or '').strip()),
        'telegram_owner_paired': str(creds.get('TELEGRAM_ALLOWED_USERS', '')).strip().isdigit(),
        'intro_configured': bool(cfg.get('intro')),
        'skip_intro': prefs.get('skip_intro'),
        'logo_configured': bool(cfg.get('logo')),
        'skip_logo': prefs.get('skip_logo'),
        'bgm_mode': 'skipped' if prefs.get('skip_bgm') else (cfg.get('bgm', {}).get('id') or prefs.get('bgm_id') or 'auto'),
        'sfx_gain_db': prefs.get('sfx_gain_db', -8.0),
        'hermes_configured': (c.LOCAL / 'hermes-home/config.yaml').is_file(),
        'onboarding_blockers': c.onboarding_errors(),
        'required_keys': ['NVIDIA_API_KEY', 'TELEGRAM_BOT_TOKEN'],
    }


def main():
    args = parser().parse_args()
    try:
        c.need(sys.version_info >= (3, 10), 'Python 3.10 or later required')
        command = args.command
        if command in ('doctor', 'setup'):
            if command == 'setup':
                c.LOCAL.mkdir(exist_ok=True); c.PROJECTS.mkdir(exist_ok=True)
                cfg = c.config()
                _seed_default_config(
                    cfg,
                    skip_intro=bool(getattr(args, 'skip_intro', False)),
                    skip_logo=bool(getattr(args, 'skip_logo', False)),
                    explicit_skip_intro=bool(getattr(args, 'skip_intro', False)),
                    explicit_skip_logo=bool(getattr(args, 'skip_logo', False)),
                )
                if not (c.LOCAL/'config.json').exists() or getattr(args, 'skip_intro', False) or getattr(args, 'skip_logo', False):
                    c.save(c.LOCAL/'config.json', cfg)
                if args.install_tools and not all(c.binary(n) for n in ('ffmpeg', 'ffprobe')):
                    if platform.system() == 'Windows' and shutil.which('winget'):
                        # No silent agreement acceptance or elevation flags.
                        c.execute(['winget', 'install', '--id', 'Gyan.FFmpeg', '--exact', '--source', 'winget'])
                    elif platform.system() == 'Darwin':
                        brew = shutil.which('brew') or shutil.which('brew', path='/opt/homebrew/bin:/usr/local/bin')
                        if brew:
                            c.execute([brew, 'install', 'ffmpeg'])
                    else:
                        print('Install FFmpeg/FFprobe through your official OS package manager, then run doctor.', file=sys.stderr)
            result = doctor(); emit(result)
            if not all(result['tools'].values()): raise ValueError('FFmpeg/FFprobe unavailable on current PATH; restart terminal after installation if necessary')
            return
        if command == 'intro':
            src = Path(args.file).expanduser().resolve()
            _, _, duration = c.media(src, 'video'); c.media(src, 'audio')
            c.need(4.99 <= duration <= 6.01, 'Intro must be 5–6 seconds with audio')
            out = c.LOCAL/'intro'/f'intro-{c.digest(src)[:12]}{src.suffix.lower()}'
            out.parent.mkdir(parents=True, exist_ok=True)
            if not out.exists(): shutil.copy2(src, out)
            cfg = c.config(); cfg['intro'] = {'file': out.relative_to(c.LOCAL).as_posix(), 'sha256': c.digest(out), 'duration_seconds': duration}
            cfg.setdefault('preferences', {})['skip_intro'] = False
            c.save(c.LOCAL/'config.json', cfg); emit(cfg['intro']); return
        if command == 'logo':
            src = Path(args.file).expanduser().resolve()
            c.need(src.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'), 'Channel logo must be a PNG, JPG, or WebP image')
            vstream = c.probe_image(src)
            w, h = int(vstream['width']), int(vstream['height'])
            out = c.LOCAL/'logo'/f'logo-{c.digest(src)[:12]}{src.suffix.lower()}'
            out.parent.mkdir(parents=True, exist_ok=True)
            if not out.exists(): shutil.copy2(src, out)
            cfg = c.config(); cfg['logo'] = {'file': out.relative_to(c.LOCAL).as_posix(), 'sha256': c.digest(out), 'width': w, 'height': h}
            cfg.setdefault('preferences', {})['skip_logo'] = False
            c.save(c.LOCAL/'config.json', cfg); emit(cfg['logo']); return
        if command == 'bgm':
            from runtime.audio_director import AUDIO_EXTENSIONS, MAX_BGM_GAIN_DB, MIN_BGM_GAIN_DB, load_catalog, resolve_sfx_gain_db

            cat = load_catalog()
            cfg = c.config()
            prefs = cfg.setdefault('preferences', {})
            if args.list:
                emit({
                    'active': {
                        'skip_bgm': bool(prefs.get('skip_bgm')),
                        'pinned_file': cfg.get('bgm'),
                        'pinned_mood': prefs.get('bgm_id'),
                        'sfx_gain_db': resolve_sfx_gain_db(None, cfg),
                    },
                    'bgm': [{'id': b['id'], 'mood': b.get('mood'), 'description': b.get('description')} for b in cat.get('bgm', [])],
                    'beds': [b['id'] for b in cat.get('beds', [])],
                    'spots': [s['id'] for s in cat.get('spots', [])],
                }); return
            if args.sfx_gain_db is not None:
                prefs['sfx_gain_db'] = resolve_sfx_gain_db(args.sfx_gain_db, cfg)
            if args.skip:
                prefs['skip_bgm'] = True
            elif args.auto:
                cfg.pop('bgm', None)
                prefs.pop('bgm_id', None)
                prefs['skip_bgm'] = False
            elif args.mood:
                valid = {b['id']: b for b in cat.get('bgm', [])}
                c.need(args.mood in valid, f"Unknown BGM mood ID: {args.mood}. Run `studio.py bgm --list`.")
                cfg.pop('bgm', None)
                prefs['bgm_id'] = args.mood
                prefs['skip_bgm'] = False
            elif args.file:
                src = Path(args.file).expanduser().resolve()
                c.need(src.suffix.lower() in AUDIO_EXTENSIONS, f'BGM must be one of {AUDIO_EXTENSIONS}')
                _, _, dur = c.media(src, 'audio')
                c.need(dur >= 1.0, 'BGM audio file must be at least 1 second long')
                out = c.LOCAL / 'bgm' / f'bgm-{c.digest(src)[:12]}{src.suffix.lower()}'
                out.parent.mkdir(parents=True, exist_ok=True)
                if not out.exists(): shutil.copy2(src, out)
                gain = -19.0 if args.gain_db is None else max(MIN_BGM_GAIN_DB, min(MAX_BGM_GAIN_DB, float(args.gain_db)))
                cfg['bgm'] = {'id': f'custom_{src.stem}', 'file': out.relative_to(c.LOCAL).as_posix(), 'sha256': c.digest(out), 'gain_db': gain}
                prefs.pop('bgm_id', None)
                prefs['skip_bgm'] = False
            c.save(c.LOCAL / 'config.json', cfg)
            emit({'bgm': cfg.get('bgm'), 'bgm_id': prefs.get('bgm_id'), 'skip_bgm': bool(prefs.get('skip_bgm')), 'sfx_gain_db': resolve_sfx_gain_db(None, cfg)}); return
        if command == 'openverse-search':
            from runtime.openverse_audio import fetch_and_prepare_openverse_asset, search_openverse_audio

            if args.download:
                hit = fetch_and_prepare_openverse_asset(args.q, kind=args.kind)
                emit({'query': args.q, 'kind': args.kind, 'downloaded': hit})
            else:
                rows = search_openverse_audio(args.q, kind=args.kind, page_size=8)
                emit({
                    'query': args.q,
                    'kind': args.kind,
                    'count': len(rows),
                    'results': [
                        {
                            'id': r.get('id'),
                            'title': r.get('title'),
                            'source': r.get('source'),
                            'license': r.get('license'),
                            'duration_sec': round(float(r.get('duration') or 0) / 1000.0, 2),
                            'url': r.get('url'),
                            'attribution': r.get('foreign_landing_url'),
                        }
                        for r in rows[:6]
                    ],
                })
            return
        if command == 'browser-check':
            c.valid_url(args.url, args.service); c.text(args.evidence, 'browser evidence')
            cfg = c.config(); cfg.setdefault('browser', {})[args.service] = {'url': args.url, 'evidence': args.evidence, 'observed_at': c.now()}
            c.save(c.LOCAL/'config.json', cfg); emit({'recorded': args.service, 'note': 'Agent attestation; not a terminal browser-access test'}); return
        if command == 'voices':
            cfg = c.config()
            if args.import_file:
                inventory = c.read(args.import_file)
                provider = inventory.get('provider')
                c.need(provider in c.PROVIDERS and c.recent(inventory.get('observed_at')), 'Unknown provider or stale voice inventory')
                c.text(inventory.get('account_scope'), 'account_scope')
                c.need(type(inventory.get('partial')) is bool, 'partial must be true or false')
                items = inventory.get('voices')
                c.need(isinstance(items, list) and items, 'Voice inventory must contain actual UI choices')
                ids = set()
                for item in items:
                    c.text(item.get('id'), 'voice id'); c.text(item.get('name'), 'voice name')
                    c.need(item['id'] not in ids, 'Duplicate voice id'); ids.add(item['id'])
                cfg.setdefault('voices', {})[provider] = inventory
                c.save(c.LOCAL/'config.json', cfg)
            emit(cfg.get('voices', {})); return
        if command == 'onboarding-status':
            errors = c.onboarding_errors(); emit({'ready': not errors, 'blockers': errors})
            c.need(not errors, 'Onboarding incomplete'); return
        if command == 'login':
            from runtime.browser_session import default_profile_dir, detect_secondary_profile, finish_login_sessions, launch_login_sessions
            if args.profile_dir or args.vibes_only or args.chatgpt_only:
                default_count = 1
            elif args.muse_only:
                default_count = 2 if detect_secondary_profile(default_profile_dir()) else 1
            else:
                default_count = 2
            login_count = args.count if args.count is not None else default_count
            if args.finish:
                result = finish_login_sessions(count=args.count, profile_dir=args.profile_dir, vibes_only=args.vibes_only, muse_only=args.muse_only, chatgpt_only=args.chatgpt_only)
            elif args.detach:
                result = launch_login_sessions(count=login_count, profile_dir=args.profile_dir, vibes_only=args.vibes_only, muse_only=args.muse_only, chatgpt_only=args.chatgpt_only, detach=True)
                emit(result); return
            else:
                result = launch_login_sessions(count=login_count, profile_dir=args.profile_dir, vibes_only=args.vibes_only, muse_only=args.muse_only, chatgpt_only=args.chatgpt_only, detach=False)

            cfg = c.config()
            if args.chatgpt_only:
                cfg.setdefault('browser', {})['chatgpt'] = {
                    'url': 'https://chatgpt.com/',
                    'evidence': 'Persistent .local/chrome-profile ChatGPT login session',
                    'observed_at': c.now(),
                }
            elif args.muse_only:
                prim_prof = str(Path(result.get('primary_profile') or result.get('profile')).resolve())
                prim_key = 'muse_secondary' if result.get('is_secondary') else 'muse'
                cfg.setdefault('browser', {})[prim_key] = {
                    'url': 'https://muse.ai/',
                    'profile': prim_prof,
                    'evidence': f'Persistent {prim_prof} Muse login session',
                    'observed_at': c.now(),
                }
                if result.get('secondary_saved') and result.get('secondary_profile'):
                    sec_prof = str(Path(result['secondary_profile']).resolve())
                    cfg.setdefault('browser', {})['muse_secondary'] = {
                        'url': 'https://muse.ai/',
                        'profile': sec_prof,
                        'evidence': f'Persistent {sec_prof} Muse login session',
                        'observed_at': c.now(),
                    }
            elif result.get('is_secondary') or (args.vibes_only and not result.get('secondary_saved')):
                sec_prof = str(Path(result.get('primary_profile') or result.get('profile')).resolve())
                key = 'vibes_secondary' if result.get('is_secondary') else 'vibes'
                cfg.setdefault('browser', {})[key] = {
                    'url': 'https://vibes.ai/',
                    'profile': sec_prof,
                    'evidence': f'Persistent {sec_prof} Vibes login session',
                    'observed_at': c.now(),
                }
            else:
                for service, url in (('chatgpt', 'https://chatgpt.com/'), ('flow', 'https://flow.google.com/'), ('vibes', 'https://vibes.ai/'), ('google-ai-studio', 'https://aistudio.google.com/generate-speech')):
                    cfg.setdefault('browser', {})[service] = {'url': url, 'evidence': 'Persistent .local/chrome-profile login session', 'observed_at': c.now()}
                if result.get('secondary_saved') and result.get('secondary_profile'):
                    sec_prof = str(Path(result['secondary_profile']).resolve())
                    cfg.setdefault('browser', {})['vibes_secondary'] = {
                        'url': 'https://vibes.ai/',
                        'profile': sec_prof,
                        'evidence': f'Persistent {sec_prof} Vibes login session',
                        'observed_at': c.now(),
                    }
                _seed_default_config(cfg, skip_intro=True, refresh_voices=True)
            c.save(c.LOCAL/'config.json', cfg)
            result['onboarding_blockers'] = c.onboarding_errors()
            emit(result); return
        if command == 'new':
            duration = None if args.source == 'supplied' else args.duration
            c.need(args.source == 'supplied' or (duration is not None and 15 <= duration <= 3600), 'For a scratch story, ask duration first and pass --duration in seconds')
            slug = re.sub(r'[^a-z0-9]+', '-', args.title.lower()).strip('-')[:45] or 'hindi-horror'
            folder = c.PROJECTS/f'{slug}-{uuid.uuid4().hex[:8]}'
            folder.mkdir(parents=True)
            workflow_mode = 'legacy' if args.source == 'supplied' else args.workflow
            plan = {'format': 'antigravity.horror.v1', 'title': args.title, 'target_seconds': duration, 'script_source': args.source,
                    'video_provider': args.video_provider, 'workflow_mode': workflow_mode,
                    'script_options': [], 'script': [], 'characters': [], 'backgrounds': [], 'scenes': []}
            c.save(folder/'plan.json', plan); c.save(folder/'state.json', {'created_at': c.now()})
            from runtime.run_lifecycle import bind_new_project
            bind_new_project(folder/'plan.json',args.request_id)
            next_msg = (
                'Run chatgpt-ideas to generate 3 story ideas on chatgpt.com and send clickable Telegram buttons.'
                if workflow_mode == 'chatgpt'
                else 'Ask for supplied script or write two complete options, obtain choice/approval, then fill the plan.'
            )
            emit({'project': str(folder/'plan.json'), 'video_provider': args.video_provider, 'workflow_mode': workflow_mode, 'next': next_msg}); return
        if command=='resume':
            from runtime.run_lifecycle import resume_project
            selected,_,_=c.project(args.project)
            resume_project(selected);emit({'resumed_project':str(selected),'new_generation':False});return
        project_file = args.project or c.config().get('current_project')
        c.need(project_file, 'No current project. Create a project with new or pass --project.')
        path, plan, state = c.project(project_file)
        if command not in ('status','validate','preflight'):
            from runtime.run_lifecycle import require_active
            require_active(path)
        if command == 'status':
            try: c.ready(path, plan, state); next_step = 'Ready to edit or inspect saved delivery'
            except (ValueError, KeyError, TypeError) as error: next_step = str(error)
            emit({'project': str(path), 'next': next_step, 'approval_current': state.get('approval', {}).get('plan_sha256') == c.plan_hash(plan), 'delivery': state.get('delivery')}); return
        if command == 'chatgpt-ideas':
            from runtime.chatgpt_runner import generate_ideas
            emit(generate_ideas(path, category=args.category or '', idea_count=args.count, send_telegram=not args.no_telegram)); return
        if command == 'chatgpt-build':
            from runtime.chatgpt_runner import build_from_chatgpt
            emit(build_from_chatgpt(path, idea_choice=args.idea, language=args.language)); return
        if command == 'draft-options':
            from runtime.storyboard_builder import draft_story_options
            emit(draft_story_options(path, concept=args.concept or '')); return
        if command == 'build-storyboard':
            from runtime.storyboard_builder import build_storyboard
            from runtime.run_lifecycle import require_active
            emit(build_storyboard(path, source=args.source, check_active_fn=require_active)); return
        if command == 'append-scenes':
            emit(_append_scene_chunk(path, plan, state, args.chunk, getattr(args, 'option', None))); return
        c.validate(plan)
        if command == 'validate':
            from runtime.plan_checks import duration_requirements
            req = duration_requirements(plan)
            total_words = sum(len((row.get('text') or '').split()) for row in plan.get('script', []))
            emit({
                'valid': True,
                'plan_sha256': c.plan_hash(plan),
                'scenes': len(plan['scenes']),
                'words': total_words,
                'duration_requirements': {'min_scenes': req[0], 'min_words': req[1]} if req else None,
                'semantic_review': 'Agent must check Hindi/action/continuity before approval',
            }); return
        if command == 'preflight':
            emit({'project': str(path), 'target_seconds': plan['target_seconds'],
                  'approval_current': state.get('approval', {}).get('plan_sha256') == c.plan_hash(plan),
                  'onboarding_blockers': c.onboarding_errors()}); return
        if command == 'accept-script':
            from runtime.plan_checks import duration_requirements
            req = duration_requirements(plan)
            if args.source != 'supplied' and req:
                min_scenes, _min_words = req
                actual_scenes = len(plan.get('scenes', []))
                c.need(
                    actual_scenes >= min_scenes,
                    f"Target duration is {plan['target_seconds']}s (~5s per Vibes clip), requiring at least {min_scenes} scenes (got {actual_scenes}). Expand script or append chunks with `studio.py append-scenes`.",
                )
            c.accept_plan(plan,state,args.source)
            c.update(path, state); emit({'accepted_script':args.source}); return
        c.approved(plan, state)
        if command == 'flow-agent':
            from runtime.flow_agent_runner import run_flow_agent
            emit(run_flow_agent(path, send_gallery=not args.no_gallery)); return
        if command == 'flow':
            if plan.get('workflow_mode') == 'chatgpt' and not getattr(args, 'legacy_flow', False):
                from runtime.flow_agent_runner import run_flow_agent
                emit(run_flow_agent(path, send_gallery=not args.no_gallery)); return
            from runtime.flow_runner import run_flow
            emit(run_flow(path, send_gallery=not args.no_gallery)); return
        if command in ('vibes', 'muse', 'video'):
            secondary = False if args.no_second_profile else args.second_profile
            provider = (
                (args.provider or plan.get('video_provider') or 'vibes')
                if command == 'video'
                else command
            )
            c.need(provider in c.VIDEO_PROVIDERS, f'Unsupported video_provider: {provider}')
            if provider == 'muse':
                from runtime.muse_runner import run_muse
                emit(run_muse(
                    path,
                    tabs_per_account=args.tabs_per_account,
                    submit_gap_seconds=2.0 if args.gap is None else float(args.gap),
                    secondary_profile_dir=secondary,
                    fresh_muse=bool(getattr(args, 'fresh_muse', False)),
                    clear_selections=bool(args.all_scenes),
                )); return
            from runtime.vibes_runner import run_vibes
            gap_val = 95.0 if args.gap is None else float(args.gap)
            emit(run_vibes(
                path,
                submit_gap_seconds=min(100.0, gap_val),
                max_in_flight=args.in_flight,
                secondary_profile_dir=secondary,
                fresh_vibes=bool(getattr(args, 'fresh_vibes', False)),
                clear_selections=bool(args.all_scenes),
                min_takes_to_review=3,
                pick_best=True,
            )); return
        if command == 'tts-provider':
            from runtime import intake_callbacks
            emit(intake_callbacks.send_tts_provider_card(path)); return
        if command == 'tts':
            from runtime.tts_runner import run_tts
            kwargs = {'chunk_mode': args.chunk_mode, 'force': bool(args.force)}
            if args.provider: kwargs['provider'] = args.provider
            if args.voice: kwargs['voice_name'] = args.voice
            if args.direction: kwargs['voice_direction'] = args.direction
            if args.target_seconds is not None: kwargs['target_seconds'] = args.target_seconds
            if args.from_audio: kwargs['from_audio'] = args.from_audio
            emit(run_tts(path, **kwargs)); return
        if command == 'trim-line':
            emit(c.retime_scene_text(path, plan, state, args.scene, args.text)); return
        current = c.plan_hash(plan)
        if command.startswith('gallery-'):
            from . import gallery
            if command == 'gallery-prepare': emit(gallery.prepare(path, plan, state)); return
            from runtime.settings import credentials
            secrets = credentials(); owner = secrets.get('TELEGRAM_ALLOWED_USERS','')
            c.need(owner.isdigit(), 'Bind the single Telegram owner in onboarding first')
            if command == 'gallery-decision':
                emit(gallery.decide(path, plan, state, args.text, actor=args.chat_id, owner=owner)); return
            from runtime.telegram_api import Telegram
            emit(gallery.send(path, plan, state, Telegram(secrets.get('TELEGRAM_BOT_TOKEN')), owner)); return
        if command in ('motion-prompt','review-take','select','replacement-batch'):
            from .gallery import require_continue
            require_continue(path, plan, state)
        if command == 'replacement-batch':
            from runtime.settings import credentials
            c.line_for(plan,args.scene); c.text(args.batch,'batch id')
            limit=int(credentials().get('MAX_REPLACEMENT_BATCHES','1'))
            c.need(0 <= limit <= 5,'MAX_REPLACEMENT_BATCHES must be 0–5')
            batches=state.setdefault('replacement_batches',{}).setdefault(str(args.scene),[])
            if args.batch not in batches:
                c.need(len(batches)<limit,'Automatic replacement budget reached; report the failed scene without a permission loop')
                batches.append(args.batch);c.update(path,state)
            emit({'recorded_replacement_batch':args.batch});return
        if command == 'motion-prompt':
            line, scene = c.line_for(plan, args.scene)
            print(scene['motion_prompt']); return
        if command == 'asset':
            ids = {x['id'] for x in plan['characters']+plan['backgrounds']} | {f'opening-{s["scene"]:03}' for s in plan['scenes']}
            c.need(args.id in ids, 'Unknown asset id')
            c.valid_url(args.source_url, 'flow')
            c.need(Path(args.file).suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'), 'Reference/opening assets must be still PNG/JPG/WebP images')
            from runtime.media_files import validate_image_download
            validate_image_download(args.file)
            # Validate still image decoding through FFprobe, without retaining private source metadata.
            info = c.probe(args.file)
            c.need(any(s['codec_type'] == 'video' and s.get('width', 0) > 0 for s in info['streams']), 'Image file is not readable')
            c.need((args.source_width is None)==(args.source_height is None),'Provide both original source dimensions together')
            if args.source_width is not None:
                c.need(args.source_width>0 and args.source_height>0,'Original source dimensions must be positive')
                image=next(s for s in info['streams'] if s['codec_type']=='video')
                c.need((image['width'],image['height'])==(args.source_width,args.source_height),
                       'Downloaded dimensions differ from the observed original. Do not register a scaled preview, browser screenshot or guessed crop; save the original image.')
            count = json.loads(c.execute([c.binary('ffprobe'), '-v', 'error', '-count_frames', '-select_streams', 'v:0', '-show_entries', 'stream=nb_read_frames', '-of', 'json', args.file]).stdout)
            c.need(count['streams'][0].get('nb_read_frames') == '1', 'Opening/reference asset must be one still frame, not an animation')
            provenance={'status':'unverified'}
            from runtime.operation_store import queue_file, active_revision
            ledger_file=queue_file(path.parent,active_revision(path.parent))
            controller_asset=ledger_file.exists() and c.read(ledger_file).get('jobs',{}).get(args.id,{}).get('controller') is True
            c.need(args.evidence,'Every image asset requires --evidence binding the original download, accepted provider job and exact file; this is a technical check, not visual review')
            if args.evidence:
                from runtime.asset_evidence import verify_asset
                compiled=c.read(path.parent/'visual-prompts.json')
                c.need(compiled.get('plan_sha256')==current,'Recompile prompts before importing asset evidence')
                packet=compiled['images'][args.id]
                expected={'asset_id':args.id,'prompt_sha256':c.plan_hash(packet),
                          'dependencies':{key:state['assets'][key]['sha256'] for key in packet.get('references',[])}}
                c.need(ledger_file.exists(),'Reserve and record actual job acceptance before importing an image')
                job=c.read(ledger_file).get('jobs',{}).get(args.id,{})
                c.need(job.get('status')=='accepted' and job.get('receipt'),'Import only the accepted job for this asset')
                c.need(job.get('plan_sha256')==current and job.get('prompt_sha256')==expected['prompt_sha256'] and job.get('dependencies')==expected['dependencies'],
                       'Accepted job plan, prompt or reference hashes changed; reconcile the original job before importing')
                from urllib.parse import urlparse
                source_path=urlparse(args.source_url).path
                project_match=re.search(r'/project/([A-Za-z0-9_-]+)(?:/|$)',source_path)
                media_match=re.search(r'/edit/([A-Za-z0-9_-]+)(?:/|$)',source_path)
                source_media=media_match[1] if media_match else job.get('provider_media_id')
                c.need(project_match and source_media,'Bind the selected original with its project and exact media URL or observed job output ID')
                if job.get('provider_media_id'):
                    c.need(job['provider_media_id']==source_media,'Selected download identity differs from the accepted job output')
                context_file=path.parent/'browser-context.json'
                if context_file.exists():
                    c.need(c.read(context_file).get('project_id')==project_match[1],'Selected download belongs to another Flow project')
                expected.update(provider_project_id=project_match[1],submission_receipt=job['receipt'],provider_media_id=source_media)
                if controller_asset:
                    job=c.read(ledger_file)['jobs'][args.id]
                    context=c.read(path.parent/'browser-context.json')
                    c.need(job.get('status')=='accepted' and job.get('provider_media_id'),'Inspect the accepted job and bind its output before importing')
                    expected.update(provider_project_id=context['project_id'],submission_receipt=job['receipt'],provider_media_id=job['provider_media_id'])
                proof=verify_asset(Path(args.file),expected,c.read(args.evidence))
                c.need(proof['ready'],'; '.join(proof['errors']))
                provenance=proof['provenance']
            item = c.import_file(path, args.file, 'assets', args.id)
            item.update(plan_sha256=current, source_url=args.source_url)
            item['provenance']=provenance
            if provenance['status']=='verified-original':item['provider_asset_id']=provenance['provider_media_id']
            state.setdefault('assets', {})[args.id] = item
        elif command == 'choose-voice':
            c.need(args.speaker in {r['speaker'] for r in plan['script']}, 'Unknown script speaker')
            inv = c.config().get('voices', {}).get(args.provider, {})
            c.need(c.recent(inv.get('observed_at')), 'Refresh voice inventory before selection')
            voice = next((v for v in inv.get('voices', []) if v['id'] == args.voice_id), None)
            c.need(voice, 'Voice is not in the observed account inventory')
            item = {'provider': args.provider, 'id': args.voice_id, 'name': voice['name'], 'plan_sha256': current, 'chosen_at': c.now()}
            state.setdefault('voices', {})[args.speaker] = item
        elif command == 'review-take':
            vp = plan.get('video_provider') or 'vibes'
            if any(d in str(args.url).lower() for d in c.DOMAINS.get('muse', ())):
                vp = 'muse'
            elif any(d in str(args.url).lower() for d in c.DOMAINS.get('vibes', ())):
                vp = 'vibes'
            c.line_for(plan, args.scene); c.valid_url(args.url, vp); c.text(args.batch, 'batch')
            c.need(args.full_playback, 'Full playback review required; a thumbnail or sampled screenshot is insufficient')
            observations = c.read(args.observations)
            for key in ('start', 'middle', 'end', 'motion', 'speech', 'continuity'):
                c.text(observations.get(key), f'review observation {key}')
            if args.native_sync_verified: c.need(plan['scenes'][args.scene-1]['audio_mode'] == 'native', 'Native sync flag only applies to native dialogue')
            item = {'url': args.url, 'verdict': args.verdict, 'reviewed_by': args.reviewed_by, 'full_playback': True,
                    'observations': observations, 'native_sync_verified': args.native_sync_verified,
                    'speech_only_verified': args.speech_only_verified, 'input_sha256': c.input_fingerprint(path, plan, state, args.scene), 'plan_sha256': current, 'at': c.now()}
            state.setdefault('reviews', {}).setdefault(str(args.scene), {}).setdefault(args.batch, {})[str(args.take)] = item
        elif command == 'select':
            c.line_for(plan, args.scene)
            reviews = state.get('reviews', {}).get(str(args.scene), {}).get(args.batch, {})
            inputs = c.input_fingerprint(path, plan, state, args.scene)
            if set(reviews) == {'1'}:
                vp = 'muse'
                c._validate_batch_reviews(args.scene, reviews, current, inputs, ('1',))
            else:
                vp = plan.get('video_provider') or 'vibes'
                c.need(vp in c.VIDEO_PROVIDERS, f'Unsupported video_provider: {vp}')
                c.validate_vibes_batch_reviews(args.scene, reviews, current, inputs)
            selected = reviews[str(args.take)]; c.need(selected['verdict'] == 'pass', 'Cannot select a rejected take')
            c.media(args.file, 'video')
            item = c.import_file(path, args.file, 'videos', f'scene-{args.scene:03}-take-{args.take}')
            item.update(batch=args.batch, take=args.take, provider=vp, source_url=selected['url'], review_sha256=c.plan_hash(selected), plan_sha256=current)
            state.setdefault('selections', {})[str(args.scene)] = item
        elif command == 'audio':
            line, scene = c.line_for(plan, args.scene)
            c.need(scene['audio_mode'] not in ('native', 'ambient'), 'Native character dialogue or ambient SFX beat stays with the selected source video')
            supplied = Path(args.text_file).read_text(encoding='utf-8-sig').rstrip('\r\n')
            c.need(supplied == line['text'], 'Audio text must match the locked Hindi line exactly')
            voice = state.get('voices', {}).get(line['speaker'], {})
            c.need(voice.get('plan_sha256') == current and voice.get('provider') == args.provider and voice.get('id') == args.voice_id, 'Choose this exact provider/voice first')
            c.media(args.file, 'audio'); c.text(args.evidence, 'listening review evidence')
            item = c.import_file(path, args.file, 'audio', f'scene-{args.scene:03}')
            item.update(plan_sha256=current, voice=voice.copy(), text_sha256=hashlib.sha256(line['text'].encode()).hexdigest(), verified_by=args.verified_by, evidence=args.evidence)
            state.setdefault('audio', {})[str(args.scene)] = item
        elif command in ('ready', 'edit'):
            c.ready(path, plan, state)
            if command == 'ready': emit({'ready': True, 'scenes': len(plan['scenes'])}); return
            from .editor import render
            delivery = render(
                path,
                plan,
                state,
                keep_full_scenes=bool(args.full_scenes),
                min_trim_excess=args.min_trim_excess,
                add_music=False if args.no_music else None,
                add_sfx=False if args.no_sfx else None,
                sfx_gain_db=args.sfx_gain_db,
            )
            if not args.no_deliver:
                from runtime import notifications
                delivery = notifications.deliver_final_video(
                    path,
                    delivery=delivery,
                    reveal_on_pc=not args.no_open,
                )
            elif not args.no_open:
                from runtime import notifications
                delivery['revealed_on_pc'] = bool(notifications.reveal_video_on_pc(delivery['video_path']).get('revealed'))
            emit(delivery); return
        c.update(path, state); emit({'recorded': command, 'project': str(path)})
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, json.JSONDecodeError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        sys.exit(1)
