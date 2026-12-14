import asyncio
import fractions
import logging
import os
import signal
import time
from datetime import timedelta
from functools import wraps

import av
import sounddevice as sd
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from dotenv import load_dotenv
from flask import Flask, abort, jsonify, render_template, Response, request, redirect, url_for, session, flash, send_file

from applog import recent_errors, redact, setup_logging, supervised_thread
from audio import AudioFanout
from cameras import PI_ID, Camera, pi_camera_name, tapo_configs
from mjpeg import MjpegStream
from motion import FrameMotion
from picam import VideoGet, run_with_timeout
from pan_tilt import PanTiltServo
from recorder import PiRecorder, RecordingCleaner, TapoRecorder, list_recordings, recording_path, stop_all
from tapo import TapoCamera, TapoLive
from webrtc_video import EncodedVideoTrack, H264Fanout, prefer_h264

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=1)

AUDIO_DEVICE = 1  # sounddevice index: USB PnP Sound Device (hw:3,0)
SAMPLE_RATE = 48000
CHUNK_SIZE = 960  # 20ms @ 48kHz

rtc_log = logging.getLogger("webrtc")
# aioice는 연결마다 후보 주소 확인 과정을 INFO로 수십 줄씩 남김: 경고 이상만 기록
logging.getLogger("aioice").setLevel(logging.WARNING)

webrtc_loop = asyncio.new_event_loop()
supervised_thread("webrtc-loop", webrtc_loop.run_forever)
pcs = set()

# Pi USB 마이크 - 서버 시작 시 한 번만 열고 유지
pi_audio = AudioFanout()
# Pi 카메라 실시간 영상 (녹화용 H.264 인코더 출력을 나눠 받음)
pi_video = H264Fanout()


def _pi_audio_callback(indata, frames, time_info, status):
    pi_audio.dispatch(indata.copy())


class MicrophoneTrack(AudioStreamTrack):
    kind = "audio"

    def __init__(self, source):
        super().__init__()
        self._queue = asyncio.Queue()
        self._pts = 0
        self._source = source
        source.add_listener(self._on_audio)

    def _on_audio(self, data):
        asyncio.run_coroutine_threadsafe(self._queue.put(data), webrtc_loop)

    async def recv(self):
        data = await self._queue.get()
        frame = av.AudioFrame(format="s16", layout="mono", samples=CHUNK_SIZE)
        frame.sample_rate = SAMPLE_RATE
        frame.time_base = fractions.Fraction(1, SAMPLE_RATE)
        frame.pts = self._pts
        frame.planes[0].update(data.tobytes())
        self._pts += CHUNK_SIZE
        return frame

    def stop(self):
        self._source.remove_listener(self._on_audio)
        super().stop()


def api_login_required(view):
    """버튼에서 보내는 요청용: 로그인하지 않았으면 로그인 화면 대신 401로 거절"""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if "id" not in session:
            return "unauthorized", 401
        return view(*args, **kwargs)
    return wrapper


# 카메라 id -> Camera (화면 탭 순서대로). 아래 __main__에서 채움
cameras = {}


def find_camera(cam_id):
    """요청한 카메라. 없는 id면 404"""
    cam = cameras.get(cam_id)
    if cam is None:
        abort(404)
    return cam


def camera_list():
    """화면(탭)에 넘길 카메라 목록"""
    return [{"id": cam.id, "name": cam.name} for cam in cameras.values()]


def valid_login(id, password):
    try:
        value = login_db[id]
        if value == password:
            return True
        else:
            return False

    except KeyError:
        return False


@app.route("/")
def index():
    if "id" in session:
        return render_template("index.html")
    else:
        flash("Please Login")
        return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        id = request.form["id"]
        password = request.form["password"]
        if valid_login(id, password):
            session.permanent = True
            session["id"] = id
            return redirect(url_for("index"))
        else:
            flash("Invalid ID or Password")

    return render_template("/login.html")


@app.route("/logout")
def logout():
    session.pop("id", None)
    return redirect(url_for("login"))


@app.route("/get_cam")
def get_cam():
    if "id" in session:
        return render_template("get_cam.html", cameras=camera_list())
    else:
        flash("Please Login")
        return redirect(url_for("login"))


@app.route("/status")
@api_login_required
def camera_status():
    """웹 배너용: Pi 카메라가 멈춰 있는지, 최근 24시간 멈춤/복구 기록, 최근 24시간 경고/오류 시각"""
    return jsonify({"pi": picam.status(), "error_ts": [e["ts"] for e in recent_errors()]})


@app.route("/errors")
def errors_page():
    if "id" not in session:
        flash("Please Login")
        return redirect(url_for("login"))
    return render_template("errors.html", cameras=camera_list())


@app.route("/errors/list")
@api_login_required
def errors_list():
    return jsonify(recent_errors())


@app.route("/recordings")
def recordings():
    if "id" not in session:
        flash("Please Login")
        return redirect(url_for("login"))
    return render_template("recordings.html", cameras=camera_list())


@app.route("/recordings/list")
@api_login_required
def recordings_list():
    cam = find_camera(request.args.get("cam", PI_ID))
    return jsonify(list_recordings(cam.id))


@app.route("/recordings/file/<cam>/<name>")
@api_login_required
def recordings_file(cam, name):
    find_camera(cam)
    path = recording_path(cam, name)
    if path is None:
        abort(404)
    # conditional=True: 영상 중간으로 넘기기(Range 요청) 지원
    return send_file(path, mimetype="video/mp4", conditional=True,
                     as_attachment=request.args.get("download") == "1", download_name=f"{cam}_{name}")


@app.route("/video_feed/<cam_id>")
def video_feed(cam_id):
    """예비 실시간 영상 (MJPEG). 평소에는 WebRTC(/offer)를 씀"""
    if "id" not in session:
        return redirect(url_for("login"))
    cam = find_camera(cam_id)
    return Response(cam.mjpeg.frames(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/offer", methods=["POST"])
def offer():
    if "id" not in session:
        return redirect(url_for("login"))

    params = request.json

    # media: "video"(실시간 영상) 또는 "audio"(소리 버튼). 둘은 따로 연결함
    cam = find_camera(params.get("cam", PI_ID))
    want_video = params.get("media") == "video"
    # 연결 시작/끝을 기록해서 화면이 끊기는 원인을 나중에 확인할 수 있게 함
    # (reason: 브라우저가 이 연결을 왜 새로 만들었는지 - 처음, 탭 전환, 재연결 이유 등)
    label = f"{'영상' if want_video else '소리'} {cam.id}"
    reason = str(params.get("reason", "-"))[:40]
    rtc_log.info(f"WebRTC {label} 연결 요청 (이유: {reason})")
    started = time.time()

    async def process():
        # 접속은 항상 Tailscale 안에서 오므로 라즈베리파이 자체 주소(host 후보)로 충분함.
        # 외부 STUN 서버로 공인 주소를 알아내는 단계를 빼서 연결마다 5초씩 기다리던 것을 없앰
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        if want_video:
            track = EncodedVideoTrack(cam.live_video, webrtc_loop)
        else:
            track = MicrophoneTrack(cam.live_audio)
        pcs.add(pc)

        @pc.on("connectionstatechange")
        async def on_connectionstatechange():
            if pc.connectionState in ("failed", "closed", "disconnected"):
                if pc in pcs:
                    rtc_log.info(f"WebRTC {label} 연결 끝 ({pc.connectionState}, {time.time() - started:.0f}초 유지)")
                track.stop()
                await pc.close()
                pcs.discard(pc)

        pc.addTrack(track)
        if want_video:
            # 코덱 선택은 브라우저 제안(offer)을 적용할 때 정해지므로 그 전에 H.264로 고정
            prefer_h264(pc)
        sdp_offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])
        await pc.setRemoteDescription(sdp_offer)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        while pc.iceGatheringState != "complete":
            await asyncio.sleep(0.1)

        return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}

    future = asyncio.run_coroutine_threadsafe(process(), webrtc_loop)
    result = future.result(timeout=10)
    return jsonify(result)


# Pi 서보: 버튼 한 번에 (팬, 틸트) 각도를 얼마나 바꿀지. Tapo는 같은 방향을 ONVIF PTZ로 보냄
PI_SERVO_STEPS = {"right": (1, 0), "left": (-1, 0), "up": (0, 1), "down": (0, -1)}


@app.route("/servo/<direction>")
@api_login_required
def servo(direction):
    if direction != "center" and direction not in PI_SERVO_STEPS:
        abort(404)
    cam = find_camera(request.args.get("cam", PI_ID))
    if cam.ptz is not None:
        try:
            if direction == "center":
                cam.ptz.center()
            else:
                cam.ptz.move(direction, per_angle)
        except Exception as e:
            return f"tapo error: {redact(str(e))}", 502
        return "ok"
    if direction == "center":
        pan_tilt_servo.set_pan_angle(45)
        pan_tilt_servo.set_tilt_angle(45)
        return "ok"
    dpan, dtilt = PI_SERVO_STEPS[direction]
    if dpan:
        pan_tilt_servo.set_pan_angle(min(90, max(0, pan_tilt_servo.get_pan_angle() + dpan * per_angle)))
    if dtilt:
        pan_tilt_servo.set_tilt_angle(min(90, max(0, pan_tilt_servo.get_tilt_angle() + dtilt * per_angle)))
    return "ok"


@app.route("/set/angle", methods=["POST"])
@api_login_required
def set_angle():
    global per_angle
    angle = request.json["angle"]
    per_angle = int(angle)
    return "ok"


if __name__ == "__main__":
    setup_logging()
    logging.getLogger("cctv").info("서비스 시작")
    login_db = {
        "michael": os.environ["MICHAEL_PASSWORD"],
        "natalia": os.environ["NATALIA_PASSWORD"],
    }

    # 카메라 목록: Pi 카메라 + .env의 TAPO_CAMERAS에 적은 Tapo들 (cameras.py)
    picam = VideoGet().start()
    cameras[PI_ID] = Camera(PI_ID, pi_camera_name(os.environ), picam, MjpegStream(picam), pi_video, pi_audio)
    for cfg in tapo_configs(os.environ):
        tapo = TapoCamera(cfg.id, cfg.name, cfg.ip, cfg.user, cfg.password, cfg.live_stream,
                          cfg.upside_down).start()
        live = TapoLive(tapo)
        cameras[cfg.id] = Camera(cfg.id, cfg.name, tapo, MjpegStream(tapo), live.video, live.audio, ptz=tapo)
    logging.getLogger("cctv").info("카메라: " + ", ".join(f"{cam.name}({cam.id})" for cam in cameras.values()))
    pan_tilt_servo = PanTiltServo()
    per_angle = 5

    global_audio_stream = sd.InputStream(
        device=AUDIO_DEVICE,
        channels=1,
        samplerate=SAMPLE_RATE,
        dtype="int16",
        blocksize=CHUNK_SIZE,
        callback=_pi_audio_callback,
    )
    global_audio_stream.start()

    # 24시간 녹화 (USB /mnt/cctv), 3일 보관
    PiRecorder(picam, pi_audio, pi_video).start()
    for cam in cameras.values():
        if cam.ptz is not None:
            TapoRecorder(cam.ptz).start()
    RecordingCleaner().start()

    # 움직임 감지: 모든 카메라가 실시간 화면 프레임을 비교 (Pi는 서보, Tapo는 PTZ를 돌린 직후 쉼)
    FrameMotion(PI_ID, picam, pan_tilt_servo).start()
    for cam in cameras.values():
        if cam.ptz is not None:
            FrameMotion(cam.id, cam.frames, cam.ptz).start()

    def _shutdown(signum, frame):
        # 서비스 종료/재시작 시 녹화 파일을 제대로 닫은 다음 끝냄
        stop_all()
        os._exit(0)

    def _camera_fatal():
        # 카메라를 여러 번 다시 열어도 복구되지 않으면, 녹화 파일을 닫고 프로세스를 끝내서
        # systemd(Restart=always)가 서비스를 새로 시작하게 함
        logging.getLogger("pi-camera").error("Pi 카메라 복구 실패, 서비스를 재시작함")
        try:
            # 녹화 파일 닫기가 막혀도 재시작은 되도록 20초까지만 기다림
            run_with_timeout(stop_all, 20)
        except Exception:
            logging.getLogger("recorder").exception("재시작 전 녹화 파일 닫기 실패")
        os._exit(1)

    picam.on_fatal = _camera_fatal

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    # Tailscale HTTPS(tailscale serve)를 거친 요청만 받도록 라즈베리파이 내부에서만 열어둠
    app.run(host="127.0.0.1", port="5000", debug=False, threaded=True)
