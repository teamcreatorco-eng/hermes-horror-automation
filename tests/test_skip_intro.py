import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from studio import core as c
from studio import editor


class SkipIntroTests(unittest.TestCase):
    def config(self, skip):
        return {
            'preferences': {'skip_intro': skip},
            'browser': {s: {'observed_at': c.now()} for s in ('flow', 'vibes', 'google-ai-studio')},
            'voices': {'google-ai-studio': {'observed_at': c.now()}},
        }

    def test_explicit_skip_allows_onboarding_without_intro(self):
        with patch.object(c, 'config', return_value=self.config(True)):
            self.assertEqual(c.onboarding_errors(), [])

    def test_intro_remains_required_without_explicit_true(self):
        for skip in (False, None, 'true'):
            with self.subTest(skip=skip), patch.object(c, 'config', return_value=self.config(skip)):
                self.assertIn('Valid 5–6s intro with audio missing', c.onboarding_errors())

    def test_real_render_with_and_without_intro_preserves_story(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source.mp4'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
                       '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
                       '-t', '0.25', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                       '-pix_fmt', 'yuv420p', '-c:a', 'aac', source])
            expected = editor.frame_hashes(source)
            plan = {'title': 'Regression fixture', 'scenes': [{'scene': 1, 'audio_mode': 'native'}]}
            for skip in (True, False):
                with self.subTest(skip=skip):
                    project = root / str(skip)
                    project.mkdir()
                    cfg = {'preferences': {'skip_intro': skip}}
                    if not skip:
                        cfg['intro'] = {'file': source.name}
                    state = {'selections': {'1': {'file': str(source)}}}
                    with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                         patch.object(c, 'ready'), patch.object(c, 'update'), \
                         patch.object(c, 'checked_file', side_effect=lambda path, item: Path(item['file'])):
                        result = editor.render(project / 'plan.json', plan, state)
                    report = c.read(result['edit_report'])
                    self.assertEqual(report['intro_seconds'], 0 if skip else 0.25)
                    hashes = editor.frame_hashes(result['video_path'])
                    self.assertEqual(hashes if skip else hashes[len(expected):], expected)
                    self.assertTrue(report['source_story_frames_identical'])
                    self.assertAlmostEqual(result['duration_seconds'], 0.25 if skip else 0.5, delta=.12)

    def test_narration_scene_trims_dead_silent_tail_from_video_and_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source.mp4'
            speech = root / 'speech.wav'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
                       '-t', '2.0', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                       '-pix_fmt', 'yuv420p', '-an', source])
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=0.70',
                       '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=1.30',
                       '-filter_complex', '[0:a][1:a]concat=n=2:v=0:a=1[out]', '-map', '[out]',
                       '-c:a', 'pcm_s16le', speech])
            plan = {'title': 'Trim dead tail test', 'scenes': [{'scene': 1, 'audio_mode': 'narration'}]}
            project = root / 'proj'
            project.mkdir()
            cfg = {'preferences': {'skip_intro': True}}
            state = {'selections': {'1': {'file': str(source)}}, 'audio': {'1': {'file': str(speech)}}}
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _path, item: Path(item['file'])):
                result = editor.render(project / 'plan.json', plan, state)
            report = c.read(result['edit_report'])
            self.assertFalse(report['source_story_frames_identical'])
            self.assertGreaterEqual(report['dead_tail_trimmed_seconds'], 1.1)
            self.assertLess(result['duration_seconds'], 1.0)
            self.assertEqual(report['story_frames'], len(editor.frame_hashes(result['video_path'])))

    def test_keep_full_scenes_preserves_every_source_frame_even_when_audio_is_shorter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source.mp4'
            speech = root / 'speech.wav'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
                       '-t', '2.0', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                       '-pix_fmt', 'yuv420p', '-an', source])
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=0.70',
                       '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=1.30',
                       '-filter_complex', '[0:a][1:a]concat=n=2:v=0:a=1[out]', '-map', '[out]',
                       '-c:a', 'pcm_s16le', speech])
            plan = {'title': 'Full scenes test', 'scenes': [{'scene': 1, 'audio_mode': 'narration'}]}
            project = root / 'proj'
            project.mkdir()
            cfg = {'preferences': {'skip_intro': True}}
            state = {'selections': {'1': {'file': str(source)}}, 'audio': {'1': {'file': str(speech)}}}
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _path, item: Path(item['file'])):
                result = editor.render(project / 'plan.json', plan, state, keep_full_scenes=True)
            report = c.read(result['edit_report'])
            self.assertTrue(report['source_story_frames_identical'])
            self.assertEqual(0.0, report['dead_tail_trimmed_seconds'])
            self.assertAlmostEqual(2.0, result['duration_seconds'], delta=0.12)

    def test_five_second_story_clip_preserves_internal_pauses_and_action_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source-5s.mp4'
            speech = root / 'speech-paused.wav'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
                       '-t', '5.0', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                       '-pix_fmt', 'yuv420p', '-an', source])
            # 1.0s clause + 0.30s natural breath pause + 1.0s clause + 2.7s silence
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1.0',
                       '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=0.30',
                       '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1.0',
                       '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=2.70',
                       '-filter_complex', '[0:a][1:a][2:a][3:a]concat=n=4:v=0:a=1[out]', '-map', '[out]',
                       '-c:a', 'pcm_s16le', speech])
            plan = {'title': '5s Pacing Test', 'scenes': [{'scene': 1, 'audio_mode': 'narration'}]}
            project = root / 'proj5'
            project.mkdir()
            cfg = {'preferences': {'skip_intro': True}}
            state = {'selections': {'1': {'file': str(source)}}, 'audio': {'1': {'file': str(speech)}}}
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _path, item: Path(item['file'])):
                result = editor.render(project / 'plan.json', plan, state)
            report = c.read(result['edit_report'])
            sc_rep = report['scenes'][0]
            # Preserves the 0.30s natural internal pause uncut AND trims dead tail so dead space stays <= 1.0s without speeding/slowing video.
            self.assertEqual(1, len(sc_rep['kept_intervals']))
            self.assertGreaterEqual(sc_rep['speech_seconds'], 2.2)
            self.assertGreaterEqual(result['duration_seconds'], 2.60)
            self.assertLessEqual(result['duration_seconds'] - sc_rep['speech_seconds'], 1.05)

    def test_clean_speech_leaves_internal_pauses_uncut_when_span_fits_clip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source-5s.mp4'
            speech = root / 'speech-long-pause.wav'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
                       '-t', '5.0', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                       '-pix_fmt', 'yuv420p', '-an', source])
            # 0.80s speech + 0.70s internal pause + 0.80s speech (2.30s span) + 2.70s trailing silence.
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=0.80',
                       '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=0.70',
                       '-f', 'lavfi', '-i', 'sine=frequency=520:sample_rate=48000:duration=0.80',
                       '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=2.70',
                       '-filter_complex', '[0:a][1:a][2:a][3:a]concat=n=4:v=0:a=1[out]', '-map', '[out]',
                       '-c:a', 'pcm_s16le', speech])
            plan = {'title': 'Uncut Speech + Back Tail Trim', 'scenes': [{'scene': 1, 'audio_mode': 'narration'}]}
            project = root / 'proj'
            project.mkdir()
            cfg = {'preferences': {'skip_intro': True}}
            state = {'selections': {'1': {'file': str(source)}}, 'audio': {'1': {'file': str(speech)}}}
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _path, item: Path(item['file'])):
                result = editor.render(project / 'plan.json', plan, state)
            sc_rep = c.read(result['edit_report'])['scenes'][0]
            self.assertEqual(1, len(sc_rep['kept_intervals']))  # Zero internal audio cuts!
            self.assertEqual(1.0, sc_rep['tempo_multiplier'])
            self.assertGreaterEqual(sc_rep['speech_seconds'], 2.2)
            self.assertGreater(sc_rep['trimmed_seconds'], 1.0)

    def test_logo_onboarding_geometry_scaling_and_render_overlay(self):
        # 1. Exact geometry check at 1280x720 and proportional scaling at 1920x1080 & 2560x1440.
        g720 = editor.logo_layout(1280, 720, 200, 200)
        self.assertEqual({'width': 76, 'height': 76, 'x': 1132, 'y': 569, 'right_margin': 72, 'bottom_margin': 75, 'canvas_width': 1280, 'canvas_height': 720}, g720)
        g1080 = editor.logo_layout(1920, 1080, 200, 200)
        self.assertEqual({'width': 114, 'height': 114, 'x': 1698, 'y': 854, 'right_margin': 108, 'bottom_margin': 112, 'canvas_width': 1920, 'canvas_height': 1080}, g1080)
        g2k = editor.logo_layout(2560, 1440, 200, 200)
        self.assertEqual({'width': 152, 'height': 152, 'x': 2264, 'y': 1138, 'right_margin': 144, 'bottom_margin': 150, 'canvas_width': 2560, 'canvas_height': 1440}, g2k)

        # 2. Onboarding asks for logo whenever intro onboarding is enabled (skip_intro=False).
        with patch.object(c, 'config', return_value={
            'intro': {'file': 'intro/demo.mp4', 'sha256': 'a' * 64},
            'preferences': {'skip_intro': False},
            'browser': {s: {'observed_at': c.now()} for s in ('flow', 'vibes', 'google-ai-studio')},
            'voices': {'google-ai-studio': {'observed_at': c.now()}},
        }):
            self.assertIn('Valid channel logo image missing', c.onboarding_errors())

        # 3. Real FFmpeg composite places the square logo cleanly at x=1132, y=569 on 1280x720.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source.mp4'
            logo_png = root / 'channel-logo.png'
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=1280x720:r=24:d=0.5',
                       '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1', '-pix_fmt', 'yuv420p', str(source)])
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=100x100:d=0.1', '-frames:v', '1', str(logo_png)])
            stored_logo = root / 'logo/logo.png'
            stored_logo.parent.mkdir(parents=True)
            stored_logo.write_bytes(logo_png.read_bytes())

            project = root / 'proj-logo'
            project.mkdir()
            plan = {'title': 'Logo Overlay Test', 'scenes': [{'scene': 1, 'audio_mode': 'ambient'}]}
            cfg = {
                'preferences': {'skip_intro': True, 'skip_logo': False},
                'logo': {'file': 'logo/logo.png', 'sha256': c.digest(stored_logo), 'width': 100, 'height': 100},
            }
            state = {'selections': {'1': {'file': str(source)}}}
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _p, item: Path(item['file'])):
                res = editor.render(project / 'plan.json', plan, state)

            rep = c.read(res['edit_report'])
            self.assertEqual(1132, rep['logo']['x'])
            self.assertEqual(569, rep['logo']['y'])
            self.assertEqual(76, rep['logo']['height'])
            # Inspect RGB raw bytes cleanly via direct binary subprocess check.
            import subprocess
            rgb_bytes = subprocess.check_output([
                c.binary('ffmpeg'), '-hide_banner', '-v', 'error', '-i', res['video_path'],
                '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-',
            ])
            px_in = ((600 * 1280) + 1160) * 3
            px_out = ((100 * 1280) + 100) * 3
            self.assertGreater(rgb_bytes[px_in], 180)
            self.assertLess(rgb_bytes[px_in + 1], 40)
            self.assertLess(rgb_bytes[px_out], 20)

    def test_continuous_audio_block_never_slices_voiceover_trims_only_video_clips(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src1 = root / 'clip-1.mp4'
            src2 = root / 'clip-2.mp4'
            for src in (src1, src2):
                editor.ff([
                    '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
                    '-t', '5.0', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                    '-pix_fmt', 'yuv420p', '-an', src,
                ])
            # Unbroken 7.4s continuous block: 5.30s first clause (>5.0s clip1) + 0.30s breath + 1.80s second clause.
            blk_wav = root / 'block-full.wav'
            editor.ff([
                '-v', 'error',
                '-f', 'lavfi', '-i', 'sine=frequency=340:sample_rate=48000:duration=5.30',
                '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=0.30',
                '-f', 'lavfi', '-i', 'sine=frequency=480:sample_rate=48000:duration=1.80',
                '-filter_complex', '[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]',
                '-map', '[out]', '-c:a', 'pcm_s16le', blk_wav,
            ])
            plan = {
                'title': 'Continuous Voiceover Test',
                'scenes': [
                    {'scene': 1, 'audio_mode': 'narration'},
                    {'scene': 2, 'audio_mode': 'narration'},
                ],
                'script': [
                    {'scene': 1, 'speaker': 'NARRATOR', 'text': 'Peepal ke ped ke neeche bahut gehra sannata aur andhera tha.'},
                    {'scene': 2, 'speaker': 'NARRATOR', 'text': 'Ravi chaukanna tha.'},
                ],
            }
            p_hash = c.plan_hash(plan)
            voice = {'provider': 'google-ai-studio', 'id': 'Riko', 'name': 'Riko', 'plan_sha256': p_hash}
            project = root / 'proj'
            project.mkdir()
            cfg = {'preferences': {'skip_intro': True}}
            state = {
                'selections': {'1': {'file': str(src1)}, '2': {'file': str(src2)}},
                'voices': {'NARRATOR': voice},
                'audio_blocks': [{
                    'scenes': [1, 2],
                    'file': str(blk_wav),
                    'sha256': c.digest(blk_wav),
                    'plan_sha256': p_hash,
                    'speech_sha256': c.plan_hash([row['text'] for row in plan['script']]),
                    'voice': voice,
                }],
            }
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _p, item: Path(item['file'])):
                res = editor.render(project / 'plan.json', plan, state)

            rep = c.read(res['edit_report'])
            self.assertEqual(2, len(rep['scenes']))
            for sc_rep in rep['scenes']:
                self.assertEqual(1, len(sc_rep['kept_intervals']))
                self.assertEqual(0, sc_rep['internal_audio_cuts'])
                self.assertEqual(1.0, sc_rep['tempo_multiplier'])
            self.assertGreater(rep['dead_tail_trimmed_seconds'], 1.5)
            speech_ffconcat = (Path(res['edit_report']).parent / 'speech.ffconcat').read_text(encoding='utf-8')
            self.assertEqual(1, speech_ffconcat.count('file '))
            self.assertEqual(rep['story_frames'], len(editor.frame_hashes(res['video_path'])))
            _, _, vid_dur = c.media(res['video_path'], 'video')
            _, _, aud_dur = c.media(res['video_path'], 'audio')
            self.assertAlmostEqual(vid_dur, aud_dur, delta=0.20)

    def test_short_voiceover_on_five_second_clip_caps_dead_space_under_one_second_without_cutting_speech(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'clip-5s.mp4'
            speech = root / 'short-vo.wav'
            editor.ff([
                '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
                '-t', '5.0', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                '-pix_fmt', 'yuv420p', '-an', source,
            ])
            # 1.60s unbroken voiceover on a 5.0s clip: must NEVER get a forced 3.6s tail leaving >1.0s dead silence.
            editor.ff([
                '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1.60',
                '-c:a', 'pcm_s16le', speech,
            ])
            plan = {'title': 'Dead Space Cap Test', 'scenes': [{'scene': 1, 'audio_mode': 'narration'}]}
            project = root / 'proj-dead'
            project.mkdir()
            cfg = {'preferences': {'skip_intro': True}}
            state = {'selections': {'1': {'file': str(source)}}, 'audio': {'1': {'file': str(speech)}}}
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _p, item: Path(item['file'])):
                res = editor.render(project / 'plan.json', plan, state)
            rep = c.read(res['edit_report'])
            sc = rep['scenes'][0]
            self.assertEqual(1, len(sc['kept_intervals']))
            self.assertEqual(1.0, sc['tempo_multiplier'])
            dead_air = res['duration_seconds'] - sc['speech_seconds']
            self.assertGreaterEqual(dead_air, 0.25)
            self.assertLessEqual(dead_air, 1.0)
            _, _, aud_dur = c.media(res['video_path'], 'audio')
            self.assertAlmostEqual(res['duration_seconds'], aud_dur, delta=0.18)

    def test_continuous_long_block_never_mutes_at_quarter_duration_after_loudnorm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources = []
            for idx in range(1, 5):
                src = root / f'long-{idx}.mp4'
                editor.ff([
                    '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
                    '-t', '5.0', '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                    '-pix_fmt', 'yuv420p', '-an', src,
                ])
                sources.append(src)
            # 16.0s unbroken voiceover block (>12s!): regression guard against loudnorm 192kHz 1/4-length audio cutoff.
            blk_wav = root / 'block-16s.wav'
            editor.ff([
                '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=360:sample_rate=24000:duration=16.0',
                '-c:a', 'pcm_s16le', blk_wav,
            ])
            plan = {
                'title': 'Full Duration Continuity Test',
                'scenes': [{'scene': i, 'audio_mode': 'narration'} for i in range(1, 5)],
                'script': [{'scene': i, 'speaker': 'NARRATOR', 'text': f'Scene {i} ki kahani line'} for i in range(1, 5)],
            }
            p_hash = c.plan_hash(plan)
            voice = {'provider': 'google-ai-studio', 'id': 'Riko', 'name': 'Riko', 'plan_sha256': p_hash}
            project = root / 'proj-16s'
            project.mkdir()
            cfg = {'preferences': {'skip_intro': True}}
            state = {
                'selections': {str(i): {'file': str(sources[i - 1])} for i in range(1, 5)},
                'voices': {'NARRATOR': voice},
                'audio_blocks': [{
                    'scenes': [1, 2, 3, 4],
                    'file': str(blk_wav),
                    'sha256': c.digest(blk_wav),
                    'plan_sha256': p_hash,
                    'speech_sha256': c.plan_hash([row['text'] for row in plan['script']]),
                    'voice': voice,
                }],
            }
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _p, item: Path(item['file'])):
                res = editor.render(project / 'plan.json', plan, state)
            _, _, vid_dur = c.media(res['video_path'], 'video')
            _, _, aud_dur = c.media(res['video_path'], 'audio')
            self.assertGreaterEqual(aud_dur, 15.8)
            self.assertAlmostEqual(vid_dur, aud_dur, delta=0.25)

    def test_continuous_audio_block_with_channel_logo_never_shadows_video_dimensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sources = []
            for idx in (1, 2):
                src = root / f'blk-logo-{idx}.mp4'
                editor.ff([
                    '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=1280x720:r=24:d=2.0',
                    '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                    '-pix_fmt', 'yuv420p', '-an', src,
                ])
                sources.append(src)
            blk_wav = root / 'blk-logo.wav'
            editor.ff([
                '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=400:sample_rate=24000:duration=3.2',
                '-c:a', 'pcm_s16le', blk_wav,
            ])
            logo_png = root / 'logo/logo.png'
            logo_png.parent.mkdir(parents=True)
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'color=c=white:s=350x350:d=0.1', '-frames:v', '1', str(logo_png)])

            plan = {
                'title': 'Continuous Block + Logo Overlay Test',
                'scenes': [{'scene': 1, 'audio_mode': 'narration'}, {'scene': 2, 'audio_mode': 'narration'}],
                'script': [
                    {'scene': 1, 'speaker': 'NARRATOR', 'text': 'Peepal ke neeche hawa thi.'},
                    {'scene': 2, 'speaker': 'NARRATOR', 'text': 'Aman wahan ruk gaya.'},
                ],
            }
            p_hash = c.plan_hash(plan)
            voice = {'provider': 'google-ai-studio', 'id': 'Riko', 'name': 'Riko', 'plan_sha256': p_hash}
            project = root / 'proj-blk-logo'
            project.mkdir()
            cfg = {
                'preferences': {'skip_intro': True, 'skip_logo': False},
                'logo': {'file': 'logo/logo.png', 'sha256': c.digest(logo_png), 'width': 350, 'height': 350},
            }
            state = {
                'selections': {'1': {'file': str(sources[0])}, '2': {'file': str(sources[1])}},
                'voices': {'NARRATOR': voice},
                'audio_blocks': [{
                    'scenes': [1, 2],
                    'file': str(blk_wav),
                    'sha256': c.digest(blk_wav),
                    'plan_sha256': p_hash,
                    'speech_sha256': c.plan_hash([row['text'] for row in plan['script']]),
                    'voice': voice,
                }],
            }
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _p, item: Path(item['file'])):
                res = editor.render(project / 'plan.json', plan, state)
            rep = c.read(res['edit_report'])
            self.assertEqual(1132, rep['logo']['x'])
            self.assertEqual(569, rep['logo']['y'])
            self.assertEqual(76, rep['logo']['width'])
            self.assertEqual(76, rep['logo']['height'])

    def test_intro_and_channel_logo_render_together_with_continuous_audio_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            intro_mp4 = root / 'intro/intro.mp4'
            intro_mp4.parent.mkdir(parents=True)
            editor.ff([
                '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=1280x720:r=24:d=5.0',
                '-f', 'lavfi', '-i', 'sine=frequency=520:sample_rate=48000:duration=5.0',
                '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                '-pix_fmt', 'yuv420p', '-c:a', 'aac', intro_mp4,
            ])
            sources = []
            for idx in (1, 2):
                src = root / f'scene-both-{idx}.mp4'
                editor.ff([
                    '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=1280x720:r=24:d=2.0',
                    '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '3.1',
                    '-pix_fmt', 'yuv420p', '-an', src,
                ])
                sources.append(src)
            blk_wav = root / 'blk.wav'
            editor.ff([
                '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=400:sample_rate=24000:duration=3.2',
                '-c:a', 'pcm_s16le', blk_wav,
            ])
            logo_png = root / 'logo/logo.png'
            logo_png.parent.mkdir(parents=True)
            editor.ff(['-v', 'error', '-f', 'lavfi', '-i', 'color=c=white:s=350x350:d=0.1', '-frames:v', '1', str(logo_png)])

            plan = {
                'title': 'Intro + Logo + Block Test',
                'scenes': [{'scene': 1, 'audio_mode': 'narration'}, {'scene': 2, 'audio_mode': 'narration'}],
                'script': [
                    {'scene': 1, 'speaker': 'NARRATOR', 'text': 'Yeh raat khatarnak thi.'},
                    {'scene': 2, 'speaker': 'NARRATOR', 'text': 'Aman wahan ruk gaya.'},
                ],
            }
            p_hash = c.plan_hash(plan)
            voice = {'provider': 'google-ai-studio', 'id': 'Riko', 'name': 'Riko', 'plan_sha256': p_hash}
            project = root / 'proj-both'
            project.mkdir()
            cfg = {
                'preferences': {'skip_intro': False, 'skip_logo': False},
                'intro': {'file': 'intro/intro.mp4', 'sha256': c.digest(intro_mp4), 'duration_seconds': 5.0},
                'logo': {'file': 'logo/logo.png', 'sha256': c.digest(logo_png), 'width': 350, 'height': 350},
            }
            state = {
                'selections': {'1': {'file': str(sources[0])}, '2': {'file': str(sources[1])}},
                'voices': {'NARRATOR': voice},
                'audio_blocks': [{
                    'scenes': [1, 2],
                    'file': str(blk_wav),
                    'sha256': c.digest(blk_wav),
                    'plan_sha256': p_hash,
                    'speech_sha256': c.plan_hash([row['text'] for row in plan['script']]),
                    'voice': voice,
                }],
            }
            with patch.object(c, 'LOCAL', root), patch.object(c, 'config', return_value=cfg), \
                 patch.object(c, 'ready'), patch.object(c, 'update'), \
                 patch.object(c, 'checked_file', side_effect=lambda _p, item: Path(item['file'])):
                res = editor.render(project / 'plan.json', plan, state)
            rep = c.read(res['edit_report'])
            self.assertAlmostEqual(5.0, rep['intro_seconds'], delta=0.1)
            self.assertEqual(1132, rep['logo']['x'])
            self.assertEqual(569, rep['logo']['y'])
            _, _, vid_dur = c.media(res['video_path'], 'video')
            _, _, aud_dur = c.media(res['video_path'], 'audio')
            self.assertAlmostEqual(vid_dur, aud_dur, delta=0.25)
            self.assertGreaterEqual(vid_dur, 8.2)

    def test_deliver_final_video_sends_uncompressed_document_and_reveals_on_pc(self):
        import os
        from runtime import notifications

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / 'projects/demo'
            proj_dir.mkdir(parents=True)
            plan_file = proj_dir / 'plan.json'
            mp4 = proj_dir / 'final-demo.mp4'
            editor.ff([
                '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=320x240:r=24:d=1.2',
                '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1.2',
                '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(mp4),
            ])
            plan_obj = {'title': 'Haunted Haveli', 'scenes': [], 'script': []}
            state_obj = {'delivery': {'video_path': str(mp4), 'sha256': c.digest(mp4), 'duration_seconds': 1.2, 'uploaded': False}}
            c.save(plan_file, plan_obj)
            c.save(proj_dir / 'state.json', state_obj)
            c.save(proj_dir / 'delivery.json', state_obj['delivery'])

            sent_calls = []

            class FakeTg:
                def __init__(self, token):
                    self.token = token

                def call(self, method, data=None, files=None):
                    doc_tuple = (files or {}).get('document')
                    payload_bytes = doc_tuple[1].read() if doc_tuple else b''
                    sent_calls.append((method, data, len(payload_bytes), doc_tuple[0] if doc_tuple else ''))
                    return {'message_id': 9123}

            popen_calls = []

            def fake_reveal(path):
                cmd = notifications.desktop_reveal_command(path)
                popen_calls.append(cmd)
                return {'revealed': True, 'command': cmd, 'path': str(path)}

            with patch.object(c, 'ROOT', root), patch.object(c, 'LOCAL', root / '.local'), \
                 patch.object(c, 'PROJECTS', root / 'projects'), \
                 patch('runtime.notifications._telegram_target', return_value=(FakeTg('123:TOK'), '99999')), \
                 patch('runtime.notifications.reveal_video_on_pc', side_effect=fake_reveal):
                out = notifications.deliver_final_video(plan_file)

            self.assertTrue(out['uploaded'])
            self.assertTrue(out['revealed_on_pc'])
            self.assertTrue(out['original_quality'])
            self.assertEqual(9123, out['telegram_message_id'])
            doc_calls = [call for call in sent_calls if call[0] == 'sendDocument']
            msg_calls = [call for call in sent_calls if call[0] == 'sendMessage']
            self.assertEqual(1, len(doc_calls))
            self.assertEqual(1, len(msg_calls))
            self.assertEqual(mp4.stat().st_size, doc_calls[0][2])
            self.assertEqual('final-demo.mp4', doc_calls[0][3])
            self.assertEqual('true', doc_calls[0][1]['disable_content_type_detection'])
            if os.name == 'nt':
                self.assertEqual('explorer.exe', popen_calls[0][0])
            # Guarded default skips Explorer popups inside unit test process.
            skipped = notifications.reveal_video_on_pc(mp4)
            self.assertFalse(skipped['revealed'])

            from runtime import manage
            self.assertIn('ELEVENLABS_API_KEY', manage.ALLOWED_PROFILE_ENV)
            self.assertIn('ELEVENLABS_VOICE_ID', manage.ALLOWED_PROFILE_ENV)
            self.assertIn('ELEVENLABS_API_KEY=', (Path(__file__).resolve().parents[1] / '.env.example').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
