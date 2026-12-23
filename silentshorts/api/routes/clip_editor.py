"""Clip editor routes (edit, transcript, EDL, re-render, cut), split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import glob
import json
import os
import re
import shutil
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from typing import List, Optional

from silentshorts.api import app as core
from silentshorts.api.clip_music import keeps_music
from silentshorts.api import live_preview
from silentshorts.render import music

router = APIRouter()


class EditRequest(BaseModel):
    job_id: str
    clip_index: int
    api_key: Optional[str] = None
    input_filename: Optional[str] = None

@router.post("/api/edit")
@keeps_music
async def edit_clip(
    req: EditRequest,
    request: Request,
):
    final_api_key = req.api_key or await core.resolve_gemini(request)

    if not final_api_key:
        raise core.gemini_missing_error()
    if req.job_id not in core.jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = core.jobs[req.job_id]
    if 'result' not in job or 'clips' not in job['result']:
        raise HTTPException(status_code=400, detail="Job result not available")

    try:
        # Resolve Input Path: Prefer explict input_filename from frontend (chaining edits)
        if req.input_filename:
            # Security: Ensure just a filename, no paths
            safe_name = os.path.basename(req.input_filename)
            input_path = os.path.join(core.OUTPUT_DIR, req.job_id, safe_name)
            filename = safe_name
        else:
            # Fallback to original clip
            clip = job['result']['clips'][req.clip_index]
            filename = clip['video_url'].split('/')[-1]
            input_path = os.path.join(core.OUTPUT_DIR, req.job_id, filename)
        
        if not os.path.exists(input_path):
             raise HTTPException(status_code=404, detail=f"Video file not found: {input_path}")

        # Edit the clip WITHOUT its burned captions, then put them back on top —
        # otherwise the captions are baked into the edit and the next subtitle
        # pass stacks a second layer over them (see _reapply_captions).
        clean_name = await asyncio.to_thread(
            core._strip_burned_captions, os.path.join(core.OUTPUT_DIR, req.job_id), filename)
        had_captions = clean_name != filename
        if had_captions:
            filename = clean_name
            input_path = os.path.join(core.OUTPUT_DIR, req.job_id, clean_name)

        # Define output path for edited video
        edited_filename = f"edited_{filename}"
        output_path = os.path.join(core.OUTPUT_DIR, req.job_id, edited_filename)
        
        # Run editing in a thread to avoid blocking main loop
        # Since VideoEditor uses blocking calls (subprocess, API wait)
        def run_edit():
            editor = core.VideoEditor(api_key=final_api_key)
            
            # SAFE FILE RENAMING STRATEGY (Avoid UnicodeEncodeError in Docker)
            # Create a safe ASCII filename in the same directory
            safe_filename = f"temp_input_{req.job_id}.mp4"
            safe_input_path = os.path.join(core.OUTPUT_DIR, req.job_id, safe_filename)
            
            # Copy original file to safe path
            # (Copy is safer than rename if something crashes, we keep original)
            shutil.copy(input_path, safe_input_path)
            
            try:
                # 1. Upload (using safe path)
                vid_file = editor.upload_video(safe_input_path)
                
                # 2. Get duration
                import cv2
                cap = cv2.VideoCapture(safe_input_path)
                fps = cap.get(cv2.CAP_PROP_FPS)
                frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                duration = frame_count / fps if fps else 0
                cap.release()
                
                # Load transcript from metadata
                transcript = None
                try:
                    meta_files = glob.glob(os.path.join(core.OUTPUT_DIR, req.job_id, "*_metadata.json"))
                    if meta_files:
                        with open(meta_files[0], 'r') as f:
                            data = json.load(f)
                            transcript = data.get('transcript')
                except Exception as e:
                    print(f"⚠️ Could not load transcript for editing context: {e}")

                # 3. Get Plan (Filter String)
                # Zooms would crop burned-in captions/hooks off screen, so tell
                # the editor when the source already carries them. `filename` is
                # the original clip name (safe_input_path is an ASCII temp copy).
                has_captions = ("subtitled_" in filename) or ("hook_" in filename) or ("hooked_" in filename)
                filter_data = editor.get_ffmpeg_filter(vid_file, duration, fps=fps, width=width, height=height, transcript=transcript, has_captions=has_captions)
                
                # 4. Apply
                # Use safe output name first
                safe_output_path = os.path.join(core.OUTPUT_DIR, req.job_id, f"temp_output_{req.job_id}.mp4")
                editor.apply_edits(safe_input_path, safe_output_path, filter_data)
                
                # Move result to final destination (rename works even if dest name has unicode if filesystem supports it, 
                # but python might still struggle if locale is broken? No, os.rename usually handles it better than subprocess args)
                # Actually, output_path is defined above: f"edited_{filename}"
                # If filename has unicode, output_path has unicode.
                # Let's hope shutil.move / os.rename works.
                if os.path.exists(safe_output_path):
                    shutil.move(safe_output_path, output_path)
                
                return filter_data
            finally:
                # Cleanup temp safe input
                if os.path.exists(safe_input_path):
                    os.remove(safe_input_path)

        # Run in thread pool
        loop = asyncio.get_event_loop()
        plan = await loop.run_in_executor(None, run_edit)

        # Captions back on top, so the clip the user sees keeps them and the
        # clean edited file stays available for a later restyle.
        if had_captions:
            recap = await loop.run_in_executor(
                None, core._reapply_captions, req.job_id, req.clip_index, output_path)
            if recap:
                edited_filename = os.path.basename(recap)
        new_video_url = f"/videos/{req.job_id}/{edited_filename}"

        # Persist the new current file like /api/subtitle does: in-memory job
        # result + metadata.json, so reload/recovery/re-archive see this version.
        if req.clip_index < len(job['result']['clips']):
            job['result']['clips'][req.clip_index]['video_url'] = new_video_url
        try:
            meta_files = glob.glob(os.path.join(core.OUTPUT_DIR, req.job_id, "*_metadata.json"))
            if meta_files:
                with open(meta_files[0], 'r') as f:
                    meta = json.load(f)
                shorts = meta.get('shorts', [])
                if req.clip_index < len(shorts):
                    shorts[req.clip_index]['video_url'] = new_video_url
                    meta['shorts'] = shorts
                    core.write_json_atomic(meta_files[0], meta, indent=4)
        except Exception as e:
            print(f"⚠️ Failed to update metadata.json: {e}")
        return {
            "success": True,
            "new_video_url": new_video_url,
            "edit_plan": plan
        }

    except Exception as e:
        print(f"❌ Edit Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/clip/{job_id}/{clip_index}/transcript", dependencies=[Depends(core.valid_job_id)])
async def get_clip_transcript(job_id: str, clip_index: int, request: Request):
    """Return word-level captions for a specific clip, formatted for Remotion."""
    if job_id not in core.jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    output_dir = os.path.join(core.OUTPUT_DIR, job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))

    if not json_files:
        raise HTTPException(status_code=404, detail="Metadata not found")

    with open(json_files[0], 'r') as f:
        data = json.load(f)

    transcript = data.get('transcript')
    if not transcript:
        raise HTTPException(status_code=400, detail="Transcript not found in metadata")

    clips = data.get('shorts', [])
    if clip_index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")

    clip_data = clips[clip_index]

    # Recut clips are concatenations of source segments; remap the transcript
    # onto the clip timeline so every consumer keeps its flat start..end logic.
    recipe_segments = (clip_data.get('recipe') or {}).get('segments')
    if recipe_segments:
        transcript = core.recut.virtual_transcript(transcript, recipe_segments)
        clip_start, clip_end = 0.0, core.recut.total_duration(recipe_segments)
    else:
        clip_start = clip_data.get('start', 0)
        clip_end = clip_data.get('end', 0)

    # Extract words within clip range and convert to CaptionWord format
    captions = []
    for segment in transcript.get('segments', []):
        for word_info in segment.get('words', []):
            if word_info['end'] > clip_start and word_info['start'] < clip_end:
                captions.append({
                    "text": word_info.get('word', '').strip(),
                    "startMs": int((max(0, word_info['start'] - clip_start)) * 1000),
                    "endMs": int((max(0, word_info['end'] - clip_start)) * 1000),
                })

    duration_sec = clip_end - clip_start

    return {
        "captions": captions,
        "durationSec": duration_sec,
        "language": transcript.get('language', 'en'),
    }


@router.get("/api/clip/{job_id}/{clip_index}/edl", dependencies=[Depends(core.valid_job_id)])
async def get_clip_edl(job_id: str, clip_index: int, request: Request):
    """The clip's editable recipe: which source segments it was cut from, the
    word timeline around them, and whether the source is still available for
    cuts outside the original range."""
    if job_id not in core.jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    job = core.jobs[job_id]

    output_dir = os.path.join(core.OUTPUT_DIR, job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
    if not json_files:
        raise HTTPException(status_code=404, detail="Metadata not found")
    with open(json_files[0], 'r') as f:
        data = json.load(f)

    clips = data.get('shorts', [])
    if clip_index < 0 or clip_index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")
    clip = clips[clip_index]

    segments, canonical_range = core._clip_recipe_parts(clip)
    transcript = data.get('transcript') or {}
    words = core.recut.transcript_words(transcript)

    # The file the monitor plays: for a range job, the piece holding this clip.
    source_path, source_offset = core._locate_source_for_range(
        job_id, *core._segments_span(segments + [canonical_range]))
    source_duration = core._source_total_duration(job_id, source_path)
    duration_estimated = source_duration is None
    if duration_estimated:
        # Best remaining scale for the source track: the last spoken word or
        # the furthest point any recipe touches.
        candidates = [canonical_range['end']] + [s['end'] for s in segments]
        if words:
            candidates.append(words[-1]['e'])
        source_duration = round(max(candidates), 3)

    # "c": the word as the captions spell it, where that is not the spoken one.
    spelled = core.recut.transcript_words(live_preview.caption_words(clip, transcript))
    words_out = [
        {"w": w["w"], "s": round(w["s"], 3), "e": round(w["e"], 3),
         **({"c": c["w"]} if c["w"] != w["w"] else {})}
        for w, c in zip(words, spelled)
    ]

    base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
    current_file = (clip.get('video_url') or '').split('/')[-1]
    if not current_file:
        current_file = core._canonical_clip_file(output_dir, base_name, clip_index)

    total = core.recut.total_duration(segments)
    clean_name = f"{base_name}_clip_{clip_index + 1}.mp4"
    return {
        "job_id": job_id,
        "clip_index": clip_index,
        "title": clip.get('video_title_for_youtube_short') or '',
        "segments": segments,
        "framing": (clip.get('recipe') or {}).get('framing') or 'auto',
        "canonical_range": canonical_range,
        "duration": total,
        "current_file": current_file,
        "has_captions": bool(re.match(r'^subtitled_\d+_', music.under(output_dir, current_file))),
        "words": words_out,
        "preview": live_preview.edl_block(
            clip, core._clip_card(os.path.join(output_dir, clean_name), clip),
            os.path.join(output_dir, clean_name),
            f"/videos/{job_id}/{clean_name}", data.get('output_format') or 'auto'),
        "source": {
            "available": bool(source_path),
            "url": (core._source_url(job_id, *(core._segments_span(segments + [canonical_range])
                                                  if core._is_range_job(job_id) else ()))
                    if source_path else None),
            "offset": source_offset,
            "duration": source_duration,
            "duration_estimated": duration_estimated,
            "subtitle_band": data.get('source_subtitle_band'),
            **(live_preview.frame_size(source_path) if source_path else {}),
        },
        "limits": {
            "max_segments": core.recut.MAX_SEGMENTS,
            "min_segment_seconds": core.recut.MIN_SEGMENT_SECONDS,
            "max_total_seconds": core.recut.MAX_TOTAL_SECONDS,
        },
    }


@router.get("/api/clip/{job_id}/{clip_index}/focus", dependencies=[Depends(core.valid_job_id)])
async def get_clip_focus(job_id: str, clip_index: int, start: float, end: float):
    """Where the subject stands in ``[start, end]`` of the source, for the live
    preview of material no render has framed yet. An estimate from about one
    frame a second: the render follows every frame."""
    if job_id not in core.jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    if not 0 <= start < end or end - start > core.recut.MAX_TOTAL_SECONDS:
        raise HTTPException(status_code=400, detail="start and end must span up to "
                                                    f"{core.recut.MAX_TOTAL_SECONDS:.0f} seconds.")
    path, offset = core._locate_source_for_range(job_id, start, end)
    if not path:
        raise HTTPException(status_code=409, detail="That part of the source is not on the server.")
    async with core._scenes_locks.setdefault(job_id, asyncio.Lock()):
        points = await asyncio.get_running_loop().run_in_executor(
            None, live_preview.focus_points, path, start, end, offset)
    return {"points": points}


class RerenderSegment(BaseModel):
    start: float
    end: float


class RerenderRequest(BaseModel):
    job_id: str
    clip_index: int
    segments: List[RerenderSegment]
    snap_to_words: bool = False
    reapply_captions: bool = True
    # None = inherit the recipe's framing (so plain trims keep the look);
    # 'auto' resets to the classifier; 'full'/'track' force a layout.
    framing: Optional[str] = None


@router.post("/api/clip/rerender")
@keeps_music
async def rerender_clip(req: RerenderRequest, request: Request):
    """Re-render a clip from an edited EDL (the clip editor's save button).

    Two paths, chosen automatically:
    - FAST: every segment stays inside the range the canonical clip was cut
      from → recut straight from the already-reframed canonical file. No ML,
      no source needed.
    - SOURCE: a segment reaches outside → recut from the retained source and
      re-reframe with the same engine the pipeline used. 409 when the source
      already aged out.
    """
    if req.job_id not in core.jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    job = core.jobs[req.job_id]

    # Serialize rerenders per job: concurrent saves (easy for an MCP agent to
    # produce) would otherwise race on the shared metadata.json
    # read-modify-write below, with the last writer silently reverting the
    # other clip's recipe/video_url.
    lock = core._rerender_locks.setdefault(req.job_id, asyncio.Lock())
    async with lock:
        return await _rerender_locked(req, request, job)


async def _rerender_locked(req: RerenderRequest, request: Request, job, new_clip=None):
    """``new_clip``: render it as a new clip appended to the job (/api/clip/cut);
    nothing is written unless the render succeeds."""
    output_dir = os.path.join(core.OUTPUT_DIR, req.job_id)
    json_files = glob.glob(os.path.join(output_dir, "*_metadata.json"))
    if not json_files:
        raise HTTPException(status_code=404, detail="Metadata not found")
    with open(json_files[0], 'r') as f:
        data = json.load(f)

    clips = data.get('shorts', [])
    if new_clip is not None:
        clips.append(new_clip)
        req.clip_index = len(clips) - 1
    if req.clip_index < 0 or req.clip_index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")
    clip = clips[req.clip_index]
    transcript = data.get('transcript') or {}

    base_name = os.path.basename(json_files[0]).replace('_metadata.json', '')
    clean_name = f"{base_name}_clip_{req.clip_index + 1}.mp4"
    canonical_path = os.path.join(output_dir, clean_name)

    _, canonical_range = core._clip_recipe_parts(clip)
    source_path = core._locate_source(req.job_id)
    source_duration = core._source_total_duration(req.job_id, source_path)

    framing = req.framing or (clip.get('recipe') or {}).get('framing') or 'auto'
    if framing not in core._FRAMING_STRATEGIES:
        raise HTTPException(status_code=400,
                            detail="framing must be one of: auto, full, track")
    # The card's window always shows the whole shot, so framing means nothing there.
    card = core._clip_card(canonical_path, clip)
    if card:
        framing = 'auto'
    force_strategy = core._FRAMING_STRATEGIES[framing]

    try:
        segments = core.recut.normalize_segments(
            [{"start": s.start, "end": s.end} for s in req.segments],
            source_duration)
        if req.snap_to_words:
            snap_bound = source_duration or max(s['end'] for s in segments)
            segments = core.recut.snap_segments(segments, transcript, snap_bound)
            if not source_path:
                # Snapping trails into silence and may nudge a boundary past
                # the canonical range; without a source the fast path is the
                # only path, so clamp back instead of failing with a 409.
                segments = [
                    {"start": round(max(s['start'], canonical_range['start']), 3),
                     "end": round(min(s['end'], canonical_range['end']), 3)}
                    for s in segments]
            # Re-validate after snapping/clamping: a segment fully outside the
            # canonical range clamps to an inverted (end < start) window, and
            # snapping can stretch the total past the cap. Without this it
            # reaches ffmpeg and dies as a 500 instead of a clean 400.
            segments = core.recut.normalize_segments(segments, source_duration)
    except core.recut.RecutError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # A framing override always re-reframes from the source: the canonical file
    # has the old layout baked into its pixels.
    fast = (force_strategy is None
            and os.path.exists(canonical_path)
            and core.recut.within_range(segments, canonical_range['start'],
                                   canonical_range['end']))
    # Range job: the piece holding every segment, and where it starts.
    source_offset = 0.0
    if source_path and not fast:
        source_path, source_offset = core._locate_source_for_range(req.job_id, *core._segments_span(segments))
        if not source_path:
            raise HTTPException(
                status_code=409,
                detail="That part of the source was not kept (only the clip and a "
                       "margin around it are). Keep the segments within it.")
    if not fast and not source_path:
        raise HTTPException(
            status_code=409,
            detail=("The source video is no longer on the server; changing the "
                    "framing needs it." if force_strategy is not None else
                    "The source video is no longer on the server, so segments "
                    "must stay within the original clip range."))

    total = core.recut.total_duration(segments)

    v_transcript = (core.recut.virtual_transcript(transcript, segments)
                    if req.reapply_captions else None)

    def run_recut():
        if fast:
            return core.recut.perform_recut(
                input_path=canonical_path,
                segments=core.recut.rebase_segments(
                    segments, canonical_range['start'], canonical_range['end']),
                output_dir=output_dir, clean_name=clean_name,
                reframe=False, captions_transcript=v_transcript,
                captioner=core._recut_captioner(clip))
        return core.recut.perform_recut(
            input_path=source_path,
            segments=core.recut.rebase_segments(segments, source_offset),
            output_dir=output_dir, clean_name=clean_name,
            reframe=True, output_format=data.get('output_format', 'auto'),
            force_strategy=force_strategy,
            captions_transcript=v_transcript,
            captioner=core._recut_captioner(clip),
            # Trim the source's own subtitles only when ours go back on.
            subtitle_band=(data.get('source_subtitle_band')
                           if v_transcript else None),
            card=card)

    try:
        loop = asyncio.get_event_loop()
        served_name, _clean_recut_name = await loop.run_in_executor(None, run_recut)

        new_video_url = f"/videos/{req.job_id}/{served_name}"
        new_recipe = {"v": 1, "segments": segments,
                      "canonical_range": canonical_range}
        if framing != 'auto':
            new_recipe["framing"] = framing
        # Covering range, deliberately not segments[0]/segments[-1]: segments
        # may legally be out of source order, and downstream consumers only
        # need a sane positive window (the recipe is the real timeline).
        new_start = min(s['start'] for s in segments)
        new_end = max(s['end'] for s in segments)

        updates = {'video_url': new_video_url, 'start': new_start,
                   'end': new_end, 'recipe': new_recipe,
                   # The stacked stretches of THIS render (empty on the fast
                   # path, which never reframes): captions follow them.
                   'layout_ranges': core.layout_ranges.read(
                       os.path.join(output_dir, _clean_recut_name))}
        # Per-scene manual framing is keyed by scene indices of a specific cut;
        # this render neither applied it nor can it survive a changed cut, so
        # clear it rather than let /scenes serve stale overrides against the
        # wrong shots (re-frame after trimming to re-apply by hand).
        if clip.get('crop_overrides'):
            updates['crop_overrides'] = None
        # Edited caption words are timed against the previous cut; the new one
        # captions from the transcript (in the recorded style, if any).
        if clip.get('caption_words'):
            updates['caption_words'] = None
        clip.update(updates)
        data['shorts'] = clips
        core.write_json_atomic(json_files[0], data, indent=2)
        mem_clips = (job.get('result') or {}).get('clips') or []
        if new_clip is not None:
            job['result'] = job.get('result') or {}
            job['result']['clips'] = mem_clips + [dict(clip)]
        elif req.clip_index < len(mem_clips):
            mem_clips[req.clip_index].update(updates)
        return {
            "success": True,
            "clip_index": req.clip_index,
            "new_video_url": new_video_url,
            "recipe": new_recipe,
            "framing": framing,
            "start": new_start,
            "end": new_end,
            "duration": total,
            "render_path": "fast" if fast else "source",
        }
    except Exception as e:
        print(f"❌ Rerender Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class CutRequest(BaseModel):
    """A new clip of exactly [start, end], or of the words from_text .. to_text."""
    job_id: str
    start: Optional[float] = None
    end: Optional[float] = None
    from_text: Optional[str] = Field(None, max_length=300)
    to_text: Optional[str] = Field(None, max_length=300)
    reapply_captions: bool = True


@router.post("/api/clip/cut")
async def cut_new_clip(req: CutRequest, request: Request):
    """Pick it yourself: a NEW clip of the range the user chose, appended to the
    job. Rendered by the rerender source path (same guards and lock);
    409 when that part of the source was not kept."""
    core._require_job_id(req.job_id)
    if req.job_id not in core.jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    job = core.jobs[req.job_id]
    if job.get('status') != 'completed':
        # main.py rewrites metadata.json until it exits; an appended clip would be lost.
        raise HTTPException(status_code=409, detail="The job is not finished yet.")

    lock = core._rerender_locks.setdefault(req.job_id, asyncio.Lock())
    async with lock:
        json_files = glob.glob(os.path.join(core.OUTPUT_DIR, req.job_id, "*_metadata.json"))
        if not json_files:
            raise HTTPException(status_code=404, detail="Metadata not found")
        with open(json_files[0], 'r') as f:
            transcript = json.load(f).get('transcript') or {}
        duration = core._source_total_duration(req.job_id, core._locate_source(req.job_id))
        try:
            start, end = core.manual_cut.resolve(transcript, duration, req.start, req.end,
                                            req.from_text, req.to_text)
        except core.manual_cut.CutError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if core._locate_source_for_range(req.job_id, start, end)[0] is None:
            raise HTTPException(
                status_code=409,
                detail="That part of the video is not on the server any more (only the "
                       "clips and a margin around them are kept). Pick a range inside them.")
        excerpt = core.clip_selection.clip_excerpt(core.recut.transcript_words(transcript), start, end)
        clip = {"start": start, "end": end, "manual": True, "source_window_id": "manual",
                "excerpt": excerpt, "why": "",
                "video_title_for_youtube_short": excerpt[:97] + ("…" if len(excerpt) > 97 else "")}
        core.language_notes.finalize_copy([clip], str(transcript.get('language') or ''),
                                     os.environ.get("HINDI_SCRIPT", "hinglish"))
        rr = RerenderRequest(job_id=req.job_id, clip_index=0,
                             segments=[RerenderSegment(start=start, end=end)],
                             reapply_captions=req.reapply_captions)
        return await _rerender_locked(rr, request, job, new_clip=clip)
