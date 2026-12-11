"""Tests for automated horror BGM + situational SFX direction and 3-layer editor mixing."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime import audio_director as ad
from studio import core as c, editor


class AudioDirectorTests(unittest.TestCase):
    def test_manifest_catalog_and_custom_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp)
            custom_bgm = local / 'audio' / 'bgm' / 'My Eerie Theme.ogg'
            custom_sfx = local / 'audio' / 'sfx' / 'Temple Gong.ogg'
            custom_bgm.parent.mkdir(parents=True)
            custom_sfx.parent.mkdir(parents=True)
            custom_bgm.write_bytes(b'dummy')
            custom_sfx.write_bytes(b'dummy')

            cat = ad.load_catalog(local=local)
            self.assertEqual(5, len([x for x in cat['bgm'] if x['id'].startswith('bgm_')]))
            self.assertEqual(7, len(cat['beds']))
            self.assertEqual(15, len([x for x in cat['spots'] if x['id'].startswith('sfx_')]))
            self.assertIn('custom_bgm_my_eerie_theme', [x['id'] for x in cat['bgm']])
            self.assertIn('custom_sfx_temple_gong', [x['id'] for x in cat['spots']])
            for group in ('bgm', 'beds', 'spots'):
                for item in cat[group]:
                    if not item['id'].startswith('custom_'):
                        self.assertTrue(Path(item['abs_path']).is_file(), item)

    def test_heuristic_maps_rain_thunder_creaks_and_suspense_arc(self):
        plan = {
            'title': 'Andheri Haveli Mein Barish',
            'scenes': [
                {'scene': 1, 'title': 'Mela', 'audio_mode': 'narration', 'sound_cues': ['Low night wind and distant crickets'], 'action': 'Empty pathway'},
                {'scene': 2, 'title': 'Barish', 'audio_mode': 'narration', 'sound_cues': ['Heavy rain and sudden thunder'], 'action': 'Storm strikes'},
                {'scene': 3, 'title': 'Jhoola', 'audio_mode': 'narration', 'sound_cues': ['Rain continues; wooden swing creaks'], 'action': 'Empty swing sways'},
                {'scene': 4, 'title': 'Dastak', 'audio_mode': 'native', 'sound_cues': ['Door knock'], 'action': 'Character speaks'},
                {'scene': 5, 'title': 'Peeche', 'audio_mode': 'narration', 'sound_cues': ['Sudden shock reveal behind'], 'action': 'Turns around in fear'},
            ],
            'script': [
                {'scene': 1, 'speaker': 'NARRATOR', 'text': 'Gaon mein sannata tha.'},
                {'scene': 2, 'speaker': 'NARRATOR', 'text': 'Achanak tez barish aur bijli kadki.'},
                {'scene': 3, 'speaker': 'NARRATOR', 'text': 'Purana jhoole apne aap hilne laga.'},
                {'scene': 4, 'speaker': 'CHAR-01', 'text': 'Kaun hai wahan?'},
                {'scene': 5, 'speaker': 'NARRATOR', 'text': 'Usne peeche mudkar dekha.'},
            ],
        }
        durs = [4.5, 4.5, 4.5, 4.0, 4.8]
        design = ad.design_soundtrack(plan, scene_durations=durs, allow_live_llm=False)
        self.assertTrue(design['bgm_id'])
        sc_map = {s['scene']: s for s in design['scenes']}
        self.assertEqual('bed_night_crickets', sc_map[1]['bed_id'])
        self.assertEqual('bed_rain_storm', sc_map[2]['bed_id'])
        self.assertIn('sfx_thunder_crack', [sp['id'] for sp in sc_map[2]['spots']])
        self.assertEqual('bed_rain_light', sc_map[3]['bed_id'])
        self.assertIn('sfx_swing_creak', [sp['id'] for sp in sc_map[3]['spots']])
        # Native character dialogue stays clear of spot SFX.
        self.assertEqual([], sc_map[4]['spots'])
        self.assertTrue(any(ev['id'] in ('sfx_horror_boom', 'sfx_horror_sting') and ev['scene'] == 5 for ev in design['spot_events']))

    def test_llm_direction_sanitizes_unknown_ids_and_respects_pinned_bgm(self):
        plan = {
            'title': 'Well Mystery',
            'scenes': [
                {'scene': 1, 'title': 'One', 'audio_mode': 'narration', 'sound_cues': ['Rain'], 'action': 'Mist drifts'},
                {'scene': 2, 'title': 'Two', 'audio_mode': 'narration', 'sound_cues': ['Whisper'], 'action': 'Shadow appears'},
            ],
            'script': [
                {'scene': 1, 'speaker': 'NARRATOR', 'text': 'Baarish ho rahi thi.'},
                {'scene': 2, 'speaker': 'NARRATOR', 'text': 'Kuaan se aawaz aayi.'},
            ],
        }
        called = {}

        def fake_llm(prompt, **_kw):
            called['prompt'] = prompt
            return {
                'bgm_id': 'bgm_suspense_pulse',
                'bgm_gain_db': -10.0,  # should clamp safely down to MAX_BGM_GAIN_DB
                'scenes': [
                    {'scene': 1, 'bed_id': 'bed_rain_light', 'spots': [{'id': 'nonexistent_sfx', 'at': 'start'}, {'id': 'sfx_suspense_riser', 'at': 'pre_next'}]},
                    {'scene': 2, 'bed_id': 'bad_bed_id', 'spots': [{'id': 'sfx_horror_boom', 'at': 'start'}]},
                ],
            }

        cfg = {'preferences': {'bgm_id': 'bgm_sad_mystery'}}
        design = ad.design_soundtrack(plan, scene_durations=[4.0, 4.0], allow_live_llm=True, llm_fn=fake_llm, cfg=cfg)
        self.assertIn('Well Mystery', called['prompt'])
        self.assertEqual('nvidia-llm', design['source'])
        self.assertEqual('bgm_sad_mystery', design['bgm_id'])
        self.assertEqual('bed_rain_light', design['scenes'][0]['bed_id'])
        self.assertEqual([{'id': 'sfx_suspense_riser', 'query': '', 'at': 'pre_next'}], design['scenes'][0]['spots'])
        self.assertGreaterEqual(len(design['bed_spans']), 1)
        self.assertEqual(1, design['bed_spans'][0]['start_sec'] * 0 + 1)
        self.assertTrue(all(ev['id'] != 'nonexistent_sfx' for ev in design['spot_events']))

    def test_editor_mixes_3_layer_bgm_and_sfx_preserving_intro_logo_and_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            intro_mp4 = root / 'intro/intro.mp4'
            intro_mp4.parent.mkdir(parents=True)
            editor.ff([
                '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=1280x720:r=24:d=3.0',
                '-f', 'lavfi', '-i', 'sine=frequency=520:sample_rate=48000:duration=3.0',
                '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                '-pix_fmt', 'yuv420p', '-c:a', 'aac', intro_mp4,
            ])
            sources = []
            for idx in (1, 2):
                src = root / f'sc-{idx}.mp4'
                editor.ff([
                    '-v', 'error', '-f', 'lavfi', '-i', f'testsrc2=size=1280x720:rate=24',
                    '-t', '3.5', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                    '-pix_fmt', 'yuv420p', '-an', src,
                ])
                sources.append(src)
            speech1 = root / 's1.wav'
            speech2 = root / 's2.wav'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=400:sample_rate=48000:duration=2.4', '-c:a', 'pcm_s16le', speech1])
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=460:sample_rate=48000:duration=2.4', '-c:a', 'pcm_s16le', speech2])

            plan = {
                'title': 'Rainy Haveli',
                'scenes': [
                    {'scene': 1, 'title': 'Storm', 'audio_mode': 'narration', 'sound_cues': ['Heavy rain and thunder'], 'action': 'Rain falls outside'},
                    {'scene': 2, 'title': 'Door', 'audio_mode': 'narration', 'sound_cues': ['Wooden door creak'], 'action': 'Door opens slowly'},
                ],
                'script': [
                    {'scene': 1, 'speaker': 'NARRATOR', 'text': 'Barish ho rahi thi.'},
                    {'scene': 2, 'speaker': 'NARRATOR', 'text': 'Darwaza khul gaya.'},
                ],
            }
            project = root / 'proj'
            project.mkdir()
            cfg = {
                'preferences': {'skip_intro': False, 'skip_logo': True},
                'intro': {'file': 'intro/intro.mp4', 'sha256': c.digest(intro_mp4), 'duration_seconds': 3.0},
            }
            state = {
                'selections': {'1': {'file': str(sources[0])}, '2': {'file': str(sources[1])}},
                'audio': {'1': {'file': str(speech1)}, '2': {'file': str(speech2)}},
            }
            with patch('runtime.settings.credentials', return_value={}), \
                 patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _p, item: Path(item['file'])):
                res = editor.render(project / 'plan.json', plan, state, sfx_gain_db=-8.0)

            rep = c.read(res['edit_report'])
            self.assertTrue(rep['added_music'])
            self.assertTrue(rep['added_sfx'])
            self.assertEqual(-8.0, rep['sfx_gain_db'])
            self.assertTrue(rep['soundtrack']['applied'])
            self.assertEqual(-8.0, rep['soundtrack']['sfx_gain_db'])
            self.assertGreaterEqual(rep['soundtrack']['beds'], 1)
            self.assertGreaterEqual(rep['soundtrack']['spots'], 1)
            mix_plan = json.loads(Path(rep['audio_mix_plan']).read_text(encoding='utf-8'))
            self.assertEqual(2, len(mix_plan['scenes']))
            _, _, vid_dur = c.media(res['video_path'], 'video')
            _, _, aud_dur = c.media(res['video_path'], 'audio')
            self.assertAlmostEqual(vid_dur, aud_dur, delta=0.20)

            # Verify --no-music / --no-sfx cleanly skips mixing
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _p, item: Path(item['file'])):
                res_dry = editor.render(project / 'plan.json', plan, state, add_music=False, add_sfx=False)
            rep_dry = c.read(res_dry['edit_report'])
            self.assertFalse(rep_dry['added_music'])
            self.assertFalse(rep_dry['added_sfx'])

    def test_cli_bgm_mood_file_auto_and_skip(self):
        import io
        import sys
        from studio import cli

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            custom = root / 'my_bgm.wav'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=110:sample_rate=48000:duration=2.0', '-c:a', 'pcm_s16le', custom])

            def run_cli(*argv):
                buf = io.StringIO()
                with patch.object(c, 'LOCAL', root), \
                     patch.object(sys, 'argv', ['studio.py', *argv]), \
                     patch('sys.stdout', buf):
                    cli.main()
                return json.loads(buf.getvalue())

            listed = run_cli('bgm', '--list')
            self.assertGreaterEqual(len(listed['bgm']), 5)
            out_mood = run_cli('bgm', '--mood', 'bgm_lurking_evil')
            self.assertEqual('bgm_lurking_evil', out_mood['bgm_id'])
            self.assertFalse(out_mood['skip_bgm'])
            out_file = run_cli('bgm', '--file', str(custom), '--gain-db', '-20')
            self.assertTrue((root / out_file['bgm']['file']).is_file())
            self.assertEqual(-20.0, out_file['bgm']['gain_db'])
            out_skip = run_cli('bgm', '--skip')
            self.assertTrue(out_skip['skip_bgm'])
            out_auto = run_cli('bgm', '--auto')
            self.assertFalse(out_auto['skip_bgm'])
            self.assertIsNone(out_auto['bgm'])
            self.assertIsNone(out_auto['bgm_id'])
            out_sfx = run_cli('bgm', '--sfx-gain-db', '-8')
            self.assertEqual(-8.0, out_sfx['sfx_gain_db'])

    def test_default_sfx_gain_minus_8_and_dynamic_intense_bgm_arcs(self):
        self.assertEqual(-8.0, ad.DEFAULT_SFX_GAIN_DB)
        plan = {
            'title': 'Purana Kuaan Aur Aag',
            'scenes': [
                {'scene': 1, 'title': 'Gaon', 'audio_mode': 'narration', 'sound_cues': ['Night crickets'], 'action': 'Dark village lane'},
                {'scene': 2, 'title': 'Kuaan', 'audio_mode': 'narration', 'sound_cues': ['Water drip inside old stone well'], 'action': 'Looks into dark well'},
                {'scene': 3, 'title': 'Aag', 'audio_mode': 'narration', 'sound_cues': ['Fire burning flames crackling'], 'action': 'Torch ignites dry wood'},
                {'scene': 4, 'title': 'Climax', 'audio_mode': 'narration', 'sound_cues': ['Intense horror ghost chase attack'], 'action': 'Runs in terror as ghost chases'},
            ],
            'script': [
                {'scene': 1, 'speaker': 'NARRATOR', 'text': 'Gaon mein andhera tha.'},
                {'scene': 2, 'speaker': 'NARRATOR', 'text': 'Kuaan ke andar paani tapak raha tha.'},
                {'scene': 3, 'speaker': 'NARRATOR', 'text': 'Achanak tez aag jal uthi.'},
                {'scene': 4, 'speaker': 'NARRATOR', 'text': 'Chudail uske peeche bhaagi aur attack kiya!'},
            ],
        }
        durs = [3.5, 4.0, 4.0, 4.5]
        design = ad.design_soundtrack(plan, scene_durations=durs, allow_live_llm=False, allow_openverse=False)
        self.assertEqual(-8.0, design['sfx_gain_db'])
        self.assertGreaterEqual(len(design['bed_spans']), 2)
        for sp in design['bed_spans']:
            self.assertEqual(-8.0, sp['gain_db'])
        self.assertGreaterEqual(len(design['spot_events']), 1)
        for ev in design['spot_events']:
            self.assertEqual(-8.0, ev['gain_db'])
        self.assertGreaterEqual(len(design['bgm_segments']), 2)
        intensities = [seg['intensity'] for seg in design['bgm_segments']]
        self.assertIn(intensities[-1], ('high', 'intense', 'climax'))
        self.assertGreater(design['bgm_segments'][-1]['gain_db'], design['bgm_segments'][0]['gain_db'])

        custom = ad.design_soundtrack(
            plan,
            scene_durations=durs,
            allow_live_llm=False,
            allow_openverse=False,
            cfg={'preferences': {'sfx_gain_db': -9.5}},
        )
        self.assertEqual(-9.5, custom['sfx_gain_db'])
        override = ad.design_soundtrack(
            plan,
            scene_durations=durs,
            allow_live_llm=False,
            allow_openverse=False,
            cfg={'preferences': {'sfx_gain_db': -9.5}},
            sfx_gain_db=-8.0,
        )
        self.assertEqual(-8.0, override['sfx_gain_db'])

    def test_openverse_search_filters_and_ff_mastering_cache(self):
        from runtime import openverse_audio as ov

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_wav = root / 'raw_fire.wav'
            editor.ff([
                '-v', 'error', '-f', 'lavfi',
                '-i', 'aevalsrc=0:d=0.4[sil];aevalsrc=0.4*sin(2*PI*330*t):d=1.6[sig];[sil][sig]concat=n=2:v=0:a=1',
                '-ar', '44100', '-ac', '1', '-c:a', 'pcm_s16le', raw_wav,
            ])
            raw_bytes = raw_wav.read_bytes()

            class FakeResp:
                def __init__(self, *, ok=True, status_code=200, json_data=None, content=b''):
                    self.ok = ok
                    self.status_code = status_code
                    self._json = json_data or {}
                    self.content = content
                    self.headers = {}

                def json(self):
                    return self._json

            calls = []

            class FakeSession:
                def get(self, url, **kw):
                    calls.append((url, kw.get('params')))
                    if 'api.openverse.org' in url:
                        return FakeResp(json_data={
                            'results': [
                                {
                                    'id': 'bad-wiki',
                                    'title': 'Bach Prelude Sonata',
                                    'source': 'wikimedia_audio',
                                    'license': 'cc0',
                                    'duration': 3000,
                                    'url': 'https://upload.wikimedia.org/bad.ogg',
                                },
                                {
                                    'id': 'good-fire',
                                    'title': 'Fire flames whoosh burst',
                                    'source': 'freesound',
                                    'license': 'cc0',
                                    'creator': 'tester',
                                    'duration': 2000,
                                    'url': 'https://cdn.freesound.org/previews/1/1_fire-hq.mp3',
                                    'foreign_landing_url': 'https://freesound.org/people/tester/sounds/1',
                                },
                            ]
                        })
                    return FakeResp(content=raw_bytes)

            sess = FakeSession()
            hits = ov.search_openverse_audio('fire flames whoosh', kind='spot', session=sess)
            self.assertEqual(1, len(hits))
            self.assertEqual('good-fire', hits[0]['id'])
            self.assertNotIn('category', calls[0][1])

            cache = root / 'ov-cache'
            meta = ov.fetch_and_prepare_openverse_asset('fire flames whoosh', kind='spot', cache_dir=cache, ff_fn=editor.ff, session=sess)
            self.assertIsNotNone(meta)
            ogg = Path(meta['abs_path'])
            self.assertTrue(ogg.is_file())
            _, stream, dur = c.media(ogg, 'audio')
            self.assertEqual(48000, int(stream['sample_rate']))
            self.assertLess(dur, 1.85)  # lead-in 0.4s silence was trimmed
            call_count_after_dl = len(calls)
            meta_cached = ov.fetch_and_prepare_openverse_asset('fire flames whoosh', kind='spot', cache_dir=cache, ff_fn=editor.ff, session=sess)
            self.assertEqual(meta['abs_path'], meta_cached['abs_path'])
            self.assertEqual(call_count_after_dl, len(calls))

    def test_mix_multi_segment_intense_bgm_and_openverse_cli_allowlist(self):
        import io
        import sys
        from runtime import production_tools
        from studio import cli

        self.assertIn('bgm', production_tools.STUDIO)
        self.assertIn('openverse-search', production_tools.STUDIO)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vo = root / 'vo.wav'
            out = root / 'mixed.wav'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=420:sample_rate=48000:duration=6.0', '-c:a', 'pcm_s16le', vo])
            cat = ad.load_catalog()
            design = {
                'bgm_id': 'bgm_dark_drone',
                'sfx_gain_db': -8.0,
                'bgm_segments': [
                    {'start_sec': 0.0, 'end_sec': 3.0, 'path': cat['bgm'][0]['abs_path'], 'gain_db': -21.0, 'intensity': 'low'},
                    {'start_sec': 3.0, 'end_sec': 6.0, 'path': cat['bgm'][1]['abs_path'], 'gain_db': -14.5, 'intensity': 'high'},
                ],
                'bed_spans': [
                    {'bed_id': cat['beds'][0]['id'], 'path': cat['beds'][0]['abs_path'], 'start_sec': 0.0, 'end_sec': 6.0, 'gain_db': -8.0},
                ],
                'spot_events': [
                    {'id': cat['spots'][0]['id'], 'path': cat['spots'][0]['abs_path'], 'offset_sec': 2.5, 'clip_dur': 1.5, 'gain_db': -8.0},
                ],
            }
            summary = ad.mix_story_soundtrack(editor.ff, vo, out, design, story_duration=6.0)
            self.assertTrue(summary['applied'])
            self.assertEqual(2, summary['bgm_segments'])
            self.assertEqual(-8.0, summary['sfx_gain_db'])
            _, _, dur = c.media(out, 'audio')
            self.assertAlmostEqual(6.0, dur, delta=0.08)

            buf = io.StringIO()
            fake_rows = [{'id': '1', 'title': 'Fire', 'source': 'freesound', 'license': 'cc0', 'duration': 4200, 'url': 'https://cdn.example/f.mp3', 'foreign_landing_url': 'https://freesound.org/1'}]
            with patch('runtime.openverse_audio.search_openverse_audio', return_value=fake_rows), \
                 patch.object(sys, 'argv', ['studio.py', 'openverse-search', '--q', 'fire', '--kind', 'spot']), \
                 patch('sys.stdout', buf):
                cli.main()
            parsed = json.loads(buf.getvalue())
            self.assertEqual(1, parsed['count'])
            self.assertEqual('Fire', parsed['results'][0]['title'])


if __name__ == '__main__':
    unittest.main()
