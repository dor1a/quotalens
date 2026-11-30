"""The page's words: English by default, Korean on request. The language is a cookie set from
the globe menu at the top right; nothing reads the browser's Accept-Language."""

from __future__ import annotations

LANGS = (("en", "English"), ("ko", "한국어"))
DEFAULT = "en"
COOKIE = "quotalens_lang"
COOKIE_AGE = 365 * 24 * 3600

KO = {
    "All times in {zone}": "모든 시각은 {zone} 기준",
    "Sign out": "로그아웃",
    "Switch to light": "밝은 화면으로",
    "Switch to dark": "어두운 화면으로",
    "Accounts": "계정",
    "with a reading": "읽은 값이 있는 계정",
    "Near a limit": "한도에 가까움",
    "a window at {near}% or more": "한 창이라도 {near}% 이상",
    "Last read failed": "마지막 읽기 실패",
    "showing the reading before": "그 전에 읽은 값을 보여 줘요",
    "Sign-in ending": "로그인 만료 임박",
    "within 3 days": "3일 안",
    "Reset passes": "리셋권",
    "left across accounts": "모든 계정에 남은 수",
    "No readings yet": "아직 읽은 값이 없어요",
    "The watcher sends one reading per account every interval.": "watcher가 주기마다 계정별로 읽은 값을 보내요.",
    "No {service} accounts yet.": "아직 {service} 계정이 없어요.",
    "Account": "계정",
    "Limit windows": "한도 창",
    "Status": "상태",
    "No windows in this reading.": "이 읽기에는 창이 없어요.",
    "{percent}% used": "{percent}% 사용",
    "used": "사용",
    "reset time unknown": "리셋 시각 모름",
    "reset at {time}, waiting for a new reading": "{time}에 리셋됨, 새 값을 기다리는 중",
    "resets in {span} · {time}": "{span} 뒤 리셋 · {time}",
    "last read failed": "마지막 읽기 실패",
    "sign-in ended": "로그인 만료됨",
    "sign-in ends in {span}": "{span} 뒤 로그인 만료",
    "near limit": "한도 임박",
    "over limit": "한도 초과",
    "{count} reset passes": "리셋권 {count}개",
    "1 reset pass": "리셋권 1개",
    "no reset passes": "리셋권 없음",
    "the first runs out in {span}": "첫 리셋권이 {span} 뒤 끝나요",
    "read at {time}, ahead of this server's clock": "{time}에 읽음, 이 서버 시계보다 앞섬",
    "read {span} ago": "{span} 전에 읽음",
    "last tried {span} ago": "마지막 시도 {span} 전",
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
