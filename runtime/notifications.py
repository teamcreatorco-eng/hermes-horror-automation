"""Send deduplicated milestones, clickable story options, single-message live progress, or actionable errors."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from runtime import operation_store as store
from runtime import settings as _settings
from runtime.settings import credentials
from runtime.telegram_api import Telegram
from studio import core as c

_SECRET_RE=re.compile(r'nvapi-|\b\d{8,12}:[A-Za-z0-9_-]{25,}|gh[opusr]_[A-Za-z0-9]{20,}|https?://\S+[?&](?:token|key|secret)=',re.I)

_DEFAULT_STAGE_TEXT={
    'storyboard':'Generating your storyboard...',
    'images':'Generating your images...',
    'videos':'Generating your videos...',
    'audio':'Generating voiceover...',
    'edit':'Assembling final video...',
}


_ORIG_CREDENTIALS=credentials


def _effective_credentials():
    if (credentials is not _ORIG_CREDENTIALS) or (_settings.credentials is not _ORIG_CREDENTIALS) or (
        Path(c.ROOT).resolve()==Path(_settings.ROOT).resolve() and Path(c.LOCAL).resolve()==Path(_settings.LOCAL).resolve()
    ):
        return _settings.credentials() if _settings.credentials is not _ORIG_CREDENTIALS else credentials()
    values=_settings.read_env(Path(c.ROOT)/'.env')
    values.update(_settings.read_env(Path(c.LOCAL)/'hermes-home/.env'))
    return values


def _telegram_target(*,required=False):
    secrets=_effective_credentials()
    token=(secrets.get('TELEGRAM_BOT_TOKEN') or '').strip()
    owner=(secrets.get('TELEGRAM_ALLOWED_USERS') or '').strip()
    if required:
        c.need(owner.isdigit(),'Bind the Telegram owner first')
        c.need(':' in token,'Set TELEGRAM_BOT_TOKEN in the local .env')
    elif not token or ':' not in token or not owner.isdigit():
        return None,None
    return Telegram(token),owner


class LiveProgress:
    """Single-message in-place Telegram progress ticker persisted in project progress.json."""

    def __init__(self,project,stage_key,*,enabled=True):
        self.project=Path(project)
        self.stage_key=stage_key
        self.enabled=bool(enabled)
        self.progress_file=self.project.parent/'progress.json'
        self._last_text=''
        self._message_id=None
        self._disabled_error=False

    def update(self,text,*,force=False):
        if not self.enabled or self._disabled_error:
            return False
        clean=' '.join(str(text or '').split())
        if not clean or (not force and clean==self._last_text):
            return False
        api,owner=_telegram_target(required=False)
        if api is None:
            return False
        try:
            data=c.read(self.progress_file) if self.progress_file.exists() else {}
            live=data.setdefault('live',{})
            slot=live.get(self.stage_key) or {}
            msg_id=slot.get('message_id') or self._message_id
            if not force and clean==slot.get('last_text'):
                self._last_text=clean
                self._message_id=msg_id
                return False
            if msg_id:
                try:
                    api.call('editMessageText',{'chat_id':owner,'message_id':int(msg_id),'text':clean})
                except Exception as exc:
                    if 'message is not modified' in str(exc).lower():
                        self._last_text=clean
                        return False
                    raise
            else:
                resp=api.call('sendMessage',{'chat_id':owner,'text':clean})
                msg_id=resp.get('message_id')
            self._last_text=clean
            self._message_id=msg_id
            live[self.stage_key]={'message_id':msg_id,'last_text':clean,'at':c.now()}
            store.save(self.progress_file,data)
            return True
        except Exception:
            return False


def stage_notice(project,stage_name,text=None):
    """Best-effort deduplicated stage update (or quiet no-op if Telegram is unconfigured)."""
    path,plan,_=c.project(project)
    from runtime.run_lifecycle import require_active
    require_active(path)
    msg=(text or _DEFAULT_STAGE_TEXT.get(stage_name) or '').strip()
    c.need(msg,'Provide stage name or text')
    c.need(not _SECRET_RE.search(msg),'Remove credentials from stage notice')
    api,owner=_telegram_target(required=False)
    if api is None:
        return {'sent':False,'stage':stage_name}
    progress_file=path.parent/'progress.json'
    data=c.read(progress_file) if progress_file.exists() else {}
    announced=data.setdefault('stages',{})
    event_key=f'{stage_name}:{c.plan_hash(msg)}'
    if event_key in announced:
        return {'sent':False,'duplicate':True}
    try:
        resp=api.call('sendMessage',{'chat_id':owner,'text':msg})
        announced[event_key]={'message_id':resp.get('message_id'),'at':c.now()}
        store.save(progress_file,data)
        return {'sent':True,'stage':stage_name,'message_id':resp.get('message_id')}
    except Exception:
        return {'sent':False,'stage':stage_name}


def notify_options(project,*,option1_title=None,option1_text=None,option2_title=None,option2_text=None):
    """Send Story Option 1 and Option 2 with clickable Pick buttons."""
    path,plan,_=c.project(project)
    from runtime.run_lifecycle import require_active
    require_active(path)
    opts=plan.get('script_options') or []
    def _pick(idx,title,body):
        raw=opts[idx] if idx<len(opts) else {}
        if isinstance(raw,dict):
            title=title or raw.get('title') or f'Option {idx+1}'
            if not body:
                summary_txt=str(raw.get('summary') or raw.get('hook') or raw.get('logline') or '').strip()
                full_txt=str(raw.get('text') or '').strip()
                if summary_txt and full_txt and full_txt!=summary_txt:
                    preview=full_txt if len(full_txt)<=450 else full_txt[:447].rstrip()+'...'
                    body=f'{summary_txt}\n{preview}'
                else:
                    body=summary_txt or full_txt
        elif isinstance(raw,str):
            title=title or f'Option {idx+1}'
            body=body or raw
        c.need(isinstance(body,str) and body.strip(),f'Provide option {idx+1} summary text or populate plan.script_options')
        return str(title or f'Option {idx+1}').strip(),body.strip()
    t1,b1=_pick(0,option1_title,option1_text)
    t2,b2=_pick(1,option2_title,option2_text)
    combined=f'{t1}\n{b1}\n{t2}\n{b2}'
    c.need(not _SECRET_RE.search(combined),'Remove credentials from story option text')
    from runtime import intake_callbacks
    return intake_callbacks.send_story_options_card(path,t1,b1,t2,b2)


def notify_ideas(project):
    """Send 3–4 ChatGPT story ideas with clickable Pick Idea buttons."""
    path,plan,_=c.project(project)
    from runtime.run_lifecycle import require_active
    require_active(path)
    ideas=plan.get('script_options') or []
    c.need(isinstance(ideas,list) and len(ideas)>=2,'Populate plan.script_options before sending ideas')
    from runtime import intake_callbacks
    return intake_callbacks.send_story_ideas_card(path,ideas,category=str(plan.get('category') or ''))


_TELEGRAM_MAX_UPLOAD_BYTES = 49_500_000


def desktop_reveal_command(video_path: str | Path) -> list[str]:
    """Return OS file-manager command revealing a saved MP4 without stealing playback apps."""
    target = Path(video_path).expanduser().resolve()
    if os.name == 'nt':
        return ['explorer.exe', f'/select,{os.path.normpath(str(target))}']
    if sys.platform == 'darwin':
        return ['open', '-R', str(target)]
    return ['xdg-open', str(target.parent)]


def reveal_video_on_pc(video_path: str | Path, *, force: bool = False) -> dict:
    """Open File Explorer / Finder highlighted on the newly saved MP4 outside unit tests."""
    target = Path(video_path).expanduser().resolve()
    if not target.is_file():
        return {'revealed': False, 'reason': 'missing_file', 'path': str(target)}
    if not force and (os.environ.get('HERMES_SKIP_DESKTOP_OPEN') == '1' or 'unittest' in sys.modules):
        return {'revealed': False, 'reason': 'test_environment', 'path': str(target)}
    cmd = desktop_reveal_command(target)
    kwargs = {
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.DEVNULL,
        'stderr': subprocess.DEVNULL,
        'close_fds': True,
    }
    if os.name == 'nt':
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200) | getattr(subprocess, 'DETACHED_PROCESS', 0x00000008)
    subprocess.Popen(cmd, **kwargs)
    return {'revealed': True, 'command': cmd, 'path': str(target)}


def _fit_video_for_telegram(source_path: Path, target_path: Path, duration_seconds: float) -> Path:
    """Transcode a high-quality H.264 copy under Telegram's 50 MB Bot API limit when source exceeds 49.5 MB."""
    ffmpeg = c.binary('ffmpeg')
    c.need(ffmpeg, 'ffmpeg missing for large Telegram delivery copy')
    dur = max(10.0, float(duration_seconds or 60.0))
    total_kbps = max(250, int((44.0 * 8.0 * 1024.0) / dur) - 192)
    c.execute([
        ffmpeg, '-y', '-v', 'error', '-i', str(source_path),
        '-map', '0:v:0', '-map', '0:a:0?',
        '-c:v', 'libx264', '-preset', 'fast',
        '-b:v', f'{total_kbps}k', '-maxrate', f'{total_kbps}k', '-bufsize', f'{total_kbps * 2}k',
        '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '160k', '-movflags', '+faststart',
        str(target_path),
    ])
    return target_path


def deliver_final_video(
    project: str | Path,
    *,
    delivery: dict | None = None,
    reveal_on_pc: bool = True,
) -> dict:
    """Reveal saved MP4 on the user's PC and upload uncompressed original MP4 to Telegram via sendDocument."""
    path, plan, state = c.project(project)
    delivery_file = path.parent / 'delivery.json'
    record = dict(delivery or (c.read(delivery_file) if delivery_file.exists() else state.get('delivery') or {}))
    video_raw = record.get('video_path')
    c.need(video_raw, 'Final video path missing from delivery.json')
    final_path = Path(video_raw).expanduser().resolve()
    c.need(final_path.is_file(), f'Final video missing on disk: {final_path}')

    if reveal_on_pc:
        try:
            reveal_info = reveal_video_on_pc(final_path)
            record['revealed_on_pc'] = bool(reveal_info.get('revealed'))
        except Exception as exc:
            record['revealed_on_pc'] = False
            record['reveal_error'] = str(exc)

    if record.get('uploaded') and record.get('telegram_message_id'):
        c.save(delivery_file, record)
        state['delivery'] = record
        c.update(path, state)
        return record

    api, owner = _telegram_target(required=False)
    if api is None:
        record['upload_skipped'] = 'no_telegram_credentials'
        c.save(delivery_file, record)
        state['delivery'] = record
        c.update(path, state)
        return record

    dur = float(record.get('duration_seconds') or 0.0)
    title = str(plan.get('title') or path.parent.name).strip()
    upload_path = final_path
    compressed = False
    tmp_dir_ctx = None
    try:
        if final_path.stat().st_size > _TELEGRAM_MAX_UPLOAD_BYTES:
            tmp_dir_ctx = tempfile.TemporaryDirectory()
            upload_path = _fit_video_for_telegram(
                final_path,
                Path(tmp_dir_ctx.name) / final_path.name,
                dur,
            )
            compressed = True
            caption = (
                f"{title} ({dur:.1f}s)\n"
                f"Telegram 50 MB size-fit copy attached; full original quality opened on PC: {final_path.name}"
            )[:1024]
        else:
            caption = f"{title} ({dur:.1f}s) — Original quality MP4"[:1024]

        with upload_path.open('rb') as stream:
            resp = api.call(
                'sendDocument',
                {
                    'chat_id': owner,
                    'caption': caption,
                    'disable_content_type_detection': 'true',
                },
                {'document': (final_path.name, stream, 'video/mp4')},
            )
        record.update(
            uploaded=True,
            telegram_message_id=resp.get('message_id'),
            uploaded_at=c.now(),
            upload_method='sendDocument',
            original_quality=not compressed,
        )
        record.pop('upload_skipped', None)
        record.pop('upload_error', None)
        LiveProgress(path, 'edit').update('Final video delivered to Telegram and opened on PC.')
    except Exception as exc:
        record['uploaded'] = False
        record['upload_error'] = str(exc)
        raise
    finally:
        if tmp_dir_ctx is not None:
            tmp_dir_ctx.cleanup()
        c.save(delivery_file, record)
        state['delivery'] = record
        c.update(path, state)
    return record


def notify(kind, *, project=None, stage=None, name=None, text=None,
           option1_title=None, option1_text=None, option2_title=None, option2_text=None,
           message=None, fix=None):
    if kind=='stage':
        c.need(project,'Stage notice requires --project')
        return stage_notice(project,name,text=text)
    if kind=='ideas':
        c.need(project,'Ideas menu requires --project')
        return notify_ideas(project)
    if kind=='options':
        c.need(project,'Options menu requires --project')
        return notify_options(project,option1_title=option1_title,option1_text=option1_text,
                              option2_title=option2_title,option2_text=option2_text)
    if kind=='vibes-reset':
        c.need(project,'Vibes reset menu requires --project')
        from runtime import intake_callbacks
        return intake_callbacks.send_vibes_reset_card(project,reason=text or '')
    if kind=='tts-provider':
        c.need(project,'TTS provider choice requires --project')
        from runtime import intake_callbacks
        return intake_callbacks.send_tts_provider_card(project)
    if kind=='video':
        c.need(project,'Video delivery requires --project')
        return deliver_final_video(project)
    if project:
        path,plan,state=c.project(project)
        from runtime.run_lifecycle import require_active
        require_active(path)
        ledger=path.parent/'notifications.json'
    else:
        c.need(kind=='error','Milestones require a real project')
        ledger=ROOT/'.local/notifications.json'
    if kind=='milestone':
        c.approved(plan,state)
        if stage=='videos':
            from studio.gallery import require_continue
            require_continue(path,plan,state)
            for scene in plan['scenes']:
                number=str(scene['scene'])
                item=state.get('selections',{}).get(number,{})
                c.need(item.get('plan_sha256')==c.plan_hash(plan),'Finish selecting all current videos before announcing completion')
                reviews=state.get('reviews',{}).get(number,{}).get(item.get('batch'),{})
                fingerprint=c.input_fingerprint(path,plan,state,scene['scene'])
                c.validate_vibes_batch_reviews(number,reviews,c.plan_hash(plan),fingerprint)
                take=reviews.get(str(item.get('take')), {})
                c.need(take.get('verdict')=='pass' and item.get('review_sha256')==c.plan_hash(take) and item.get('source_url')==take.get('url'),'Selected take no longer matches a passing review')
                c.checked_file(path,item)
            text='All scene videos are generated and selected.'
        elif stage=='audio':
            c.ready(path,plan,state)
            text='Narration is ready.'
        else:raise ValueError('Only videos/audio milestones are supported. Images use the gallery; final delivery uses its file caption.')
        event={'stage':stage,'plan':c.plan_hash(plan)}
    else:
        c.need(isinstance(message,str) and message.strip(),'Provide the actual error')
        c.need(isinstance(fix,str) and fix.strip(),'Provide its fix or required next action')
        message=' '.join(message.split());fix=' '.join(fix.split())
        c.need(len(message)<=240 and len(fix)<=240,'Keep the error and fix brief, at most 240 characters each')
        text='Error: '+message+'\nFix: '+fix
        c.need(not _SECRET_RE.search(text),'Remove credentials and credential-bearing URLs from the error message')
        event={'error':message,'fix':fix}
    secrets=_effective_credentials();owner=secrets.get('TELEGRAM_ALLOWED_USERS','')
    c.need(owner.isdigit(),'Bind the Telegram owner first')
    event['owner']=owner;key=c.plan_hash(event)
    saved=c.read(ledger) if ledger.exists() else {'sent':{}}
    if key in saved['sent']:return {'sent':False,'duplicate':True}
    result=Telegram(secrets.get('TELEGRAM_BOT_TOKEN')).call('sendMessage',{'chat_id':owner,'text':text})
    saved['sent'][key]={'message_id':result['message_id'],'at':c.now()};c.save(ledger,saved)
    return {'sent':True,'kind':kind}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kind',choices=['milestone','error','stage','options','ideas','vibes-reset','tts-provider','video']);parser.add_argument('--project')
    parser.add_argument('--stage',choices=['videos','audio'])
    parser.add_argument('--name',choices=['storyboard','images','videos','audio','edit'])
    parser.add_argument('--text')
    parser.add_argument('--option1-title');parser.add_argument('--option1-text')
    parser.add_argument('--option2-title');parser.add_argument('--option2-text')
    parser.add_argument('--message');parser.add_argument('--fix')
    args=parser.parse_args()
    try:print(json.dumps(notify(**vars(args))))
    except (RuntimeError,ValueError,KeyError,OSError):
        print('Notification not sent. Check owner binding, actual stage completion and local notification state; credentials withheld.',file=sys.stderr)
        sys.exit(1)
