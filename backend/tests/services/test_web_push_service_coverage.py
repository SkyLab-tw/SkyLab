"""Coverage tests for app.services.notification.web_push_service."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from app.core.i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGES
from app.models import PushSubscription
from app.services.notification import push_policy, web_push_service
from app.services.notification.push_policy import PushMessage

ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc"


def _message(text: str = "hi") -> PushMessage:
    return PushMessage(title=text, body=text, tag="t", url="/", kind="test", id="1")


def _subscription(**overrides: Any) -> PushSubscription:
    values: dict[str, Any] = {
        "user_id": uuid.uuid4(),
        "endpoint": ENDPOINT,
        "p256dh": "p",
        "auth": "a",
        "language": DEFAULT_LANGUAGE,
        "failure_count": 0,
    }
    values.update(overrides)
    return PushSubscription(**values)


class _FakeSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.updates: list[dict[str, Any]] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            self.updates.append(dict(statement.compile().params))
        except Exception:
            self.updates.append({})
        return SimpleNamespace(rowcount=1)


@pytest.fixture(autouse=True)
def _clean_tick_state():
    web_push_service.reset_tick_state()
    yield
    web_push_service.reset_tick_state()


# ---------------------------------------------------------------- availability


def test_is_available_reports_missing_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pywebpush", None)
    assert web_push_service.is_available() is False


def test_is_available_reports_installed_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pywebpush", ModuleType("pywebpush"))
    assert web_push_service.is_available() is True


def test_is_public_address_rejects_non_ip() -> None:
    assert web_push_service._is_public_address("not-an-ip") is False


def test_check_endpoint_unresolved_when_no_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        web_push_service,
        "socket",
        SimpleNamespace(getaddrinfo=lambda *a, **kw: [], IPPROTO_TCP=6),
    )
    assert (
        web_push_service.check_endpoint(ENDPOINT)
        is web_push_service.EndpointVerdict.UNRESOLVED
    )


# ---------------------------------------------------------------- _send_one


def _install_fake_pywebpush(monkeypatch: pytest.MonkeyPatch, webpush) -> None:
    fake_pywebpush = ModuleType("pywebpush")

    class WebPushException(Exception):
        pass

    fake_pywebpush.WebPushException = WebPushException  # type: ignore[attr-defined]
    fake_pywebpush.webpush = webpush  # type: ignore[attr-defined]
    fake_vapid = ModuleType("py_vapid")
    fake_vapid.Vapid = SimpleNamespace(from_pem=lambda pem: "vapid")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pywebpush", fake_pywebpush)
    monkeypatch.setitem(sys.modules, "py_vapid", fake_vapid)
    monkeypatch.setattr(
        web_push_service,
        "check_endpoint",
        lambda endpoint: web_push_service.EndpointVerdict.ALLOWED,
    )


def test_send_one_swallows_unexpected_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def webpush(**_kwargs: Any) -> None:
        raise RuntimeError("socket closed")

    _install_fake_pywebpush(monkeypatch, webpush)

    result = web_push_service._send_one(
        _subscription(), _message(), private_key_pem="PEM", subject="mailto:a@b.c"
    )

    assert result == (False, None)


# ---------------------------------------------------------------- send_messages


def _patch_repo(monkeypatch: pytest.MonkeyPatch) -> list[list[uuid.UUID]]:
    deleted: list[list[uuid.UUID]] = []
    repo = web_push_service.push_repo
    monkeypatch.setattr(
        repo,
        "get_web_push_config",
        lambda *, session: SimpleNamespace(subject="mailto:admin@example.edu"),
    )
    monkeypatch.setattr(repo, "get_vapid_private_key", lambda *, session, config: "PEM")

    def delete(*, session, ids):
        deleted.append(list(ids))
        return len(ids)

    monkeypatch.setattr(repo, "delete_subscriptions_by_ids", delete)
    return deleted


def test_send_messages_without_subscriptions_is_noop() -> None:
    report = web_push_service.send_messages(
        session=_FakeSession(), subscriptions=[], message_for_language=_message()
    )
    assert report.sent == 0 and report.removed == 0


def test_send_messages_resets_failure_count_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_repo(monkeypatch)
    monkeypatch.setattr(web_push_service, "_send_one", lambda *a, **kw: (True, None))
    subscription = _subscription(failure_count=3)
    session = _FakeSession()

    report = web_push_service.send_messages(
        session=session,
        subscriptions=[subscription],
        message_for_language=_message(),
    )

    assert report.sent == 1
    # failure_count 改以 id 為條件的 UPDATE 寫回，不再改 ORM 物件
    assert len(session.updates) == 1
    assert session.updates[0]["failure_count"] == 0
    assert session.added == []


# ---------------------------------------------------------------- send_to_user / test


def test_send_to_user_and_send_test(monkeypatch: pytest.MonkeyPatch) -> None:
    subscription = _subscription(language="unknown-lang")
    monkeypatch.setattr(
        web_push_service.push_repo,
        "list_subscriptions_for_user",
        lambda *, session, user_id: [subscription],
    )
    captured: list[Any] = []

    def fake_send_messages(*, session, subscriptions, message_for_language):
        captured.append((subscriptions, message_for_language))
        return web_push_service.SendReport(sent=len(subscriptions))

    monkeypatch.setattr(web_push_service, "send_messages", fake_send_messages)

    report = web_push_service.send_test(
        session=_FakeSession(), user=SimpleNamespace(id=uuid.uuid4())
    )

    assert report.sent == 1
    subscriptions, messages = captured[0]
    assert subscriptions == [subscription]
    assert set(messages) == set(SUPPORTED_LANGUAGES)


# ---------------------------------------------------------------- tick helpers


def test_process_user_fetches_jobs_per_subscription_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.jobs import jobs_service

    user = SimpleNamespace(id=uuid.uuid4())
    requested_langs: list[Any] = []

    def fake_list_recent(**kwargs: Any) -> Any:
        requested_langs.append(kwargs.get("lang"))
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    id="j1",
                    user_id=user.id,
                    title=f"title-{kwargs.get('lang')}",
                )
            ]
        )

    monkeypatch.setattr(jobs_service, "list_recent_for_user", fake_list_recent)
    monkeypatch.setattr(
        push_policy,
        "diff_job_snapshot",
        lambda items, baseline: (items, push_policy.JobBaseline()),
    )
    monkeypatch.setattr(
        push_policy,
        "job_message",
        lambda job, lang: _message(job.title),
    )
    captured: list[Any] = []

    def fake_send_messages(*, session, subscriptions, message_for_language):
        captured.append(message_for_language)
        return web_push_service.SendReport(sent=1)

    monkeypatch.setattr(web_push_service, "send_messages", fake_send_messages)
    sent = web_push_service._process_user(
        session=_FakeSession(),
        user=user,
        subscriptions=[_subscription(language="en"), _subscription(language="ja")],
        state=web_push_service._UserState(),
        include_reminders=False,
    )

    assert sent == 1
    assert requested_langs == ["en", "ja"]
    assert set(captured[0]) == {"en", "ja"}
    assert captured[0]["en"].title == "title-en"
    assert captured[0]["ja"].title == "title-ja"


def test_process_user_pushes_job_transitions_and_reminders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.course import reminder_service
    from app.services.jobs import jobs_service

    user = SimpleNamespace(id=uuid.uuid4())
    own = SimpleNamespace(id="a", user_id=user.id)
    other = SimpleNamespace(id="b", user_id=uuid.uuid4())
    silent = SimpleNamespace(id="c", user_id=user.id)
    monkeypatch.setattr(
        jobs_service,
        "list_recent_for_user",
        lambda **_kwargs: SimpleNamespace(items=[own, other, silent]),
    )
    seen_jobs: list[list[Any]] = []

    def diff_jobs(items, baseline):
        seen_jobs.append(items)
        return items, push_policy.JobBaseline()

    monkeypatch.setattr(push_policy, "diff_job_snapshot", diff_jobs)
    monkeypatch.setattr(
        push_policy,
        "job_message",
        lambda job, lang: None if job is silent else _message(lang),
    )
    reminder = SimpleNamespace(id="r1")
    monkeypatch.setattr(
        reminder_service,
        "list_student_reminders",
        lambda session, *, user_id: [reminder],
    )
    monkeypatch.setattr(
        push_policy,
        "diff_reminders",
        lambda reminders, baseline: (reminders, push_policy.ReminderBaseline()),
    )
    monkeypatch.setattr(push_policy, "reminder_message", lambda r: _message("rem"))
    sent_messages: list[Any] = []

    def fake_send_messages(*, session, subscriptions, message_for_language):
        sent_messages.append(message_for_language)
        return web_push_service.SendReport(sent=1)

    monkeypatch.setattr(web_push_service, "send_messages", fake_send_messages)
    state = web_push_service._UserState()

    sent = web_push_service._process_user(
        session=_FakeSession(),
        user=user,
        subscriptions=[_subscription()],
        state=state,
        include_reminders=True,
    )

    assert sent == 2
    assert seen_jobs == [[own, silent]]
    # 提醒改逐語言產生：只有 zh-TW 訂閱時，送出的是語言對應表
    assert sent_messages[1] == {DEFAULT_LANGUAGE: _message("rem")}
    assert state.reminders is not None


def test_subscription_languages_skips_unreadable_language_and_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenSubscription:
        @property
        def language(self) -> str:
            raise RuntimeError("detached")

    exceptions: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(
        web_push_service.logger,
        "exception",
        lambda msg, *a, **k: exceptions.append((msg, a)),
    )
    languages = web_push_service._subscription_languages(
        [_BrokenSubscription(), _subscription(language="en")]
    )
    # 讀不到語言的那筆略過，不補預設語言；可讀的訂閱照常計入
    assert languages == ["en"]
    assert len(exceptions) == 1


# ---------------------------------------------------------------- tick


def test_process_push_notifications_disabled_without_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_push_service, "is_available", lambda: False)
    assert web_push_service.process_push_notifications() == 0


def test_process_push_notifications_walks_subscribed_users(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_push_service, "is_available", lambda: True)
    active = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    inactive = SimpleNamespace(id=uuid.uuid4(), is_active=False)
    no_subs = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    broken = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    missing_id = uuid.uuid4()
    users = {u.id: u for u in (active, inactive, no_subs, broken)}
    session = _FakeSession()
    session.get = lambda _model, user_id: users.get(user_id)  # type: ignore[attr-defined]

    @contextmanager
    def fake_session(_engine):
        yield session

    monkeypatch.setattr(web_push_service, "Session", fake_session)
    monkeypatch.setattr(
        web_push_service.push_repo,
        "list_subscribed_user_ids",
        lambda *, session: [missing_id, inactive.id, no_subs.id, active.id, broken.id],
    )
    subscription = _subscription()

    def list_subs(*, session, user_id):
        if user_id == no_subs.id:
            return []
        if user_id == broken.id:
            raise RuntimeError("db hiccup")
        return [subscription]

    monkeypatch.setattr(
        web_push_service.push_repo, "list_subscriptions_for_user", list_subs
    )
    processed: list[tuple[Any, bool]] = []

    def fake_process_user(*, session, user, subscriptions, state, include_reminders):
        processed.append((user, include_reminders))
        return 3

    monkeypatch.setattr(web_push_service, "_process_user", fake_process_user)
    stale_id = uuid.uuid4()
    web_push_service._tick_state.users[stale_id] = web_push_service._UserState()

    sent = web_push_service.process_push_notifications()

    assert sent == 3
    assert processed == [(active, True)]
    assert stale_id not in web_push_service._tick_state.users
    assert active.id in web_push_service._tick_state.users
    assert session.rollbacks == 1
    assert web_push_service._tick_state.round_index == 1


def test_run_push_notifier_returns_when_package_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_push_service, "is_available", lambda: False)
    asyncio.run(web_push_service.run_push_notifier(asyncio.Event()))


# ---------------------------------------------------------------- L-1342：長度限制


def test_bounded_payload_truncates_long_chinese_text_by_utf8_bytes() -> None:
    message = PushMessage(
        title="標題" * 200,
        body="審核意見" * 600,
        tag="t",
        url="/jobs?job=1",
        kind="job",
        id="1",
    )
    payload = web_push_service._bounded_payload(message)
    assert len(payload["title"].encode("utf-8")) <= web_push_service.MAX_PUSH_TITLE_BYTES
    assert len(payload["body"].encode("utf-8")) <= web_push_service.MAX_PUSH_BODY_BYTES
    assert (
        len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        <= web_push_service.MAX_PUSH_PAYLOAD_BYTES
    )
    assert payload["body"] != message.body


def test_send_one_sends_truncated_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    def webpush(**kwargs: Any) -> None:
        captured.append(kwargs)

    _install_fake_pywebpush(monkeypatch, webpush)
    message = PushMessage(
        title="標題" * 10,
        body="審核意見" * 600,
        tag="t",
        url="/jobs?job=1",
        kind="job",
        id="1",
    )
    assert (
        web_push_service._send_one(
            _subscription(), message, private_key_pem="PEM", subject="mailto:a@b.c"
        )
        == (True, None)
    )
    payload = json.loads(captured[0]["data"])
    assert len(payload["body"].encode("utf-8")) <= web_push_service.MAX_PUSH_BODY_BYTES
    assert len(captured[0]["data"].encode("utf-8")) <= 4096


def test_send_messages_413_does_not_count_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted = _patch_repo(monkeypatch)
    monkeypatch.setattr(web_push_service, "_send_one", lambda *a, **kw: (False, 413))
    session = _FakeSession()
    subscription = _subscription(failure_count=web_push_service.MAX_FAILURES - 1)
    report = web_push_service.send_messages(
        session=session,
        subscriptions=[subscription],
        message_for_language=_message(),
    )
    assert report.sent == 0 and report.removed == 0
    assert deleted == []
    assert session.updates == []


# ---------------------------------------------------------------- L-582：逐筆隔離


def test_send_messages_one_subscription_exception_does_not_block_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_repo(monkeypatch)
    first = _subscription()
    second = _subscription()
    seen: list[Any] = []

    def fake_send(subscription: Any, message: Any, **kwargs: Any) -> Any:
        seen.append(subscription)
        if subscription.id == first.id:
            raise RuntimeError("simulated stale row")
        return True, None

    monkeypatch.setattr(web_push_service, "_send_one", fake_send)
    report = web_push_service.send_messages(
        session=_FakeSession(),
        subscriptions=[first, second],
        message_for_language=_message(),
    )
    assert report.sent == 1
    # 送出收到的是純資料快照，不是會過期的 ORM 物件
    assert all(
        isinstance(item, web_push_service._SubscriptionSnapshot) for item in seen
    )


def test_send_messages_update_for_deleted_row_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_repo(monkeypatch)
    monkeypatch.setattr(web_push_service, "_send_one", lambda *a, **kw: (False, 500))

    class _ZeroRowSession(_FakeSession):
        def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
            super().execute(statement, *args, **kwargs)
            return SimpleNamespace(rowcount=0)

    session = _ZeroRowSession()
    report = web_push_service.send_messages(
        session=session,
        subscriptions=[_subscription()],
        message_for_language=_message(),
    )
    assert report.sent == 0 and report.removed == 0
    assert len(session.updates) == 1


def test_send_messages_defers_failure_count_updates_until_after_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """送出期間不寫 failure_count：否則行列鎖會握到所有對外 HTTP 送完。"""
    _patch_repo(monkeypatch)
    first = _subscription(failure_count=0)
    second = _subscription(failure_count=3)
    session = _FakeSession()
    updates_seen_during_send: list[int] = []

    def fake_send(subscription: Any, message: Any, **kwargs: Any) -> Any:
        updates_seen_during_send.append(len(session.updates))
        if subscription.id == first.id:
            return False, 500
        return True, None

    monkeypatch.setattr(web_push_service, "_send_one", fake_send)
    report = web_push_service.send_messages(
        session=session,
        subscriptions=[first, second],
        message_for_language=_message(),
    )

    assert report.sent == 1
    assert updates_seen_during_send == [0, 0]
    assert [update["failure_count"] for update in session.updates] == [1, 0]
    assert session.commits == 1


def test_send_messages_rollback_failure_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _patch_repo(monkeypatch)
    first = _subscription()
    second = _subscription()

    def fake_send(subscription: Any, message: Any, **kwargs: Any) -> Any:
        if subscription.id == first.id:
            raise RuntimeError("simulated stale row")
        return True, None

    class _RollbackFailsSession(_FakeSession):
        def rollback(self) -> None:
            raise RuntimeError("rollback failed")

    monkeypatch.setattr(web_push_service, "_send_one", fake_send)
    with caplog.at_level("ERROR", logger=web_push_service.logger.name):
        report = web_push_service.send_messages(
            session=_RollbackFailsSession(),
            subscriptions=[first, second],
            message_for_language=_message(),
        )

    assert report.sent == 1
    assert "Web Push rollback failed" in caplog.text


def test_is_orm_deleted_only_tolerates_no_inspection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import NoInspectionAvailable

    def _no_inspection(_obj: Any) -> Any:
        raise NoInspectionAvailable("not an ORM object")

    monkeypatch.setattr(web_push_service, "sa_inspect", _no_inspection)
    assert web_push_service._is_orm_deleted(object()) is False

    def _other_error(_obj: Any) -> Any:
        raise RuntimeError("inspect failed")

    monkeypatch.setattr(web_push_service, "sa_inspect", _other_error)
    with pytest.raises(RuntimeError, match="inspect failed"):
        web_push_service._is_orm_deleted(object())


# ---------------------------------------------------------------- M-232：提醒語言


def test_process_user_reminder_messages_are_per_subscription_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from app.core.i18n import get_current_language
    from app.schemas.course import CourseReminderStudent
    from app.services.course import reminder_service
    from app.services.jobs import jobs_service

    user = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(
        jobs_service,
        "list_recent_for_user",
        lambda **_kwargs: SimpleNamespace(items=[]),
    )
    monkeypatch.setattr(
        push_policy,
        "diff_job_snapshot",
        lambda items, baseline: ([], push_policy.JobBaseline()),
    )

    def fake_reminders(session: Any, *, user_id: Any) -> list[CourseReminderStudent]:
        lang = get_current_language()
        return [
            CourseReminderStudent(
                id="r1",
                kind="resource_expiry",
                tone="warning",
                icon="schedule",
                title=f"title-{lang}",
                description=f"desc-{lang}",
                time_label="today",
                target="/my-resources",
                occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ]

    monkeypatch.setattr(reminder_service, "list_student_reminders", fake_reminders)
    monkeypatch.setattr(
        push_policy,
        "diff_reminders",
        lambda reminders, baseline: (reminders, push_policy.ReminderBaseline()),
    )
    monkeypatch.setattr(
        push_policy,
        "reminder_message",
        lambda r: PushMessage(
            title=r.title,
            body=r.description,
            tag=r.id,
            url=r.target or "/",
            kind="reminder",
            id=r.id,
        ),
    )
    captured: list[Any] = []

    def fake_send_messages(*, session: Any, subscriptions: Any, message_for_language: Any) -> Any:
        captured.append(message_for_language)
        return web_push_service.SendReport(sent=1)

    monkeypatch.setattr(web_push_service, "send_messages", fake_send_messages)
    sent = web_push_service._process_user(
        session=_FakeSession(),
        user=user,
        subscriptions=[_subscription(language="en"), _subscription(language="ja")],
        state=web_push_service._UserState(),
        include_reminders=True,
    )
    assert sent == 1
    assert set(captured[0]) == {"en", "ja"}
    assert captured[0]["en"].title == "title-en"
    assert captured[0]["ja"].title == "title-ja"
    assert get_current_language() == DEFAULT_LANGUAGE
