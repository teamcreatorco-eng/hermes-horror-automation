import unittest
from copy import deepcopy
from runtime.plan_checks import check_plan
from verification.adaptive.fixtures import plan, review


class PlanChecks(unittest.TestCase):
    def test_durations_do_not_impose_cast_or_word_counts(self):
        for seconds, shots in ((30, 2), (60, 5), (120, 7)):
            p = plan(seconds, shots)
            self.assertTrue(check_plan(p, review(p))['ready'])

    def test_hand_reference_is_not_full_person(self):
        p = plan()
        p['characters'].append({'id': 'CHAR-02-HAND', 'name': 'hand', 'reference_kind': 'body-part', 'reference_prompt': 'One isolated hand.'})
        p['scenes'][0]['characters'].append('CHAR-02-HAND')
        self.assertTrue(check_plan(p, review(p))['ready'])

    def test_offscreen_speaker_need_not_be_visible(self):
        p = plan()
        p['script'][0]['speaker'] = 'CHAR-01-MEERA'
        p['scenes'][0].update(audio_mode='offscreen', offscreen_staging='Meera behind camera.', characters=[], opening_characters=[])
        self.assertTrue(check_plan(p, review(p))['ready'])

    def test_review_missing_or_wrong_hash_is_pending(self):
        p = plan()
        self.assertFalse(check_plan(p)['ready'])
        r = review(p); r['plan_sha256'] = 'old'
        self.assertTrue(check_plan(p, r)['review_required'])

    def test_pickup_already_held_is_flagged_by_review(self):
        p = plan(); p['scenes'][0].update(opening='Key already in hand.', action='Pick key up from table.')
        r = review(p); r['scenes'][0]['pre_action'] = {'pass': False, 'observation': 'Key already held before pickup.'}
        result = check_plan(p, r)
        self.assertFalse(result['ready']); self.assertIn('Key already held', str(result['semantic_issues']))

    def test_missing_visible_reference_blocks(self):
        p = plan(); p['scenes'][0]['opening_characters'].append('CHAR-99-UNKNOWN')
        self.assertTrue(check_plan(p, review(p))['structural_errors'])

    def test_supplied_script_is_never_mutated(self):
        p = plan(supplied=True); before = deepcopy(p)
        self.assertTrue(check_plan(p, review(p))['ready']); self.assertEqual(before, p)

    def test_incomplete_or_duplicate_review_does_not_pass(self):
        p = plan(); r = review(p); r['scenes'] = [r['scenes'][0]] * 2
        self.assertFalse(check_plan(p, r)['ready'])

    def test_rejects_mouth_hidden_contradictory_cast_unsafe_motion_and_static_repetition(self):
        p = plan(shots=4)
        for idx, s in enumerate(p['scenes']):
            s.update(
                opening=f'Room angle {idx}',
                action=f'Meera opens drawer {idx}',
                ending=f'Drawer open {idx}',
                image_prompt=f'Meera by drawer {idx}',
                motion_prompt=f'Meera opens drawer {idx}.',
            )
        p['scenes'][0]['opening'] = 'Empty room, Meera not in frame, desk lit.'
        p['scenes'][0]['opening_characters'] = ['CHAR-01-MEERA']
        p['scenes'][1]['motion_prompt'] = 'Meera stands still, mouth hidden while fire dies and corpse falls.'
        p['scenes'][2]['action'] = 'Meera stands motionless by desk.'
        p['scenes'][3]['action'] = 'Meera stands frozen near window.'
        errs = '\n'.join(check_plan(p, review(p))['structural_errors'])
        self.assertIn('absent from frame', errs)
        self.assertIn('mouth hidden', errs)
        self.assertIn('moderation-risky', errs)
        self.assertIn('stands still/motionless', errs)

        p2 = plan(shots=4)
        for s in p2['scenes']:
            s['opening'] = 'Same identical room framing every shot.'
        res2 = check_plan(p2, review(p2))
        self.assertTrue(res2['quality_warnings'])

    def test_rejects_speaking_or_mouth_opening_in_non_native_scenes(self):
        p = plan(shots=1)
        p['script'][0]['speaker'] = 'CHAR-01-MEERA'
        p['scenes'][0].update(
            audio_mode='offscreen',
            offscreen_staging='Over-the-shoulder rear 3/4 view toward doorway.',
            action='Meera speaks in a chilling voice, her mouth opening wide toward the hall.',
            motion_prompt='Camera holds as she continues speaking.',
        )
        errs = '\n'.join(check_plan(p, review(p))['structural_errors'])
        self.assertIn('remove speaking/mouth-opening verbs', errs)

        p_native = plan(shots=1)
        p_native['script'][0]['speaker'] = 'CHAR-01-MEERA'
        p_native['scenes'][0].update(
            audio_mode='native',
            action='Meera speaks sharply toward the doorway.',
            motion_prompt='Subtle push-in as Meera speaks clearly.',
        )
        self.assertEqual([], check_plan(p_native, review(p_native))['structural_errors'])

    def test_impossible_180_neck_twist_and_post_approval_backward_compat(self):
        p = plan(shots=1)
        p['script'][0]['speaker'] = 'CHAR-01-MEERA'
        p['scenes'][0].update(
            audio_mode='offscreen',
            offscreen_staging='Over-the-shoulder rear 3/4 view toward doorway.',
            action='Meera speaks loudly while her neck turns 180 degrees unnaturally.',
            motion_prompt='Camera holds on 180-degree neck turn.',
        )
        strict = check_plan(p, review(p), pre_approval=True)
        self.assertFalse(strict['ready'])
        strict_errs = '\n'.join(strict['structural_errors'])
        self.assertIn('remove speaking/mouth-opening verbs', strict_errs)
        self.assertIn('impossible 180°/360° neck/head rotation', strict_errs)

        # Already-approved plans downgrade new authoring rules to warnings rather than deadlocking Flow regeneration.
        approved_res = check_plan(p, review(p), pre_approval=False)
        self.assertTrue(approved_res['ready'])
        self.assertEqual([], approved_res['structural_errors'])
        self.assertTrue(approved_res['quality_warnings'])

    def test_large_durations_enforce_minimum_scenes_and_words(self):
        import contextlib
        import io
        import sys
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from studio import cli, core as c

        p_short = plan(seconds=600, shots=20)
        res_short = check_plan(p_short, review(p_short), pre_approval=True)
        self.assertFalse(res_short['ready'])
        errs = '\n'.join(res_short['structural_errors'])
        warns = '\n'.join(res_short['quality_warnings'])
        self.assertIn('109 scenes (got 20)', errs)
        self.assertIn('545 words', warns)

        # Shorter Hindi word counts below target word heuristic warn without blocking check_plan or accept-script.
        p_few_words = plan(seconds=600, shots=110)
        for row in p_few_words['script']:
            row['text'] = 'रात सुनसान।'
        p_few_words['script_options'][0]['text'] = ' '.join(row['text'] for row in p_few_words['script'])
        res_few = check_plan(p_few_words, review(p_few_words), pre_approval=True)
        self.assertTrue(res_few['ready'])
        self.assertEqual([], res_few['structural_errors'])
        self.assertIn('545 words', '\n'.join(res_few['quality_warnings']))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / 'projects' / 'short-words-ok'
            proj_dir.mkdir(parents=True)
            proj = proj_dir / 'plan.json'
            c.save(proj, p_few_words)
            c.save(proj_dir / 'state.json', {'created_at': '2026-01-01T00:00:00Z'})
            c.save(proj_dir / 'semantic-review.json', review(p_few_words))
            buf = io.StringIO()
            with patch.object(c, 'ROOT', root), \
                 patch.object(c, 'LOCAL', root / '.local'), \
                 patch.object(c, 'PROJECTS', root / 'projects'), \
                 patch('runtime.run_lifecycle.require_active'), \
                 patch.object(sys, 'argv', ['studio.py', 'accept-script', '--project', str(proj), '--source', 'option-a']), \
                 contextlib.redirect_stdout(buf):
                cli.main()
            import json
            self.assertEqual('option-a', json.loads(buf.getvalue())['accepted_script'])
            self.assertEqual(c.plan_hash(c.read(proj)), c.read(proj.with_name('state.json'))['approval']['plan_sha256'])

        # Post-approval check softens duration gaps to warnings so in-flight legacy runs remain runnable.
        res_post = check_plan(p_short, review(p_short), pre_approval=False)
        self.assertTrue(res_post['ready'])
        self.assertTrue(res_post['quality_warnings'])

        p_full = plan(seconds=600, shots=110)
        for row in p_full['script']:
            row['text'] = 'रात के अंधेरे में हवेली का दरवाज़ा अचानक खुद ही कांप उठा।'
        p_full['script_options'][0]['text'] = ' '.join(row['text'] for row in p_full['script'])
        res_full = check_plan(p_full, review(p_full), pre_approval=True)
        self.assertTrue(res_full['ready'])
        self.assertEqual([], res_full['structural_errors'])

    def test_sound_only_phrases_in_motion_prompt_warn(self):
        p = plan(shots=1)
        p['scenes'][0]['motion_prompt'] = 'Knocking echoes across the hallway as shadows move.'
        res = check_plan(p, review(p))
        self.assertTrue(res['ready'])
        self.assertIn('sound-only phrasing', '\n'.join(res['quality_warnings']))

    def test_cli_accept_script_enforces_duration_and_append_scenes_grows_chunks(self):
        import contextlib
        import io
        import json
        import sys
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from studio import cli, core as c

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / 'projects' / 'duration-chunk-test'
            proj_dir.mkdir(parents=True)
            proj = proj_dir / 'plan.json'
            p = plan(seconds=120, shots=14)
            c.save(proj, p)
            c.save(proj_dir / 'state.json', {'created_at': '2026-01-01T00:00:00Z'})
            c.save(proj_dir / 'semantic-review.json', review(p))

            with patch.object(c, 'ROOT', root), \
                 patch.object(c, 'LOCAL', root / '.local'), \
                 patch.object(c, 'PROJECTS', root / 'projects'), \
                 patch('runtime.run_lifecycle.require_active'):
                err_buf, out_buf = io.StringIO(), io.StringIO()
                with patch.object(sys, 'argv', ['studio.py', 'accept-script', '--project', str(proj), '--source', 'option-a']), \
                     contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(out_buf):
                    with self.assertRaises(SystemExit) as ctx:
                        cli.main()
                self.assertEqual(1, ctx.exception.code)
                self.assertIn('22 scenes (got 14)', err_buf.getvalue())

                extra = plan(seconds=120, shots=24)
                for row in extra['script']:
                    row['text'] = 'रात के अंधेरे में हवेली का दरवाज़ा अचानक तेज़ी से हिलने लगा।'
                extra_rev = review(extra)
                chunk_file = proj_dir / 'chunk-2.json'
                chunk_file.write_text(
                    json.dumps({
                        'script': extra['script'][14:],
                        'scenes': extra['scenes'][14:],
                        'review_scenes': extra_rev['scenes'][14:],
                    }),
                    encoding='utf-8',
                )
                cur_plan = c.read(proj)
                for row in cur_plan['script']:
                    row['text'] = 'रात के अंधेरे में हवेली का दरवाज़ा अचानक तेज़ी से हिलने लगा।'
                cur_plan['script_options'][0]['text'] = ' '.join(row['text'] for row in cur_plan['script'])
                c.save(proj, cur_plan)

                out_buf = io.StringIO()
                with patch.object(sys, 'argv', ['studio.py', 'append-scenes', '--project', str(proj), '--chunk', str(chunk_file), '--option', 'option-a']), \
                     contextlib.redirect_stdout(out_buf):
                    cli.main()
                updated = c.read(proj)
                self.assertEqual(24, len(updated['scenes']))
                synced_review = c.read(proj_dir / 'semantic-review.json')
                self.assertEqual(c.plan_hash(updated), synced_review['plan_sha256'])
                self.assertEqual(24, len(synced_review['scenes']))

                out_buf = io.StringIO()
                with patch.object(sys, 'argv', ['studio.py', 'accept-script', '--project', str(proj), '--source', 'option-a']), \
                     contextlib.redirect_stdout(out_buf):
                    cli.main()
                saved_state = c.read(proj_dir / 'state.json')
                self.assertEqual(c.plan_hash(updated), saved_state['approval']['plan_sha256'])

    def test_location_mismatch_and_exited_vehicle_continuity_caught(self):
        p = plan(shots=4)
        p['backgrounds'] = [
            {'id': 'BG-01-BUS-STOP', 'name': 'Bus Stop', 'empty_prompt': 'Empty rural bus stop and asphalt road under rain.'},
            {'id': 'BG-02-BUS-INTERIOR', 'name': 'Bus Interior', 'empty_prompt': 'Empty interior of an old bus with vinyl seats and steering wheel.'},
            {'id': 'BG-03-HOME-DOORWAY', 'name': "Home Doorway", 'empty_prompt': 'Empty traditional Indian wooden home doorway and veranda.'},
        ]
        # Shot 1: exterior bus arrival wrongly placed in Bus Interior plate.
        p['scenes'][0].update(
            background='BG-02-BUS-INTERIOR',
            opening='A vintage bus approaches on the asphalt road toward the bus stop.',
            action='The bus pulls up and stops.',
            ending='The bus sits at the stop.',
        )
        # Shot 2: steering wheel / driver wrongly placed in Home Doorway plate.
        p['scenes'][1].update(
            background='BG-03-HOME-DOORWAY',
            opening='Driver sits at the steering wheel inside the bus under dashboard light.',
            action='Driver turns slightly toward the seats.',
            ending='Driver watches the passenger.',
        )
        # Shot 3: protagonist exits bus.
        p['scenes'][2].update(
            background='BG-01-BUS-STOP',
            opening='Meera steps at the bus door.',
            action='Meera leaps from the bus and sprints down the road toward home.',
            ending='Meera runs across the wet road away from the bus.',
        )
        # Shot 4: teleports back into BG-02-BUS-INTERIOR without re-boarding.
        p['scenes'][3].update(
            background='BG-02-BUS-INTERIOR',
            opening='Meera sits on a bus seat checking a ticket.',
            action='Meera turns the ticket in her palm.',
            ending='Meera stares at the old date.',
        )
        errs = '\n'.join(check_plan(p, review(p), pre_approval=True)['structural_errors'])
        self.assertIn('Scene 1:', errs)
        self.assertIn('exterior road/bus arrival', errs)
        self.assertIn('Scene 2:', errs)
        self.assertIn('inside a vehicle', errs)
        self.assertIn('Scene 4:', errs)
        self.assertIn('re-enters a bus interior plate', errs)
