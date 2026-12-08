# CHZZK Auto Archive 개발 계획

## 기술 검토

| 자료 | 적용 및 제한 |
|---|---|
| Hitomi Downloader | 작업 목록 중심의 GUI를 참고한다. 이 환경에서 GitHub 접근이 차단되어 소스와 라이선스는 확인하지 못했다. |
| Chzzk-Rekoda (MIT) | README에서 Streamlink·FFmpeg, 인증된 브라우저 로그인, 트레이, 재연결 설계를 확인했다. |
| chzzk-live-recorder (MIT) | README에서 쿠키 기반 세션과 방송 재감지 방식을 확인했다. |
| Streamlink (BSD-2-Clause) | 상류 CHZZK 플러그인 소스에서 live-detail 경로와 성인 방송의 재생 정보 확인 방식을 확인했다. 쿠키가 적용된 같은 서비스를 사용한다. 별도 플러그인 저장소는 GitHub API에서 404를 반환했다. |
| FFmpeg / FFprobe | 스트림 복사, TS 복구, MP4 병합과 분할에 사용한다. FFmpeg의 LGPL/GPL 조건은 빌드 옵션에 따라 달라지므로 사용자 설치본을 사용한다. |
| 치지직 공식 API | 공식 공개 라이브 목록만으로 개별 채널의 비공개 시청 권한 및 전체 방송 상태를 판정하기 어렵다. Streamlink 상류 구현이 사용하는 서비스 조회 경로를 어댑터에 격리한다. 스키마 변경과 호출 제한을 고려한다. |
| Google 공식 문서 | 설치형 OAuth, videos.insert, 재개 세션의 308 및 Range, 업로드 후 videos.list 처리 확인을 사용한다. API 프로젝트 감사 여부와 일일 쿼터는 실제 계정에서 확인해야 한다. 연령 제한 직접 설정은 YouTube Studio 검토로 남긴다. |

참고 프로젝트 코드는 복사하지 않는다.

## 순서

1. 상태 어댑터와 네이버 자격 증명 저장을 구현하고 정상·종료·인증·네트워크 응답을 분리한다.
2. Streamlink와 FFmpeg로 TS를 저장하고 방송별 재연결을 검증한다.
3. FFprobe 기반 변환·분할을 구현하고 생성 영상으로 검증한다.
4. YouTube OAuth, 재개 세션, 처리 확인을 구현한다.
5. SQLite에 방송·파일·업로드 이력을 기록하고 재시작을 복구한다.
6. 한국어 PySide6 GUI 및 Windows 빌드 스크립트를 연결한다.
7. 자동화 검사 후 Windows, 권한 있는 성인 계정과 비공개 업로드, 장시간 운영을 검증한다.

archive/에는 서비스, 작업 및 GUI 모듈을 배치하고 tests/에는 회귀 검사를 배치한다.
