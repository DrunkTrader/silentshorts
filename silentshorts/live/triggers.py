"""When did something clip-worthy just happen on stream?

A pure state machine: no I/O, no clock. The watcher feeds events in time order,
``t`` in seconds since it started watching, and gets back the moments to save.
The rules come from a stream-clipper guide:

- shout: while the streamer speaks, the mic sits ``shout_db`` (13 dB, never
  less) over the median of their own speaking level of the last 180 s, for at
  least 2 s. Levels that are not speech (game audio, an explosion) never count.
- chat: a 10 s bucket with at least 2.5x the median count of the previous
  180 s and at least 5 messages, or at least 4 hype messages (clip, lol, omg,
  a laughing emoji) that are at least 1/3 of the bucket. Ignored for the first
  300 s. Chat lags the stream, so the moment sits 12 s before the bucket closes.
- hotkey: clip the last 50 s now.

A trigger within ``merge_s`` (40 s) of the current moment joins it and raises
its score, and no new moment starts within ``cooldown_s`` (40 s) of it. A
hotkey is the streamer asking, so it always makes its own moment. Every trigger
lands in ``log`` as ``{t, kind, numbers, outcome}``.
"""
import re
from collections import deque
from dataclasses import dataclass
from statistics import median

HYPE = re.compile(r"\b(?:clip|lol|omg)\b|\U0001F602|\U0001F923", re.IGNORECASE)
SHOUT_DB_FLOOR = 13.0


@dataclass
class Moment:
    t: float        # when it happened, in the watcher's seconds
    before: float   # seconds of stream to keep before t
    after: float    # seconds after t: the replay is saved at t + after
    kinds: list     # one entry per trigger merged into this moment

    @property
    def score(self):
        return len(self.kinds)


class Triggers:
    def __init__(self, shout_db=13.0, shout_hold_s=2.0, baseline_s=180.0,
                 min_speech_samples=20, bucket_s=10.0, chat_ratio=2.5, chat_min=5,
                 warmup_s=300.0, chat_lag_s=12.0, hype_min=4, hype_share=1 / 3,
                 hotkey_s=50.0, merge_s=40.0, cooldown_s=40.0, before_s=38.0, after_s=14.0):
        self.shout_db = max(SHOUT_DB_FLOOR, shout_db)  # lower and normal talk fires
        self.shout_hold_s = shout_hold_s
        self.baseline_s = baseline_s
        self.min_speech_samples = min_speech_samples
        self.bucket_s = bucket_s
        self.chat_ratio = chat_ratio
        self.chat_min = chat_min
        self.warmup_s = warmup_s
        self.chat_lag_s = chat_lag_s
        self.hype_min = hype_min
        self.hype_share = hype_share
        self.hotkey_s = hotkey_s
        self.merge_s = merge_s
        self.cooldown_s = cooldown_s
        self.before_s = before_s
        self.after_s = after_s
        self.log = []
        self._speech = deque()   # (t, db) of speaking samples in the last baseline_s
        self._run = None         # (start, fired) while the voice stays over the bar
        self._buckets = {}       # chat bucket index -> [messages, hype messages]
        self._next_bucket = None  # first bucket not judged yet
        self._last = None        # the current moment

    def mic_level(self, t, db, speaking):
        out = self._tick(t)
        if not speaking:
            self._run = None
            return out
        while self._speech and self._speech[0][0] < t - self.baseline_s:
            self._speech.popleft()
        base = (median(d for _, d in self._speech)
                if len(self._speech) >= self.min_speech_samples else None)
        self._speech.append((t, db))
        if base is None or db < base + self.shout_db:
            self._run = None
            return out
        start, fired = self._run or (t, False)
        if not fired and t - start >= self.shout_hold_s:
            fired = True
            out += self._fire(t, "shout", start, self.before_s, self.after_s, {
                "db": round(db, 1), "baseline": round(base, 1), "held": round(t - start, 1)})
        self._run = (start, fired)
        return out

    def chat_message(self, t, text):
        out = self._tick(t)
        b = self._buckets.setdefault(int(t // self.bucket_s), [0, 0])
        b[0] += 1
        b[1] += bool(HYPE.search(text))
        return out

    def hotkey(self, t):
        return self._tick(t) + self._fire(t, "hotkey", t, self.hotkey_s, 0.0,
                                          {"span": self.hotkey_s})

    def _tick(self, t):
        """Judge every chat bucket that closed by t."""
        now = int(t // self.bucket_s)
        if self._next_bucket is None:
            self._next_bucket = now
        out = []
        while self._next_bucket < now:
            out += self._judge(self._next_bucket)
            self._next_bucket += 1
        return out

    def _judge(self, b):
        n_prev = round(self.baseline_s / self.bucket_s)
        self._buckets.pop(b - n_prev - 1, None)  # no later bucket looks that far back
        n, hype = self._buckets.get(b, (0, 0))
        base = median(self._buckets.get(i, (0, 0))[0] for i in range(b - n_prev, b))
        spike = n >= self.chat_min and n >= self.chat_ratio * base
        hyped = hype >= self.hype_min and hype >= self.hype_share * n
        if b * self.bucket_s < self.warmup_s or not (spike or hyped):
            return []
        end = (b + 1) * self.bucket_s
        return self._fire(end, "chat", end - self.chat_lag_s, self.before_s, self.after_s,
                          {"messages": n, "median": base, "hype": hype})

    def _fire(self, t, kind, at, before, after, numbers):
        last, new = self._last, []
        gap = abs(at - last.t) if last else None
        if kind != "hotkey" and gap is not None and gap <= self.merge_s:
            last.kinds.append(kind)
            outcome = "merged"
        elif kind != "hotkey" and gap is not None and gap < self.cooldown_s:
            outcome = "cooldown"
        else:
            self._last = Moment(at, before, after, [kind])
            new.append(self._last)
            outcome = "moment"
        self.log.append({"t": t, "kind": kind, "numbers": numbers, "outcome": outcome})
        return new
