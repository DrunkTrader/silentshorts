# silentshorts-tinyasr

The command line around [TinyASR](https://github.com/dkaraush/tinyasr) that `silentshorts/pipeline/tinyasr.py` calls. Build
it with `./build.sh`; the top of `src/main.rs` has its usage and `docs/architecture/transcription.md` the reasons.

To update TinyASR: change `COMMIT` in `build.sh` and in `silentshorts/pipeline/tinyasr.py` together with the SHA-256 sums there.
