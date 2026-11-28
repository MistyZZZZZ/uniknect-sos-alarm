from struct import unpack_from


READ_BYTES = 1024
FRAME_MS = 40
WINDOW_FRAMES = 5
REQUIRED_FRAMES = 3


def pcm_data(file, size):
    """Find the PCM data chunk without treating WAV headers or padding as sound."""
    header = file.read(READ_BYTES)
    if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        raise ValueError("Expected a RIFF/WAVE recording")
    offset = 12
    cached_at = 0
    audio_format = None
    while offset + 8 <= size:
        pos = offset - cached_at
        if pos + 24 > len(header):
            file.seek(offset, 0)
            header = file.read(READ_BYTES)
            cached_at = offset
            pos = 0
        if pos + 8 > len(header):
            break
        name = header[pos:pos + 4]
        length = unpack_from("<I", header, pos + 4)[0]
        start = offset + 8
        if length > size - start:
            raise ValueError("Truncated WAV chunk")
        if name == b"fmt ":
            if length < 16 or len(header) < pos + 24:
                raise ValueError("Truncated WAV format")
            audio_format = unpack_from("<HHIIHH", header, pos + 8)
        if name == b"data":
            if audio_format is None:
                raise ValueError("WAV format must precede audio data")
            encoding, channels, rate, _, stride, bits = audio_format
            if (encoding != 1 or channels not in (1, 2) or not 8000 <= rate <= 48000 or
                    bits != 16 or stride != channels * 2 or length % stride):
                raise ValueError("Expected mono or stereo PCM16 WAV")
            file.seek(start, 0)
            return rate, stride, length
        offset = start + length + (length & 1)
    raise ValueError("Missing WAV audio data")


def sample16(data, index):
    value = data[index] | (data[index + 1] << 8)
    return value - 65536 if value >= 32768 else value


class VolumeGate:
    def __init__(self, file, size, threshold):
        if type(threshold) is not int or not 1 <= threshold <= 32767:
            raise ValueError("AUDIO_MIN_RMS must be an integer from 1 to 32767")
        self.file = file
        self.threshold = threshold
        rate, self.stride, self.remaining = pcm_data(file, size)
        self.frame_samples = rate * FRAME_MS // 1000
        self.count = 0
        self.total = 0
        self.squares = 0
        self.levels = []
        self.sustained_rms = 0

    def step(self):
        """Read a bounded block. Return None for pending, False for quiet or True to send."""
        if not self.remaining:
            return False
        data = self.file.read(min(self.remaining, READ_BYTES))
        if not data or len(data) % self.stride:
            raise ValueError("Incomplete PCM samples")
        self.remaining -= len(data)
        for index in range(0, len(data), self.stride):
            value = sample16(data, index)
            if self.stride == 4:
                value = (value + sample16(data, index + 2)) // 2
            self.count += 1
            self.total += value
            self.squares += value * value
            if self.count != self.frame_samples:
                continue

            mean = self.total / self.count
            variance = self.squares / self.count - mean * mean
            rms = int(max(0, variance) ** 0.5)
            self.count = self.total = self.squares = 0
            self.levels.append(rms)
            if len(self.levels) > WINDOW_FRAMES:
                self.levels.pop(0)
            if len(self.levels) >= REQUIRED_FRAMES:
                sustained = sorted(self.levels)[-REQUIRED_FRAMES]
                self.sustained_rms = max(self.sustained_rms, sustained)
                if sustained >= self.threshold:
                    return True
        return None if self.remaining else False
