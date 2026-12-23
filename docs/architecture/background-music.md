# Background music

A track from the music library, mixed under a clip at a percentage of the clip's
own loudness.

## The layer

The music is the last layer of a clip. `music_<ms>_<file>` lies next to `<file>`:
the same picture (stream copy, so it takes seconds) and the sound of `<file>` with
the track under it (`silentshorts/render/music.py`).

- Edits never work on that file. `keeps_music` (`silentshorts/api/clip_music.py`)
  is on every route that makes a new file of a clip: it hands the route the file
  without music, and makes the layer again from what the route produced. A new
  route like that needs it too.
- So music is never stacked, and its volume can change any number of times without
  a loss in the voice.
- When the file below is gone (a pruned job keeps only what it serves) a change is
  refused with 409.
- The clip's metadata has `music`: `{id, name, volume, gain_db}`. The job folder
  keeps a copy of the track (`track_<id>.m4a`), so deleting it from the library
  does not touch clips that have it.

## The percentage

Clips are delivered at -14 LUFS. A track is measured when it joins the library and
`gain_db` brings it to the same loudness, so 10 means 20 dB under the clip for a
quiet song and for a loud one. There is no loudness normalisation after the mix (it
would lift the music in every pause) and no ducking (the percentage would no longer
be true). A track loops to the length of the clip and fades out at the end.

## The library

`uploads/music_library/`: AAC files and an index, at most `MUSIC_MAX_ITEMS` (50)
tracks. Only the first 15 minutes of a track are kept. Tracks come from

- a file (`POST /api/music`, up to `MUSIC_MAX_MB`, 200), audio or a video,
- a link (the same route with `url`), downloaded like the source of a job,
- the import folder (`MUSIC_IMPORT_DIR`, default `music_library/`), read at startup
  and by `POST /api/music/import`.

## A job

`POST /api/process` takes `music_id` and `music_volume` (1 to 100, default 10). The
pipeline gets them as `CLIP_MUSIC` and adds the layer right before it announces a
clip. If the track is gone by then, the clip is delivered without music and the log
says so. `POST /api/clip/music` adds, changes or removes the music of a finished
clip.
