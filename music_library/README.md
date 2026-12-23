# Music library import folder

Put audio files (`.mp3`, `.m4a`, `.wav`, `.ogg`, `.flac`) or videos here. The
API adds their sound to the background music library when it starts and when
the library is opened in the Telegram bot (`POST /api/music/import`). A file
that joined the library leaves this folder; one that cannot be used stays.
Subfolders and symlinks are ignored. Everything here except this README is
git-ignored. Another folder can be set with `MUSIC_IMPORT_DIR`.
