# Speech to text

`transcribe_backends.transcribe_media` is the one entry. `TRANSCRIBE_BACKEND`, or the job field `transcriber` on
`/api/process` (Speech to text in the Telegram panel), picks who goes first:

| Backend | Languages | Notes |
| --- | --- | --- |
| `tinyasr` (default) | Hindi, English, Japanese | CPU, about 0.1 GB of memory |
| `whisper` | all | `WHISPER_MODEL`, `WHISPER_MODEL_HI`, `WHISPER_DEVICE` |
| `parakeet` | 25 European languages | GPU image |

Whisper takes over when the first choice does not know the language, fails, or hears fewer than 0.2 words a second.
The log says which one ran: `[ASR] tinyasr ok` or `[ASR] tinyasr not used (<reason>)`.

## TinyASR (`pipeline/tinyasr.py`, `tinyasr-cli/`)

[TinyASR](https://github.com/dkaraush/tinyasr) is Telegram's recognizer: a Rust library with a 30 to 40 MB model per
language group. `tinyasr-cli/` is a small program around it, a separate process because the library aborts on errors.
`build.sh` fetches its source at one commit. The models come from the same commit on first use, are checked by SHA-256,
and live in the Hugging Face cache (`HF_HOME`).

**Never give it a whole recording.** It then leaves out up to a minute of speech at a time, without an error
(dkaraush/tinyasr#91). `cuts` splits the sound at its quietest spots into pieces of at most 8 s (English 14 s), and drops
nothing. The program decodes each piece twice, beam search and greedy, and keeps the greedy result when the beam lost
over a third of its words. Pieces that overlap by 1 s were tried and lost more words.

**Language.** `auto` asks TinyASR's own identifier about the first 30 s of speech. When that is not one of its three
languages, Whisper's detection decides, because short Hindi speech can sound like Urdu, Gujarati or Punjabi.

Measured on 2 Neoverse-N1 cores (30 Dec 2026), wrong words against a reference, one recording each:

| Audio | Whisper small | TinyASR |
| --- | --- | --- |
| Hindi with English words, 7 min | 39% | 15% |
| Hindi, 5 min | 17% | 12% |
| Time for 5 min of Hinglish | 379 s | 30 s |

Whisper is `collabora/faster-whisper-small-hindi` with the Hindi settings of `whisper_params`; part of its 39% is English
words spelled in Devanagari. On English the two agree on over 90% of the words. Japanese: 6% wrong characters over 4 minutes.

## Japanese (`render/japanese.py`)

TinyASR's Japanese model gives one time per sentence. `tinyasr-cli/japanese.patch` turns on the time per character that
the library has for Chinese. `japanese.phrases` groups the characters into phrases of up to 8, which are the "words" of
captions and cuts. Whisper's Japanese goes through it too. Captions put no space between two Japanese words, count a
character as two and shrink until the longest line fits a 9:16 frame. Captions and hooks use `fonts/NotoSansJP-Bold.otf` (SIL OFL).
