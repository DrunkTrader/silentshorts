#!/bin/bash
# Rebuild the app.py split, one move at a time, from the commit before it
# (line numbers refer to that app.py). Review aid: rerun it, then diff.
# It resets app.py and tests/ to HEAD first: commit or stash other work.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv-ci/bin/python
APP=silentshorts/api/app.py
git checkout -q -- $APP
git checkout -q -- tests/  # tests are only ever edited by the tool
rm -rf silentshorts/api/routes
retitle() { sed -i "1s|.*|\"\"\"$2|" silentshorts/api/routes/$1.py; }

sed -i 's|^@app.get("/api/saasshorts/status/{job_id}")|@app.get("/api/saasshorts/status/{job_id}", dependencies=[Depends(valid_job_id)])|' $APP

$PY ops/split_app_routes.py social_analytics "# --- Social analytics (thin proxies over Upload-Post) ---" "# --- Thumbnail Studio Endpoints ---"
$PY - <<'P'
p='silentshorts/api/routes/social_analytics.py'
s=open(p).read()
a="# --- Social analytics (thin proxies over Upload-Post) ---\n# Read-only mirrors of the posting flow above:"
assert a in s
open(p,'w').write(s.replace(a,"# Read-only mirrors of the posting flow (/api/social/post in app.py):"))
P
retitle social_analytics "Social analytics and scheduled-post routes (thin proxies over Upload-Post), split out of app.py."

$PY ops/split_app_routes.py saas_gallery "# The gallery and the per-video pages are rendered by this API service, but the" '@app.get("/api/saasshorts/actor-gallery")'
retitle saas_gallery "Public SaaSShorts gallery and per-video HTML pages, split out of app.py."
$PY ops/split_app_routes.py saasshorts 8700 "# --- Route modules (split out of this file; included last) ---"
retitle saasshorts "SaaSShorts routes (AI UGC videos for SaaS products), split out of app.py."

# Dead code: a commented-out /api/gallery/clips endpoint.
$PY - <<'P'
p='silentshorts/api/app.py'
L=open(p,'rb').read().decode().split('\r\n')
i=L.index('# @app.get("/api/gallery/clips")'); j=i
while L[j].startswith('#'): j+=1
del L[i:j]
open(p,'wb').write('\r\n'.join(L).encode())
P

$PY ops/split_app_routes.py thumbnail_studio 7891 8668
retitle thumbnail_studio "Thumbnail Studio routes (upload, analyze, titles, generate, publish), split out of app.py."

move() { $PY ops/split_app_routes.py "$1" "$2" "$3"; retitle "$1" "$4"; }
move social_post      7536 7891 "Social posting routes (Upload-Post publish, status, account), split out of app.py."
move translate        7427 7536 "Dubbing routes (ElevenLabs translation of a clip), split out of app.py."
move overlays         6866 7427 "Overlay routes (effects, subtitles, hooks), split out of app.py."
move render_proxy     6777 6866 "Remotion render proxy routes, split out of app.py."
move slot_split       6425 6777 "Slot split routes (uploaded clips as one half of the stack), split out of app.py."
move manual_framing   6068 6425 "Manual framing routes (per-scene crop corrections), split out of app.py."
move clip_editor      5390 6068 "Clip editor routes (edit, transcript, EDL, re-render, cut), split out of app.py."
move source_media     5031 5197 "Source video and clip download routes, split out of app.py."
move publish_queue    4878 5031 "Publish queue routes (the dashboard's view of the bot's clip queue), split out of app.py."
move process          4301 4878 "Job submission routes (estimate, process, status), split out of app.py."
move tweet_card       4162 4301 "Tweet card routes (avatar, profile, preview), split out of app.py."
move uploads          3968 4162 "Agent upload routes (reserve, upload, delete a slot), split out of app.py."
move system           3817 3968 "Health and config routes, split out of app.py."
move jobs             3658 3817 "Job control routes (cancel, keep clips, active jobs), split out of app.py."
