"""OBS through obs-websocket 5 (built into OBS 28+), via obsws-python.

obsws-python is not a CI dependency, so it is imported inside the methods. It
logs its connection settings, password included, at INFO, and its clients'
repr shows the password too: its logger is pinned to WARNING before any client
exists, and the clients are never printed. The password comes only from
OBS_PASSWORD.
"""
import logging
import math
import os

log = logging.getLogger(__name__)


def to_db(level):
    """OBS meter level (linear, 0..1) to dBFS; silence is -100."""
    return 20 * math.log10(level) if level > 0 else -100.0


class Obs:
    def __init__(self, host, port, password):
        import obsws_python
        logging.getLogger("obsws_python").setLevel(logging.WARNING)
        self._conn = {"host": host, "port": port, "password": password, "timeout": 5}
        self._req = obsws_python.ReqClient(**self._conn)
        self._events = None
        self.restarts = 0

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("OBS_HOST") or "localhost",
                   int(os.environ.get("OBS_PORT") or 4455),
                   os.environ.get("OBS_PASSWORD", ""))

    def list_inputs(self):
        """[{name, kind}] for every OBS input (nested data stays camelCase)."""
        return [{"name": i["inputName"], "kind": i["inputKind"]}
                for i in self._req.get_input_list().inputs]

    def subscribe_volume(self, fn):
        """Call fn(input_name, db) for each input on every meter tick (about 20 a second)."""
        import obsws_python

        def on_input_volume_meters(data):  # obsws-python dispatches on this exact name
            for i in data.inputs:
                # one [magnitude, peak, input peak] per channel, linear
                fn(i["inputName"], to_db(max((c[0] for c in i["inputLevelsMul"]), default=0.0)))

        self._events = obsws_python.EventClient(
            subs=obsws_python.Subs.INPUTVOLUMEMETERS, **self._conn)
        self._events.callback.register(on_input_volume_meters)

    def replay_buffer_active(self):
        return bool(self._req.get_replay_buffer_status().output_active)

    def ensure_replay_buffer_on(self):
        """Start the replay buffer if it stopped; True when it had to.

        It stops on its own (14 times in one night in the guide), and a stopped
        buffer means every moment after it is lost without a word."""
        if self.replay_buffer_active():
            return False
        self._req.start_replay_buffer()
        self.restarts += 1
        log.warning("OBS replay buffer was off: turned it back on (%d time(s) this run)",
                    self.restarts)
        return True

    def save_replay_buffer(self):
        self._req.save_replay_buffer()

    def get_scene_item_rect(self, source):
        """[x, y, w, h] of a source in the program scene, canvas pixels (the facecam box)."""
        scene = self._req.get_current_program_scene().current_program_scene_name
        item = self._req.get_scene_item_id(scene, source).scene_item_id
        tf = self._req.get_scene_item_transform(scene, item).scene_item_transform
        # shortcut: assumes top-left alignment, no rotation and no bounding box;
        # read alignment/rotation/bounds* from tf when a layout needs them.
        return [round(tf[k]) for k in ("positionX", "positionY", "width", "height")]

    def close(self):
        for client in (self._events, self._req):
            try:
                if client:
                    client.disconnect()
            except Exception:
                pass


class FakeObs:
    """Obs for tests: records calls, and writes a replay file on save like OBS does."""

    def __init__(self, inputs=(), replay_dir=None, replay_on=True, rects=None):
        self.inputs = list(inputs)
        self.replay_dir = replay_dir
        self.replay_on = replay_on
        self.rects = rects or {}
        self.saves = 0
        self.restarts = 0
        self.volume = None  # the subscribed callback: tests call it as OBS would

    def list_inputs(self):
        return list(self.inputs)

    def subscribe_volume(self, fn):
        self.volume = fn

    def replay_buffer_active(self):
        if self.replay_on is None:  # not enabled in OBS settings: requests fail
            raise RuntimeError("replay buffer not available")
        return self.replay_on

    def ensure_replay_buffer_on(self):
        if self.replay_buffer_active():
            return False
        self.replay_on = True
        self.restarts += 1
        return True

    def save_replay_buffer(self):
        self.saves += 1
        if self.replay_dir:
            with open(os.path.join(self.replay_dir, f"Replay {self.saves}.mkv"), "wb") as f:
                f.write(b"\0" * 1024)

    def get_scene_item_rect(self, source):
        return list(self.rects[source])

    def close(self):
        pass
