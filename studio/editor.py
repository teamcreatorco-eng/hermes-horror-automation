"""Source-preserving picture assembly, conservative speech cleanup, reusable intro."""
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import json
import math
import re
from pathlib import Path
from . import core as c


def ff(args):
    tool = c.binary('ffmpeg')
    c.need(tool, 'FFmpeg missing')
    return c.execute([tool, '-hide_banner', '-y', *args])


def frame_hashes(file):
    result = ff(['-v', 'error', '-i', file, '-map', '0:v:0', '-f', 'framemd5', '-']).stdout
    return [ln.rsplit(',', 1)[-1].strip() for ln in result.splitlines() if ln and not ln.startswith('#')]


def signature(stream):
    return tuple(stream.get(k) for k in ('codec_name', 'profile', 'level', 'width', 'height', 'pix_fmt', 'r_frame_rate', 'time_base'))


def _encode_profile_args(stream):
    """Extract normalized H.264 encoder settings matching the source stream signature."""
    timescale = Fraction(stream['time_base']).denominator
    profile = str(stream.get('profile', 'High')).lower()
    profile = {'constrained baseline': 'baseline'}.get(profile, profile)
    c.need(profile in ('high', 'main', 'baseline'), 'Unsupported source H.264 profile')
    level = str(int(stream['level']) / 10)
    return timescale, profile, level


def logo_layout(canvas_width: int, canvas_height: int, logo_width: int, logo_height: int) -> dict:
    """Compute proportional bottom-right channel logo geometry matching 1280x720 (h=76, right=72, bottom=75)."""
    cw = max(1, int(canvas_width))
    ch = max(1, int(canvas_height))
    lw = max(1, int(logo_width))
    lh = max(1, int(logo_height))
    sx = float(cw) / 1280.0
    sy = float(ch) / 720.0
    target_h = max(1, round(76.0 * sy))
    target_w = max(1, round(target_h * (float(lw) / float(lh))))
    right_margin = round(72.0 * sx)
    bottom_margin = round(75.0 * sy)
    x = max(0, cw - target_w - right_margin)
    y = max(0, ch - target_h - bottom_margin)
    return {
        'width': target_w,
        'height': target_h,
        'x': x,
        'y': y,
        'right_margin': right_margin,
        'bottom_margin': bottom_margin,
        'canvas_width': cw,
        'canvas_height': ch,
    }


def _reencode_scene_frame_count(src, dest, target_frames, fps, enc_args, sig, *, vf=None, label='Adjusted'):
    """Trim or tail-extend a scene clip cleanly to target_frames while preserving exact source video format."""
    timescale, profile, level = enc_args
    cmd = ['-v', 'error', '-i', src, '-map', '0:v:0', '-an']
    if vf:
        cmd.extend(['-vf', vf])
    cmd.extend([
        '-r', str(fps), '-frames:v', str(target_frames),
        '-c:v', 'libx264', '-preset', 'fast', '-profile:v', profile, '-level:v', level,
        '-pix_fmt', 'yuv420p', '-video_track_timescale', str(timescale), '-crf', '16', dest,
    ])
    ff(cmd)
    _, out_stream, _ = c.media(dest, 'video')
    c.need(signature(out_stream) == sig, f'{label} scene {dest.name} encoder cannot match source format')
    hashes = frame_hashes(dest)
    c.need(len(hashes) == target_frames, f'{label} scene {dest.name} produced {len(hashes)} frames, expected {target_frames}')
    return dest, target_frames / float(fps), hashes


def _trim_scene_clip(src, dest, kept_frames, fps, enc_args, sig):
    """Trim dead silent tail frames from a non-native scene while preserving exact source video signature."""
    return _reencode_scene_frame_count(src, dest, kept_frames, fps, enc_args, sig, label='Trimmed')


def _extend_scene_clip(src, dest, needed_frames, orig_frames, fps, enc_args, sig):
    """Hold the last frame gently when untouched 1.0x narration exceeds source clip length."""
    extra_sec = max(0.25, (int(needed_frames) - int(orig_frames)) / float(fps) + 0.5)
    return _reencode_scene_frame_count(
        src,
        dest,
        needed_frames,
        fps,
        enc_args,
        sig,
        vf=f'tpad=stop_mode=clone:stop_duration={extra_sec:.6f}',
        label='Extended',
    )


def clean_speech(source, output, seconds, *, trim_to_speech: bool = False, fps: Fraction | None = None, min_trim_excess: float = 0.10, allow_extend: bool = False):
    raw = output.with_name(output.stem + '-raw.wav')
    ff(['-v', 'error', '-i', source, '-vn', '-af', 'aresample=48000,loudnorm=I=-14:TP=-2:LRA=7,aresample=48000', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', raw])
    _, _, duration = c.media(raw, 'audio')
    scan = ff(['-i', raw, '-af', 'silencedetect=noise=-40dB:d=0.15', '-f', 'null', '-']).stderr
    starts = [float(x) for x in re.findall(r'silence_start: ([\d.]+)', scan)]
    ends = [float(x) for x in re.findall(r'silence_end: ([\d.]+)', scan)]
    cuts = []
    for start, end in zip(starts, ends):
        if end - start < .15: continue
        if start < .025: cuts.append((0, max(0, end - .02)))
        elif end >= duration - .025: cuts.append((min(duration, start + .04), duration))
        else: cuts.append((start + .04, end - .04))
    kept_tight, cursor = [], 0.0
    for start, end in cuts:
        if start > cursor: kept_tight.append((cursor, start))
        cursor = end
    if cursor < duration: kept_tight.append((cursor, duration))
    speech_seconds = sum(e - s for s, e in kept_tight)
    c.need(kept_tight and speech_seconds > .10, f'Speech file contains no usable speech ({source.name}, {duration:.2f}s); rerun studio.py tts to regenerate narration.')
    c.need(not (len(cuts) == 1 and cuts[0][0] == 0 and cuts[0][1] >= duration - .1), 'Speech file is effectively silent')

    # Keep the voiceover completely intact without any internal cuts — outer leading/trailing silence trim only.
    head_cut = cuts[0][1] if (cuts and cuts[0][0] == 0) else 0.0
    tail_cut = cuts[-1][0] if (cuts and cuts[-1][1] >= duration - 0.001) else duration
    span_dur = max(0.10, tail_cut - head_cut) if tail_cut > head_cut else duration
    max_spoken = max(.1, seconds - .025)
    kept = [(head_cut, tail_cut)]
    active_seconds = span_dur

    rate = 1.0
    req = active_seconds / max_spoken
    orig_frames = max(1, round(seconds * float(fps))) if fps is not None else None
    if active_seconds > max_spoken and not allow_extend:
        c.need(
            False,
            f'{source.name}: narration requires {req:.2f}x speed (exceeds 1.0x natural velocity limit; '
            f'{active_seconds:.2f}s > {max_spoken:.2f}s fit budget for {seconds:.2f}s clip). '
            f'Re-record shorter/faster or generate a longer take; no voice speedup or video hold was added.',
        )

    kept_frames = None
    lead_delay_ms = 100 if (seconds - active_seconds) >= 0.25 else 15
    lead_sec = lead_delay_ms / 1000.0
    if active_seconds > max_spoken and allow_extend:
        lead_delay_ms = 50
        lead_sec = 0.050
        natural = active_seconds + lead_sec + 0.12
        if fps is not None and orig_frames is not None:
            kept_frames = max(orig_frames + 1, math.ceil(natural * float(fps)))
            out_seconds = kept_frames / float(fps)
        else:
            out_seconds = natural
    elif trim_to_speech:
        # Keep voiceover completely unbroken and cap total dead air cleanly at <= 1.0s (no forced 3.6s silent floor).
        max_dead_air = 0.85
        tail_pad = min(0.70, max(0.12, max_dead_air - lead_sec))
        if seconds >= 4.0:
            natural = min(seconds, max(min(seconds, 1.25), active_seconds + lead_sec + tail_pad))
        else:
            lead_delay_ms = 15
            lead_sec = 0.015
            natural = min(seconds, active_seconds + .12)
        excess = max(0.0, seconds - natural)
        untrimmed_dead = max(0.0, seconds - (active_seconds + lead_sec))
        should_trim = excess >= max(0.0, float(min_trim_excess)) or (untrimmed_dead > 1.0 and excess > 0.04)
        if fps is not None and orig_frames is not None:
            min_cut_frames = max(3, round(.10 * float(fps)))
            want_frames = min(orig_frames, max(6, math.ceil(natural * float(fps))))
            kept_frames = want_frames if (should_trim and (orig_frames - want_frames) >= min_cut_frames) else orig_frames
            out_seconds = kept_frames / float(fps)
        else:
            out_seconds = max(.25, natural) if (should_trim and excess >= .04) else seconds
    else:
        lead_delay_ms = 15
        out_seconds = seconds
    graph = [f'[0:a]asplit={len(kept)}' + ''.join(f'[s{i}]' for i in range(len(kept)))]
    for i, (start, end) in enumerate(kept):
        graph.append(f'[s{i}]atrim=start={start}:end={end},asetpts=PTS-STARTPTS,afade=t=in:d=0.002,afade=t=out:st={max(0,end-start-.002)}:d=0.002[p{i}]')
    samples = round(out_seconds * 48000)
    graph.append(''.join(f'[p{i}]' for i in range(len(kept))) + f'concat=n={len(kept)}:v=0:a=1,adelay={lead_delay_ms}:all=1,apad,atrim=end_sample={samples}[out]')
    ff(['-v', 'error', '-i', raw, '-filter_complex', ';'.join(graph), '-map', '[out]', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', output])
    return {'original_seconds': duration, 'speech_seconds': active_seconds, 'kept_intervals': kept,
            'tempo_multiplier': rate, 'output_seconds': samples / 48000,
            'trimmed_seconds': max(0.0, seconds - samples / 48000), 'kept_frames': kept_frames,
            'review_limit': 'Conservative amplitude-based silence detection is not speech recognition; listen to line boundaries.'}


def _measure_continuous_span(source: Path) -> tuple[float, float, float, float]:
    """Inspect a continuous voiceover file for outer leading/trailing silence without internal slicing."""
    _, _, duration = c.media(source, 'audio')
    scan = ff(['-i', str(source), '-af', 'aresample=48000,silencedetect=noise=-40dB:d=0.15', '-f', 'null', '-']).stderr
    starts = [float(x) for x in re.findall(r'silence_start: ([\d.]+)', scan)]
    ends = [float(x) for x in re.findall(r'silence_end: ([\d.]+)', scan)]
    cuts = []
    for start, end in zip(starts, ends):
        if end - start < .15:
            continue
        if start < .025:
            cuts.append((0.0, max(0.0, end - .02)))
        elif end >= duration - .025:
            cuts.append((min(duration, start + .04), duration))
        else:
            cuts.append((start + .04, end - .04))
    kept_tight, cursor = [], 0.0
    for start, end in cuts:
        if start > cursor:
            kept_tight.append((cursor, start))
        cursor = end
    if cursor < duration:
        kept_tight.append((cursor, duration))
    speech_seconds = sum(e - s for s, e in kept_tight)
    c.need(kept_tight and speech_seconds > .10, f'Speech file contains no usable speech ({source.name}, {duration:.2f}s); rerun studio.py tts to regenerate narration.')
    c.need(not (len(cuts) == 1 and cuts[0][0] == 0 and cuts[0][1] >= duration - .1), 'Speech file is effectively silent')
    head_cut = cuts[0][1] if (cuts and cuts[0][0] == 0) else 0.0
    tail_cut = cuts[-1][0] if (cuts and cuts[-1][1] >= duration - 0.001) else duration
    span_dur = max(0.10, tail_cut - head_cut) if tail_cut > head_cut else duration
    return duration, head_cut, tail_cut, span_dur


def _allocate_block_video_frames(orig_frames_list: list[int], weights: list[int], target_total_frames: int, fps: Fraction) -> list[int]:
    """Allocate whole video frames per scene (cutting only video tails) totaling target_total_frames."""
    k = len(orig_frames_list)
    if k == 0:
        return []
    total_orig = sum(orig_frames_list)
    goal = max(k, min(total_orig, int(target_total_frames)))
    if goal >= total_orig:
        return list(orig_frames_list)
    floors = [min(orig, max(6, round(min(1.50, orig / float(fps)) * float(fps)))) for orig in orig_frames_list]
    if sum(floors) > goal:
        scale = float(goal) / float(max(1, sum(floors)))
        floors = [max(1, min(orig, int(f * scale))) for f, orig in zip(floors, orig_frames_list)]
    frames = list(floors)
    rem = goal - sum(frames)
    safe_weights = [max(1.0, float(w)) for w in weights]
    while rem > 0:
        room = [i for i in range(k) if frames[i] < orig_frames_list[i]]
        if not room:
            break
        wsum = sum(safe_weights[i] for i in room)
        added = 0
        for i in room:
            share = int(round(rem * (safe_weights[i] / wsum)))
            give = min(orig_frames_list[i] - frames[i], share)
            if give > 0:
                frames[i] += give
                added += give
        rem = goal - sum(frames)
        if added == 0:
            for i in sorted(room, key=lambda idx: (orig_frames_list[idx] - frames[idx], safe_weights[idx]), reverse=True):
                if rem <= 0:
                    break
                take = min(rem, orig_frames_list[i] - frames[i])
                frames[i] += take
                rem -= take
            break
    while sum(frames) > goal:
        over = sum(frames) - goal
        reducible = [i for i in range(k) if frames[i] > 1]
        if not reducible:
            break
        for i in sorted(reducible, key=lambda idx: frames[idx], reverse=True):
            if over <= 0:
                break
            cut = min(over, frames[i] - 1)
            frames[i] -= cut
            over -= cut
    return frames


def _render_continuous_audio_block(
    path: Path,
    work: Path,
    block_entry: dict,
    group_indices: list[int],
    plan: dict,
    sources: list[Path],
    durations: list[float],
    original_hashes: list[list[str]],
    fps: Fraction,
    trim_to_speech: bool,
    keep_full_scenes: bool,
    min_trim_excess: float,
) -> tuple[Path, float, dict[int, int], list[dict]]:
    """Process one unbroken multi-scene voiceover file with zero internal cuts; trim only video tails."""
    blk_src = c.checked_file(path, block_entry)
    duration, head_cut, tail_cut, active_span = _measure_continuous_span(blk_src)
    orig_frames_list = [len(original_hashes[idx]) for idx in group_indices]
    block_raw_video = sum(durations[idx] for idx in group_indices)
    max_spoken = max(0.10, block_raw_video - 0.025)

    should_trim = bool(trim_to_speech and not keep_full_scenes)
    total_orig_frames = sum(orig_frames_list)
    block_extended = False
    if active_span > max_spoken:
        block_extended = True
        want_total_frames = max(total_orig_frames + 1, math.ceil((active_span + 0.050 + 0.12) * float(fps)))
        kept_frames_list = list(orig_frames_list)
        kept_frames_list[-1] += want_total_frames - total_orig_frames
    elif should_trim:
        natural = min(block_raw_video, active_span + 0.65) if (active_span + 0.65 <= block_raw_video) else min(block_raw_video, active_span + 0.15)
        excess = max(0.0, block_raw_video - natural)
        min_cut_frames = max(3, round(max(0.0, float(min_trim_excess)) * float(fps)))
        want_total_frames = min(total_orig_frames, max(len(group_indices) * 6, math.ceil(natural * float(fps))))
        if excess >= max(0.0, float(min_trim_excess)) and (total_orig_frames - want_total_frames) >= min_cut_frames:
            weights = [
                max(2, len(re.sub(r'\s+', '', str(plan['script'][idx].get('text') or ''))))
                for idx in group_indices
            ]
            kept_frames_list = _allocate_block_video_frames(orig_frames_list, weights, want_total_frames, fps)
        else:
            kept_frames_list = list(orig_frames_list)
    else:
        kept_frames_list = list(orig_frames_list)

    block_out_frames = sum(kept_frames_list)
    block_used_dur = block_out_frames / float(fps)
    s_a = plan['scenes'][group_indices[0]]['scene']
    s_b = plan['scenes'][group_indices[-1]]['scene']
    blk_out = work / f'block-{s_a:03}-{s_b:03}.wav'
    samples_out = round(block_used_dur * 48000)
    lead_delay_ms = 50 if block_extended else (100 if (active_span + 0.25 <= block_used_dur) else 15)
    ff([
        '-v', 'error', '-i', str(blk_src), '-vn',
        '-af', (
            f'atrim=start={head_cut:.6f}:end={tail_cut:.6f},asetpts=PTS-STARTPTS,'
            f'aresample=48000,loudnorm=I=-14:TP=-2:LRA=7,aresample=48000,'
            f'adelay={lead_delay_ms}:all=1,apad,atrim=end_sample={samples_out}'
        ),
        '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', str(blk_out),
    ])
    _, _, blk_out_dur = c.media(blk_out, 'audio')
    c.need(
        abs(blk_out_dur - block_used_dur) <= 0.12,
        f'Continuous block audio {blk_out.name} length mismatch ({blk_out_dur:.2f}s != {block_used_dur:.2f}s).',
    )

    # Preserve subtle Vibes ambient bed continuously under block if any source clip carries audio.
    if plan.get('workflow_mode') == 'chatgpt' and any(
        any(s.get('codec_type') == 'audio' for s in c.probe(sources[idx])['streams'])
        for idx in group_indices
    ):
        try:
            sfx_parts = []
            sfx_inputs = []
            for j, idx in enumerate(group_indices):
                src = sources[idx]
                used_scene_dur = kept_frames_list[j] / float(fps)
                scene_samples = round(used_scene_dur * 48000)
                if any(s.get('codec_type') == 'audio' for s in c.probe(src)['streams']):
                    sfx_inputs.extend(['-i', str(src)])
                    sfx_parts.append(f'[{len(sfx_inputs) // 2 - 1}:a]aresample=48000,apad,atrim=end_sample={scene_samples},asetpts=PTS-STARTPTS[sx{j}]')
                else:
                    sfx_inputs.extend(['-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=48000'])
                    sfx_parts.append(f'[{len(sfx_inputs) // 2 - 1}:a]atrim=end_sample={scene_samples},asetpts=PTS-STARTPTS[sx{j}]')
            bed_wav = work / f'block-{s_a:03}-{s_b:03}-sfx.wav'
            bed_graph = ';'.join(sfx_parts) + ';' + ''.join(f'[sx{j}]' for j in range(len(group_indices))) + f'concat=n={len(group_indices)}:v=0:a=1[bed]'
            ff(['-v', 'error', *sfx_inputs, '-filter_complex', bed_graph, '-map', '[bed]', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', str(bed_wav)])
            mixed_wav = work / f'block-{s_a:03}-{s_b:03}-mix.wav'
            ff([
                '-v', 'error', '-i', str(blk_out), '-i', str(bed_wav),
                '-filter_complex',
                f'[1:a]aresample=48000,apad,atrim=end_sample={samples_out},volume=0.18[sfx];'
                f'[0:a][sfx]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[out]',
                '-map', '[out]', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', str(mixed_wav),
            ])
            mixed_wav.replace(blk_out)
        except Exception:
            pass

    trim_targets: dict[int, int] = {}
    audits: list[dict] = []
    for j, idx in enumerate(group_indices):
        kf = kept_frames_list[j]
        used_d = kf / float(fps)
        orig_d = durations[idx]
        if kf != orig_frames_list[j]:
            trim_targets[idx] = kf
        mode = 'native-tts-fallback' if plan['scenes'][idx]['audio_mode'] == 'native' else plan['scenes'][idx]['audio_mode']
        audits.append({
            'mode': mode,
            'continuous_block': blk_src.name,
            'original_seconds': duration,
            'speech_seconds': active_span,
            'kept_intervals': [[head_cut, tail_cut]],
            'internal_audio_cuts': 0,
            'tempo_multiplier': 1.0,
            'output_seconds': used_d,
            'trimmed_seconds': max(0.0, orig_d - used_d),
            'kept_frames': kf,
            'review_limit': 'Continuous unbroken full-block voiceover; zero internal audio cuts.',
        })
    return blk_out, block_used_dur, trim_targets, audits


def _is_fixed_h264(stream: dict) -> bool:
    """Return True when a stream already uses CFR H.264/yuv420p compatible with stream-copy concat."""
    return (
        stream.get('codec_name') == 'h264'
        and stream.get('pix_fmt') == 'yuv420p'
        and stream.get('avg_frame_rate') == stream.get('r_frame_rate')
    )


def _normalize_muse_clip(
    src: Path,
    dest: Path,
    target_stream: dict,
    fps: Fraction,
    enc_args: tuple[int, str, str],
    target_sig: tuple | None = None,
) -> dict:
    """Transcode an incompatible/VFR Muse clip to match the canonical CFR H.264 concat signature."""
    timescale, profile, level = enc_args
    w, h = int(target_stream['width']), int(target_stream['height'])
    vf = f'scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1'
    ff([
        '-v', 'error', '-i', src, '-map', '0:v:0', '-map', '0:a?',
        '-vf', vf, '-fps_mode', 'cfr', '-r', str(fps),
        '-c:v', 'libx264', '-preset', 'fast', '-profile:v', profile, '-level:v', level,
        '-pix_fmt', 'yuv420p', '-video_track_timescale', str(timescale), '-crf', '16',
        '-c:a', 'aac', '-ar', '48000', '-ac', '2', dest,
    ])
    _, norm_stream, _ = c.media(dest, 'video')
    if target_sig is not None:
        c.need(signature(norm_stream) == target_sig, f'Normalized Muse scene {dest.name} could not match target format')
    c.need(norm_stream.get('avg_frame_rate') == norm_stream.get('r_frame_rate'), f'Normalized Muse scene {dest.name} remained VFR')
    return norm_stream


def concat_file(file, entries):
    # CLI-controlled imported names only. Never interpolate shell commands.
    def quote(path):
        return str(Path(path).resolve()).replace('\\', '/').replace("'", "'\\''")
    file.write_text('ffconcat version 1.0\n' + ''.join(f"file '{quote(p)}'\nduration {d:.12f}\n" for p, d in entries), encoding='utf-8')


def render(path, plan, state, *, trim_to_speech: bool = True, keep_full_scenes: bool = False, min_trim_excess: float = 0.10, add_music: bool | None = None, add_sfx: bool | None = None, sfx_gain_db: float | None = None):
    c.ready(path, plan, state)
    try:
        from runtime.notifications import stage_notice
        stage_notice(path, 'edit', 'Assembling final video...')
    except Exception:
        pass
    work = path.parent / 'edit' / c.now().replace(':', '').replace('+', '-')
    work.mkdir(parents=True, exist_ok=False)
    sources = [c.checked_file(path, state['selections'][str(s['scene'])]) for s in plan['scenes']]
    videos = [c.media(f, 'video')[1] for f in sources]
    clip_providers = [
        c.selection_provider(
            plan,
            state['selections'][str(s['scene'])],
            state.get('reviews', {}).get(str(s['scene'])),
        )
        for s in plan['scenes']
    ]
    if 'muse' in clip_providers:
        ref = next((st for st, p in zip(videos, clip_providers) if p != 'muse' and _is_fixed_h264(st)), None)
        if ref is None:
            ref = next((st for st in videos if _is_fixed_h264(st)), None)
        if ref is None:
            base_fps = Fraction(videos[0].get('r_frame_rate') or '24')
            if base_fps <= 0 or base_fps > 120:
                base_fps = Fraction(24, 1)
            target0 = {
                'width': max(640, int(videos[0]['width']) - (int(videos[0]['width']) % 2)),
                'height': max(360, int(videos[0]['height']) - (int(videos[0]['height']) % 2)),
            }
            norm0 = work / f"muse-norm-{plan['scenes'][0]['scene']:03}.mp4"
            videos[0] = _normalize_muse_clip(sources[0], norm0, target0, base_fps, (12288, 'high', '4.0'))
            sources[0] = norm0
            ref = videos[0]
        ref_sig = signature(ref)
        ref_fps = Fraction(ref['r_frame_rate'])
        c.need(ref_fps > 0 and ref_fps <= 120, 'Invalid source frame rate')
        ref_enc_args = _encode_profile_args(ref)
        for idx, (sc, stream, prov) in enumerate(zip(plan['scenes'], list(videos), clip_providers)):
            if signature(stream) != ref_sig or not _is_fixed_h264(stream):
                c.need(
                    prov == 'muse',
                    'Selected Vibes video formats differ. Obtain matching 720p/native-fps takes; Vibes motion will not be silently converted.',
                )
                src_orig = sources[idx]
                norm_dest = work / f"muse-norm-{sc['scene']:03}.mp4"
                videos[idx] = _normalize_muse_clip(src_orig, norm_dest, ref, ref_fps, ref_enc_args, ref_sig)
                sources[idx] = norm_dest

    sig = signature(videos[0])
    c.need(all(signature(vid_s) == sig for vid_s in videos), 'Selected video formats differ. Obtain matching 720p/native-fps takes; source motion will not be silently converted.')
    video_stream = videos[0]
    c.need(video_stream['codec_name'] == 'h264' and video_stream.get('pix_fmt') == 'yuv420p', 'Source-preserving editor currently supports H.264/yuv420p clips')
    fps = Fraction(video_stream['r_frame_rate'])
    c.need(fps > 0 and fps <= 120, 'Invalid source frame rate')
    # A fixed native frame cadence is required for source-copy assembly.
    for stream in videos:
        c.need(stream.get('avg_frame_rate') == stream.get('r_frame_rate'), 'Variable-frame-rate source requires a separately reviewed edit')
    enc_args = _encode_profile_args(video_stream)
    original_hashes = [frame_hashes(f) for f in sources]
    durations = [len(h) / float(fps) for h in original_hashes]
    c.need(all(d > 0 for d in durations), 'A selected source has no decoded frames')
    cfg = c.config()
    intro_length, intro_actual = 0.0, 0
    intro_pictures, intro_audio_entries, story_audio_entries, records = [], [], [], []
    if cfg.get('preferences', {}).get('skip_intro') is not True:
        intro_file = c.LOCAL / cfg['intro']['file']
        intro_video = work / 'intro.mp4'
        _, _, intro_duration = c.media(intro_file, 'video')
        intro_frames = round(intro_duration * float(fps))
        timescale, profile, level = enc_args
        # Only the intro is normalized. Un-trimmed story frames remain stream-copied.
        ff(['-v', 'error', '-i', intro_file, '-map', '0:v:0', '-an', '-vf', f'scale={video_stream["width"]}:{video_stream["height"]}:force_original_aspect_ratio=decrease,pad={video_stream["width"]}:{video_stream["height"]}:(ow-iw)/2:(oh-ih)/2,setsar=1', '-r', str(fps), '-frames:v', str(intro_frames), '-c:v', 'libx264', '-profile:v', profile, '-level:v', level, '-pix_fmt', 'yuv420p', '-video_track_timescale', str(timescale), '-crf', '18', intro_video])
        _, intro_stream, _ = c.media(intro_video, 'video')
        c.need(signature(intro_stream) == sig, 'Intro encoder cannot match the selected source format')
        intro_length = intro_frames / float(fps)
        intro_wav = work / 'intro.wav'
        ff(['-v', 'error', '-i', intro_file, '-vn', '-af', f'aresample=48000,apad,atrim=end_sample={round(intro_length*48000)}', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', intro_wav])
        intro_pictures.append((intro_video, intro_length))
        intro_audio_entries.append((intro_wav, intro_length))
        intro_actual = len(frame_hashes(intro_video))
    used_sources = list(sources)
    used_durations = list(durations)
    used_hashes = [list(h) for h in original_hashes]
    trim_jobs = []
    has_vid_audio_flags = [
        any(s.get('codec_type') == 'audio' for s in c.probe(src)['streams'])
        for src in sources
    ]
    use_native_flags = [
        scene['audio_mode'] == 'ambient'
        or (scene['audio_mode'] == 'native' and (has_vid_audio_flags[idx] or str(scene['scene']) not in state.get('audio', {})))
        for idx, scene in enumerate(plan['scenes'])
    ]
    current_plan_hash = c.plan_hash(plan)
    scene_num_to_idx = {scene['scene']: idx for idx, scene in enumerate(plan['scenes'])}
    block_starts: dict[int, tuple[dict, list[int]]] = {}
    covered_by_block: set[int] = set()
    for blk in (state.get('audio_blocks') or []):
        if not isinstance(blk, dict) or blk.get('plan_sha256') != current_plan_hash:
            continue
        sc_nums = blk.get('scenes') or []
        if len(sc_nums) < 2 or not all(sn in scene_num_to_idx for sn in sc_nums):
            continue
        idxs = [scene_num_to_idx[sn] for sn in sc_nums]
        if idxs != list(range(idxs[0], idxs[0] + len(idxs))):
            continue
        if any(idx in covered_by_block or use_native_flags[idx] for idx in idxs):
            continue
        expected_speech = c.plan_hash([plan['script'][idx]['text'] for idx in idxs])
        if blk.get('speech_sha256') != expected_speech:
            continue
        blk_voice = blk.get('voice') or {}
        blk_voice_key = (blk_voice.get('provider'), blk_voice.get('id'), blk_voice.get('name'), blk_voice.get('plan_sha256'))
        if any(
            (
                (sc_voice := state.get('voices', {}).get(plan['script'][idx]['speaker']) or {}).get('provider'),
                sc_voice.get('id'),
                sc_voice.get('name'),
                sc_voice.get('plan_sha256'),
            ) != blk_voice_key
            for idx in idxs
        ):
            continue
        try:
            c.checked_file(path, blk)
        except Exception:
            continue
        block_starts[idxs[0]] = (blk, idxs)
        covered_by_block.update(idxs)

    processed_indices: set[int] = set()
    for idx, (scene, src, duration) in enumerate(zip(plan['scenes'], sources, durations)):
        if idx in processed_indices:
            continue
        if idx in block_starts:
            blk_entry, group_idxs = block_starts[idx]
            blk_out, block_used_dur, trim_targets, audits = _render_continuous_audio_block(
                path,
                work,
                blk_entry,
                group_idxs,
                plan,
                sources,
                durations,
                original_hashes,
                fps,
                trim_to_speech,
                keep_full_scenes,
                min_trim_excess,
            )
            story_audio_entries.append((blk_out, block_used_dur))
            for g_idx, g_audit in zip(group_idxs, audits):
                processed_indices.add(g_idx)
                used_durations[g_idx] = g_audit['output_seconds']
                if g_idx in trim_targets:
                    g_scene_num = plan['scenes'][g_idx]['scene']
                    g_kf = trim_targets[g_idx]
                    g_suffix = 'ext' if g_kf > len(original_hashes[g_idx]) else 'trim'
                    trim_jobs.append((g_idx, sources[g_idx], work / f'scene-{g_scene_num:03}-{g_suffix}.mp4', g_kf))
                records.append({'scene': plan['scenes'][g_idx]['scene'], 'source': str(sources[g_idx]), 'duration': g_audit['output_seconds'], **g_audit})
            continue
        n = scene['scene']; wav = work/f'line-{n:03}.wav'
        has_vid_audio = has_vid_audio_flags[idx]
        use_native_track = use_native_flags[idx]
        if use_native_track:
            # Native character audio / ambient SFX and original motion remain on one clock.
            if has_vid_audio:
                ff(['-v', 'error', '-i', src, '-vn', '-af', f'aresample=48000,apad,atrim=end_sample={round(duration*48000)}', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', wav])
            else:
                ff(['-v', 'error', '-f', 'lavfi', '-i', 'anullsrc=channel_layout=stereo:sample_rate=48000', '-t', f'{duration:.6f}', '-c:a', 'pcm_s16le', wav])
            audit = {'mode': scene['audio_mode'], 'tempo_multiplier': 1, 'timing': 'Original picture/audio clock, reviewed by take reviewer'}
            used_dur = duration
        else:
            speech = c.checked_file(path, state['audio'][str(n)])
            audit = clean_speech(
                speech,
                wav,
                duration,
                trim_to_speech=(False if keep_full_scenes else trim_to_speech),
                fps=fps,
                min_trim_excess=min_trim_excess,
                allow_extend=True,
            )
            audit['mode'] = 'native-tts-fallback' if scene['audio_mode'] == 'native' else scene['audio_mode']
            kept_frames = audit.get('kept_frames')
            used_dur = audit['output_seconds']
            # In ChatGPT workflow, preserve subtle ambient/SFX from Vibes underneath narrator speech when present.
            if plan.get('workflow_mode') == 'chatgpt' and has_vid_audio:
                mixed_wav = work / f'line-{n:03}-mix.wav'
                samples_out = round(used_dur * 48000)
                try:
                    ff([
                        '-v', 'error', '-i', wav, '-i', src,
                        '-filter_complex',
                        f'[1:a]aresample=48000,apad,atrim=end_sample={samples_out},volume=0.18[sfx];'
                        f'[0:a][sfx]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[out]',
                        '-map', '[out]', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', mixed_wav,
                    ])
                    mixed_wav.replace(wav)
                    audit['mixed_ambient_bed'] = True
                except Exception:
                    pass
            if kept_frames is not None and kept_frames != len(original_hashes[idx]):
                suffix = 'ext' if kept_frames > len(original_hashes[idx]) else 'trim'
                trim_jobs.append((idx, src, work / f'scene-{n:03}-{suffix}.mp4', kept_frames))
        used_durations[idx] = used_dur
        story_audio_entries.append((wav, used_dur)); records.append({'scene': n, 'source': str(src), 'duration': used_dur, **audit})
    if trim_jobs:
        def _adjust_scene(item):
            idx_j, src_j, dest_j, kf_j = item
            orig_j = len(original_hashes[idx_j])
            if kf_j > orig_j:
                return _extend_scene_clip(src_j, dest_j, kf_j, orig_j, fps, enc_args, sig)
            return _trim_scene_clip(src_j, dest_j, kf_j, fps, enc_args, sig)

        with ThreadPoolExecutor(max_workers=min(4, len(trim_jobs))) as pool:
            futs = {pool.submit(_adjust_scene, job): job[0] for job in trim_jobs}
            for fut, idx in futs.items():
                dest, trim_dur, trim_hashes = fut.result()
                used_sources[idx] = dest
                used_durations[idx] = trim_dur
                used_hashes[idx] = trim_hashes
    story_dur = sum(used_durations)
    prefs = cfg.get('preferences') or {}
    want_music = (prefs.get('skip_bgm') is not True) if add_music is None else bool(add_music)
    want_sfx = (prefs.get('skip_sfx') is not True) if add_sfx is None else bool(add_sfx)
    soundtrack_summary = {'applied': False, 'music': False, 'beds': 0, 'spots': 0}
    mix_plan_path = None
    audio_files = list(intro_audio_entries)
    if (want_music or want_sfx) and story_audio_entries:
        from runtime.audio_director import design_soundtrack, load_catalog, mix_story_soundtrack

        catalog = load_catalog()
        if catalog.get('bgm') or catalog.get('beds') or catalog.get('spots') or isinstance(cfg.get('bgm'), dict):
            if len(story_audio_entries) == 1:
                story_voice_src = story_audio_entries[0][0]
            else:
                story_list = work / 'story-voice.ffconcat'
                concat_file(story_list, story_audio_entries)
                story_voice_src = work / 'story-voice.wav'
                ff([
                    '-v', 'error', '-f', 'concat', '-safe', '0', '-i', story_list,
                    '-af', f'aresample=48000,aformat=channel_layouts=stereo,apad,atrim=end_sample={round(story_dur * 48000)}',
                    '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', story_voice_src,
                ])
            design = design_soundtrack(
                plan,
                scene_durations=list(used_durations),
                cfg=cfg,
                catalog=catalog,
                sfx_gain_db=sfx_gain_db,
                ff_fn=ff,
            )
            mix_plan_path = work / 'audio-mix-plan.json'
            c.save(mix_plan_path, design)
            story_mixed = work / 'story-mixed.wav'
            soundtrack_summary = mix_story_soundtrack(
                ff,
                story_voice_src,
                story_mixed,
                design,
                story_duration=story_dur,
                add_music=want_music,
                add_sfx=want_sfx,
            )
            audio_files.append((story_mixed, story_dur))
        else:
            audio_files.extend(story_audio_entries)
    else:
        audio_files.extend(story_audio_entries)

    picture_list, audio_list = work/'picture.ffconcat', work/'speech.ffconcat'
    concat_file(picture_list, intro_pictures + list(zip(used_sources, used_durations)))
    concat_file(audio_list, audio_files)
    temporary = work/'final.mp4'
    ff(['-v', 'error', '-f', 'concat', '-safe', '0', '-i', picture_list, '-f', 'concat', '-safe', '0', '-i', audio_list, '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', temporary])
    full_hashes = frame_hashes(temporary)
    expected = [h for scene_hashes in used_hashes for h in scene_hashes]
    c.need(full_hashes[intro_actual:] == expected, 'Decoded output story frames differ from originals; render not delivered')
    decoded = ff(['-v', 'error', '-i', temporary, '-f', 'null', '-'])
    c.need(not decoded.stderr.strip(), f'Output decode warnings/errors: {decoded.stderr[-1500:]}')
    expected_total_dur = intro_length + sum(used_durations)
    _, out_aud_stream, out_aud_dur = c.media(temporary, 'audio')
    c.need(
        abs(out_aud_dur - expected_total_dur) <= 0.25,
        f'Rendered audio stream ({out_aud_dur:.2f}s) truncated vs video ({expected_total_dur:.2f}s); render aborted.',
    )

    logo_report = False
    logo_cfg = cfg.get('logo')
    if logo_cfg and cfg.get('preferences', {}).get('skip_logo') is not True:
        logo_file = c.LOCAL / logo_cfg['file']
        c.need(logo_file.resolve().is_relative_to(c.LOCAL.resolve()) and logo_file.is_file(), 'Channel logo missing/changed')
        logo_stream = c.probe_image(logo_file)
        layout = logo_layout(int(video_stream['width']), int(video_stream['height']), int(logo_stream['width']), int(logo_stream['height']))
        timescale, profile, level = enc_args
        overlaid = work / 'final-logo.mp4'
        ff([
            '-v', 'error', '-i', temporary, '-i', logo_file,
            '-filter_complex', f'[1:v]scale={layout["width"]}:{layout["height"]}:flags=lanczos[lg];[0:v][lg]overlay=x={layout["x"]}:y={layout["y"]}:format=auto[vout]',
            '-map', '[vout]', '-map', '0:a:0', '-r', str(fps),
            '-c:v', 'libx264', '-preset', 'fast', '-profile:v', profile, '-level:v', level,
            '-pix_fmt', 'yuv420p', '-video_track_timescale', str(timescale), '-crf', '16',
            '-c:a', 'copy', '-movflags', '+faststart', overlaid,
        ])
        overlaid.replace(temporary)
        c.need(len(frame_hashes(temporary)) == len(full_hashes), 'Channel logo overlay altered output frame count')
        decoded_logo = ff(['-v', 'error', '-i', temporary, '-f', 'null', '-'])
        c.need(not decoded_logo.stderr.strip(), f'Logo overlay decode warnings/errors: {decoded_logo.stderr[-1500:]}')
        logo_report = {**layout, 'file': logo_cfg['file']}

    final = path.parent / f'final-{c.plan_hash(plan)[:10]}-{work.name}.mp4'
    temporary.replace(final)
    verified_duration = float(c.probe(final)['format']['duration'])
    expected_duration = intro_length + sum(used_durations)
    c.need(abs(verified_duration - expected_duration) < .12, 'Export duration mismatch')
    trimmed_dead_total = round(sum(max(0.0, orig - used) for orig, used in zip(durations, used_durations)), 3)
    inserted_holds = sum(max(0, len(used_hashes[i]) - len(original_hashes[i])) for i in range(len(used_hashes)))
    report = {'output': str(final), 'plan_sha256': c.plan_hash(plan), 'duration_seconds': verified_duration,
              'intro_seconds': intro_length, 'logo': logo_report, 'story_frames': len(expected), 'source_story_frames_identical': (not trim_jobs and not logo_report),
              'dead_tail_trimmed_seconds': trimmed_dead_total,
              'native_frame_rate': str(fps), 'inserted_story_holds': inserted_holds, 'captions': False, 'title': False,
              'added_music': bool(soundtrack_summary.get('music')), 'added_sfx': bool(soundtrack_summary.get('beds') or soundtrack_summary.get('spots')),
              'sfx_gain_db': soundtrack_summary.get('sfx_gain_db'), 'soundtrack': soundtrack_summary, 'audio_mix_plan': str(mix_plan_path) if mix_plan_path else None,
              'speech_only': 'Required; native tracks attested by listening reviewer, not machine-isolated', 'scenes': records,
              'limitations': ['Visual and speech reviews are agent/user observations, not a perfection guarantee.', 'Silence detection does not independently verify spoken words or pronunciation.', 'Native character tracks are preserved whole after explicit listening review for unwanted background audio.']}
    c.save(work/'edit-report.json', report)
    delivery = {'video_path': str(final), 'sha256': c.digest(final), 'status': 'awaiting_review', 'duration_seconds': verified_duration,
                'edit_report': str(work/'edit-report.json'), 'chat_markdown': f'![{plan["title"]}]({final.as_posix()})', 'uploaded': False}
    c.save(path.parent/'delivery.json', delivery)
    state['delivery'] = delivery; c.update(path, state)
    return delivery
