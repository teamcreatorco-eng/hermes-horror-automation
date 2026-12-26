import contextlib
import io
import asyncio
import ast
from dataclasses import dataclass
import os
from types import SimpleNamespace as NS
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from studio import core as c
from studio.cli import main
from runtime.submission_queue import run
from runtime.visual_prompts import compile_plan
from verification.adaptive.fixtures import plan
from runtime import run_lifecycle as lifecycle


@dataclass
class Event:
    text:str
    source:object
    message_id:str='1'
    internal:bool=False


class Adapter:
    def __init__(self):self.events=[]
    async def handle_message(self,event):
        if not await lifecycle.route(self,event):self.events.append(event)


class RunLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.old=self.root/'projects/old/plan.json';self.old.parent.mkdir(parents=True)
        for name,value in [('ROOT',self.root),('LOCAL',self.root/'.local'),('PROJECTS',self.root/'projects')]:
            item=patch.object(c,name,value);item.start();self.addCleanup(item.stop)
        self.plan=plan();state={};c.accept_plan(self.plan,state,'option-a')
        c.save(self.old,self.plan);c.save(self.old.with_name('state.json'),state);compile_plan(self.old)
        c.save(c.LOCAL/'config.json',{'current_project':'projects/old/plan.json'})

    def test_creating_new_project_fences_old_explicit_project_calls(self):
        args=['studio.py','new','--title','Fresh story','--source','supplied']
        before=self.old.read_bytes()
        with patch('sys.argv',args),contextlib.redirect_stdout(io.StringIO()):main()
        with self.assertRaisesRegex(ValueError,'active|paused|fresh'):
            run('reserve',self.old,asset='CHAR-01-MEERA',now=100)
        self.assertEqual(before,self.old.read_bytes())

    def test_intent_distinguishes_fresh_from_resume_negation_and_questions(self):
        for text in ['start','/start','start automation','start a completely new generation','start a new video','/new','I want to start a new generation',
                     'Start a new video with my script']:
            self.assertEqual('new',lifecycle.intent(text),text)
        for text in ['/start pairing_token_123','continue','regenerate 1, 3',"don't start a new generation",'why does it start a new generation?',
                     'fix the new generation bug','use a new character in this generation']:
            self.assertIsNone(lifecycle.intent(text),text)

    def test_fresh_entry_resets_native_session_and_queues_intake_not_old_project(self):
        adapter=Adapter();event=Event('start a completely new generation',NS(platform='telegram',chat_type='dm',chat_id='42',user_id='42'))
        before=self.old.read_bytes()
        with patch('runtime.settings.credentials',return_value={'TELEGRAM_ALLOWED_USERS':'42'}):
            self.assertTrue(asyncio.run(lifecycle.route(adapter,event)))
            self.assertTrue(asyncio.run(lifecycle.route(adapter,event)))  # Duplicate Telegram update.
        self.assertEqual('/new',adapter.events[0].text)
        self.assertTrue(getattr(adapter.events[0],'_horror_silent_reset',False))
        self.assertEqual(2,len(adapter.events));self.assertIn('[Fresh generation request',adapter.events[1].text)
        self.assertNotIn('current_project',c.config())
        self.assertEqual('awaiting_intake',c.read(lifecycle.control_file())['status'])
        with self.assertRaises(ValueError):lifecycle.require_active(self.old)
        self.assertEqual(before,self.old.read_bytes())

    def test_stop_preserves_pending_receipts_and_fresh_creation_is_distinct(self):
        queue=self.old.with_name('submission-queue.json');c.save(queue,{'jobs':{'opening-001':{'status':'submitting'}}})
        before=queue.read_bytes();lifecycle.transition('stop')
        with self.assertRaises(ValueError):lifecycle.require_active(self.old)
        self.assertEqual(before,queue.read_bytes())
        request,_=lifecycle.transition('new')
        with patch('sys.argv',['studio.py','new','--title',self.plan['title'],'--source','supplied','--request-id',request['id']]),contextlib.redirect_stdout(io.StringIO()):main()
        active=c.ROOT/c.config()['current_project'];self.assertNotEqual(active,self.old)
        lifecycle.require_active(active)
        with self.assertRaises(ValueError):lifecycle.require_active(self.old)
        self.assertFalse(active.with_name('browser-context.json').exists())
        self.assertEqual(before,queue.read_bytes())

    def test_continue_resumes_ordinary_stop_but_not_fresh_intake(self):
        lifecycle.transition('stop')
        event=Event('Continue',NS(platform='telegram',chat_type='dm',chat_id='42',user_id='42'))
        with patch('runtime.settings.credentials',return_value={'TELEGRAM_ALLOWED_USERS':'42'}):
            self.assertFalse(asyncio.run(lifecycle.route(Adapter(),event)))
            self.assertIn('[Resume context: active project is', event.text)
            self.assertIn('`flow-agent`', event.text)
            self.assertIn('NEVER repeat an earlier failed turn', event.text)
            lifecycle.require_active(self.old)
            lifecycle.transition('new')
            event_after_new=Event('Continue',NS(platform='telegram',chat_type='dm',chat_id='42',user_id='42'))
            self.assertFalse(asyncio.run(lifecycle.route(Adapter(),event_after_new)))
            self.assertEqual('Continue', event_after_new.text)
            with self.assertRaises(ValueError):lifecycle.require_active(self.old)

    def test_later_stop_supersedes_awaiting_reset_and_old_intake_token(self):
        async def scenario():
            waiting=asyncio.Event();release=asyncio.Event();events=[]
            class Delayed:
                async def handle_message(self,event):
                    events.append(event.text)
                    if event.text=='/new':waiting.set();await release.wait()
            source=NS(platform='telegram',chat_type='dm',chat_id='42',user_id='42')
            new=asyncio.create_task(lifecycle.route(Delayed(),Event('start a new generation',source,'1')))
            await waiting.wait();request=c.read(lifecycle.control_file())['id']
            await lifecycle.route(Delayed(),Event('/stop',source,'2'))
            release.set();await new
            self.assertEqual(['/new','/stop'],events)
            fresh=self.root/'projects/new/plan.json';fresh.parent.mkdir();c.save(fresh,{'title':'draft'})
            with self.assertRaises(ValueError):lifecycle.bind_new_project(fresh,request)
        with patch('runtime.settings.credentials',return_value={'TELEGRAM_ALLOWED_USERS':'42'}):asyncio.run(scenario())

    def test_other_user_cannot_reset_owner_run(self):
        event=Event('start a new generation',NS(platform='telegram',chat_type='dm',chat_id='99',user_id='99'))
        with patch('runtime.settings.credentials',return_value={'TELEGRAM_ALLOWED_USERS':'42'}):
            self.assertFalse(asyncio.run(lifecycle.route(Adapter(),event)))
        self.assertEqual('projects/old/plan.json',c.config()['current_project'])
        self.assertFalse(lifecycle.control_file().exists())

    def test_active_or_paused_project_blocks_unrequested_studio_new(self):
        lifecycle.resume_project(self.old)
        for state_action in ('active', 'paused'):
            if state_action == 'paused':
                lifecycle.transition('stop')
            err = io.StringIO()
            with patch('sys.argv',['studio.py','new','--title','Hijack','--source','scratch','--duration','120']), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    main()
            self.assertEqual(1, ctx.exception.code)
            self.assertIn('resume the current project', err.getvalue())
            if state_action == 'paused':
                lifecycle.resume_project(self.old)

    @unittest.skipUnless(os.environ.get('HERMES_MCP_SOURCE'),'Pinned source needed for adapter patch verification')
    def test_pinned_adapter_patch_is_idempotent_and_compiles(self):
        base=Path(os.environ['HERMES_MCP_SOURCE']).parents[1]/'gateway/platforms/base.py'
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);target=root/'gateway/platforms/base.py';target.parent.mkdir(parents=True);target.write_bytes(base.read_bytes())
            res=lifecycle.apply(root);first=target.read_bytes();lifecycle.apply(root)
            self.assertEqual(first,target.read_bytes());ast.parse(first)
            text=first.decode('utf-8')
            self.assertIn('# Horror Studio: suppress internal reset banner and [[SILENT]] replies.',text)
            self.assertTrue(res['silent_reset_suppression'])
