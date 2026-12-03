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


def _trim_scene_clip(src, dest, kept_frames, fps, enc_args, sig):
    """Trim dead silent tail frames from a non-native scene while preserving exact source video signature."""
    timescale, profile, level = enc_args
    ff([
        '-v', 'error', '-i', src, '-map', '0:v:0', '-an',
        '-r', str(fps), '-frames:v', str(kept_frames),
        '-c:v', 'libx264', '-preset', 'fast', '-profile:v', profile, '-level:v', level,
        '-pix_fmt', 'yuv420p', '-video_track_timescale', str(timescale), '-crf', '16', dest,
    ])
    _, trimmed_stream, _ = c.media(dest, 'video')
    c.need(signature(trimmed_stream) == sig, f'Trimmed scene {dest.name} encoder cannot match source format')
    hashes = frame_hashes(dest)
    c.need(len(hashes) == kept_frames, f'Trimmed scene {dest.name} produced {len(hashes)} frames, expected {kept_frames}')
    return dest, kept_frames / float(fps), hashes


def clean_speech(source, output, seconds, *, trim_to_speech: bool = False, fps: Fraction | None = None):
    raw = output.with_name(output.stem + '-raw.wav')
    ff(['-v', 'error', '-i', source, '-vn', '-af', 'aresample=48000,loudnorm=I=-14:TP=-2:LRA=7', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', raw])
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
    kept, cursor = [], 0.0
    for start, end in cuts:
        if start > cursor: kept.append((cursor, start))
        cursor = end
    if cursor < duration: kept.append((cursor, duration))
    speech_seconds = sum(e - s for s, e in kept)
    c.need(kept and speech_seconds > .10, f'Speech file contains no usable speech ({source.name}, {duration:.2f}s); rerun studio.py tts to regenerate narration.')
    c.need(not (len(cuts) == 1 and cuts[0][0] == 0 and cuts[0][1] >= duration - .1), 'Speech file is effectively silent')
    kept_frames = None
    if trim_to_speech:
        natural = speech_seconds + .05
        if natural <= seconds:
            rate = 1.0
            if fps is not None:
                orig_frames = max(1, round(seconds * float(fps)))
                min_cut_frames = max(3, round(.10 * float(fps)))
                want_frames = min(orig_frames, max(6, math.ceil(natural * float(fps))))
                kept_frames = want_frames if (orig_frames - want_frames) >= min_cut_frames else orig_frames
                out_seconds = kept_frames / float(fps)
            else:
                out_seconds = max(.25, natural) if (seconds - natural) >= .10 else seconds
        else:
            rate = max(1.0, speech_seconds / max(.1, seconds - .06))
            c.need(rate <= 1.2, f'{source.name}: narration requires {rate:.2f}x speed. Re-record shorter/faster or generate a longer take; no video hold was added.')
            out_seconds = seconds
            kept_frames = round(seconds * float(fps)) if fps is not None else None
    else:
        rate = max(1.0, speech_seconds / max(.1, seconds - .12))
        c.need(rate <= 1.2, f'{source.name}: narration requires {rate:.2f}x speed. Re-record shorter/faster or generate a longer take; no video hold was added.')
        out_seconds = seconds
    graph = [f'[0:a]asplit={len(kept)}' + ''.join(f'[s{i}]' for i in range(len(kept)))]
    for i, (start, end) in enumerate(kept):
        graph.append(f'[s{i}]atrim=start={start}:end={end},asetpts=PTS-STARTPTS,afade=t=in:d=0.002,afade=t=out:st={max(0,end-start-.002)}:d=0.002[p{i}]')
    samples = round(out_seconds * 48000)
    graph.append(''.join(f'[p{i}]' for i in range(len(kept))) + f'concat=n={len(kept)}:v=0:a=1,atempo={rate:.10f},adelay=15:all=1,apad,atrim=end_sample={samples}[out]')
    ff(['-v', 'error', '-i', raw, '-filter_complex', ';'.join(graph), '-map', '[out]', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', output])
    return {'original_seconds': duration, 'speech_seconds': speech_seconds, 'kept_intervals': kept,
            'tempo_multiplier': rate, 'output_seconds': samples / 48000,
            'trimmed_seconds': max(0.0, seconds - samples / 48000), 'kept_frames': kept_frames,
            'review_limit': 'Conservative amplitude-based silence detection is not speech recognition; listen to line boundaries.'}


def concat_file(file, entries):
    # CLI-controlled imported names only. Never interpolate shell commands.
    def quote(path):
        return str(Path(path).resolve()).replace('\\', '/').replace("'", "'\\''")
    file.write_text('ffconcat version 1.0\n' + ''.join(f"file '{quote(p)}'\nduration {d:.12f}\n" for p, d in entries), encoding='utf-8')


def render(path, plan, state):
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
    sig = signature(videos[0])
    c.need(all(signature(v) == sig for v in videos), 'Selected video formats differ. Obtain matching 720p/native-fps takes; source motion will not be silently converted.')
    v = videos[0]
    c.need(v['codec_name'] == 'h264' and v.get('pix_fmt') == 'yuv420p', 'Source-preserving editor currently supports H.264/yuv420p clips')
    fps = Fraction(v['r_frame_rate'])
    c.need(fps > 0 and fps <= 120, 'Invalid source frame rate')
    # A fixed native frame cadence is required for source-copy assembly.
    for stream in videos:
        c.need(stream.get('avg_frame_rate') == stream.get('r_frame_rate'), 'Variable-frame-rate source requires a separately reviewed edit')
    enc_args = _encode_profile_args(v)
    original_hashes = [frame_hashes(f) for f in sources]
    durations = [len(h) / float(fps) for h in original_hashes]
    c.need(all(d > 0 for d in durations), 'A selected source has no decoded frames')
    cfg = c.config()
    intro_length, intro_actual = 0.0, 0
    intro_pictures, audio_files, records = [], [], []
    if cfg.get('preferences', {}).get('skip_intro') is not True:
        intro_file = c.LOCAL / cfg['intro']['file']
        intro_video = work / 'intro.mp4'
        _, _, intro_duration = c.media(intro_file, 'video')
        intro_frames = round(intro_duration * float(fps))
        timescale, profile, level = enc_args
        # Only the intro is normalized. Un-trimmed story frames remain stream-copied.
        ff(['-v', 'error', '-i', intro_file, '-map', '0:v:0', '-an', '-vf', f'scale={v["width"]}:{v["height"]}:force_original_aspect_ratio=decrease,pad={v["width"]}:{v["height"]}:(ow-iw)/2:(oh-ih)/2,setsar=1', '-r', str(fps), '-frames:v', str(intro_frames), '-c:v', 'libx264', '-profile:v', profile, '-level:v', level, '-pix_fmt', 'yuv420p', '-video_track_timescale', str(timescale), '-crf', '18', intro_video])
        _, intro_stream, _ = c.media(intro_video, 'video')
        c.need(signature(intro_stream) == sig, 'Intro encoder cannot match the selected source format')
        intro_length = intro_frames / float(fps)
        intro_wav = work / 'intro.wav'
        ff(['-v', 'error', '-i', intro_file, '-vn', '-af', f'aresample=48000,apad,atrim=end_sample={round(intro_length*48000)}', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', intro_wav])
        intro_pictures.append((intro_video, intro_length))
        audio_files.append((intro_wav, intro_length))
        intro_actual = len(frame_hashes(intro_video))
    used_sources = list(sources)
    used_durations = list(durations)
    used_hashes = [list(h) for h in original_hashes]
    trim_jobs = []
    for idx, (scene, src, duration) in enumerate(zip(plan['scenes'], sources, durations)):
        n = scene['scene']; wav = work/f'line-{n:03}.wav'
        if scene['audio_mode'] == 'native':
            # Native character audio and original motion remain on one clock.
            ff(['-v', 'error', '-i', src, '-vn', '-af', f'aresample=48000,apad,atrim=end_sample={round(duration*48000)}', '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', wav])
            audit = {'mode': 'native', 'tempo_multiplier': 1, 'timing': 'Original picture/audio clock, reviewed by take reviewer'}
            used_dur = duration
        else:
            speech = c.checked_file(path, state['audio'][str(n)])
            audit = clean_speech(speech, wav, duration, trim_to_speech=True, fps=fps)
            audit['mode'] = scene['audio_mode']
            kept_frames = audit.get('kept_frames')
            used_dur = audit['output_seconds']
            if kept_frames is not None and kept_frames < len(original_hashes[idx]):
                trim_jobs.append((idx, src, work / f'scene-{n:03}-trim.mp4', kept_frames))
        used_durations[idx] = used_dur
        audio_files.append((wav, used_dur)); records.append({'scene': n, 'source': str(src), 'duration': used_dur, **audit})
    if trim_jobs:
        with ThreadPoolExecutor(max_workers=min(4, len(trim_jobs))) as pool:
            futs = {pool.submit(_trim_scene_clip, src, dest, kf, fps, enc_args, sig): idx for idx, src, dest, kf in trim_jobs}
            for fut, idx in futs.items():
                dest, trim_dur, trim_hashes = fut.result()
                used_sources[idx] = dest
                used_durations[idx] = trim_dur
                used_hashes[idx] = trim_hashes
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
    final = path.parent / f'final-{c.plan_hash(plan)[:10]}-{work.name}.mp4'
    temporary.replace(final)
    verified_duration = float(c.probe(final)['format']['duration'])
    expected_duration = intro_length + sum(used_durations)
    c.need(abs(verified_duration - expected_duration) < .12, 'Export duration mismatch')
    trimmed_dead_total = round(sum(orig - used for orig, used in zip(durations, used_durations)), 3)
    report = {'output': str(final), 'plan_sha256': c.plan_hash(plan), 'duration_seconds': verified_duration,
              'intro_seconds': intro_length, 'story_frames': len(expected), 'source_story_frames_identical': not trim_jobs,
              'dead_tail_trimmed_seconds': trimmed_dead_total,
              'native_frame_rate': str(fps), 'inserted_story_holds': 0, 'captions': False, 'title': False,
              'added_music': False, 'speech_only': 'Required; native tracks attested by listening reviewer, not machine-isolated', 'scenes': records,
              'limitations': ['Visual and speech reviews are agent/user observations, not a perfection guarantee.', 'Silence detection does not independently verify spoken words or pronunciation.', 'Native character tracks are preserved whole after explicit listening review for unwanted background audio.']}
    c.save(work/'edit-report.json', report)
    delivery = {'video_path': str(final), 'sha256': c.digest(final), 'status': 'awaiting_review', 'duration_seconds': verified_duration,
                'edit_report': str(work/'edit-report.json'), 'chat_markdown': f'![{plan["title"]}]({final.as_posix()})', 'uploaded': False}
    c.save(path.parent/'delivery.json', delivery)
    state['delivery'] = delivery; c.update(path, state)
    return delivery
