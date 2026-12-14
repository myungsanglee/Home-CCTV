import logging
import os
import socket
import time
from threading import Lock
from urllib.parse import quote

import av
import cv2
import numpy as np
from onvif import ONVIFCamera
from onvif.client import ONVIFService

from applog import supervised_thread
from audio import AudioFanout
from webrtc_video import H264Fanout, has_sps

log = logging.getLogger("tapo")

WSDL_DIR = os.environ.get("ONVIF_WSDL_DIR", "/home/michael/.local/lib/python3.4/site-packages/wsdl")
ONVIF_PORT = 2020
RTSP_PORT = 554
STREAM = "stream2"  # 저화질 (C210 1280x720, TC72 640x360): 움직임 감지, 예비 MJPEG, 기본 실시간 보기
RECORD_STREAM = "stream1"  # 고화질 (C210 2304x1296, TC72 2560x1440): 녹화

EVENTS_NS = "http://www.onvif.org/ver10/events/wsdl"
PULLPOINT_KEY = EVENTS_NS + "/PullPointSubscription"

# 카메라 네트워크 상태 확인 (끊긴 이유 구분용)
WATCH_INTERVAL = 2         # 이 간격(초)으로 RTSP 포트에 접속했다 바로 닫아봄
OFFLINE_RECENT = 60        # 영상이 끊겼을 때 이 시간(초) 안에 응답 없던 적이 있으면 Wi-Fi 끊김으로 봄
OFFLINE_REASON = "카메라가 네트워크에서 응답하지 않음 (Wi-Fi 끊김 의심)"
REFUSED_REASON = "카메라가 연결을 거부함 (재부팅 중일 수 있음)"
STREAM_REASON = "카메라는 응답하지만 영상이 끊김"
AUTH_REASON = "카메라 계정 인증 실패 (Tapo 앱의 카메라 계정과 .env 확인, 비밀번호를 바꿨다면 카메라 재부팅)"
# 인증 실패 중 재시도 간격: Tapo는 인증 실패가 몇 번(3분에 8번으로도) 쌓이면 올바른 계정까지 RTSP를 잠금.
# 잠긴 동안 계속 두드리지 않도록 카메라당 한 번만, 1분부터 두 배씩 최대 10분 간격으로 시도 (AuthGate)
AUTH_RETRY_FIRST = 60
AUTH_RETRY_MAX = 600

# ONVIF 좌표(-1 ~ 1)를 각도로 변환하기 위한 C210 스펙 (좌우 360도, 상하 114도)
PAN_DEG_PER_UNIT = 360.0 / 2.0
TILT_DEG_PER_UNIT = 114.0 / 2.0

# RelativeMove 방향 (C210은 pan 좌표가 실제 방향과 반대)
DIRECTIONS = {
    "right": (-1, 0),
    "left": (1, 0),
    "up": (0, 1),
    "down": (0, -1),
}


def subscription_manager(cam, address):
    """이벤트 구독 연장(Renew)/해지(Unsubscribe)용 클라이언트 (onvif-zeep에 직접 만드는 함수가 없음)"""
    return ONVIFService(address, cam.user, cam.passwd, os.path.join(cam.wsdl_dir, "events.wsdl"),
                        cam.encrypt, cam.daemon, no_cache=cam.no_cache, dt_diff=cam.dt_diff,
                        binding_name=f"{{{EVENTS_NS}}}SubscriptionManagerBinding", transport=cam.transport)


def connect_onvif(ip, user, password):
    """ONVIF 연결. onvif-zeep은 연결할 때마다 만료 시간 없는 이벤트 구독을 몰래 하나 만들어서,
    여러 번 연결하면 구독이 쌓여 Tapo가 더 이상 새 구독에 알림을 보내지 않음 -> 바로 해지"""
    cam = ONVIFCamera(ip, ONVIF_PORT, user, password, WSDL_DIR)
    address = cam.xaddrs.pop(PULLPOINT_KEY, None)
    if address:
        try:
            subscription_manager(cam, address).Unsubscribe()
        except Exception:
            pass
    return cam


def probe_rtsp(host, port=RTSP_PORT, timeout=2):
    """연결이 끊긴 이유를 구분하려고 카메라 RTSP 포트에 직접 연결해봄"""
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return STREAM_REASON
    except ConnectionRefusedError:
        return REFUSED_REASON
    except OSError:
        return OFFLINE_REASON


def is_auth_error(exc):
    """PyAV(FFmpeg)가 RTSP 접속에서 401 Unauthorized를 받았는지"""
    return isinstance(exc, av.error.HTTPUnauthorizedError)


def rtsp_auth_failed(rtsp_url, timeout=5):
    """RTSP에 한 번 접속해서 계정 인증이 거절되는지 확인 (OpenCV는 401을 구분해서 알려주지 않음)"""
    try:
        av.open(rtsp_url, options={"rtsp_transport": "tcp"}, timeout=timeout).close()
    except Exception as e:
        return is_auth_error(e)
    return False


class AuthGate:
    """카메라 하나의 RTSP 계정 인증 상태 (영상, 녹화, 실시간 보기가 함께 씀)

    인증 실패가 보고되면 정해진 시각까지 아무도 새로 접속하지 않고, 시각이 되면 한 곳만 시도해 봄.
    성공하면 모두 다시 접속하고, 또 실패하면 대기 시간을 두 배로 늘림 (최대 10분).
    """

    def __init__(self):
        self._lock = Lock()
        self.failing = False
        self._retry_at = 0.0
        self._backoff = AUTH_RETRY_FIRST

    def may_try(self):
        """지금 새 RTSP 접속을 해도 되는지. 인증 실패 중이면 대기 시간이 지난 뒤 한 곳에만 True"""
        with self._lock:
            if not self.failing:
                return True
            now = time.time()
            if now < self._retry_at:
                return False
            # 이 시도의 결과가 나올 때까지 다른 곳은 기다리게 함
            self._retry_at = now + self._backoff
            return True

    def wait(self, stopped=lambda: False):
        while not stopped() and not self.may_try():
            time.sleep(1)

    def failed(self):
        with self._lock:
            if self.failing:
                self._backoff = min(self._backoff * 2, AUTH_RETRY_MAX)
            self.failing = True
            self._retry_at = time.time() + self._backoff

    def succeeded(self):
        with self._lock:
            self.failing = False
            self._backoff = AUTH_RETRY_FIRST

    def camera_restarted(self):
        """카메라가 재부팅 중이거나 네트워크에서 사라졌다 돌아옴: 잠금이 풀렸을 수 있어 기다리지 않고 바로 시도"""
        with self._lock:
            if self.failing:
                self._retry_at = 0.0
                self._backoff = AUTH_RETRY_FIRST


def diagnose(host, rtsp_url, auth=None):
    """끊긴 이유: 네트워크 응답 없음 / 연결 거부 / 계정 인증 실패 / 영상만 끊김

    포트가 응답하면 계정 확인을 위해 한 번 더 접속해 보는데, 이미 인증 실패 중이면(auth.failing)
    접속하지 않고 인증 실패로 봄 (잠긴 카메라에 시도를 더 쌓지 않으려고)
    """
    reason = probe_rtsp(host)
    if reason != STREAM_REASON:
        return reason
    if auth is not None and auth.failing:
        return AUTH_REASON
    if rtsp_auth_failed(rtsp_url):
        if auth is not None:
            auth.failed()
        return AUTH_REASON
    return reason


def needs_attention(reason):
    """녹화 쪽이 경고로 남길 이유인지. Wi-Fi 끊김은 영상 쪽(TapoCamera) 경고 하나로 충분해서 일반 기록으로.
    인증 실패는 경고: 잠긴 동안 이미 열려 있던 영상 연결은 계속 살아 있어서 영상 쪽이 경고를 못 남길 수 있음"""
    return reason != OFFLINE_REASON


class TapoCamera:
    """RTSP 영상은 전용 스레드로 계속 받아오고, PTZ는 ONVIF로 제어

    cam_id: 스레드 이름, 로그에 쓰는 카메라 id. name: 로그 문장에 쓰는 이름 (예: 안방)
    """

    def __init__(self, cam_id, name, ip, user, password, live_stream=STREAM, upside_down=False):
        self.cam_id = cam_id
        self.name = name
        self.ip = ip
        self.user = user
        self.password = password
        self.rtsp_url = self.stream_url(STREAM)            # 움직임 감지, 예비 MJPEG (디코딩하므로 저화질)
        self.record_url = self.stream_url(RECORD_STREAM)   # 녹화 (고화질)
        self.live_url = self.stream_url(live_stream)       # 실시간 보기 (디코딩 없이 그대로 전달)
        # 거꾸로 단 카메라: 화면은 Tapo 앱 설정으로 뒤집혀 오지만 모터 좌표는 그대로라
        # 화면 기준 "오른쪽"이 모터의 왼쪽, "위"가 모터의 아래가 됨
        self.ptz_sign = -1 if upside_down else 1

        self._frame = self._placeholder("Connecting to Tapo...")
        self._lock = Lock()
        self._ptz_lock = Lock()
        self._ptz = None
        self._token = None
        self.last_move = 0.0  # 마지막으로 PTZ를 움직인 시각 (움직임 감지에서 사용)
        self.last_offline = 0.0  # 마지막으로 카메라가 네트워크에서 응답하지 않은 시각
        self.auth = AuthGate()  # 계정 인증 실패 상태 (녹화, 실시간 보기와 함께 씀)
        self.stopped = False

    def stream_url(self, stream):
        return f"rtsp://{quote(self.user, safe='')}:{quote(self.password, safe='')}@{self.ip}:{RTSP_PORT}/{stream}"

    @staticmethod
    def _placeholder(text):
        frame = np.zeros((720, 1280, 3), np.uint8)
        cv2.putText(frame, text, (40, 360), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (255, 255, 255), 3)
        return frame

    @property
    def frame(self):
        with self._lock:
            return self._frame.copy()

    def start(self):
        self.stopped = False
        supervised_thread(f"tapo-camera:{self.cam_id}", self.get)
        supervised_thread(f"tapo-network:{self.cam_id}", self._watch_network)
        return self

    def _watch_network(self):
        """OpenCV는 연결이 끊긴 걸 한참 뒤에야 알아채서, 그때 확인하면 카메라 Wi-Fi가 이미 돌아와 있을 수 있음.
        그래서 2초마다 확인해서 마지막으로 응답이 없던 시각을 기억해둠"""
        while not self.stopped:
            reason = probe_rtsp(self.ip)
            if reason == OFFLINE_REASON:
                self.last_offline = time.time()
            if reason != STREAM_REASON:
                # 재부팅(연결 거부)이나 Wi-Fi 끊김: 돌아오면 인증 잠금이 풀렸을 수 있음
                # (계정 없이 포트만 확인하므로 이 감시 자체는 인증 실패를 늘리지 않음)
                self.auth.camera_restarted()
            time.sleep(WATCH_INTERVAL)

    def _disconnect_reason(self):
        if time.time() - self.last_offline < OFFLINE_RECENT:
            return OFFLINE_REASON
        return diagnose(self.ip, self.rtsp_url, self.auth)

    def get(self):
        disconnected_at = None
        while not self.stopped:
            self.auth.wait(lambda: self.stopped)
            cap = cv2.VideoCapture(self.rtsp_url)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            new_connection = True
            while not self.stopped:
                ok, new_frame = cap.read()
                if not ok:
                    break
                if new_connection:
                    # 새로 접속해서 받은 첫 프레임 = 계정 인증 통과 (잠긴 동안에도 이미 열려 있던 연결은
                    # 계속 프레임이 와서, 그건 인증이 풀렸다는 뜻이 아님)
                    new_connection = False
                    self.auth.succeeded()
                if disconnected_at is not None:
                    log.info(f"{self.name} 영상 다시 연결됨 ({time.time() - disconnected_at:.0f}초 끊김)")
                    disconnected_at = None
                with self._lock:
                    self._frame = new_frame
            cap.release()
            if not self.stopped:
                # 연결이 끊기면 안내 화면을 보여주고 재연결
                # 끊긴 순간에 이유와 함께 한 번 기록하고, 끊긴 동안 인증 실패로 바뀌면 그때 한 번 더 기록
                was_auth = self.auth.failing
                reason = self._disconnect_reason()
                if disconnected_at is None:
                    disconnected_at = time.time()
                    log.warning(f"{self.name} 영상 연결이 끊김: {reason}")
                elif reason == AUTH_REASON and not was_auth:
                    log.warning(f"{self.name} 영상 연결이 끊김: {reason}")
                if reason == AUTH_REASON and was_auth:
                    # 대기 뒤 다시 해본 접속도 거절됨: 대기 시간을 늘림
                    self.auth.failed()
                with self._lock:
                    self._frame = self._placeholder("Tapo disconnected. Reconnecting...")
                time.sleep(3)

    def stop(self):
        self.stopped = True

    def _get_ptz(self):
        if self._ptz is None:
            cam = connect_onvif(self.ip, self.user, self.password)
            self._token = cam.create_media_service().GetProfiles()[0].token
            self._ptz = cam.create_ptz_service()
        return self._ptz

    def _call_ptz(self, method, params):
        self.last_move = time.time()
        with self._ptz_lock:
            try:
                ptz = self._get_ptz()
                getattr(ptz, method)({"ProfileToken": self._token, **params})
            except Exception:
                # 다음 호출 때 ONVIF에 다시 연결
                self._ptz = None
                raise

    def move(self, direction, degrees):
        dx, dy = DIRECTIONS[direction]
        dx, dy = dx * self.ptz_sign, dy * self.ptz_sign
        self._call_ptz("RelativeMove", {
            "Translation": {"PanTilt": {
                "x": dx * degrees / PAN_DEG_PER_UNIT,
                "y": dy * degrees / TILT_DEG_PER_UNIT,
            }},
        })

    def center(self):
        self._call_ptz("AbsoluteMove", {"Position": {"PanTilt": {"x": 0.0, "y": 0.0}}})


class TapoLive:
    """Tapo 실시간 영상(H.264 그대로)과 소리: 보거나 듣는 사람이 있을 때만 stream2에 연결

    - video (H264Fanout): 카메라가 압축한 H.264 프레임을 다시 압축하지 않고 나눠 줌 (webrtc_video.py)
    - audio (AudioFanout): 8kHz G.711 소리를 48kHz로 바꿔 960샘플 조각으로 나눠 줌
    한 번의 RTSP 연결로 둘 다 받아서, 영상을 보면서 소리를 켜도 카메라 연결이 늘지 않음
    """

    def __init__(self, camera, sample_rate=48000, chunk_size=960):
        self.cam_id = camera.cam_id
        self.rtsp_url = camera.live_url
        self.auth = camera.auth
        self.sample_rate = sample_rate
        self.chunk_size = chunk_size
        self.video = H264Fanout(on_first_listener=self._ensure_running)
        self.audio = AudioFanout(on_first_listener=self._ensure_running)
        self._thread = None
        self._thread_lock = Lock()

    def _in_use(self):
        return self.video.has_listeners() or self.audio.has_listeners()

    def _ensure_running(self):
        with self._thread_lock:
            if self._thread is None:
                self._thread = supervised_thread(f"tapo-live:{self.cam_id}", self._run)

    def _run(self):
        while True:
            with self._thread_lock:
                if not self._in_use():
                    self._thread = None
                    return
            if not self.auth.may_try():
                # 계정 인증 실패 중: 잠긴 카메라에 시도를 쌓지 않도록 기다림
                time.sleep(1)
                continue
            try:
                container = av.open(self.rtsp_url, options={"rtsp_transport": "tcp"}, timeout=10)
            except Exception as e:
                # 인증 실패 기록은 실시간 영상(TapoCamera) 쪽이 남김. 여기서는 상태만 알림
                if is_auth_error(e):
                    self.auth.failed()
                time.sleep(3)
                continue
            self.auth.succeeded()
            try:
                self._relay(container)
            except Exception:
                # 연결이 끊기면 잠시 후 다시 연결
                time.sleep(3)
            finally:
                container.close()

    def _relay(self, container):
        video = container.streams.video[0]
        audio = container.streams.audio[0] if container.streams.audio else None
        # SPS/PPS(재생에 필요한 설정)가 키프레임 앞에 없으면 연결 정보(extradata)에서 붙여 줌
        extradata = bytes(video.codec_context.extradata or b"")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=self.sample_rate)
        buf = np.zeros(0, np.int16)
        streams = [video] + ([audio] if audio else [])
        for packet in container.demux(streams):
            if not self._in_use():
                return
            if packet.size == 0:
                continue
            if packet.stream is video:
                if self.video.has_listeners():
                    data = bytes(packet)
                    if packet.is_keyframe and extradata and not has_sps(data):
                        data = extradata + data
                    self.video.dispatch((data, packet.is_keyframe))
            elif self.audio.has_listeners():
                for frame in packet.decode():
                    for out in resampler.resample(frame):
                        buf = np.concatenate([buf, out.to_ndarray().reshape(-1)])
                while len(buf) >= self.chunk_size:
                    self.audio.dispatch(buf[:self.chunk_size].reshape(-1, 1).copy())
                    buf = buf[self.chunk_size:]
