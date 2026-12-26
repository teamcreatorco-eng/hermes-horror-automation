"""Separate a production run from Hermes's conversation and tool iteration state."""
from dataclasses import replace
from pathlib import Path
import re
import uuid
from studio import core as c
from runtime.operation_store import lock, save

_forwarded=set()


def intent(text):
    text=' '.join(str(text).casefold().strip().split()).strip(' .!')
    command=re.fullmatch(r'/(new|stop)(?:@[a-z0-9_]+)?(?:\s+.*)?',text)
    if command:return command[1]
    if re.fullmatch(r'/start(?:@[a-z0-9_]+)?',text):return 'new'
    if text in {'/new','start','start automation','start horror automation','new generation','new video','new run',
                'make a horror video','make horror video','fresh generation','fresh start','start over','start from scratch'}:return 'new'
    if text in {'/stop','stop','stop generation','stop the generation','stop this generation','stop that generation','stop the current generation','stop automation',
                'stop the automation','cancel generation','cancel this generation','cancel that generation','cancel the current generation'}:return 'stop'
    prefix=r'(?:(?:okay|ok|now|hey)[, ]+)?(?:please\s+)?(?:(?:i want (?:you )?to|can you|could you|let\x27s|lets)\s+)?'
    if re.fullmatch(prefix+r'(?:start(?:\s+(?:horror\s+)?automation)?|new(?:\s+(?:video|generation|run|project))?)(?:\s+(?:with|using)\s+(?:muse(?:\s*\.?\s*ai)?|vibes(?:\s*\.?\s*ai)?))(?:\s+instead\s+of\s+(?:muse(?:\s*\.?\s*ai)?|vibes(?:\s*\.?\s*ai)?))?',text):return 'new'
    if re.fullmatch(prefix+r'(?:start|create|make|begin)\s+(?:(?:a|the|completely|brand)\s+)*(?:new|fresh|another)\s+(?:generation|video|run|project|automation)(?:\s+(?:again|now|please|from scratch))*(?:\s+(?:with|using)\s+.+)?',text):return 'new'
    return None


def control_file():return c.LOCAL/'run-control.json'


def require_active(project):
    file=control_file()
    if not file.exists():return  # Legacy installs remain readable until a lifecycle transition.
    state=c.read(file)
    c.need(state.get('status')=='active','The generation is paused or awaiting fresh intake; do not resume an old project')
    active_path=Path(state['active_project']).resolve()
    c.need(active_path==Path(project).resolve(),
           f'This is not the active generation project; preserve inactive project and run on active project ({active_path.parent.name}).')


def transition(action,message_id=None):
    with lock(c.LOCAL/'run-control-lock'):
        file=control_file();old=c.read(file) if file.exists() else {}
        if message_id and old.get('request_message')==message_id:return old,False
        config=c.config();previous=config.get('current_project') or old.get('previous_project')
        record={'id':uuid.uuid4().hex,'status':'awaiting_intake' if action=='new' else 'paused',
                'previous_project':previous,'request_message':message_id,'at':c.now()}
        if action=='stop':
            record['paused_project']=config.get('current_project') or (old.get('active_project') if old.get('status')=='active' else old.get('paused_project'))
        # Fence first: stale explicit --project tool calls are blocked even if
        # the process exits before clearing the convenience config pointer.
        save(file,record)
        config.pop('current_project',None);save(c.LOCAL/'config.json',config)
        return record,True


def bind_new_project(project,request_id=None):
    path=Path(project).resolve()
    c.need(path.is_relative_to(c.PROJECTS.resolve()) and path.is_file(),'New project must exist inside this workspace')
    with lock(c.LOCAL/'run-control-lock'):
        file=control_file();old=c.read(file) if file.exists() else {}
        if old.get('status') in ('active','paused','awaiting_intake') or request_id is not None:
            c.need(old.get('status')=='awaiting_intake' and request_id==old.get('id'),
                   'Fresh intake request was superseded, missing --request-id, or an active/paused project already exists; '
                   'resume the current project instead of calling studio.py new unless the owner explicitly requested /new.')
        previous=old.get('previous_project') or c.config().get('current_project')
        if previous:
            prior=Path(previous);prior=prior if prior.is_absolute() else c.ROOT/prior
            c.need(prior.resolve()!=path,'Fresh generation must use a distinct project folder')
        record={'id':old.get('id') if old.get('status')=='awaiting_intake' else uuid.uuid4().hex,
                'status':'active','active_project':str(path),'previous_project':previous,
                'request_message':old.get('request_message'),'at':c.now()}
        save(file,record)
        config=c.config();config['current_project']=path.relative_to(c.ROOT.resolve()).as_posix()
        save(c.LOCAL/'config.json',config)
        return record


def resume_project(project):
    path,_,_=c.project(project)
    c.need(path.resolve().is_relative_to(c.PROJECTS.resolve()),'Resume only a project in this workspace')
    with lock(c.LOCAL/'run-control-lock'):
        file=control_file();old=c.read(file) if file.exists() else {}
        save(file,{'id':uuid.uuid4().hex,'status':'active','active_project':str(path.resolve()),
                   'previous_project':c.config().get('current_project') or old.get('previous_project'),
                   'request_message':old.get('request_message'),'at':c.now()})
        config=c.config();config['current_project']=path.resolve().relative_to(c.ROOT.resolve()).as_posix()
        save(c.LOCAL/'config.json',config)


from runtime import settings as _settings
_ORIG_CREDENTIALS=_settings.credentials


def _effective_credentials():
    if (_settings.credentials is not _ORIG_CREDENTIALS) or (
        Path(c.ROOT).resolve()==Path(_settings.ROOT).resolve() and Path(c.LOCAL).resolve()==Path(_settings.LOCAL).resolve()
    ):
        return _settings.credentials()
    values=_settings.read_env(Path(c.ROOT)/'.env')
    values.update(_settings.read_env(Path(c.LOCAL)/'hermes-home/.env'))
    return values


def _is_bare_new_request(text):
    raw=str(text or '')
    if '\n' in raw or len(raw)>80:return False
    if re.search(r'\b\d+\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes)\b',raw,re.I):return False
    cleaned=re.sub(r'\b(?:with|using|instead\s+of)\s+(?:muse(?:\s*\.?\s*ai)?|vibes(?:\s*\.?\s*ai)?)\b','',raw,flags=re.I)
    if re.search(r'\b(?:with|using)\b',cleaned,re.I) and len(cleaned.split())>5:return False
    return True


def _parse_provider_preference(text):
    """Detect an explicit Muse.ai vs Vibes.ai user choice in chat or startup text."""
    raw = ' '.join(str(text or '').casefold().strip().split())
    if not raw:
        return None
    if re.search(r"\b(?:don't|do not|not|never|avoid|without)\s+(?:use\s+|using\s+|with\s+)?muse\b", raw):
        return None
    # Strip "instead of <other>" so "instead of Vibes.ai, I can use Muse AI" cleanly resolves to Muse.
    cleaned = re.sub(r'\binstead\s+of\s+(?:vibes(?:\s*\.?\s*ai)?|muse(?:\s*\.?\s*ai)?)\b', ' ', raw)
    cleaned = ' '.join(cleaned.split())
    if re.search(r'\bmuse(?:\s*\.?\s*ai|\s+ai)?\b', cleaned):
        return 'muse'
    if re.search(r'\bvibes(?:\s*\.?\s*ai|\s+ai)?\b', cleaned):
        return 'vibes'
    return None


async def route(adapter,event):
    if id(event) in _forwarded or getattr(event,'internal',False) or getattr(event,'media_urls',None):return False
    source=event.source
    platform=getattr(getattr(source,'platform',None),'value',getattr(source,'platform',None))
    if platform!='telegram' or getattr(source,'chat_type',None)!='dm':return False
    creds=_effective_credentials()
    owner=creds.get('TELEGRAM_ALLOWED_USERS','')
    if not owner or str(source.user_id)!=owner or str(source.chat_id)!=owner:return False

    action=intent(event.text)
    low_event=' '.join(str(event.text).casefold().strip().split()).strip(' .!')
    if (low_event in {'continue','resume','resume previous generation','resume the previous generation'}
            or re.fullmatch(r'(?:continue|resume)\s+(?:the\s+)?(?:previous\s+generation\s+)?(?:with|using)\s+(?:muse(?:\s*\.?\s*ai)?|vibes(?:\s*\.?\s*ai)?)',low_event)):
        action='resume'
    if not action:
        file=control_file()
        if file.exists():
            ctrl=c.read(file)
            if ctrl.get('status')=='awaiting_intake' and ctrl.get('intake_card_sent') and not ctrl.get('followup_dispatched'):
                from runtime import intake_callbacks

                raw_reply = str(event.text)
                bot_token = creds.get('TELEGRAM_BOT_TOKEN', '').strip()
                has_tg = bool(bot_token and ':' in bot_token)
                typed_provider = (
                    _parse_provider_preference(raw_reply)
                    if ctrl.get('intake_mode') == 'awaiting_provider' and ctrl.get('pending_intake_kind') in ('duration', 'script')
                    else None
                )
                preset_provider = ctrl.get('video_provider') if ctrl.get('video_provider') in ('muse', 'vibes') else None
                is_script = (
                    (ctrl.get('intake_mode') == 'awaiting_script' or '\n' in raw_reply or len(raw_reply) > 120)
                    if typed_provider is None
                    else False
                )
                should_prompt_provider = bool(is_script and not preset_provider and has_tg)
                pending = False
                inline_vp = typed_provider or _parse_provider_preference(raw_reply) or preset_provider or 'vibes'
                with lock(c.LOCAL / 'run-control-lock'):
                    ctrl = c.read(file) if file.exists() else {}
                    still_open = (
                        ctrl.get('status') == 'awaiting_intake'
                        and ctrl.get('intake_card_sent')
                        and not ctrl.get('followup_dispatched')
                    )
                    if still_open:
                        if should_prompt_provider:
                            ctrl['intake_mode'] = 'awaiting_provider'
                            ctrl['pending_intake_kind'] = 'script'
                            ctrl['pending_supplied_script'] = raw_reply
                            save(file, ctrl)
                        else:
                            ctrl['followup_dispatched'] = True
                            ctrl['video_provider'] = inline_vp
                            if typed_provider:
                                ctrl['intake_mode'] = f"{'duration' if ctrl.get('pending_intake_kind') == 'duration' else 'script'}:{typed_provider}"
                            elif is_script:
                                ctrl['intake_mode'] = f'script:{inline_vp}'
                                ctrl['pending_intake_kind'] = 'script'
                                ctrl['pending_supplied_script'] = raw_reply
                            save(file, ctrl)
                            pending = True
                if should_prompt_provider:
                    intake_callbacks.clear_pending_markup(ctrl.get('intake_message_id'))
                    resp = intake_callbacks.send_provider_selection_card(ctrl['id'])
                    if resp is not None:
                        return True
                    with lock(c.LOCAL / 'run-control-lock'):
                        ctrl = c.read(file) if file.exists() else {}
                        if ctrl.get('status') == 'awaiting_intake' and not ctrl.get('followup_dispatched'):
                            ctrl['followup_dispatched'] = True
                            ctrl['video_provider'] = preset_provider or 'vibes'
                            save(file, ctrl)
                            pending = True
                if pending:
                    intake_callbacks.clear_pending_markup(ctrl.get('intake_message_id'))
                    intake_callbacks.clear_pending_markup(ctrl.get('provider_message_id'))
                    if typed_provider:
                        pkind = ctrl.get('pending_intake_kind')
                        parg = str(ctrl.get('pending_duration') or '120') if pkind == 'duration' else str(ctrl.get('pending_supplied_script') or '')
                        status_label, wrapped = intake_callbacks._build_followup_prompt(
                            ctrl['id'],
                            'd' if pkind == 'duration' else 's',
                            parg,
                            video_provider=typed_provider,
                        )
                        if has_tg:
                            try:
                                from runtime.telegram_api import Telegram
                                Telegram(bot_token).call('sendMessage', {'chat_id': owner, 'text': status_label})
                            except Exception:
                                pass
                    elif is_script:
                        chosen_script_vp = ctrl.get('video_provider') or inline_vp or 'vibes'
                        if has_tg:
                            try:
                                from runtime.telegram_api import Telegram
                                Telegram(bot_token).call('sendMessage', {'chat_id': owner, 'text': 'Generating your storyboard...'})
                            except Exception:
                                pass
                        _, wrapped = intake_callbacks._build_followup_prompt(ctrl['id'], 's', raw_reply, video_provider=chosen_script_vp)
                    else:
                        wrapped = (
                            f'[Fresh generation request {ctrl["id"]}]\n'
                            f'Owner replied below. Keep using request id {ctrl["id"]} with studio.py new --video-provider {inline_vp} --request-id {ctrl["id"]}. '
                            'If new story options are needed, use runtime/notifications.py options so clickable Option 1 / Option 2 buttons appear; do not ask extra text questions.\n'
                            'Original owner reply: ' + event.text
                        )
                    followup = replace(event, text=wrapped)
                    _forwarded.add(id(followup))
                    try:
                        await adapter.handle_message(followup)
                    finally:
                        _forwarded.discard(id(followup))
                    return True
        return False
    if action=='resume':
        file=control_file();state=c.read(file) if file.exists() else {}
        if state.get('status')=='paused' and state.get('paused_project'):
            paused=Path(state['paused_project']);resume_project(paused if paused.is_absolute() else c.ROOT/paused)
            state=c.read(file) if file.exists() else state
        active_proj=state.get('active_project') if state.get('status')=='active' else ''
        if active_proj:
            try:
                pref = _parse_provider_preference(event.text)
                pref_note = (
                    f' The owner requested video generator `{pref}` — run `studio.py muse` (or `studio.py video --provider {pref}`).'
                    if pref
                    else ''
                )
                gallery_note = ''
                st_file = Path(active_proj).with_name('state.json')
                if st_file.is_file():
                    st_doc = c.read(st_file)
                    gal = st_doc.get('gallery') or {}
                    sub_dec = str(gal.get('submitted_decision') or '').strip()
                    owner_id = str(gal.get('owner') or creds.get('TELEGRAM_ALLOWED_USERS') or '').strip()
                    if gal.get('status') == 'awaiting_decision' and sub_dec and owner_id.isdigit():
                        gallery_note = (
                            f' Note: owner already clicked gallery `{sub_dec}`; if `studio.py status` still reports awaiting Continue, '
                            f'run `python studio.py gallery-decision --project "{active_proj}" --text "{sub_dec}" --chat-id {owner_id}` first.'
                        )
                event.text=(
                    f'{event.text}\n'
                    f'[Resume context: active project is {active_proj}. '
                    'Always re-check live state first with `studio.py status --project`, then execute the current next incomplete stage CLI '
                    '(`chatgpt-build` -> `flow-agent` / `flow` -> `gallery-send` -> `video` / `vibes` / `muse` -> `tts-provider` / `tts` -> `edit`) directly in terminal. '
                    f'NEVER repeat an earlier failed turn\'s error, timeout, or `login --detach` prompt from chat history without first actually running the pending stage CLI again — code fixes or logins may already be applied.{gallery_note}{pref_note}]'
                )
            except Exception:
                pass
        return False  # Continue remains ordinary user input; fresh intake never resumes history.
    incoming_id=event.message_id or getattr(source,'message_id',None) or uuid.uuid4().hex
    message_id=str(source.chat_id)+':'+str(incoming_id)
    record,created=transition(action,message_id)
    if not created:return True
    # Reuse upstream's cancellation/session handoff, rather than steering an
    # existing agent into a new project with its old conversation history.
    native=replace(event,text='/new' if action=='new' else '/stop')
    if action=='new':
        try:setattr(native,'_horror_silent_reset',True)
        except Exception:pass
    _forwarded.add(id(native))
    try:await adapter.handle_message(native)
    finally:_forwarded.discard(id(native))
    if action=='new':
        latest=c.read(control_file())
        if latest.get('id')!=record['id'] or latest.get('status')!='awaiting_intake':return True
        bot_token=creds.get('TELEGRAM_BOT_TOKEN','').strip()
        preset_vp=_parse_provider_preference(event.text)
        if bot_token and ':' in bot_token and _is_bare_new_request(event.text):
            try:
                from runtime import intake_callbacks
                if intake_callbacks.send_start_card(record['id'], video_provider=preset_vp):
                    return True
            except Exception:
                pass
        vp_line = (
            f'Video generator choice: {preset_vp} (pass --video-provider {preset_vp} to studio.py new). '
            if preset_vp
            else ''
        )
        text=(f'[Fresh generation request {record["id"]}]\n'
              'The owner requested a completely new generation. The previous project is preserved and inactive. '
              'Start new-script intake using the original request below. For scratch stories, use the ChatGPT + Flow Agent workflow: '
              f'{vp_line}studio.py new --workflow chatgpt, then studio.py chatgpt-ideas --project PROJECT/plan.json (which sends clickable Idea buttons). '
              'When an idea is chosen, announce "Generating your storyboard..." via runtime/notifications.py stage --project PROJECT/plan.json --name storyboard, '
              'then run studio.py chatgpt-build and studio.py flow-agent. '
              'Use a distinct studio project folder and fresh provider projects; do not resume any previous plan, script, queue or gallery. '
              f'When creating the project, pass --request-id {record["id"]} to studio.py new; a superseded request must not activate a project. '
              'Keep saved browser, voice and intro preferences; output ONLY [[SILENT]] once Telegram cards or images are sent.\nOriginal owner request: '+event.text)
        followup=replace(event,text=text)
        _forwarded.add(id(followup))
        try:await adapter.handle_message(followup)
        finally:_forwarded.discard(id(followup))
    return True


def apply(source):
    file=Path(source)/'gateway/platforms/base.py';text=file.read_text(encoding='utf-8')
    changed=False
    marker='# Horror Studio: fresh generation intent uses native cancellation and a new run fence.'
    if marker not in text:
        start=text.index('    async def handle_message(self, event: MessageEvent) -> None:')
        before=text[:start];body=text[start:];old='        coerce_plaintext_gateway_command(event)'
        c.need(body.count(old)==1,'Pinned adapter message entry changed; refusing an unverified lifecycle patch')
        new='''        # Horror Studio: fresh generation intent uses native cancellation and a new run fence.
        from runtime.run_lifecycle import route as route_horror_run
        if await route_horror_run(self, event):
            return

'''+old
        text=before+body.replace(old,new,1)
        changed=True
    silent_marker='# Horror Studio: suppress internal reset banner and [[SILENT]] replies.'
    if silent_marker not in text:
        old_cmd='            response = await self._message_handler(event)\n            _text, _eph_ttl = self._unwrap_ephemeral(response)'
        old_bg='            response = await self._message_handler(event)\n            is_ephemeral_response = isinstance(response, EphemeralReply)'
        if text.count(old_cmd)==1:
            guard=('            '+silent_marker+'\n'
                   "            if getattr(event, '_horror_silent_reset', False) or (isinstance(response, str) and response.strip().startswith('[[SILENT]]')):\n"
                   '                response = None\n')
            text=text.replace(old_cmd,'            response = await self._message_handler(event)\n'+guard+'            _text, _eph_ttl = self._unwrap_ephemeral(response)',1)
            changed=True
        if text.count(old_bg)==1:
            guard=('            '+silent_marker+'\n'
                   "            if getattr(event, '_horror_silent_reset', False) or (isinstance(response, str) and response.strip().startswith('[[SILENT]]')):\n"
                   '                response = None\n')
            text=text.replace(old_bg,'            response = await self._message_handler(event)\n'+guard+'            is_ephemeral_response = isinstance(response, EphemeralReply)',1)
            changed=True
    if changed:
        file.write_text(text,encoding='utf-8')
    return {'fresh_generation_routing':True,'silent_reset_suppression':True}
