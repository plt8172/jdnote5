# JD노트 실행 절차 (예약 작업·수동 실행 공통)

한 번 실행할 때 공고 1~2건을 캐러셀로 만들어 Slack 승인 요청까지 보낸다.
Claude는 공고 선별과 한국어 풀이만 맡고, 나머지는 스크립트가 한다.

1. 준비: `pip install -r requirements.txt` (playwright==1.56.0, 세션에 Chromium 있음)
2. 수집: `python3 scripts/fetch_jobs.py` → `candidates.json` (커밋하지 않음)
   - 10개 회사(Lam, AMAT, ASML, Infineon, Synopsys, NVIDIA, Cadence, Micron, Qualcomm, Apple)를 동시에 읽는다.
     NVIDIA·Cadence(Workday)가 요청을 천천히 받아서 5~8분 걸린다. Bash timeout을 600000ms로 주고 끝날 때까지 기다린다.
   - 한 회사가 실패해도 나머지 결과는 나온다. 실패한 회사는 Slack 보고에 적는다.
3. 선별 (Claude): `engineering: true`인 새 공고 중에서
   - 신입·주니어가 지원할 수 있는 공고, 최근 게시일, 회사가 겹치지 않게 1~2건 고른다.
   - 재무·물류·HR·코디네이터 같은 비엔지니어 직무는 고르지 않는다.
4. 작성 (Claude): `posts/<오늘 KST 날짜>/<공고 id>/post.json`. 필드는 `scripts/render.py` 맨 위 설명.
   - 원문에 있는 내용만 쓴다. 마감일이 원문에 없으면 `deadline: null` (표지에 "상시"로 나온다). 추측해서 채우지 않는다.
   - 쉬운 한국어로 풀어 쓴다: 장비·공정 용어는 처음 나올 때 한국어(영어) 형태로.
   - 항목은 장마다 3~5개. 넘치면 render.py가 종료 코드 2로 알려 주니 문구를 줄인다.
   - caption 끝에 "원문 공고를 한국어로 정리한 내용" 안내와 해시태그(10개 이하).
   - 담당자 이름 같은 개인 정보는 넣지 않는다.
5. 렌더: `python3 scripts/render.py posts/<날짜>/<id>/post.json` → 1.jpg… 이미지를 열어 직접 확인한다.
6. 기록: `python3 scripts/mark_seen.py posts/<날짜>/<id>/post.json`
7. 커밋·푸시: `posts/`, `state/` 를 main에 푸시한다 (raw URL이 공개돼야 다음 단계가 된다).
8. Slack: `python3 scripts/slack_post.py posts/<날짜>/<id>/post.json` (JDNOTE_SLACK_BOT_TOKEN 필요. Semifeed용 SLACK_BOT_TOKEN은 쓰지 않는다)
   - 자동 게시(`config/jdnote.json`의 `auto_publish: true`)이면 메시지는 "잠시 뒤 자동 게시" 안내와 [지금 게시][반려]로 가고,
     보낸 공고가 `state/autopost.json`(자동 게시 대기열)에 적힌다.
9. 대기열 푸시: `git add state/autopost.json && git commit -m "autopost: <날짜>" && git push origin main`.
   거절되면 `git pull --rebase origin main` 후 한 번 더. 그래도 실패하면 보고한다 (Slack의 [지금 게시]로 올릴 수 있다).
10. Worker가 5분마다 대기열을 읽어, 들어간 지 10분(`auto_publish_delay_minutes`)이 지난 공고를 하나씩 캐러셀로 게시하고
    Slack 메시지에 결과를 적는다. 이 작업은 Instagram API를 직접 부르지 않고 Slack 버튼도 누르지 않는다. 여기서 끝난다.
