# -*- coding: utf-8 -*-
"""
asr_server.py —— 离线语音识别服务器（给 UniKnect 求救报警用）

作用：接收板子上传的录音(WAV)，本地识别出文字，
      如果听到"救命/sos/救我/帮"等求救词，返回 {"result": "SOS"}，
      否则返回 {"result": "UNKNOWN"}。
      不需要任何云端 API 账号，断网也能识别。

使用步骤（在电脑上）：
  1. 安装依赖（黑框里执行）：
     pip install flask vosk
  2. 下载中文小模型（约 40MB）：
     https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip
     解压到本文件同一目录，得到文件夹 vosk-model-small-cn-0.22
  3. 启动服务（黑框里执行）：
     python asr_server.py
  4. 看到 [READY] 后，把花生壳隧道指向本机 51018 端口，
     板子那边不用改任何东西。

板子的上传格式（与 voice_http.py 对齐）：
  POST /recognize，请求头 X-Voice-Token: ad23e1b87c9cc148f94357be7506bd5d
  请求体 = WAV 文件字节
"""

import io
import wave
import json

from flask import Flask, request, jsonify

try:
    from vosk import Model, KaldiRecognizer
except ImportError:
    print("=" * 50)
    print("缺 vosk 库！请先在黑框里执行: pip install vosk")
    print("=" * 50)
    raise

MODEL_DIR = "vosk-model-small-cn-0.22"
TOKEN = "ad23e1b87c9cc148f94357be7506bd5d"
PORT = 51018

# 命中任意一个词就判为求救
SOS_WORDS = ("救命", "救我", "sos", "help", "帮帮我", "报警")

app = Flask(__name__)
model = None


def load_model():
    global model
    print("[MODEL] 正在加载模型", MODEL_DIR, "（第一次约需十几秒）...")
    model = Model(MODEL_DIR)
    print("[MODEL] 加载完成")


def wav_to_pcm16k(data):
    """把板子传来的 WAV 字节转成 vosk 需要的 16k/16bit/单声道 PCM。"""
    buf = io.BytesIO(data)
    wf = wave.open(buf, "rb")
    rate = wf.getframerate()
    channels = wf.getnchannels()
    width = wf.getsampwidth()
    frames = wf.readframes(wf.getnframes())
    wf.close()
    # 只处理 16bit
    if width != 2:
        raise ValueError("仅支持 16bit WAV, 收到 sampwidth=%d" % width)
    # 立体声转单声道
    if channels == 2:
        import array
        a = array.array("h")
        a.frombytes(frames)
        frames = array.array("h", [
            (a[i] + a[i + 1]) // 2 for i in range(0, len(a), 2)
        ]).tobytes()
    # 简单重采样到 16k
    if rate != 16000:
        import array
        a = array.array("h")
        a.frombytes(frames)
        step = rate / 16000.0
        out = array.array("h")
        pos = 0.0
        while pos < len(a):
            out.append(a[int(pos)])
            pos += step
        frames = out.tobytes()
        rate = 16000
    return frames, rate


def recognize(data):
    frames, rate = wav_to_pcm16k(data)
    rec = KaldiRecognizer(model, rate)
    rec.AcceptWaveform(frames)
    result = json.loads(rec.FinalResult())
    text = (result.get("text") or "").strip()
    print("[ASR] 识别结果:", repr(text))
    hit = any(w in text for w in SOS_WORDS)
    if hit:
        print("[ASR] >>> 判定为求救 SOS <<<")
    return "SOS" if hit else "UNKNOWN"


@app.route("/recognize", methods=["POST", "GET"])
def do_recognize():
    if request.method == "GET":
        # 板子/浏览器探测用
        return jsonify({"status": "ok", "service": "asr-server"})
    token = request.headers.get("X-Voice-Token", "")
    if token != TOKEN:
        print("[REJECT] token 不对:", token)
        return jsonify({"result": "UNKNOWN", "error": "bad token"}), 401
    data = request.get_data()
    print("[UPLOAD] 收到", len(data), "字节")
    if not data or len(data) < 100:
        return jsonify({"result": "UNKNOWN", "error": "empty audio"})
    try:
        answer = recognize(data)
    except Exception as exc:
        print("[ERROR]", exc)
        return jsonify({"result": "UNKNOWN", "error": str(exc)})
    return jsonify({"result": answer})


if __name__ == "__main__":
    load_model()
    print("[READY] 识别服务已启动，监听 0.0.0.0:%d" % PORT)
    print("[READY] 局域网测试地址: http://127.0.0.1:%d/recognize" % PORT)
    app.run(host="0.0.0.0", port=PORT, threaded=True)
