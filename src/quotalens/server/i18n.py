"""The words of the page and of the alerts: English by default, Korean on request. The language is a cookie set from
the globe menu at the top right; nothing reads the browser's Accept-Language."""

from __future__ import annotations

LANGS = (("en", "English"), ("ko", "한국어"))
DEFAULT = "en"
COOKIE = "quotalens_lang"
COOKIE_AGE = 365 * 24 * 3600

KO = {
    "All times in {zone}": "모든 시각은 {zone} 기준",
    "Next read in {time}": "{time} 후 새로 읽음",
    "Sign out": "로그아웃",
    "Add account": "계정 추가",
    "Add an account": "계정 추가",
    "Add a {service} account": "{service} 계정 추가",
    "Sign out account": "계정 로그아웃",
    "Tag": "태그",
    "Add tag": "태그 추가",
    "Change the tag": "태그 바꾸기",
    "Development team": "개발팀",
    "Goes under the name of every account checked below, for everyone who opens the page. Empty takes the tag off.":
        "아래에서 고른 계정 이름 밑에 붙고, 페이지를 보는 모두에게 보여요. 비워 두면 태그가 없어져요.",
    "Save": "저장",
    "Service": "서비스",
    "Start": "시작",
    "Start again": "다시 시작",
    "Cancel": "취소",
    "Close": "닫기",
    "Confirm": "확인",
    "Getting the sign-in link…": "로그인 링크를 받는 중이에요…",
    "Checking the sign-in…": "로그인을 확인하는 중이에요…",
    "Signing the account out…": "계정을 로그아웃하는 중이에요…",
    "Open this page and sign in with the account to add.": "이 페이지를 열고 추가할 계정으로 로그인하세요.",
    "Open the sign-in page": "로그인 페이지 열기",
    "Enter this code there.": "거기에 이 코드를 입력하세요.",
    "Paste the code the browser shows afterwards.": "로그인한 뒤 브라우저에 나온 코드를 붙여 넣으세요.",
    "That was not the whole code. Copy all of it, the # in the middle too.":
        "코드가 다 복사되지 않았어요. 가운데 #까지 전부 복사해 주세요.",
    "This window closes by itself when the sign-in is done. Device code sign-in has to be turned on in the ChatGPT security settings first.":
        "로그인이 끝나면 이 창은 저절로 닫혀요. ChatGPT 보안 설정에서 기기 코드 로그인을 먼저 켜 둬야 해요.",
    "This deletes the sign-in kept here and takes the account, its tag and its graph off the page. The account itself stays as it is.":
        "여기 저장된 로그인을 지우고 이 페이지에서 계정과 태그, 그래프 기록을 빼요. 계정 자체는 그대로예요.",
    "The sign-in could not start. The watcher log has the reason.": "로그인을 시작하지 못했어요. 이유는 watcher 로그에 있어요.",
    "The service did not accept the sign-in. Start again to get a new link.":
        "서비스가 로그인을 받아 주지 않았어요. 다시 시작하면 새 링크가 나와요.",
    "The sign-in was not finished in time. Start again to get a new link.":
        "시간 안에 로그인이 끝나지 않았어요. 다시 시작하면 새 링크가 나와요.",
    "The service did not say which account signed in. Start again to get a new link.":
        "어느 계정으로 로그인했는지 서비스가 알려 주지 않았어요. 다시 시작하면 새 링크가 나와요.",
    "The account is signed in, but its limits did not reach the page. They come with the next read.":
        "로그인은 됐지만 한도 값이 아직 페이지에 오지 않았어요. 다음에 읽을 때 나와요.",
    "The watcher reads a fixed list of accounts (QUOTALENS_ACCOUNTS). Leave it empty to add or sign out accounts here.":
        "watcher가 정해진 계정 목록(QUOTALENS_ACCOUNTS)만 읽고 있어요. 여기서 계정을 추가하거나 로그아웃하려면 그 값을 비워 두세요.",
    "The account's files could not be changed. The watcher log has the reason.":
        "계정 파일을 바꾸지 못했어요. 이유는 watcher 로그에 있어요.",
    "The watcher does not answer. Check that it is running.": "watcher가 응답하지 않아요. 실행 중인지 확인해 주세요.",
    "Switch to light": "밝은 화면으로",
    "Switch to dark": "어두운 화면으로",
    "No reading has come in for {span}. Check that the watcher is running.":
        "{span} 동안 새로 읽은 값이 없어요. watcher가 실행 중인지 확인해 주세요.",
    "Accounts": "계정",
    "on this page": "이 페이지에 있는 계정",
    "Near a limit": "한도에 가까움",
    "a window at {near}% or more": "한 창이라도 {near}% 이상",
    "Last read failed": "마지막 읽기 실패",
    "the last good numbers stay": "마지막으로 읽은 값을 그대로 보여 줘요",
    "Sign-in ending": "로그인 만료 임박",
    "within 3 days": "3일 안",
    "Reset passes": "리셋권",
    "left across accounts": "모든 계정에 남은 수",
    "Weekly usage": "주간 사용량",
    "Weekly usage, last {range}": "지난 {range} 주간 사용량",
    "Time shown": "보여 줄 기간",
    "Accounts shown": "보여 줄 계정",
    "Order of the list": "목록 순서",
    "Larger graph": "그래프 크게 보기",
    "Back to the whole page": "원래 페이지로",
    "By name": "이름순",
    "By usage": "사용량순",
    "All": "전체",
    "24h": "24시간",
    "7d": "7일",
    "30d": "30일",
    "90d": "90일",
    "Nothing to draw yet. Every read adds a point.": "아직 그릴 값이 없어요. 읽을 때마다 점이 하나씩 쌓여요.",
    "These accounts have no reading in this time.": "이 기간에는 고른 계정을 읽은 값이 없어요.",
    "No readings yet": "아직 읽은 값이 없어요",
    "The watcher sends one reading per account every interval.": "watcher가 주기마다 계정별로 읽은 값을 보내요.",
    "If none comes in, check that the watcher is running and an account is signed in.":
        "계속 비어 있으면 watcher가 실행 중인지, 로그인한 계정이 있는지 확인해 주세요.",
    "No {service} accounts yet.": "아직 {service} 계정이 없어요.",
    "Account": "계정",
    "Limit windows": "한도 창",
    "Status": "상태",
    "No windows in this reading.": "이 읽기에는 창이 없어요.",
    "No limits read yet.": "아직 한도를 읽지 못했어요.",
    "{percent}% used": "{percent}% 사용",
    "used": "사용",
    "reset time unknown": "리셋 시각 모름",
    "reset at {time}, waiting for a new reading": "{time}에 리셋됨, 새 값을 기다리는 중",
    "resets in {span} · {time}": "{span} 뒤 리셋 · {time}",
    "{time} (resets in {span})": "{time} ({span} 뒤 리셋)",
    "last read failed": "마지막 읽기 실패",
    "sign-in ended": "로그인 만료됨",
    "sign-in ends in {span}": "{span} 뒤 로그인 만료",
    "near limit": "한도 임박",
    "over limit": "한도 초과",
    "limit reached": "한도 도달",
    "{count} reset passes": "리셋권 {count}개",
    "1 reset pass": "리셋권 1개",
    "no reset passes": "리셋권 없음",
    "the first runs out in {span}": "첫 리셋권이 {span} 뒤 끝나요",
    "read at {time}, ahead of this server's clock": "{time}에 읽음, 이 서버 시계보다 앞섬",
    "read {span} ago": "{span} 전에 읽음",
    "last tried {span} ago": "마지막 시도 {span} 전",
    "No readings coming in": "읽은 값이 안 들어옴",
    "Readings coming in again": "읽은 값이 다시 들어옴",
    "The watcher sends readings again.": "watcher가 읽은 값을 다시 보내고 있어요.",
    "Limit reached": "한도 도달",
    "Limit reset": "한도 리셋됨",
    "Sign-in ended": "로그인 만료됨",
    "Cannot be read": "읽지 못하는 계정",
    "Read again": "다시 읽히는 계정",
    "not read yet": "아직 못 읽음",
    "not read for {span}": "{span} 동안 못 읽음",
    "and {count} more": "그 밖에 {count}개",
    "Open the page": "페이지 열기",
    "Test message": "시험 메시지",
    "Alerts from quotalens come here.": "quotalens 알림이 여기로 와요.",
    "5-hour": "5시간",
    "Daily": "일간",
    "Weekly": "주간",
    "Monthly": "월간",
    "Primary": "기본",
    "Secondary": "보조",
}


def pick(code: str | None) -> str:
    """A language this page has, from a cookie value; the default for anything else."""
    return code if code in dict(LANGS) else DEFAULT


def tr(lang: str, text: str, **values: object) -> str:
    """`text` in `lang`, with its {names} filled in. Text without a translation stays English."""
    words = KO.get(text, text) if lang == "ko" else text
    return words.format(**values) if values else words
