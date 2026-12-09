"""The windows over the page for adding an account, tagging accounts and signing one out. Plain forms and links:
window.js only loads a window again when its job has moved on."""

from __future__ import annotations

from html import escape
from urllib.parse import urlencode

from ..jobs import FAILED, OPEN, REASONS, SIGN_OUT
from ..reading import SERVICES
from ..store import MAX_TAG, Key
from .board import CHECKING, Job
from .i18n import tr
from .tags import colors

SERVICE_NAMES = {"claude": "Claude", "codex": "Codex"}


def address(path: str, view: str = "", **fields: str) -> str:
    """A path with these fields and the graph's `view` (graph.py), which the page keeps that way."""
    query = "&".join(part for part in (urlencode(fields), view) if part)
    return f"{path}?{query}" if query else path


def _window(title: str, body: str, mark: str = "") -> str:
    """One window. With a job's mark, window.js loads it again when that has changed."""
    watch = f' data-job-mark="{escape(mark)}"' if mark else ""
    script = '<script src="/static/window.js"></script>' if mark else ""
    return (f'<div class="scrim"><section class="window" role="dialog" aria-modal="true" aria-labelledby="window-title"'
            f'{watch}><h2 id="window-title">{escape(title)}</h2>{body}</section></div>{script}')


def _form(action: str, token: str, body: str) -> str:
    return (f'<form method="post" action="{escape(action)}"><input type="hidden" name="token" value="{escape(token)}">'
            f'{body}</form>')


def _job(job: Job) -> str:
    return f'<input type="hidden" name="job" value="{escape(job.id)}">'


def _close(job: Job, token: str, lang: str, text: str, view: str) -> str:
    return _form(address("/accounts/close", view), token,
                 f'{_job(job)}<button type="submit" class="button">{escape(tr(lang, text))}</button>')


def add(token: str, lang: str, view: str = "") -> str:
    """Pick a service and start. The account's name comes from its email once it is signed in."""
    choices = "".join(
        f'<label class="choice"><input type="radio" name="service" value="{s}"{" checked autofocus" if i == 0 else ""}>'
        f'<span>{escape(SERVICE_NAMES[s])}</span></label>' for i, s in enumerate(SERVICES))
    body = (f'<fieldset class="choices"><legend>{escape(tr(lang, "Service"))}</legend>{choices}</fieldset>'
            f'<div class="window-foot"><a class="button" href="{escape(address("/", view))}">{escape(tr(lang, "Cancel"))}</a>'
            f'<button type="submit" class="button button-main">{escape(tr(lang, "Start"))}</button></div>')
    return _window(tr(lang, "Add an account"), _form(address("/accounts/new", view), token, body))


def link(window: str, service: str, account: str, view: str = "") -> str:
    """Where an account's "sign-out" or "tag" window is."""
    return address(f"/accounts/{window}", view, service=service, account=account)


def _account(service: str, account: str) -> str:
    return (f'<input type="hidden" name="service" value="{escape(service)}">'
            f'<input type="hidden" name="account" value="{escape(account)}">')


def tag(key: Key, names: dict[Key, str], tags: dict[Key, str], token: str, lang: str, view: str = "") -> str:
    """Asks for the words under an account's name and which other accounts get the same. `names`
    are all accounts with the name each shows; the one the window was opened for comes first."""
    text, styles = tags.get(key, ""), colors(tags.values())
    rows = []
    for k in sorted(names, key=lambda k: (k != key, k)):
        now = f'<span class="{styles[tags[k]]}">{escape(tags[k])}</span>' if k in tags else ""
        rows.append(f'<label class="pick"><input type="checkbox" name="account" value="{escape(":".join(k))}"{" checked" if k == key else ""}>'
                    f'<span class="pick-name">{escape(names[k])}</span><span class="pick-service">{SERVICE_NAMES[k[0]]}</span>{now}</label>')
    body = (f'<div class="field"><input name="tag" type="text" value="{escape(text)}" maxlength="{MAX_TAG}" autocomplete="off" '
            f'autofocus aria-label="{escape(tr(lang, "Tag"))}" placeholder="{escape(tr(lang, "Development team"))}"></div>'
            f'<p class="hint">{escape(tr(lang, "Goes under the name of every account checked below, for everyone who opens the page. Empty takes the tag off."))}</p>'
            f'<fieldset class="picks"><legend>{escape(tr(lang, "Accounts"))}</legend><div class="picks-list">{"".join(rows)}</div></fieldset>'
            f'<div class="window-foot"><a class="button" href="{escape(address("/", view))}">{escape(tr(lang, "Cancel"))}</a>'
            f'<button type="submit" class="button button-main">{escape(tr(lang, "Save"))}</button></div>')
    return _window(tr(lang, "Tag"), _form(address("/accounts/tag", view), token, body))


def sign_out(service: str, account: str, shown: str, token: str, lang: str, view: str = "") -> str:
    """Asks before an account is signed out."""
    body = (f'<p class="window-name">{escape(SERVICE_NAMES[service])} · {escape(shown)}</p>'
            f'<p>{escape(tr(lang, "This deletes the sign-in kept here and takes the account, its tag and its graph off the page. The account itself stays as it is."))}</p>'
            f'{_account(service, account)}'
            f'<div class="window-foot"><a class="button" href="{escape(address("/", view))}" autofocus>{escape(tr(lang, "Cancel"))}</a>'
            f'<button type="submit" class="button button-danger">{escape(tr(lang, "Sign out account"))}</button></div>')
    return _window(tr(lang, "Sign out account"), _form(address("/accounts/sign-out", view), token, body))


def progress(job: Job, token: str, lang: str, view: str = "") -> str:
    """Where a started job is: waiting, the link to open, checking, or why it failed. `view` is what
    the graph showed when the job was started, for the page it goes back to."""
    if job.kind == SIGN_OUT:
        title = tr(lang, "Sign out account")
    else:
        title = tr(lang, "Add a {service} account", service=SERVICE_NAMES[job.service])
    if job.state == FAILED:
        again = (f'<a class="button button-main" href="{escape(address("/accounts/new", view))}">{escape(tr(lang, "Start again"))}</a>'
                 if job.kind != SIGN_OUT else "")
        return _window(title, f'<p class="window-error" role="alert">{escape(tr(lang, REASONS[job.reason]))}</p>'
                              f'<div class="window-foot">{_close(job, token, lang, "Close", view)}{again}</div>')
    if job.kind == SIGN_OUT:
        # Closing does not call the sign-out back, so the window offers none.
        return _window(title, _busy(tr(lang, "Signing the account out…")), job.mark)
    foot = f'<div class="window-foot">{_close(job, token, lang, "Cancel", view)}</div>'
    if job.state == OPEN:
        return _window(title, _steps(job, token, lang, view) + foot, job.mark)
    text = "Checking the sign-in…" if job.state == CHECKING else "Getting the sign-in link…"
    return _window(title, _busy(tr(lang, text)) + foot, job.mark)


def _busy(text: str) -> str:
    return f'<p class="busy" role="status"><span class="spinner" aria-hidden="true"></span>{escape(text)}</p>'


def _steps(job: Job, token: str, lang: str, view: str) -> str:
    link = (f'<li><p>{escape(tr(lang, "Open this page and sign in with the account to add."))}</p>'
            f'<a class="button button-main" href="{escape(job.link)}" target="_blank" rel="noopener noreferrer">'
            f'{escape(tr(lang, "Open the sign-in page"))}</a></li>')
    if job.service == "codex":
        return (f'<ol class="steps">{link}<li><p>{escape(tr(lang, "Enter this code there."))}</p>'
                f'<p class="user-code mono">{escape(job.user_code)}</p></li></ol>'
                f'<p class="hint">{escape(tr(lang, "This window closes by itself when the sign-in is done. Device code sign-in has to be turned on in the ChatGPT security settings first."))}</p>')
    error = (f'<p class="window-error" role="alert">{escape(tr(lang, "That was not the whole code. Copy all of it, the # in the middle too."))}</p>'
             if job.again else "")
    paste = _form(address("/accounts/code", view), token,
                  f'{_job(job)}<label for="code">{escape(tr(lang, "Paste the code the browser shows afterwards."))}</label>{error}'
                  f'<div class="paste"><input id="code" name="code" type="text" required maxlength="2048" autocomplete="off" '
                  f'autocapitalize="off" spellcheck="false" class="mono">'
                  f'<button type="submit" class="button">{escape(tr(lang, "Confirm"))}</button></div>')
    return f'<ol class="steps">{link}<li>{paste}</li></ol>'
