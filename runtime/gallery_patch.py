"""Narrow callback hook for the pinned Hermes Telegram adapter."""
from pathlib import Path


def apply(source):
    path = Path(source)/'gateway/platforms/telegram.py'
    text = path.read_text(encoding='utf-8')
    old = '        # --- Model picker callbacks ---'
    if text.count(old) != 1:
        raise RuntimeError('Pinned Telegram callback handler changed. Refusing an unverified gallery patch.')
    marker = '# Horror Studio: owner-bound gallery selections bypass the AI.'
    if marker not in text:
        new = '''        # Horror Studio: owner-bound gallery selections bypass the AI.
        if data.startswith("hg:"):
            from runtime.gallery_callbacks import handle
            await handle(self, update)
            return

''' + old
        text = text.replace(old, new, 1)
    intake_marker = '# Horror Studio: owner-bound intake buttons bypass extra typing.'
    if intake_marker not in text:
        intake_block = '''        # Horror Studio: owner-bound intake buttons bypass extra typing.
        if data.startswith("hi:"):
            from runtime.intake_callbacks import handle as handle_intake
            await handle_intake(self, update)
            return

''' + old
        text = text.replace(old, intake_block, 1)
    path.write_text(text, encoding='utf-8')
    return {'telegram_scene_multiselect': True, 'telegram_intake_buttons': True}
