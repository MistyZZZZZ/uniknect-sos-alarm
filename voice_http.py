import time
import usocket as socket
import ujson as json


CHUNK_SIZE = 512
CHUNK_DELAY_MS = 40
SOCKET_TIMEOUT_S = 20
MAX_RESPONSE_BYTES = 4096


class MemoryFile:
    """为 VolumeGate 提供基于内存视图的类文件接口。"""

    def __init__(self, data):
        self._mv = memoryview(data)
        self._pos = 0
        self._len = len(self._mv)

    def read(self, size=-1):
        if size is None or size < 0:
            end = self._len
        else:
            end = min(self._pos + size, self._len)
        chunk = bytes(self._mv[self._pos:end])
        self._pos = end
        return chunk

    def seek(self, offset, whence=0):
        if whence == 0:
            pos = offset
        elif whence == 1:
            pos = self._pos + offset
        elif whence == 2:
            pos = self._len + offset
        else:
            raise ValueError("Invalid whence: {}".format(whence))
        if pos < 0:
            pos = 0
        elif pos > self._len:
            pos = self._len
        self._pos = pos
        return self._pos

    def tell(self):
        return self._pos

    def close(self):
        pass


def _parse_http_url(url):
    if not url.startswith("http://"):
        raise ValueError("Only http:// URL is supported: {}".format(url))
    rest = url[7:]
    if "/" in rest:
        host_port, path = rest.split("/", 1)
        path = "/" + path
    else:
        host_port = rest
        path = "/"
    if ":" in host_port:
        host, port_str = host_port.rsplit(":", 1)
        port = int(port_str)
    else:
        host = host_port
        port = 80
    return host, port, path


def _send_paced(sock, data, chunk_size=CHUNK_SIZE, delay_ms=CHUNK_DELAY_MS):
    mv = memoryview(data)
    total = len(mv)
    offset = 0
    while offset < total:
        end = min(offset + chunk_size, total)
        # 转为 bytes 发送，避免部分 MicroPython/Quectel socket 不支持直接发送 memoryview
        payload = bytes(mv[offset:end])
        sent = sock.send(payload)
        if not sent:
            raise OSError("Socket closed during upload at {}/{}".format(offset, total))
        offset += sent
        if offset < total and delay_ms > 0:
            time.sleep_ms(delay_ms)


def recognize_http(url, token, wav_data,
                   chunk_size=CHUNK_SIZE,
                   delay_ms=CHUNK_DELAY_MS,
                   timeout_s=SOCKET_TIMEOUT_S):
    host, port, path = _parse_http_url(url)
    mv = memoryview(wav_data)
    total = len(mv)

    host_header = "{}:{}".format(host, port) if port != 80 else host
    headers = (
        "POST {} HTTP/1.1\r\n"
        "Host: {}\r\n"
        "Content-Type: audio/wav\r\n"
        "Content-Length: {}\r\n"
        "X-Token: {}\r\n"
        "Authorization: Bearer {}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).format(path, host_header, total, token, token).encode()

    sock = None
    try:
        addr = socket.getaddrinfo(host, port)[0][-1]
        sock = socket.socket()
        sock.settimeout(timeout_s)
        sock.connect(addr)

        # 一次性发送完整请求头，再分片限速发送 WAV 音频体
        _send_paced(sock, headers, chunk_size=len(headers), delay_ms=0)
        time.sleep_ms(delay_ms)
        _send_paced(sock, mv, chunk_size=chunk_size, delay_ms=delay_ms)

        # 读取响应（限制最大长度，防止异常大页面撑爆模组内存）
        chunks = []
        received = 0
        while received < MAX_RESPONSE_BYTES:
            try:
                part = sock.recv(512)
            except OSError:
                if received > 0:
                    break
                raise
            if not part:
                break
            chunks.append(part)
            received += len(part)
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    raw = b"".join(chunks)
    if not raw:
        raise OSError("Empty HTTP response")

    sep = b"\r\n\r\n"
    idx = raw.find(sep)
    if idx < 0:
        sep = b"\n\n"
        idx = raw.find(sep)
    if idx < 0:
        raise OSError("Malformed HTTP response: {}".format(raw[:80]))

    head = raw[:idx].decode("utf-8", "ignore")
    body = raw[idx + len(sep):].decode("utf-8", "ignore").strip()

    status_line = head.splitlines()[0] if head else ""
    parts = status_line.split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        raise OSError("BadStatusLine: {}".format(status_line))

    status_code = int(parts[1])
    if status_code != 200:
        raise OSError("HTTP {} {}".format(status_code, body[:120]))

    if not body:
        return ""

    # 兼容 JSON 返回（如 {"command": "SOS", "text": "..."}）与纯文本返回（如 "SOS"）
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            if data.get("text") or data.get("error"):
                print("[HTTP ASR DETAIL]", data.get("text", ""), data.get("error", ""))
            return data.get("command") or data.get("result") or ""
    except ValueError:
        pass

    return body