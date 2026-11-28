try:
    import ujson as json
except ImportError:
    import json

import os
try:
    from ubinascii import hexlify
except ImportError:
    from binascii import hexlify


class KnockDetector:
    def __init__(self, threshold=1.2, release=0.6, min_gap=80, window=750, debug=False):
        self.threshold = threshold
        self.release = release
        self.min_gap = min_gap
        self.window = window
        self.debug = debug
        self.baseline = None
        self.armed = True
        self.first = None

    def update(self, xyz, now, diff):
        if self.baseline is None:
            self.baseline = list(xyz)
            return False

        dx = xyz[0] - self.baseline[0]
        dy = xyz[1] - self.baseline[1]
        dz = xyz[2] - self.baseline[2]
        energy = (dx * dx + dy * dy + dz * dz) ** 0.5

        # 无条件缓慢跟踪重力基线，避免板子轻微移动或倾斜后 energy 长期超阈值导致永久失灵
        alpha = 0.05
        self.baseline[0] += alpha * dx
        self.baseline[1] += alpha * dy
        self.baseline[2] += alpha * dz

        if self.debug and energy >= self.release:
            print("[KNOCK] E:", round(energy, 2), "armed:", self.armed, "first:", self.first is not None)

        if self.first is not None and diff(now, self.first) > self.window:
            self.first = None

        if energy < self.release:
            self.armed = True

        if energy < self.threshold or not self.armed:
            return False

        self.armed = False
        if self.first is None:
            self.first = now
            return False

        gap = diff(now, self.first)
        if gap < self.min_gap:
            return False

        self.first = None
        return gap <= self.window


class Journal:
    def __init__(self, path, sync=None):
        self.path = path
        self.sync = sync
        self.pending = {}
        self.seq = 0
        # A fresh journal can start its sequence at one while the PC still has old records.
        self.session = hexlify(os.urandom(8)).decode("ascii")
        self.bad_lines = 0
        try:
            f = open(path, "rb")
        except OSError as exc:
            if exc.args and exc.args[0] == 2:
                return
            raise
        with f:
            for raw_line in f:
                if not raw_line.strip():
                    continue
                try:
                    item = json.loads(raw_line.decode("utf-8"))
                    if not isinstance(item, dict):
                        raise ValueError("Expected an alarm record")
                    self.seq = max(self.seq, int(item.get("seq", 0)))
                    if item["type"] == "alarm":
                        self.pending[item["id"]] = item
                    elif item["type"] == "ack":
                        self.pending.pop(item["id"], None)
                except (ValueError, UnicodeError, KeyError, TypeError):
                    self.bad_lines += 1

    def _append(self, item):
        with open(self.path, "a") as f:
            f.write("\n" + json.dumps(item) + "\n")
            f.flush()
        if self.sync:
            self.sync()

    def add(self, device, source, uptime_ms, time_text=None, environment=None):
        self.seq += 1
        item = {
            "type": "alarm",
            "id": "{}:{}:{}".format(device, self.session, self.seq),
            "seq": self.seq,
            "device": device,
            "source": source,
            "uptime_ms": uptime_ms,
            "time": time_text,
        }
        if environment is not None:
            item["environment"] = environment
        self._append(item)
        self.pending[item["id"]] = item
        return item

    def reserve_voice_id(self, device):
        self.seq += 1
        self._append({"type": "sequence", "seq": self.seq})
        return "{}:voice:{}:{}".format(device, self.session, self.seq)

    def first(self):
        if not self.pending:
            return None
        return min(self.pending.values(), key=lambda item: item["seq"])

    def acknowledge(self, event_id):
        if event_id not in self.pending:
            return False
        self._append({"type": "ack", "id": event_id, "seq": self.seq})
        del self.pending[event_id]
        return True