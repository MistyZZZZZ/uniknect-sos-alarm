import time
import machine
import ujson as json
import ubinascii
import uhashlib
import gc
from struct import unpack_from
from machine import Pin
from lis2dh12 import LIS2DH12
from quectel import Audio, File, Network
from umqtt.simple import MQTTClient
import connectlab_config as cfg
from alarm_store import Journal, KnockDetector
from voice_level import VolumeGate

try:
    from http_voice_config import VOICE_HTTP_URL
except ImportError:
    VOICE_HTTP_URL = ""
if VOICE_HTTP_URL:
    from voice_http import MemoryFile, recognize_http


ENABLE_VOICE = True
TOPIC_UP = (cfg.TOPIC_BASE + "/up").encode()
TOPIC_VOICE_UP = (cfg.TOPIC_BASE + "/voice/up").encode()
TOPIC_DOWN = (cfg.TOPIC_BASE + "/down").encode()
RECORD_PATH = "UFS:ukvoice.wav"
RECORD_SETTLE_MS = 3000
UPLOAD_TIMEOUT_MS = 180000
SCAN_TIMEOUT_MS = 60000
AUDIO_MIN_RMS = getattr(cfg, "AUDIO_MIN_RMS", 180)
LIGHT_DARK_ADC = getattr(cfg, "LIGHT_DARK_ADC", 45000)
LIGHT_BRIGHT_ADC = getattr(cfg, "LIGHT_BRIGHT_ADC", 37000)


class AmbientLight:
    def __init__(self, adc):
        if not 0 <= LIGHT_BRIGHT_ADC < LIGHT_DARK_ADC <= 65535:
            raise ValueError("Require 0 <= LIGHT_BRIGHT_ADC < LIGHT_DARK_ADC <= 65535")
        self.adc = adc
        self.value = None
        self.state = "unknown"
        self.candidate = None
        self.count = 0
        self.next_sample = time.ticks_ms()

    def sample(self, now):
        if time.ticks_diff(now, self.next_sample) < 0:
            return
        self.next_sample = time.ticks_add(now, 500)
        try:
            self.value = self.adc.read_u16()
        except Exception as exc:
            if self.value is not None:
                print("[LIGHT READ ERROR]", exc)
            self.value = None
            self.state = "unknown"
            self.candidate = None
            self.count = 0
            return

        if self.value >= LIGHT_DARK_ADC:
            candidate = "dark"
        elif self.value <= LIGHT_BRIGHT_ADC:
            candidate = "bright"
        else:
            candidate = None
        if candidate is None or candidate == self.state:
            self.candidate = None
            self.count = 0
            return
        if candidate != self.candidate:
            self.candidate = candidate
            self.count = 0
        self.count += 1
        if self.count >= 3:
            self.state = candidate
            print("[LIGHT]", self.state, "ADC", self.value)


class VoiceCapture:
    def __init__(self, audio, store):
        self.audio = audio
        self.store = store
        self.phase = None
        self.file = None
        self.has_recording = False
        self.volume_gate = None
        self.wav = None
        self.checked_stale_file = False
        self.id = None
        self.deadline = 0
        self.next_record = time.ticks_ms()

    def release_file(self):
        if self.file is not None:
            try:
                self.file.close()
            finally:
                self.file = None
        if self.has_recording:
            self.has_recording = False
            try:
                File.remove(RECORD_PATH)
            except OSError as exc:
                # Errno 2 (ENOENT / +CME ERROR: 418): 文件已不存在，无需报错
                if not exc.args or exc.args[0] != 2:
                    raise

    def reset(self):
        if self.phase == "recording":
            try:
                self.audio.record_stop()
            except Exception as exc:
                print("[RECORD STOP ERROR]", exc)
        try:
            self.release_file()
        except Exception as exc:
            print("[VOICE CLEANUP ERROR]", exc)
        self.phase = None
        self.id = None
        self.volume_gate = None
        self.wav = None
        self.next_record = time.ticks_add(time.ticks_ms(), max(RECORD_SETTLE_MS,
                                         cfg.LISTEN_GAP_SECONDS * 1000))

    def advance(self, now, send):
        if self.phase is None:
            if time.ticks_diff(now, self.next_record) < 0:
                return
            self.release_file()
            if not self.checked_stale_file:
                self.checked_stale_file = True
                try:
                    leftovers = File.listdir(RECORD_PATH)
                except OSError:
                    leftovers = ()
                for item in leftovers:
                    if item.name() == RECORD_PATH:
                        try:
                            File.remove(RECORD_PATH)
                        except OSError as exc:
                            if not exc.args or exc.args[0] != 2:
                                raise
            _, free = File.statvfs("UFS")
            minimum = cfg.RECORD_SECONDS * 16000 + 16384
            if free < minimum:
                raise OSError("UFS free {} bytes, need at least {}".format(free, minimum))
            self.audio.record_start(RECORD_PATH)
            self.has_recording = True
            self.phase = "recording"
            self.deadline = time.ticks_add(time.ticks_ms(), cfg.RECORD_SECONDS * 1000)
            print("[LISTEN] 请对板载麦克风说话，录音", cfg.RECORD_SECONDS, "秒")
            return

        expired = time.ticks_diff(now, self.deadline) >= 0
        if self.phase == "recording":
            if expired:
                self.audio.record_stop()
                self.phase = "settling"
                self.deadline = time.ticks_add(time.ticks_ms(), RECORD_SETTLE_MS)
            return
        if self.phase == "settling":
            if not expired:
                return
            self.phase = "preparing"
            self.file = File.open(RECORD_PATH, "r")
            self.file.seek(0, File.SEEK_END)
            self.length = self.file.tell()
            self.file.seek(0, File.SEEK_SET)
            if not 44 < self.length <= cfg.MAX_AUDIO_BYTES:
                raise ValueError("Unexpected WAV size: {}".format(self.length))
            if VOICE_HTTP_URL:
                gc.collect()
                if self.length + 24576 > gc.mem_free():
                    raise MemoryError("Insufficient heap for WAV; shorten RECORD_SECONDS")
                self.wav = bytearray(self.length)
                self.offset = 0
                self.wav_header_checked = False
                self.empty_reads = 0
                self.read_size = 512
                self.phase = "buffering"
            else:
                self.volume_gate = VolumeGate(self.file, self.length, AUDIO_MIN_RMS)
                self.phase = "volume_scan"
            self.deadline = time.ticks_add(time.ticks_ms(), SCAN_TIMEOUT_MS)
            return
        if expired:
            print("[VOICE TIMEOUT]", self.phase, self.id)
            self.reset()
        elif self.phase == "buffering":
            count = min(self.read_size, self.length - self.offset)
            try:
                data = self.file.read(count)
            except OSError:
                data = b""
            if len(data) > count:
                raise ValueError("Unexpected UFS WAV read length")
            self.wav[self.offset:self.offset + len(data)] = data
            self.offset += len(data)
            if len(data) < count:
                self.empty_reads = self.empty_reads + 1 if not data else 0
                print("[UFS SHORT READ]", self.offset - len(data), "wanted", count, "got", len(data))
                if self.empty_reads >= 3:
                    raise OSError("UFS WAV stalled at {} of {} bytes".format(self.offset, self.length))
                self.read_size = max(64, self.read_size // 2)
                self.file.seek(self.offset, File.SEEK_SET)
            else:
                self.empty_reads = 0
            if not self.wav_header_checked and self.offset >= 12:
                if self.wav[:4] != b"RIFF" or self.wav[8:12] != b"WAVE":
                    raise ValueError("Invalid UFS WAV header")
                logical_size = unpack_from("<I", self.wav, 4)[0] + 8
                if not 44 < logical_size <= self.length:
                    raise ValueError("WAV header declares {} bytes, UFS reports {}".format(logical_size, self.length))
                self.length = logical_size
                self.offset = min(self.offset, self.length)
                self.wav_header_checked = True
            if self.offset == self.length:
                self.release_file()
                self.wav = memoryview(self.wav)[:self.length]
                self.volume_gate = VolumeGate(MemoryFile(self.wav), self.length, AUDIO_MIN_RMS)
                self.phase = "volume_scan"
        elif self.phase == "volume_scan":
            approved = self.volume_gate.step()
            if approved is None:
                return
            level = self.volume_gate.sustained_rms
            if not approved:
                print("[VOICE SKIP QUIET]", "RMS", level, "threshold", AUDIO_MIN_RMS)
                self.reset()
                return
            print("[VOICE SEND]", "RMS", level, "threshold", AUDIO_MIN_RMS)
            self.volume_gate = None
            if VOICE_HTTP_URL:
                print("[HTTP UPLOAD]", self.length, "bytes")
                try:
                    result = recognize_http(VOICE_HTTP_URL, cfg.TOKEN, self.wav)
                except Exception as exc:
                    print("[HTTP ERROR]", exc)
                    self.reset()
                    self.next_record = time.ticks_add(time.ticks_ms(), 15000)
                    return False
                print("[HTTP ASR]", result)
                self.reset()
                return result == "SOS"
            self.file.seek(0, File.SEEK_SET)
            self.id = self.store.reserve_voice_id(cfg.DEVICE_ID)
            size = cfg.AUDIO_CHUNK_BYTES
            self.parts = (self.length + size - 1) // size
            self.index = 0
            self.remaining = self.length
            self.digest = uhashlib.sha256()
            self.deadline = time.ticks_add(time.ticks_ms(), UPLOAD_TIMEOUT_MS)
            send({"type": "begin", "id": self.id, "length": self.length, "parts": self.parts})
            self.phase = "uploading"
        elif self.phase == "uploading":
            if self.index < self.parts:
                size = min(cfg.AUDIO_CHUNK_BYTES, self.remaining)
                data = self.file.read(size)
                if not data or len(data) != size:
                    raise ValueError("Incomplete WAV read")
                self.digest.update(data)
                send({"type": "chunk", "id": self.id, "index": self.index,
                      "data": ubinascii.b2a_base64(data).decode().strip()})
                self.index += 1
                self.remaining -= size
            else:
                send({"type": "end", "id": self.id,
                      "sha256": ubinascii.hexlify(self.digest.digest()).decode()})
                self.phase = "waiting"
                self.deadline = time.ticks_add(time.ticks_ms(), cfg.VOICE_TIMEOUT_SECONDS * 1000)
                try:
                    self.release_file()
                except Exception as exc:
                    print("[VOICE CLEANUP ERROR]", exc)
                print("[VOICE UPLOADED]", self.id, self.length, "bytes")

    def accept_result(self, item, now):
        if (self.phase != "waiting" or item.get("id") != self.id or
                time.ticks_diff(now, self.deadline) >= 0):
            return False
        print("[ASR]", item.get("text", ""), item.get("command"), item.get("error", ""))
        self.reset()
        return item.get("command") == "SOS"


def main():
    led = Pin("LED_BLUE", Pin.OUT, value=0)
    imu = None
    oled = None
    next_imu_try = time.ticks_ms()
    try:
        from machine import SoftI2C
        from oled_ssd1306 import AlarmDisplay

        # I2C1 also uses PB8/PB9. Give both devices the same controller.
        bus = SoftI2C(scl=Pin("PB8"), sda=Pin("PB9"), freq=100000)
        imu = LIS2DH12(bus)
        oled = AlarmDisplay(bus)
    except Exception as exc:
        print("[OLED DISABLED]", exc)
        imu = None
    detector = KnockDetector(cfg.KNOCK_THRESHOLD, cfg.KNOCK_RELEASE,
                             cfg.KNOCK_MIN_GAP_MS, cfg.KNOCK_WINDOW_MS)
    store = Journal("/flash/alarms.jsonl")
    light = None
    try:
        light = AmbientLight(machine.ADC(Pin("C5")))
        print("[LIGHT READY] C5")
    except Exception as exc:
        print("[LIGHT INIT ERROR]", exc)

    tts_playing = False
    tts_until = None

    def audio_event_cb(evt):
        nonlocal tts_playing, tts_until
        if evt in (Audio.TTS_END, Audio.TTS_STOP):
            tts_playing = False
            tts_until = None
            print("[TTS DONE]")

    audio = None
    try:
        candidate = Audio()
        if not candidate.init(audio_event_cb):
            raise OSError("Audio.init failed")
        candidate.set_speaker_volume(cfg.SPEAKER_VOLUME)
        audio = candidate
        print("[AUDIO READY]")
    except Exception as exc:
        print("[AUDIO INIT ERROR]", exc)

    voice = VoiceCapture(audio, store) if ENABLE_VOICE and audio is not None else None
    net = Network()
    net_ready = False
    cellular_up = None
    next_net_check = time.ticks_ms()
    client = None
    ready_at = None
    next_connect = time.ticks_ms()
    last_ping = next_connect
    alarm_until = None
    last_sent = None
    confirmed_sos = False

    def publish(item, topic=TOPIC_UP):
        packet = dict(item)
        packet["token"] = cfg.TOKEN
        client.publish(topic, json.dumps(packet).encode())

    def publish_voice(item):
        publish(item, TOPIC_VOICE_UP)

    def receive(topic, payload):
        nonlocal ready_at, confirmed_sos, last_sent
        try:
            item = json.loads(payload)
            if item.get("token") != cfg.TOKEN:
                return
            kind = item.get("type")
            if kind == "ready":
                if ready_at is None:
                    print("[PC READY]")
                ready_at = time.ticks_ms()
            elif kind == "result" and voice is not None:
                if voice.accept_result(item, time.ticks_ms()):
                    confirmed_sos = True
            elif kind == "ack" and store.acknowledge(item.get("id")):
                last_sent = None
                print("[ALARM ACK]", item.get("id"))
        except Exception as exc:
            print("[MQTT RX ERROR]", exc)

    def disconnect():
        nonlocal client, next_connect, ready_at
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
        client = None
        ready_at = None
        next_connect = time.ticks_add(time.ticks_ms(), cfg.RETRY_SECONDS * 1000)
        if voice is not None and not VOICE_HTTP_URL:
            voice.reset()

    try:
        print("[START] 双击可报警，语音等待网络连接")
        while True:
            now = time.ticks_ms()
            if light is not None:
                light.sample(now)
            if imu is None and time.ticks_diff(now, next_imu_try) >= 0:
                try:
                    imu = LIS2DH12(machine.I2C(1, freq=400000))
                except Exception as exc:
                    next_imu_try = time.ticks_add(time.ticks_ms(), 1000)
                    print("[IMU RETRY]", exc)

            knocked = False
            if imu is not None:
                try:
                    acceleration = imu.acceleration
                except Exception as exc:
                    print("[IMU IO ERROR]", exc)
                    next_imu_try = time.ticks_add(time.ticks_ms(), 1000 if oled is None else 0)
                    if oled is not None:
                        print("[OLED DISABLED] shared I2C error")
                    oled = None
                    imu = None
                    detector.first = None
                else:
                    knocked = detector.update(acceleration, now, time.ticks_diff)
            if alarm_until is not None and time.ticks_diff(now, alarm_until) >= 0:
                alarm_until = None
                led.off()
            if tts_playing and tts_until is not None and time.ticks_diff(now, tts_until) >= 0:
                tts_playing = False
                tts_until = None
            if (knocked or confirmed_sos) and alarm_until is None:
                source = "voice_sos" if confirmed_sos else "double_knock"
                if voice is not None:
                    voice.reset()
                led.on()
                alarm_until = time.ticks_add(time.ticks_ms(), 3000)
                try:
                    light_state = light.state if light is not None else "unknown"
                    light_adc = light.value if light is not None else None
                    environment = {"light": light_state, "light_adc": light_adc}
                    event = store.add(cfg.DEVICE_ID, source, time.ticks_ms(), environment=environment)
                    print("[LOCAL ALARM]", source, event["id"], light_state, light_adc)
                except Exception as exc:
                    print("[ALARM SAVE ERROR]", exc)
                if audio is not None:
                    try:
                        tts_playing = True
                        tts_until = time.ticks_add(time.ticks_ms(), 8000)
                        audio.tts_play("求救，求救，请家属注意")
                    except Exception as exc:
                        tts_playing = False
                        tts_until = None
                        print("[TTS ERROR]", exc)
            confirmed_sos = False

            if oled is not None:
                try:
                    network = "CHECK" if cellular_up is None else ("UP" if cellular_up else "DOWN")
                    mqtt = "UP" if client is not None else "WAIT"
                    oled.step(alarm_until is not None, network, mqtt, len(store.pending))
                except Exception as exc:
                    print("[OLED DISABLED]", exc)
                    oled = None
                    imu = None
                    next_imu_try = time.ticks_ms()

            if client is None and time.ticks_diff(now, next_connect) >= 0:
                try:
                    if not net_ready:
                        net.init()
                        net_ready = True
                        if cfg.APN:
                            net.set_apn(cfg.APN)
                    cellular_up = net.is_connected()
                    if not cellular_up:
                        net.attach()
                        cellular_up = None
                    client = MQTTClient(client_id=(cfg.DEVICE_ID + "-board").encode(),
                                        server=cfg.SERVER_HOST, port=cfg.SERVER_PORT,
                                        user=cfg.MQTT_USERNAME or None,
                                        password=cfg.MQTT_PASSWORD or None, keepalive=60)
                    client.set_callback(receive)
                    client.connect()
                    client.subscribe(TOPIC_DOWN)
                    publish_voice({"type": "hello", "device": cfg.DEVICE_ID})
                    last_ping = time.ticks_ms()
                    last_sent = None
                    cellular_up = True
                    next_net_check = time.ticks_add(last_ping, 3000)
                    print("[MQTT CONNECTED]")
                except Exception as exc:
                    print("[MQTT CONNECT ERROR]", exc)
                    disconnect()

            if client is not None:
                try:
                    client.check_msg()
                    now = time.ticks_ms()
                    if time.ticks_diff(now, last_ping) >= cfg.HEARTBEAT_SECONDS * 1000:
                        client.ping()
                        last_ping = now
                    event = store.first()
                    if event and (last_sent is None or
                                  time.ticks_diff(now, last_sent) >= cfg.RESEND_SECONDS * 1000):
                        publish(event)
                        last_sent = now
                    if ready_at is not None and time.ticks_diff(now, ready_at) >= cfg.PC_READY_SECONDS * 1000:
                        ready_at = None
                        if voice is not None and not VOICE_HTTP_URL:
                            voice.reset()
                except Exception as exc:
                    print("[MQTT IO ERROR]", exc)
                    cellular_up = None
                    disconnect()

            if VOICE_HTTP_URL and net_ready and time.ticks_diff(now, next_net_check) >= 0:
                next_net_check = time.ticks_add(now, 3000)
                try:
                    cellular_up = bool(net.is_connected())
                except Exception:
                    cellular_up = False

            voice_http_ready = bool(VOICE_HTTP_URL and net_ready and cellular_up)
            voice_ready = voice_http_ready or (client is not None and ready_at is not None)
            if (voice is not None and voice_ready
                    and alarm_until is None and not tts_playing and not confirmed_sos):
                try:
                    if voice.advance(now, publish_voice):
                        confirmed_sos = True
                except Exception as exc:
                    print("[VOICE ERROR]", exc)
                    voice.reset()
                    voice.next_record = time.ticks_add(time.ticks_ms(), 10000)

            time.sleep_ms(3)
    finally:
        disconnect()
        if audio is not None:
            try:
                audio.deinit()
            except Exception as exc:
                print("[AUDIO DEINIT ERROR]", exc)
        led.off()


main()