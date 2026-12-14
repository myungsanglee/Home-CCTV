# cameras.py — 카메라 목록과 설정

## 역할

어떤 카메라가 몇 대 있는지를 `.env` 설정에서 읽어, 나머지 코드가 **카메라 id 하나로** 모든 카메라를 똑같이 다루게 한다.

- Pi 카메라 1대 + Tapo 카메라 여러 대 (Tapo는 설정 줄만 늘리면 추가됨)
- 카메라마다 **id**(주소·폴더·로그용)와 **이름**(화면 표시용)을 따로 둔다
- 지금 구성: 거실(`pi`, Pi 카메라), 안방(`tapo`, Tapo C210), 서재(`tapo2`, Tapo TC72)

## 왜 만들었나

처음에는 Tapo가 1대라고 가정하고 코드 곳곳에 `"tapo"`가 박혀 있었다: `.env` 키(`TAPO_IP`), 웹 주소(`/video_feed/tapo`, `?cam=tapo`), 녹화 폴더 목록(`CAMERAS = ("pi", "tapo")`), 화면 탭 두 개, 움직임 기록 정리 목록. 카메라를 한 대 더 사면서, 앞으로 또 늘 수 있게 "카메라 목록"을 한곳에서 만들고 나머지는 그 목록을 따르게 바꿨다.

## 코드 구조

| 이름 | 하는 일 |
|---|---|
| `PI_ID` | Pi 카메라 id `"pi"` (녹화 폴더 `recordings/pi/`) |
| `CAMERA_ID_RE` | 카메라 id 규칙: 영문 소문자로 시작, 소문자·숫자·`_`, 20자 이내 |
| `TapoConfig` | Tapo 1대의 설정 (id, 이름, IP, 계정). 비밀번호는 `repr`에서 빠져 로그에 찍히지 않음 |
| `Camera` | 실행 중인 카메라 1대. 웹 라우트가 이것만 보고 동작 (아래) |
| `pi_camera_name(env)` | Pi 카메라 이름 (`PI_CAMERA_NAME`, 없으면 "Pi 카메라") |
| `tapo_configs(env)` | `TAPO_CAMERAS`를 읽어 Tapo 설정 목록을 만듦 |

`Camera`가 가진 것:

| 필드 | 내용 | Pi 카메라 | Tapo |
|---|---|---|---|
| `frames` | 최신 프레임 (움직임 감지, 예비 MJPEG) | `picam.VideoGet` | `tapo.TapoCamera` |
| `mjpeg` | 예비 실시간 영상 | `MjpegStream` | `MjpegStream` |
| `live_video` | 실시간 영상 (H.264 나눠 주기) | 녹화 인코더 출력 | `TapoLive.video` |
| `live_audio` | 실시간 소리 | USB 마이크 | `TapoLive.audio` |
| `ptz` | 방향 버튼 | 없음 (Pi 서보) | `TapoCamera` (ONVIF) |

`app.py`는 이 객체들을 `cameras = {id: Camera}`에 화면 탭 순서대로 넣는다. 라우트(`/offer`, `/video_feed/<id>`, `/servo/<방향>?cam=<id>`, `/recordings/list?cam=<id>`)는 id로 카메라를 찾고, 종류에 따라 갈라지는 곳은 방향 버튼(`ptz`가 있으면 ONVIF, 없으면 Pi 서보) 하나뿐이다.

## 설정 방법 (`.env`)

```
PI_CAMERA_NAME=거실
TAPO_CAMERAS=tapo:안방,tapo2:서재       # "id:이름"을 쉼표로, 적은 순서가 탭 순서

TAPO_IP=...    TAPO_USER=...    TAPO_PASSWORD=...     # id "tapo"  → 접두어 TAPO_
TAPO2_IP=...   TAPO2_USER=...   TAPO2_PASSWORD=...    # id "tapo2" → 접두어 TAPO2_
TAPO2_LIVE_STREAM=stream1                             # (선택) 실시간 보기 화질, 기본 stream2
```

- 접속 정보의 접두어는 **id를 대문자로 바꾼 것 + `_`** 이다. 카메라마다 계정이 달라도 된다.
- `<ID>_LIVE_STREAM`: 실시간 보기(WebRTC)에 쓸 스트림. 기본 `stream2`(저화질). 녹화는 항상 `stream1`(고화질), 움직임 감지와 예비 MJPEG는 디코딩 부담 때문에 항상 `stream2`.

| 모델 | stream1 (녹화) | stream2 | 실시간 보기 설정 |
|---|---|---|---|
| C210 (안방) | 2304x1296, 약 1.1Mbps | 1280x720 | 기본(stream2) |
| TC72 (서재) | 2560x1440, 약 1.9Mbps | **640x360** | `stream1` (stream2가 너무 작아서) |

두 모델 모두 H.264 High, B 프레임 없음, 키프레임 2초마다, 소리 G.711(확인 방법: `docs/webrtc_video.md` 7번).
- **카메라 추가**: Tapo 앱에서 카메라 계정을 만들고, 공유기에서 IP를 고정하고, `TAPO_CAMERAS`에 `,tapo3:이름`을 붙이고 `TAPO3_IP/USER/PASSWORD`를 넣은 뒤 서비스를 다시 시작한다. 코드는 바꾸지 않는다.
- **이름 바꾸기**: `TAPO_CAMERAS`의 이름만 바꾼다. id가 그대로라 녹화 기록이 이어진다.
- **id는 바꾸지 않는다**: id가 녹화 폴더 이름이라, 바꾸면 예전 녹화가 화면 목록에서 사라진다 (파일은 보관 기간이 지나면 지워짐).
- 접속 정보가 비어 있는 카메라는 건너뛰고 일반 기록만 남긴다. 카메라를 아직 설치하지 않았을 때 오류 목록이 쌓이지 않게 하려는 것이다.
- id가 규칙에 안 맞거나 겹치거나 `pi`면 경고를 남기고 건너뛴다.
- 예전 설정(`TAPO_CAMERAS` 없이 `TAPO_IP`만)도 그대로 동작한다: id `tapo`, 이름 "Tapo" 1대.

## id와 이름을 나눈 이유

| | id | 이름 |
|---|---|---|
| 예 | `tapo2` | 서재 |
| 쓰이는 곳 | 웹 주소, 녹화 폴더, 움직임 기록 폴더, 로그 출처(`tapo-camera:tapo2`), 브라우저에 기억한 탭 | 화면 탭, 로그 문장("서재 영상 연결이 끊김"), 오류 목록 |
| 바꾸면 | 예전 녹화와 연결이 끊김 | 화면 표시만 바뀜 |
| 규칙 | 영문 소문자·숫자·`_` (주소·경로에 안전) | 자유 (한글 가능) |

기존 Tapo의 id를 `tapo` 그대로 둬서, 이름을 "Tapo" → "안방"으로 바꿔도 지난 3일 녹화가 그대로 이어졌다.

## 카메라 수와 상관없이 동작하게 바꾼 곳

| 위치 | 예전 | 지금 |
|---|---|---|
| `app.py` | 전역 변수 `tapo`, `tapo_live`, `tapo_stream` | `cameras` 목록 |
| 웹 주소 | `/video_feed`, `/video_feed/tapo`, `/servo/center` 등 방향마다 라우트 | `/video_feed/<id>`, `/servo/<방향>` |
| `recorder.py` | `CAMERAS = ("pi", "tapo")` | 녹화 정리는 실제로 있는 카메라 폴더 기준(`recorded_cameras()`), 파일 요청은 id 규칙과 카메라 목록으로 검사 |
| `motion.py` | 기록 정리 목록 `("pi", "tapo")` | `recorded_cameras()` |
| `tapo.py`, `recorder.py` | 스레드 이름 `tapo-camera`, 로그 "Tapo 영상…" | `tapo-camera:<id>`, "<이름> 영상…" |
| 화면 탭 | 두 개 고정 | 서버가 준 목록으로 만듦. 기억한 탭이 없어졌으면 첫 카메라 |
| 오류 목록 | 출처 이름표 고정 | `tapo-camera:tapo2` → "Tapo 영상 (서재)" |

녹화 정리를 설정 목록이 아니라 **실제 폴더** 기준으로 한 이유: 카메라를 설정에서 빼도 그 카메라의 옛 녹화가 보관 기간(3일)이 지나면 지워지게 하려는 것이다.

## 시험

서재 카메라가 아직 없어서, `tapo2`를 잠깐 안방 카메라에 연결해 Tapo 2대처럼 돌려봤다.

| 시험 | 결과 |
|---|---|
| 설정 읽기 | `tapo:안방,tapo2:서재` → 접속 정보 없는 서재는 건너뜀. 예전 설정은 `tapo` 1대. 잘못된 id(`Bad`, `pi`)는 경고 후 건너뜀. 비밀번호는 `repr`에 안 나옴 |
| 화면 | 실시간·녹화 페이지 탭이 거실, 안방, 서재로 나옴 |
| 녹화 | `pi`, `tapo`, `tapo2` 세 폴더에 동시에 녹화 |
| 잘못된 요청 | 없는 카메라 id, `../x`, 없는 방향 → 404 |
| 방향 버튼 | Pi 서보와 안방 PTZ를 오른쪽 5° → 왼쪽 5°, 원래 위치로 돌아옴 |
| 인증 실패 | 서재에 없는 아이디를 넣었을 때 경고 1건("카메라 계정 인증 실패"). 단, 3분에 8번 실패로 같은 카메라(안방)의 RTSP가 잠겨 안방 녹화가 5분 멈춤 → 카메라당 시도를 한 곳으로 모으는 `AuthGate`로 바꾸고, 이후 시험은 가짜 카메라로만 함 (`docs/tapo.md` 2-2) |

같은 카메라에 2대분을 걸었더니 C210이 5번째 연결부터 거절했다(`Operation not permitted`). 실제로는 카메라마다 별도 기기라 상관없다. 카메라 1대가 쓰는 연결은 평소 2개(움직임 감지용 영상, 녹화), 실시간으로 볼 때 3개다.

## 한계

- 카메라 종류는 Pi 카메라 1대와 Tapo(RTSP + ONVIF)만 지원한다. 다른 제조사 카메라는 RTSP 주소 형식과 PTZ 방식이 달라 클래스가 더 필요하다.
- PTZ 각도 변환은 C210 사양(좌우 360°, 상하 114°)을 모든 Tapo에 똑같이 쓴다. TC72도 10° 명령에 좌표가 좌우 0.055, 상하 0.175 바뀌어 같은 값이 맞았다 (화면에서 실제 방향은 사용자 확인 필요).
- 카메라가 늘면 녹화 공간이 그만큼 더 든다 (Tapo 고화질 1대 약 10GB/일). 공간이 모자라면 `RecordingCleaner`가 3일이 안 됐어도 가장 오래된 것부터 지운다.
