"""One user-facing scene-image checkpoint, bound to current input files."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import re
import secrets
from . import core as c


def _preview_attachment(file_path: str | Path, scene_num: int) -> tuple[str, io.BytesIO]:
    """Encode a fast ~45KB JPEG preview for Telegram while keeping full 2K PNGs locally on disk."""
    src = Path(file_path)
    try:
        from PIL import Image

        with Image.open(src) as img:
            rgb = img.convert('RGB')
            rgb.thumbnail((960, 540))
            buf = io.BytesIO()
            rgb.save(buf, format='JPEG', quality=72)
            buf.seek(0)
            return f'scene-{scene_num:03}.jpg', buf
    except Exception:
        return f'scene-{scene_num:03}.png', io.BytesIO(src.read_bytes())


def _grid_preview_attachment(items: list[dict], title: str) -> tuple[str, str, io.BytesIO, str]:
    """Pack up to 4 numbered scene images into one labeled 2x2 JPEG sheet for rapid Telegram review."""
    first_n = items[0]['scene']
    last_n = items[-1]['scene']
    key_name = f'scenes_{first_n}_{last_n}'
    caption = f'{title} — Scenes {first_n}–{last_n}' if first_n != last_n else f'{title} — Scene {first_n}'
    try:
        from PIL import Image, ImageDraw, ImageFont

        cell_w, cell_h = 800, 450
        cols = 2 if len(items) > 1 else 1
        rows = 2 if len(items) > 2 else 1
        canvas = Image.new('RGB', (cols * cell_w, rows * cell_h), (12, 12, 16))
        draw = ImageDraw.Draw(canvas)
        try:
            font = ImageFont.load_default(size=24)
        except TypeError:
            font = ImageFont.load_default()
        for idx, item in enumerate(items):
            col, row = idx % cols, idx // cols
            ox, oy = col * cell_w, row * cell_h
            with Image.open(item['file']) as img:
                rgb = img.convert('RGB')
                rgb.thumbnail((cell_w, cell_h))
                px = ox + (cell_w - rgb.width) // 2
                py = oy + (cell_h - rgb.height) // 2
                canvas.paste(rgb, (px, py))
            label = f'Scene {item["scene"]}'
            draw.rectangle((ox + 10, oy + 10, ox + 170, oy + 46), fill=(12, 12, 16))
            draw.text((ox + 18, oy + 15), label, fill=(255, 232, 120), font=font)
        buf = io.BytesIO()
        canvas.save(buf, format='JPEG', quality=76)
        buf.seek(0)
        return key_name, f'scenes-{first_n:03}-{last_n:03}.jpg', buf, caption
    except Exception:
        fname, buf = _preview_attachment(items[0]['file'], first_n)
        return key_name, fname, buf, caption


def manifest(path, plan, state):
    from runtime.run_lifecycle import require_active
    require_active(path)
    c.approved(plan, state)
    from runtime.asset_evidence import registered_asset_ready
    compiled_file=path.with_name('visual-prompts.json')
    c.need(compiled_file.exists(),'Compile original prompts before publishing the gallery')
    compiled=c.read(compiled_file)
    c.need(compiled.get('plan_sha256')==c.plan_hash(plan),'Gallery prompts changed; recompile and reconcile originals')
    scenes = []
    for scene in plan['scenes']:
        n = scene['scene']
        asset = state.get('assets', {}).get(f'opening-{n:03}', {})
        req_keys = ([scene['background']] if scene.get('background') else []) + [*scene['opening_characters'], f'opening-{n:03}']
        for key in req_keys:
            c.need(registered_asset_ready(path,key,plan,state,compiled),f'Scene {n}: original download evidence missing or stale for {key}; reconcile the saved file before gallery delivery')
        c.need(asset.get('plan_sha256') == c.plan_hash(plan), f'Scene {n}: opening image not ready')
        file = c.checked_file(path, asset)
        scenes.append({'scene':n, 'file':str(file), 'sha256':c.digest(file),
                       'input_sha256':c.input_fingerprint(path, plan, state, n)})
    digest = c.plan_hash({'title':plan['title'], 'scenes':scenes})
    return {'id':digest, 'title':plan['title'], 'scenes':scenes}


def _prepare(path, plan, state):
    result = manifest(path, plan, state)
    old = state.get('gallery', {})
    if old.get('id') != result['id']:
        state['gallery'] = {'id':result['id'], 'status':'prepared', 'deliveries':{}, 'at':c.now()}
    c.save(path.parent/'scene-gallery.json', result)
    c.update(path, state)
    return result


def require_continue(path, plan, state):
    current = manifest(path, plan, state)
    approval = state.get('gallery', {})
    c.need(approval.get('status') == 'continued' and approval.get('id') == current['id'],
           'Scene images await gallery Continue or changed since Continue. No animation submitted.')
    return True


def _decide(path, plan, state, text, *, actor, owner):
    c.need(str(actor) == str(owner) and bool(owner), 'Gallery decision must come from the bound Telegram owner')
    current = manifest(path, plan, state)
    checkpoint = state.get('gallery', {})
    message = text.strip()
    match = re.fullmatch(r'regenerate\s+(\d+(?:\s*[, ]\s*\d+)*)', message, re.I)
    allowed_statuses = ('awaiting_decision', 'continued') if match else ('awaiting_decision',)
    c.need(checkpoint.get('id') == current['id'] and checkpoint.get('status') in allowed_statuses,
           'Publish the current scene gallery before accepting a decision')
    if message.lower() == 'continue':
        checkpoint.update(status='continued', actor=str(actor), at=c.now())
        c.update(path, state)
        return {'continue':True, 'next':'animation'}
    if message.lower() == 'regenerate':
        return {'continue':False, 'next':'Ask which scene numbers; for example Regenerate 1, 3, 6.'}
    c.need(match, 'Reply Continue or Regenerate followed by scene numbers, for example Regenerate 1, 3')
    numbers = sorted({int(n) for n in re.findall(r'\d+', match[1])})
    valid = {s['scene'] for s in plan['scenes']}
    c.need(set(numbers) <= valid, 'Regenerate contains a scene number outside this project')
    for n in numbers:
        state.get('assets', {}).pop(f'opening-{n:03}', None)
        state.get('selections', {}).pop(str(n), None)
        state.get('vibes_batches', {}).pop(str(n), None)
        state.get('muse_batches', {}).pop(str(n), None)
        state.get('replacement_batches', {}).pop(str(n), None)
        state.get('reviews', {}).pop(str(n), None)
    checkpoint.update(status='regenerating', regenerate=numbers, deliveries={}, controls_sent=False, at=c.now())
    c.update(path, state)
    return {'continue':False, 'regenerate':numbers, 'next':'Regenerate only these scene openings, then publish a fresh gallery.'}


def keyboard(plan, checkpoint):
    """Compact revision-bound buttons; toggles never authorize regeneration."""
    prefix = f'hg:{checkpoint["callback_token"]}:{checkpoint.get("revision", 0)}:'
    selected = checkpoint.get('selected', [])
    buttons = [{'text': ('✓ ' if s['scene'] in selected else '') + str(s['scene']),
                'callback_data': prefix + 't' + str(s['scene'])} for s in plan['scenes']]
    return {'inline_keyboard': [buttons[n:n+5] for n in range(0, len(buttons), 5)] + [[
        {'text':'Regenerate selected', 'callback_data':prefix+'r'},
        {'text':'Continue', 'callback_data':prefix+'c'}]]}


def callback(path, data, *, owner, user_id, chat_id, chat_type, message_id, query_id):
    from runtime.run_lifecycle import require_active
    require_active(path)
    """Validate an actual callback and persist only the picker or final intent."""
    from runtime.operation_store import lock
    c.need(str(owner).isdigit() and str(user_id) == str(chat_id) == str(owner)
           and str(chat_type) == 'private', 'Only the bound owner in their private chat can use this gallery')
    match = re.fullmatch(r'hg:([0-9a-f]{16}):(\d+):(t\d+|r|c)', str(data))
    c.need(match and bool(query_id), 'Invalid gallery button')
    path, _, _ = c.project(path)
    with lock(path.parent):
        path, plan, state = c.project(path)
        checkpoint = state.get('gallery', {})
        current = manifest(path, plan, state)
        c.need(checkpoint.get('id') == current['id'] and checkpoint.get('status') == 'awaiting_decision',
               'This gallery is no longer current')
        action = match[3]
        revision = checkpoint.get('revision', 0)
        clicked_revision = int(match[2])
        # Rapid distinct taps can arrive from the same still-visible markup.
        # Permit older toggle revisions only for this exact current gallery;
        # a final decision must use the latest selection's revision.
        revision_valid = (clicked_revision <= revision if action.startswith('t')
                          else clicked_revision == revision)
        c.need(checkpoint.get('owner') == str(owner) and checkpoint.get('callback_token') == match[1]
               and str(checkpoint.get('controls_message_id')) == str(message_id)
               and revision_valid
               and not checkpoint.get('submitted_decision'), 'This gallery button has expired')
        seen = checkpoint.get('callback_queries', [])
        c.need(str(query_id) not in seen, 'This button press was already processed')
        selected = set(checkpoint.get('selected', []))
        decision = None
        if action.startswith('t'):
            number = int(action[1:])
            c.need(number in {s['scene'] for s in plan['scenes']}, 'Scene number outside this project')
            selected.symmetric_difference_update({number})
        elif action == 'r':
            c.need(selected, 'Select at least one scene first')
            decision = 'Regenerate ' + ', '.join(map(str, sorted(selected)))
        else:
            decision = 'Continue'
        checkpoint.update(selected=sorted(selected), revision=revision+1,
                          callback_queries=seen+[str(query_id)], at=c.now())
        if decision:
            checkpoint['submitted_decision'] = decision
        c.update(path, state)
        return {'decision':decision, 'keyboard':None if decision else keyboard(plan, checkpoint),
                'project':str(path), 'gallery_id':current['id']}


def _encode_gallery_batches(scenes: list[dict], title: str, deliveries: dict | None = None) -> list[tuple[str, list[tuple[str, str, io.BytesIO, str]]]]:
    """Build parallel-encoded un-delivered Telegram upload batches (1:1 for <=20 scenes, 2x2 grids for larger sets)."""
    delivered = deliveries or {}
    if len(scenes) > 20:
        groups = [scenes[i:i + 4] for i in range(0, len(scenes), 4)]
        meta_batches = [groups[i:i + 10] for i in range(0, len(groups), 10)]
        encoded: list[tuple[str, list[tuple[str, str, io.BytesIO, str]]]] = []
        pending_jobs: list[tuple[int, int, list[dict]]] = []
        for b_idx, grp_batch in enumerate(meta_batches):
            key = str(b_idx * 10)
            if key in delivered:
                continue
            for item_idx, grp in enumerate(grp_batch):
                pending_jobs.append((b_idx, item_idx, grp))
        if not pending_jobs:
            return []
        with ThreadPoolExecutor(max_workers=min(8, max(2, os.cpu_count() or 4))) as pool:
            results = list(pool.map(lambda job: (job[0], _grid_preview_attachment(job[2], title)), pending_jobs))
        grouped: dict[int, list[tuple[str, str, io.BytesIO, str]]] = {}
        for b_idx, payload in results:
            grouped.setdefault(b_idx, []).append(payload)
        for b_idx in sorted(grouped):
            encoded.append((str(b_idx * 10), grouped[b_idx]))
        return encoded

    def _single(item):
        fname, buf = _preview_attachment(item['file'], item['scene'])
        return 'scene' + str(item['scene']), fname, buf, f'{title} — Scene {item["scene"]}'

    encoded = []
    for start in range(0, len(scenes), 10):
        key = str(start)
        if key in delivered:
            continue
        batch_items = scenes[start:start + 10]
        if len(batch_items) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(batch_items))) as pool:
                entries = list(pool.map(_single, batch_items))
        else:
            entries = [_single(batch_items[0])]
        encoded.append((key, entries))
    return encoded


def _send(path, plan, state, api, owner):
    c.need(str(owner).isdigit(), 'Bind the Telegram owner during onboarding first')
    result = _prepare(path, plan, state)
    checkpoint = state['gallery']
    if checkpoint.get('status') == 'continued':
        return {'already_continued':True, 'gallery_id':result['id']}
    deliveries = checkpoint.setdefault('deliveries', {})
    batches = _encode_gallery_batches(result['scenes'], plan['title'], deliveries)
    for key, batch in batches:
        with ExitStack() as handles:
            files = {}
            media = []
            for attach_name, fname, buf, caption in batch:
                handles.callback(buf.close)
                files[attach_name] = (fname, buf)
                media.append({'type':'photo', 'media':'attach://'+attach_name, 'caption':caption})
            if len(batch) == 1:
                attachment = next(iter(files.values()))
                response = api.call('sendPhoto', {'chat_id':str(owner),'caption':media[0]['caption']}, {'photo':attachment})
                ids = [response['message_id']]
            else:
                response = api.call('sendMediaGroup', {'chat_id':str(owner),'media':json.dumps(media)}, files)
                ids = [m['message_id'] for m in response]
        deliveries[key] = ids
        c.update(path, state)
    if not checkpoint.get('controls_sent') or not checkpoint.get('callback_token') or not checkpoint.get('controls_message_id'):
        checkpoint.update(callback_token=secrets.token_hex(8), revision=0, selected=[], owner=str(owner))
        checkpoint.pop('submitted_decision', None)
        response = api.call('sendMessage', {'chat_id':str(owner),
                 'text':'Image generation is complete. Tap any scene numbers to regenerate, then Regenerate selected — or tap Continue to animate. (You can also type Continue or Regenerate 1, 3.)',
                 'reply_markup':json.dumps(keyboard(plan, checkpoint))})
        checkpoint['controls_message_id'] = response['message_id']
        checkpoint['controls_sent'] = True
    checkpoint.update(status='awaiting_decision', at=c.now())
    c.update(path, state)
    return {'gallery_id':result['id'], 'scenes_sent':len(result['scenes']), 'waiting_for':'Continue or Regenerate scene numbers'}


def _serialized(path, state, operation, *args, **kwargs):
    from runtime.operation_store import lock
    path, _, _ = c.project(path)
    with lock(path.parent):
        from runtime.run_lifecycle import require_active
        require_active(path)
        path, plan, latest = c.project(path)
        result = operation(path, plan, latest, *args, **kwargs)
        state.clear()
        state.update(latest)
        return result


def prepare(path, plan, state):
    return _serialized(path, state, _prepare)


def decide(path, plan, state, text, *, actor, owner):
    return _serialized(path, state, _decide, text, actor=actor, owner=owner)


def send(path, plan, state, api, owner):
    return _serialized(path, state, _send, api, owner)
