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


if __name__ == '__main__':
    unittest.main()
