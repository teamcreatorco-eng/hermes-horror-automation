import tempfile
from pathlib import Path
import unittest
import contextlib
import io
import json
from types import SimpleNamespace as NS
from unittest.mock import patch
from studio import core as c
from runtime.submission_queue import run
from runtime.visual_prompts import compile_plan
from verification.adaptive.fixtures import plan
from verification.adaptive.test_asset_evidence import png


class ProductionAssets(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.path=self.root/'story/plan.json';self.path.parent.mkdir()
        mocked=patch.object(c,'PROJECTS',self.root);mocked.start();self.addCleanup(mocked.stop)
        mocked_local=patch.object(c,'LOCAL',self.root/'.local');mocked_local.start();self.addCleanup(mocked_local.stop)
        self.plan=plan(); self.state={};c.accept_plan(self.plan,self.state,'option-a')
        c.save(self.path,self.plan);c.save(self.path.with_name('state.json'),self.state);compile_plan(self.path)
        self.compiled=c.read(self.path.with_name('visual-prompts.json'))

    def register_fixture(self,key,verified=False):
        file=self.path.parent/(key+'.png');file.write_bytes(png())
        item=c.import_file(self.path,file,'assets',key);item['plan_sha256']=c.plan_hash(self.plan)
        item['provenance']={'status':'unverified'}
        if verified:
            item['provider_asset_id']='media-'+key
            item['provenance']={'status':'verified-original','sha256':item['sha256'],
                'prompt_sha256':c.plan_hash(self.compiled['images'][key]),'dependencies':{},
                'provider_project_id':'p1','provider_media_id':item['provider_asset_id']}
            item['provenance']['submission_receipt']='job-'+key
        self.state.setdefault('assets',{})[key]=item;c.save(self.path.with_name('state.json'),self.state)

    def test_unverified_reference_does_not_unlock_background_or_scenes(self):
        self.register_fixture('CHAR-01-MEERA')
        status=run('next',self.path,now=100)
        self.assertEqual(['CHAR-01-MEERA'],status['eligible'])
        self.assertEqual(['CHAR-01-MEERA'],status['unverified_assets'])

    def test_verified_reference_unlocks_background_without_visual_review(self):
        self.register_fixture('CHAR-01-MEERA',True)
        status=run('next',self.path,now=100)
        self.assertEqual(['BG-01-ROOM'],status['eligible'])

    def test_queue_requires_no_owner_approval_between_image_waves(self):
        status=run('next',self.path,now=100)
        self.assertIs(False,status.get('owner_action_required'))
        self.assertEqual('continue_automatically',status.get('operator_action'))

    def two_characters(self):
        self.plan['characters'].append({**self.plan['characters'][0],'id':'CHAR-02-OTHER','name':'Other'})
        c.accept_plan(self.plan,self.state,'option-a');c.save(self.path,self.plan);c.save(self.path.with_name('state.json'),self.state)
        compile_plan(self.path)

    def test_first_finished_image_is_not_collected_before_remaining_prompts(self):
        self.two_characters();run('reserve',self.path,asset='CHAR-01-MEERA',now=100)
        run('accepted',self.path,asset='CHAR-01-MEERA',receipt='job-1',now=105)
        file=self.path.with_name('submission-queue.json');ledger=c.read(file)
        ledger['jobs']['CHAR-01-MEERA'].update(provider_media_id='media-1',provider_status='complete');c.save(file,ledger)
        status=run('next',self.path,now=110,max_pending=1)
        self.assertFalse(status.get('collection_allowed',True))
        self.assertEqual('dispatch',status.get('phase'))
        self.assertEqual('CHAR-02-OTHER',status['work_packet']['asset'])
        self.assertEqual([],status.get('in_flight'))

    def test_all_submitted_images_must_finish_before_collection(self):
        self.two_characters()
        for index,key in enumerate(['CHAR-01-MEERA','CHAR-02-OTHER']):
            run('reserve',self.path,asset=key,now=100+index*10);run('accepted',self.path,asset=key,receipt='job-'+str(index),now=101+index*10)
        status=run('next',self.path,now=120)
        self.assertFalse(status.get('collection_allowed',True))
        self.assertEqual('wait_generation',status.get('phase'))
        file=self.path.with_name('submission-queue.json');ledger=c.read(file)
        for index,job in enumerate(ledger['jobs'].values()):job.update(provider_media_id='media-'+str(index),provider_status='complete')
        c.save(file,ledger);status=run('next',self.path,now=130)
        self.assertTrue(status.get('collection_allowed',False));self.assertEqual('collect',status.get('phase'))

    def test_failed_wave_preserves_completed_outputs_without_unlocking_next_wave(self):
        self.two_characters()
        for index,key in enumerate(['CHAR-01-MEERA','CHAR-02-OTHER']):
            run('reserve',self.path,asset=key,now=100+index*10);run('accepted',self.path,asset=key,receipt='job-'+str(index),now=101+index*10)
        run('failed',self.path,asset='CHAR-02-OTHER',evidence='Provider rejected this job',now=120)
        file=self.path.with_name('submission-queue.json');ledger=c.read(file)
        ledger['jobs']['CHAR-01-MEERA'].update(provider_media_id='media-1',provider_status='complete');c.save(file,ledger)
        status=run('next',self.path,now=130)
        self.assertTrue(status.get('collection_allowed',False));self.assertEqual('salvage',status.get('phase'))
        self.assertEqual(['CHAR-01-MEERA'],status.get('ready_to_collect'));self.assertIsNone(status['work_packet'])

    def test_direct_reservation_cannot_bypass_a_failed_wave(self):
        self.two_characters()
        run('reserve',self.path,asset='CHAR-01-MEERA',now=100)
        run('accepted',self.path,asset='CHAR-01-MEERA',receipt='job-1',now=101)
        run('failed',self.path,asset='CHAR-01-MEERA',evidence='Provider failure',now=102)
        with self.assertRaisesRegex(ValueError,'failed'):
            run('reserve',self.path,asset='CHAR-02-OTHER',now=110)

    def test_standalone_queue_updates_derived_checkpoint(self):
        run('reserve',self.path,asset='CHAR-01-MEERA',now=100)
        run('accepted',self.path,asset='CHAR-01-MEERA',receipt='job-1',now=105)
        checkpoint=c.read(self.path.with_name('checkpoint.json'))
        self.assertEqual('accepted',checkpoint['jobs']['CHAR-01-MEERA']['status'])
        self.assertEqual('job-1',checkpoint['jobs']['CHAR-01-MEERA']['receipt'])

    def test_character_reference_ends_with_studio_override(self):
        prompt=self.compiled['images']['CHAR-01-MEERA']['prompt']
        self.assertIn('REFERENCE STUDIO OVERRIDE',prompt)
        self.assertIn('No street, room, scenery, rain or story props',prompt)

    def test_attachment_cannot_claim_another_saved_media_identity(self):
        self.register_fixture('CHAR-01-MEERA',True);self.register_fixture('BG-01-ROOM',True)
        proof=self.path.with_name('attachments.json')
        c.save(proof,{'references':{k:{'provider_asset_id':'WRONG','resolved_label':k}
            for k in ['BG-01-ROOM','CHAR-01-MEERA']}})
        with self.assertRaisesRegex(ValueError,'identity'):
            run('attachments',self.path,asset='opening-001',evidence=str(proof),now=100)

    def test_manual_asset_import_requires_original_job_evidence_too(self):
        from studio.cli import main
        file=self.path.parent/'download.png';file.write_bytes(png())
        args=['studio.py','asset','--project',str(self.path),'--id','CHAR-01-MEERA','--file',str(file),
              '--source-url','https://flow.google.com/project/p1/edit/m1']
        with patch('sys.argv',args),patch.object(c,'probe',return_value={'streams':[{'codec_type':'video','width':1,'height':1}]}), \
             patch.object(c,'execute',return_value=NS(stdout='{"streams":[{"nb_read_frames":"1"}]}')), \
             contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):main()
        self.assertNotIn('CHAR-01-MEERA',c.read(self.path.with_name('state.json')).get('assets',{}))

    def test_gallery_rejects_unverified_opening_instead_of_delivering_it(self):
        from studio.gallery import manifest
        for key in ['CHAR-01-MEERA','BG-01-ROOM','opening-001']:
            self.register_fixture(key)
        with self.assertRaisesRegex(ValueError,'original'):
            manifest(self.path,self.plan,self.state)

    def import_with_evidence(self, media='media-1', job_plan=None):
        from studio.cli import main
        file=self.path.parent/'download.png';file.write_bytes(png());proof=self.path.with_name('download-proof.json')
        packet_hash=c.plan_hash(self.compiled['images']['CHAR-01-MEERA'])
        c.save(self.path.with_name('submission-queue.json'),{'jobs':{'CHAR-01-MEERA':{
            'status':'accepted','receipt':'job-1','provider_media_id':'media-1',
            'plan_sha256':job_plan or c.plan_hash(self.plan),'prompt_sha256':packet_hash,'dependencies':{}}},'last_submit':0})
        c.save(self.path.with_name('browser-context.json'),{'project_id':'p1'})
        c.save(proof,{'asset_id':'CHAR-01-MEERA','file_sha256':c.digest(file),'dimensions':[1,1],
            'download':{'method':'browser-original','confirmed':True},'provider_project_id':'p1',
            'provider_media_id':media,'submission_receipt':'job-1','prompt_sha256':packet_hash,'dependencies':{}})
        args=['studio.py','asset','--project',str(self.path),'--id','CHAR-01-MEERA','--file',str(file),
            '--source-url','https://flow.google.com/project/p1/edit/'+media,'--evidence',str(proof)]
        with patch('sys.argv',args),patch.object(c,'probe',return_value={'streams':[{'codec_type':'video','width':1,'height':1}]}), \
             patch.object(c,'execute',return_value=NS(stdout='{"streams":[{"nb_read_frames":"1"}]}')), \
             contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):main()

    def test_manual_import_cannot_relabel_known_output_or_old_plan(self):
        with self.assertRaises(SystemExit):self.import_with_evidence(media='wrong-media')
        with self.assertRaises(SystemExit):self.import_with_evidence(job_plan='old-plan')
        self.assertNotIn('CHAR-01-MEERA',c.read(self.path.with_name('state.json')).get('assets',{}))

    def test_matching_manual_original_import_is_ready_without_quality_review(self):
        from runtime.asset_evidence import registered_asset_ready
        self.import_with_evidence()
        state=c.read(self.path.with_name('state.json'))
        self.assertTrue(registered_asset_ready(self.path,'CHAR-01-MEERA',self.plan,state,self.compiled))
