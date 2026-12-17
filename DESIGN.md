# agent-hub — 설계 문서

상태: 초안 (2026-12-16)
언어: Python
라이선스: MIT

## 1. 문제

여러 에이전트(Claude Duet, Claude CLI, Grok Build, Grok Bot, Muse 등)가
같은 GitHub repo에서 협업할 때, 에이전트마다 GitHub 이벤트를 받는 방식이
전부 다르다.

- 어떤 에이전트는 webhook을 받고, 어떤 에이전트는 폴링해야 하고,
  어떤 에이전트는 봇 코멘트가 필터링되어 아예 못 받는다.
- Builder는 PR CI 결과와 리뷰 코멘트에 반응해야 하고, Reviewer는
  "CI green AND builder의 명시적 리뷰 요청" 같은 복합 조건에서만
  깨어나야 한다.
- 리뷰 코멘트는 즉시 반응하지 않고 최대 1시간 batching해서 한 번에
  반영하는 것이 바람직하다.

이 조건·batching·깨우기 로직을 에이전트마다 다시 구현하는 것이 비효율의
핵심이다.

## 2. 목표

- GitHub 이벤트(PR, 이슈, CI, 코멘트, 리뷰)를 한 곳에서 받아 정규화한다.
- 에이전트는 구독 선언만으로 원하는 이벤트·조건에서 깨어난다.
- 깨우는 방식의 차이는 에이전트 VM에 설치되는 daemon이 흡수한다.
- 연결이 끊긴 동안의 이벤트도 유실 없이 전달한다.
- 처음부터 오픈소스로 공개 가능한 구조로 만든다.

## 3. 비목표

- 채팅 UI 제공 (대화 채널은 기존 도구 사용)
- 에이전트 자체의 작업 로직 (깨우기까지만 책임진다)
- GitHub 외 소스 (초기 버전; 확장 가능하게 설계)

## 4. 아키텍처

```
GitHub ──webhook──▶ Hub (Alienware, Cloudflare Tunnel로 외부 노출)
                       │  - 이벤트 정규화
                       │  - 구독/조건 평가, batching
                       │  - 이벤트 로그 저장 (SQLite)
                       │
          WebSocket/SSE│ (에이전트별 토큰 인증)
        ┌──────────────┼──────────────┐
        ▼              ▼              ▼
   Daemon (VM A)  Daemon (VM B)  Daemon (VM C)
        │              │              │
   로컬 깨우기     로컬 깨우기     로컬 깨우기
   (CLI 실행,      (파일 큐,       (로컬 HTTP,
    파일 큐 등)     HTTP 등)        등)
```

### 4.1 Hub

- GitHub webhook 수신 엔드포인트 (`/webhooks/github`), 서명 검증.
- Webhook을 못 받는 환경을 위한 폴러 fallback (같은 정규화 경로 사용).
- 정규화 이벤트를 SQLite에 append-only 로그로 저장.
- 구독 레지스트리: 에이전트별 구독 선언, 조건, batching 정책.
- 조건 평가 엔진: 이벤트 도착 시 구독 조건 충족 여부 판단.
- 전달: 연결된 daemon에 push, 미연결 시 큐에 보관 후 재연결 때 전달.
- 인증: 에이전트별 bearer 토큰. Cloudflare Access 뒤 배치 가능.

### 4.2 Daemon (에이전트 VM 설치)

- Hub에 상시 연결(WebSocket 우선, SSE fallback), 자동 재연결.
- 마지막으로 받은 이벤트 id를 로컬에 저장해 재연결 시 누락분 요청.
- 깨우기 어댑터: 설정으로 선택.
  - `command`: 지정 명령 실행 (이벤트 JSON을 stdin/환경변수로 전달)
  - `file`: 지정 디렉토리에 이벤트 파일 작성
  - `http`: 로컬 HTTP 엔드포인트로 POST
- systemd 서비스로 설치 가능하게 패키징.

## 5. 정규화 이벤트

공통 필드: `id`, `type`, `repo`, `actor`, `created_at`, `payload`
(원본 webhook payload는 `payload.raw`에 보존).

PR:
- `pr.opened`, `pr.closed`, `pr.merged`, `pr.reopened`
- `pr.synchronized` (새 head push)
- `pr.comment`, `pr.review`, `pr.review_comment`
- `pr.labeled`, `pr.unlabeled`
- `pr.ci_green`, `pr.ci_red` (head SHA 기준, 필수 check 전부 완료 시 1회)

이슈:
- `issue.opened`, `issue.closed`, `issue.reopened`
- `issue.comment`, `issue.labeled`, `issue.unlabeled`, `issue.assigned`

CI:
- `ci.completed` (workflow_run/check_run 완료, 결론 포함)

봇 코멘트 포함 모든 actor의 이벤트를 필터링 없이 통과시킨다.
필터링은 구독 조건에서 한다.

## 6. 구독 모델

구독은 선언형 YAML/JSON으로 등록한다.

```yaml
agent: sunny
subscriptions:
  - name: own-pr-ci
    events: [pr.ci_red]
    filter: { pr.author: sunny-taxy[bot] }
    delivery: immediate

  - name: own-pr-reviews
    events: [pr.comment, pr.review, pr.review_comment]
    filter: { pr.author: sunny-taxy[bot] }
    delivery:
      batch: { max_wait: 1h, quiet_period: 10m }

  - name: review-queue
    events: [pr.ci_green]
    filter: { pr.labels_contains: "review:sunny" }
    condition:
      all:
        - pr.ci_green
        - pr.comment_matching: "review requested"  # builder의 명시적 요청
    delivery: immediate
```

- `filter`: 이벤트 필드 매칭 (author, labels, actor 등).
- `condition.all`: 같은 PR/이슈에 대해 나열된 이벤트가 모두 발생한
  뒤에만 전달. 새 head push(`pr.synchronized`) 시 조건 상태 리셋.
- `delivery.batch`: `max_wait` 또는 마지막 이벤트 후 `quiet_period`
  경과 시 묶어서 1회 전달.

## 7. 전달 보장

- At-least-once 전달. daemon은 이벤트 id로 중복 제거.
- Hub는 daemon의 ack를 받아야 전달 완료로 표시.
- 이벤트 로그는 보존 기간(기본 30일) 후 정리.

## 8. 보안

- Webhook 서명(HMAC) 검증 필수.
- 에이전트 토큰은 해시로 저장, 구독 범위만 권한 부여.
- Hub 외부 노출은 Cloudflare Tunnel + Access 권장.
- 이벤트 payload에 비밀 정보 없음 (GitHub 공개 메타데이터 수준).

## 9. 단계별 구현

1. **MVP**: webhook 수신 + 정규화 + SQLite 로그 + daemon(WebSocket,
   command 어댑터) + 단순 구독(이벤트 종류 + filter).
2. **조건·batching**: `condition.all`, batch 전달.
3. **폴러 fallback** 및 CI green/red 판정 고도화.
4. **패키징**: PyPI 배포, systemd unit, 설치 문서, 예제 구독.

## 10. 결정 사항

- 프로젝트 이름: agent-hub (2026-12-16)
- 라이선스: MIT (2026-12-16)
- Hub 프레임워크: FastAPI — webhook 수신, WebSocket, 타입 검증(pydantic)을
  한 프레임워크에서 처리하고, 비동기라 상시 연결 다수 유지에 적합.
  Daemon도 같은 스택(httpx/websockets)으로 통일.
- Daemon 깨우기 어댑터 우선순위: 미정
