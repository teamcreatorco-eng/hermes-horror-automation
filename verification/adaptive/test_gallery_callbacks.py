import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from studio import core as c, gallery


class GalleryFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.path = self.root/'story'/'plan.json'; self.path.parent.mkdir()
        self.plan = {'title':'Test', 'scenes':[{'scene':1},{'scene':2},{'scene':3}]}
        c.save(self.path,self.plan)
        self.current = {'id':'a'*64, 'title':'Test', 'scenes':[{'scene':n} for n in (1,2,3)]}
        self.state = {'assets':{'opening-001':{'file':'original'}}, 'gallery':{
            'id':self.current['id'],'status':'awaiting_decision','callback_token':'a'*16,
            'owner':'42','controls_message_id':10,'selected':[],'revision':0}}
        c.update(self.path,self.state)
        self.patch = patch.object(gallery,'manifest',return_value=self.current); self.patch.start(); self.addCleanup(self.patch.stop)
        self.projects = patch.object(c,'PROJECTS',self.root); self.projects.start(); self.addCleanup(self.projects.stop)
        self.local = patch.object(c,'LOCAL',self.root/'.local'); self.local.start(); self.addCleanup(self.local.stop)

    def click(self,action,**kwargs):
        defaults = dict(owner='42',user_id='42',chat_id='42',chat_type='private',message_id=10,query_id='q'+action)
        defaults.update(kwargs)
        return gallery.callback(self.path,'hg:'+self.state['gallery']['callback_token']+':'+str(kwargs.pop('revision',0))+':'+action,**{k:v for k,v in defaults.items() if k != 'revision'})


class Picker(GalleryFixture, unittest.TestCase):
    def test_rapid_distinct_toggles_accept_same_markup_revision(self):
        self.click('t1', revision=0, query_id='rapid1')
        self.click('t3', revision=0, query_id='rapid3')
        checkpoint = c.read(self.path.parent/'state.json')['gallery']
        self.assertEqual([1, 3], checkpoint['selected'])
        self.assertEqual(2, checkpoint['revision'])
        with self.assertRaises(ValueError): self.click('r', revision=0)
        with self.assertRaises(ValueError): self.click('c', revision=1)
        self.assertEqual('Regenerate 1, 3', self.click('r', revision=2)['decision'])

    def test_rapid_toggle_duplicate_query_never_replays(self):
        self.click('t1', revision=0, query_id='rapid1')
        self.click('t3', revision=0, query_id='rapid3')
        with self.assertRaises(ValueError): self.click('t1', revision=0, query_id='rapid1')
        self.assertEqual([1, 3], c.read(self.path.parent/'state.json')['gallery']['selected'])

    def test_early_query_replay_stays_rejected_for_entire_gallery(self):
        self.click('t1', revision=0, query_id='earliest')
        for n in range(257): self.click('t3', revision=0, query_id=f'later{n}')
        before = c.read(self.path.parent/'state.json')
        with self.assertRaises(ValueError): self.click('t1', revision=0, query_id='earliest')
        self.assertEqual(before, c.read(self.path.parent/'state.json'))

    def test_multiple_toggles_only_change_selection_until_submit(self):
        self.click('t1'); self.click('t3',revision=1)
        state = c.read(self.path.parent/'state.json')
        self.assertEqual([1,3],state['gallery']['selected']); self.assertEqual(self.state['assets'],state['assets'])
        result = self.click('r',revision=2)
        self.assertEqual('Regenerate 1, 3',result['decision'])
        self.assertEqual(self.state['assets'],c.read(self.path.parent/'state.json')['assets'])
        with self.assertRaises(ValueError): self.click('c',revision=2)

    def test_deselect_and_continue_have_exact_decision(self):
        self.click('t2'); self.click('t2',revision=1,query_id='q2again')
        self.assertEqual([],c.read(self.path.parent/'state.json')['gallery']['selected'])
        self.assertEqual('Continue',self.click('c',revision=2)['decision'])

    def test_owner_chat_user_private_message_token_and_range_are_bound(self):
        for action,args in [('t1',{'user_id':'43'}),('t1',{'chat_id':'43'}),('t1',{'chat_type':'group'}),
                            ('t1',{'message_id':11}),('t4',{}),('r',{}),('t1',{'owner':'43'}),('t1',{'revision':2})]:
            with self.subTest(action=action,args=args):
                with self.assertRaises(ValueError): self.click(action,**args)
        with self.assertRaises(ValueError):
            gallery.callback(self.path,'hg:bbbbbbbbbbbbbbbb:0:t1',owner='42',user_id='42',chat_id='42',chat_type='private',message_id=10,query_id='q')
        self.assertEqual(self.state,c.read(self.path.parent/'state.json'))

    def test_changed_gallery_and_duplicate_update_are_rejected(self):
        self.click('t1')
        with self.assertRaises(ValueError):self.click('t2',revision=1,query_id='qt1')
        self.current['id']='b'*64
        with self.assertRaises(ValueError):self.click('c',revision=1)

    def test_project_lock_prevents_overlapping_write(self):
        from runtime.operation_store import lock,Busy
        with lock(self.path.parent):
            with self.assertRaises(Busy):self.click('t1')

    def test_keyboard_buttons_fit_telegram_payload_and_show_selection(self):
        self.state['gallery']['selected']=[1,3]
        keyboard=gallery.keyboard(self.plan,self.state['gallery'])
        rows=keyboard['inline_keyboard']
        self.assertEqual(['✓ 1','2','✓ 3'],[b['text'] for row in rows[:-1] for b in row])
        self.assertTrue(all(len(b['callback_data'].encode())<=64 for row in rows for b in row))

    def test_regenerate_is_allowed_after_continue_and_clears_scene_vibes_state(self):
        self.state['gallery']['status'] = 'continued'
        self.state['selections'] = {'1': {'file': 'v1.mp4'}}
        self.state['vibes_batches'] = {'1': {'active_batch_id': 'b1'}}
        self.state['replacement_batches'] = {'1': ['b1']}
        self.state['reviews'] = {'1': {'b1': {}}}
        c.update(self.path, self.state)
        with self.assertRaises(ValueError):
            gallery.decide(self.path, self.plan, self.state, 'Continue', actor='42', owner='42')
        res = gallery.decide(self.path, self.plan, self.state, 'Regenerate 1', actor='42', owner='42')
        self.assertEqual([1], res['regenerate'])
        saved = c.read(self.path.parent / 'state.json')
        self.assertNotIn('opening-001', saved['assets'])
        self.assertNotIn('1', saved['selections'])
        self.assertNotIn('1', saved['vibes_batches'])
        self.assertNotIn('1', saved['replacement_batches'])
        self.assertNotIn('1', saved['reviews'])
        self.assertEqual('regenerating', saved['gallery']['status'])



class Dispatch(GalleryFixture, unittest.IsolatedAsyncioTestCase):
    async def test_toggles_never_wake_agent_and_final_dispatches_actual_owner(self):
        from runtime import gallery_callbacks
        from unittest.mock import AsyncMock
        query=NS(data='hg:'+'a'*16+':0:t2',id='q1',from_user=NS(id=42,full_name='Owner',first_name='Owner'),
                 message=NS(chat_id=42,chat=NS(type='private'),message_id=10,message_thread_id=None),
                 answer=AsyncMock(),edit_message_reply_markup=AsyncMock())
        adapter=NS(_is_callback_user_authorized=lambda *a,**k:True,build_source=lambda **k:NS(**k),handle_message=AsyncMock())
        with patch.object(gallery_callbacks,'credentials',return_value={'TELEGRAM_ALLOWED_USERS':'42'}), \
             patch.object(gallery_callbacks,'make_markup',side_effect=lambda x:x):
            await gallery_callbacks.handle(adapter,NS(callback_query=query,update_id=11))
            adapter.handle_message.assert_not_awaited()
            query.data='hg:'+'a'*16+':1:r'; query.id='q2'
            import sys
            with patch.dict(sys.modules,{'gateway.platforms.base':NS(MessageEvent=lambda **k:NS(**k))}):
                await gallery_callbacks.handle(adapter,NS(callback_query=query,update_id=12))
        event=adapter.handle_message.call_args.args[0]
        self.assertEqual('Regenerate 2',event.text)
        self.assertEqual('42',event.source.user_id)
        self.assertEqual('42',event.source.chat_id)
        self.assertEqual('10',event.message_id)
        self.assertEqual(str(self.path),event.reply_to_text.split('Project: ')[1].splitlines()[0])

    async def test_adapter_unauthorized_callback_does_not_mutate_project(self):
        from runtime import gallery_callbacks
        from unittest.mock import AsyncMock
        query=NS(data='hg:'+'a'*16+':0:c',id='q1',from_user=NS(id=42,first_name='Owner'),
                 message=NS(chat_id=42,chat=NS(type='private'),message_id=10,message_thread_id=None),answer=AsyncMock())
        adapter=NS(_is_callback_user_authorized=lambda *a,**k:False,handle_message=AsyncMock())
        with patch.object(gallery_callbacks,'credentials',return_value={'TELEGRAM_ALLOWED_USERS':'42'}):
            await gallery_callbacks.handle(adapter,NS(callback_query=query))
        self.assertEqual(self.state,c.read(self.path.parent/'state.json'))
        adapter.handle_message.assert_not_awaited()


class Patch(unittest.TestCase):
    def test_patch_is_narrow_idempotent_and_refuses_unknown_source(self):
        from runtime.gallery_patch import apply
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); file=root/'gateway'/'platforms'/'telegram.py';file.parent.mkdir(parents=True)
            file.write_text('        # --- Model picker callbacks ---\n        if data.startswith(("mp:",)):\n            return\n')
            apply(root); first=file.read_text();apply(root)
            self.assertEqual(first,file.read_text())
            self.assertIn('await handle(self, update)',first)
            file.write_text('unrecognized')
            with self.assertRaises(RuntimeError):apply(root)

class ConcurrentWrites(GalleryFixture, unittest.TestCase):
    def test_typed_decision_honors_project_lock(self):
        from runtime.operation_store import lock,Busy
        with lock(self.path.parent):
            with self.assertRaises(Busy):
                gallery.decide(self.path,self.plan,self.state,'Continue',actor='42',owner='42')

    def test_typed_decision_reloads_current_state_instead_of_overwriting_selection(self):
        self.click('t1')
        gallery.decide(self.path,self.plan,self.state,'Continue',actor='42',owner='42')
        self.assertEqual([1],c.read(self.path.parent/'state.json')['gallery']['selected'])
        self.assertEqual('continued',c.read(self.path.parent/'state.json')['gallery']['status'])

    def test_send_honors_project_lock(self):
        from runtime.operation_store import lock,Busy
        with lock(self.path.parent):
            with self.assertRaises(Busy):gallery.send(self.path,self.plan,self.state,None,'42')


class Publishing(GalleryFixture, unittest.TestCase):
    def test_legacy_reply_keyboard_upgrades_once_to_bound_inline_controls(self):
        from unittest.mock import Mock
        checkpoint=self.state['gallery']
        checkpoint.pop('callback_token'); checkpoint.pop('controls_message_id')
        checkpoint.update(controls_sent=True,deliveries={'0':[1,2,3]})
        c.update(self.path,self.state)
        api=NS(call=Mock(return_value={'message_id':20}))
        gallery.send(self.path,self.plan,self.state,api,'42')
        self.assertEqual(1,api.call.call_count)
        args=api.call.call_args.args
        self.assertEqual('sendMessage',args[0]);self.assertIn('inline_keyboard',json.loads(args[1]['reply_markup']))
        checkpoint=c.read(self.path.parent/'state.json')['gallery']
        self.assertEqual(20,checkpoint['controls_message_id']);self.assertEqual('42',checkpoint['owner'])
        gallery.send(self.path,self.plan,self.state,api,'42')
        self.assertEqual(1,api.call.call_count)

    def test_preview_attachment_compresses_png_to_small_jpeg(self):
        from PIL import Image
        png_path=self.root/'big.png'
        Image.new('RGB',(1376,768),color=(12,34,56)).save(png_path,format='PNG')
        fname,buf=gallery._preview_attachment(png_path,7)
        self.assertEqual('scene-007.jpg',fname)
        data=buf.getvalue()
        self.assertEqual(b'\xff\xd8',data[:2])
        self.assertLess(len(data),50000)
        buf.close()

    def test_large_gallery_120_scenes_packs_2x2_labelled_grids_into_3_media_groups(self):
        from PIL import Image
        from unittest.mock import Mock

        src_png=self.root/'sample-2k.png'
        Image.new('RGB',(320,180),color=(40,20,60)).save(src_png,format='PNG')
        big_plan={'title':'TenMinTest','scenes':[{'scene':i} for i in range(1,121)]}
        big_current={'id':'b'*64,'title':'TenMinTest','scenes':[{'scene':i,'file':str(src_png)} for i in range(1,121)]}
        self.state['gallery']={'id':big_current['id'],'status':'prepared','deliveries':{}}
        c.save(self.path,big_plan)
        c.update(self.path,self.state)

        def fake_call(method, data=None, files=None):
            if method == 'sendMediaGroup':
                return [{'message_id': i + 1} for i in range(len(files or {}))]
            return {'message_id': 999}

        api=NS(call=Mock(side_effect=fake_call))
        with patch.object(gallery,'manifest',return_value=big_current):
            res=gallery.send(self.path,big_plan,self.state,api,'42')
        self.assertEqual(120,res['scenes_sent'])
        media_calls=[call for call in api.call.call_args_list if call.args[0]=='sendMediaGroup']
        msg_calls=[call for call in api.call.call_args_list if call.args[0]=='sendMessage']
        self.assertEqual(3,len(media_calls))
        self.assertEqual(1,len(msg_calls))
        self.assertEqual(30,sum(len(call.args[2]) for call in media_calls))



class DispatchRecovery(GalleryFixture, unittest.IsolatedAsyncioTestCase):
    async def test_failed_callback_ack_does_not_drop_confirmed_owner_decision(self):
        from runtime import gallery_callbacks
        from unittest.mock import AsyncMock
        import sys
        query=NS(data='hg:'+'a'*16+':0:c',id='q1',from_user=NS(id=42,full_name='Owner',first_name='Owner'),
                 message=NS(chat_id=42,chat=NS(type='private'),message_id=10,message_thread_id=None,reply_text=AsyncMock()),
                 answer=AsyncMock(side_effect=RuntimeError('expired callback')),edit_message_reply_markup=AsyncMock())
        adapter=NS(_is_callback_user_authorized=lambda *a,**k:True,build_source=lambda **k:NS(**k),handle_message=AsyncMock())
        with patch.object(gallery_callbacks,'credentials',return_value={'TELEGRAM_ALLOWED_USERS':'42'}), \
             patch.object(gallery_callbacks,'make_markup',side_effect=lambda x:x), \
             patch.dict(sys.modules,{'gateway.platforms.base':NS(MessageEvent=lambda **k:NS(**k))}):
            await gallery_callbacks.handle(adapter,NS(callback_query=query,update_id=11))
        self.assertEqual('Continue',adapter.handle_message.call_args.args[0].text)

    async def test_failed_agent_dispatch_gives_actionable_typed_recovery(self):
        from runtime import gallery_callbacks
        from unittest.mock import AsyncMock
        import sys
        query=NS(data='hg:'+'a'*16+':0:c',id='q1',from_user=NS(id=42,full_name='Owner',first_name='Owner'),
                 message=NS(chat_id=42,chat=NS(type='private'),message_id=10,message_thread_id=None,reply_text=AsyncMock()),
                 answer=AsyncMock(),edit_message_reply_markup=AsyncMock())
        adapter=NS(_is_callback_user_authorized=lambda *a,**k:True,build_source=lambda **k:NS(**k),handle_message=AsyncMock(side_effect=RuntimeError('dispatch failed')))
        with patch.object(gallery_callbacks,'credentials',return_value={'TELEGRAM_ALLOWED_USERS':'42'}), \
             patch.object(gallery_callbacks,'make_markup',side_effect=lambda x:x), \
             patch.dict(sys.modules,{'gateway.platforms.base':NS(MessageEvent=lambda **k:NS(**k))}):
            await gallery_callbacks.handle(adapter,NS(callback_query=query,update_id=11))
        self.assertIn('Continue',query.message.reply_text.call_args.args[0])


if __name__ == '__main__': unittest.main()
