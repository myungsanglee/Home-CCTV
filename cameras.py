"""카메라 목록: .env 설정을 읽어 카메라 id, 화면에 보일 이름, 접속 정보를 만든다

카메라 id는 주소(?cam=), 녹화 폴더(/mnt/cctv/recordings/<id>/), 로그에 쓰이고,
이름은 화면 탭과 로그 문장에만 쓰인다. 그래서 이름을 바꿔도 녹화 기록은 그대로 이어진다.

.env 예 (Tapo는 몇 대든 TAPO_CAMERAS에 이어 적고, id마다 접속 정보를 둠):
    PI_CAMERA_NAME=거실
    TAPO_CAMERAS=tapo:안방,tapo2:서재
    TAPO_IP=...   TAPO_USER=...   TAPO_PASSWORD=...     # id "tapo"  -> 접두어 TAPO_
    TAPO2_IP=...  TAPO2_USER=...  TAPO2_PASSWORD=...    # id "tapo2" -> 접두어 TAPO2_
    TAPO2_LIVE_STREAM=stream1                           # (선택) 실시간 보기 화질, 기본 stream2
    TAPO2_UPSIDE_DOWN=1                                 # (선택) 카메라를 거꾸로 달았으면 방향 버튼을 반대로
"""
import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger("cctv")

PI_ID = "pi"
# 주소와 폴더 이름에 그대로 쓰이므로 영문 소문자로 시작하고 소문자·숫자·_ 만 허용
CAMERA_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,19}$")
# Tapo RTSP 스트림: stream1 = 고화질(녹화용), stream2 = 저화질. 실시간 보기 기본은 stream2
# (C210은 stream2가 1280x720이지만 TC72는 640x360이라, 카메라마다 고를 수 있게 함)
LIVE_STREAMS = ("stream1", "stream2")
DEFAULT_LIVE_STREAM = "stream2"
TRUE_VALUES = ("1", "true", "yes", "on")


@dataclass(frozen=True)
class TapoConfig:
    id: str
    name: str
    ip: str
    user: str
    password: str = field(repr=False)  # 로그나 오류 메시지에 찍히지 않게
    live_stream: str = DEFAULT_LIVE_STREAM  # 실시간 보기(WebRTC)에 쓸 스트림
    upside_down: bool = False  # 천장 등에 거꾸로 달아 Tapo 앱에서 화면을 뒤집었음 → 팬틸트 방향도 뒤집음


@dataclass
class Camera:
    """실행 중인 카메라 하나. 웹 라우트는 이 객체만 보고 카메라 종류와 상관없이 동작함"""
    id: str
    name: str
    frames: object        # .frame 으로 최신 프레임을 줌 (picam.VideoGet, tapo.TapoCamera): 움직임 감지, 예비 MJPEG
    mjpeg: object         # mjpeg.MjpegStream (예비 실시간 영상)
    live_video: object    # webrtc_video.H264Fanout (실시간 영상)
    live_audio: object    # audio.AudioFanout (실시간 소리)
    ptz: object = None    # tapo.TapoCamera (ONVIF 팬틸트). None이면 Pi 서보


def pi_camera_name(env):
    return env.get("PI_CAMERA_NAME") or "Pi 카메라"


def tapo_configs(env):
    """TAPO_CAMERAS="id:이름,id:이름" 순서대로 Tapo 설정 목록. 접속 정보가 빠진 카메라는 건너뜀"""
    spec = env.get("TAPO_CAMERAS")
    if spec is None:
        # 예전 설정(TAPO_IP 하나만 있음): 카메라 1대, id "tapo"
        spec = "tapo:Tapo" if env.get("TAPO_IP") else ""
    configs = []
    used = {PI_ID}
    for item in spec.split(","):
        if not item.strip():
            continue
        cam_id, _, name = item.partition(":")
        cam_id, name = cam_id.strip(), name.strip() or cam_id.strip()
        if not CAMERA_ID_RE.match(cam_id) or cam_id in used:
            log.warning(f"TAPO_CAMERAS의 카메라 id '{cam_id}'가 잘못됐거나 겹쳐서 건너뜀 "
                        "(영문 소문자로 시작, 소문자·숫자·_ 만, 'pi'는 쓸 수 없음)")
            continue
        prefix = cam_id.upper() + "_"
        ip, user, password = (env.get(prefix + key) or "" for key in ("IP", "USER", "PASSWORD"))
        if not (ip and user and password):
            # 카메라를 아직 설치하지 않았을 때도 있어서 경고가 아니라 일반 기록
            log.info(f"Tapo {name}({cam_id}): .env에 {prefix}IP, {prefix}USER, {prefix}PASSWORD가 없어서 건너뜀")
            continue
        live_stream = env.get(prefix + "LIVE_STREAM") or DEFAULT_LIVE_STREAM
        if live_stream not in LIVE_STREAMS:
            log.warning(f"Tapo {name}({cam_id}): {prefix}LIVE_STREAM은 stream1 또는 stream2만 가능, {DEFAULT_LIVE_STREAM} 사용")
            live_stream = DEFAULT_LIVE_STREAM
        upside_down = (env.get(prefix + "UPSIDE_DOWN") or "").strip().lower() in TRUE_VALUES
        used.add(cam_id)
        configs.append(TapoConfig(cam_id, name, ip, user, password, live_stream, upside_down))
    return configs
