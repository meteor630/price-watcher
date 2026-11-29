"""Проверка цен на сайте: блок запуска только у администратора, запуск и остановка, второй запуск, опрос статуса, CSRF."""

import uuid
from datetime import timedelta
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from test_web_home import NOW, account_with_list, client, engine, no_inline_code, sign_in, sql  # noqa: F401 — фикстуры модуля
from test_web_settings_items import htmx

POLL = 'hx-trigger="every 5s"'


def no_active_runs(engine: Engine) -> None:
    sql(engine, "WITH t AS (UPDATE check_tasks SET status = 'cancelled', finished_at = :t WHERE status IN ('queued', 'leased') "
                "AND run_id IN (SELECT id FROM parse_runs WHERE kind IN ('manual', 'scheduled')) RETURNING 1) SELECT count(*) FROM t", t=NOW)
    sql(engine, "WITH r AS (UPDATE parse_runs SET status = 'finished', finished_at = :t WHERE status IN ('queued', 'running', 'stopping') "
                "AND kind IN ('manual', 'scheduled') RETURNING 1) SELECT count(*) FROM r", t=NOW)


@pytest.fixture(autouse=True)
def quiet_queue(engine: Engine) -> Iterator[None]:
    # База общая на весь прогон: запуск одного теста не должен остаться «идущим» для других.
    no_active_runs(engine)
    sql(engine, "INSERT INTO workers (name, token_hash, last_seen_at) VALUES (:n, md5(:n) || md5(:n), :t) RETURNING id", n=uuid.uuid4().hex, t=NOW)
    yield
    no_active_runs(engine)


def admin(engine: Engine) -> str:
    login = account_with_list(engine, items=1)
    sql(engine, "UPDATE users SET role = 'admin' WHERE login = :l RETURNING id", l=login)
    return login


def test_home_shows_run_panel_only_to_admin(client: TestClient, engine: Engine) -> None:
    sign_in(client, account_with_list(engine, items=1))
    assert "data-run-panel" not in client.get("/web/").text
    assert client.get("/web/runs/panel").status_code == 403

    sign_in(client, admin(engine))
    home = client.get("/web/").text

    assert "data-run-panel" in home and "Запустить проверку" in home
    no_inline_code(home)


def test_start_polls_and_second_start_shows_progress(client: TestClient, engine: Engine) -> None:
    sign_in(client, admin(engine))

    started = client.post("/web/runs", headers=htmx(client))
    again = client.post("/web/runs", headers=htmx(client))

    assert started.status_code == 200
    assert "Идёт ручная проверка: 0 из" in started.text and POLL in started.text and "Остановить" in started.text
    assert 'id="run-status"' in started.text and 'hx-swap-oob="true"' in started.text  # статус шапки обновляется вместе с блоком
    assert "Запустить проверку" not in started.text
    no_inline_code(started.text)
    assert again.status_code == 200 and 'data-error-code="RUN_IN_PROGRESS"' in again.text and "Идёт ручная проверка" in again.text
    status = client.get("/web/runs/status").text
    assert POLL in status and "Идёт проверка" in status


def test_stop_ends_polling(client: TestClient, engine: Engine) -> None:
    sign_in(client, admin(engine))
    client.post("/web/runs", headers=htmx(client))
    run_id = sql(engine, "SELECT id FROM parse_runs WHERE kind = 'manual' AND status = 'queued'")

    stopped = client.post(f"/web/runs/{run_id}/stop", headers=htmx(client))

    assert stopped.status_code == 200 and POLL not in stopped.text and "Последняя проверка" in stopped.text
    assert POLL not in client.get("/web/runs/status").text
    assert client.post(f"/web/runs/{run_id}/stop", headers=htmx(client)).status_code == 404


def test_user_cannot_start_and_csrf_is_required(client: TestClient, engine: Engine) -> None:
    sign_in(client, admin(engine))
    assert client.post("/web/runs", headers={"HX-Request": "true"}).status_code == 403  # без CSRF
    sign_in(client, account_with_list(engine, items=0))

    refused = client.post("/web/runs", headers=htmx(client))

    assert refused.status_code == 403 and 'data-error-code="FORBIDDEN"' in refused.text
    assert sql(engine, "SELECT count(*) FROM parse_runs WHERE kind = 'manual' AND status = 'queued'") == 0


def test_status_needs_session(client: TestClient) -> None:
    response = client.get("/web/runs/status", follow_redirects=False)

    assert response.status_code == 303 and response.headers["location"] == "/web/login"


# --- итог последней проверки и список ошибок ---


def finished_run_with_failures(engine: Engine, owner: str, stranger: str) -> None:
    """Последний плановый запуск закончен: у владельца одна ссылка с ошибкой TIMEOUT, у другого пользователя — BLOCKED."""
    run = sql(engine, "INSERT INTO parse_runs (kind, slot_key, status, total, done, failed, created_at, started_at, finished_at) "
                      "VALUES ('scheduled', :k, 'finished', 3, 1, 2, :s, :s, :t) RETURNING id", k=uuid.uuid4().hex, s=NOW - timedelta(minutes=2), t=NOW)
    for login, code in ((owner, "TIMEOUT"), (stranger, "BLOCKED")):
        link = sql(engine, "SELECT l.tracked_link_id FROM item_links l JOIN users u ON u.id = l.user_id WHERE u.login = :l ORDER BY l.id LIMIT 1", l=login)
        sql(engine, "INSERT INTO check_tasks (run_id, tracked_link_id, status, error_code, finished_at, created_at) "
                    "VALUES (:r, :l, 'failed', :c, :t, :t) RETURNING id", r=run, l=link, c=code, t=NOW)


def test_finished_run_shows_facts_and_errors_panel_lists_own_items_with_reason(client: TestClient, engine: Engine) -> None:
    owner, stranger = admin(engine), account_with_list(engine, items=1)
    sql(engine, "UPDATE items SET name = 'Чужой секретный товар' WHERE user_id = (SELECT id FROM users WHERE login = :l) RETURNING id", l=stranger)
    finished_run_with_failures(engine, owner, stranger)
    sign_in(client, owner)

    home = client.get("/web/").text
    errors = client.get("/web/dashboard/errors").text

    assert "Последняя проверка" in home and "6 октября, 15:00" in home
    assert "проверено 1 из 3" in home and "1 ошибка — какие?" in home and "заняла 2 мин" in home  # своя, чужая не считается
    assert 'id="run-errors"' in home and "Не удалось проверить" in home and 'href="/web/#run-errors"' in home
    assert "Магазин не ответил вовремя. Проверка повторится позже." in errors
    assert errors.count('data-error-code="TIMEOUT"') == 1 and "BLOCKED" not in errors
    assert "Чужой секретный товар" not in errors  # чужие товары не видны даже администратору
    assert "&lt;" in errors  # название товара экранировано
    no_inline_code(home)
    no_inline_code(errors)


def test_without_own_errors_there_is_no_errors_panel(client: TestClient, engine: Engine) -> None:
    owner, stranger = admin(engine), account_with_list(engine, items=1)
    finished_run_with_failures(engine, stranger, stranger)
    sign_in(client, owner)

    home = client.get("/web/").text

    assert 'id="run-errors"' not in home and 'href="/web/#run-errors"' not in home
    assert "ошибк" not in home.split('id="run-panel"', 1)[1].split("</section>", 1)[0]  # чужие ошибки администратору не показываются
    assert "В последней проверке ошибок не было." in client.get("/web/dashboard/errors").text


def test_error_fixed_by_later_successful_check_disappears(client: TestClient, engine: Engine) -> None:
    # Просьба владельца 29.11.2026: после выборочной проверки с карточки, которая прошла нормально, ошибка висела —
    # список брал все сбои последнего общего запуска, даже исправленные.
    owner, stranger = admin(engine), account_with_list(engine, items=1)
    finished_run_with_failures(engine, owner, stranger)
    link = sql(engine, "SELECT l.tracked_link_id FROM item_links l JOIN users u ON u.id = l.user_id WHERE u.login = :l ORDER BY l.id LIMIT 1", l=owner)
    run = sql(engine, "INSERT INTO parse_runs (kind, status, total, created_at, finished_at) VALUES ('on_add', 'finished', 1, :t, :t) RETURNING id", t=NOW)
    task = sql(engine, "INSERT INTO check_tasks (run_id, tracked_link_id, status, finished_at, created_at) VALUES (:r, :l, 'done', :t, :t) RETURNING id",
               r=run, l=link, t=NOW + timedelta(minutes=1))
    sql(engine, "INSERT INTO price_observations (tracked_link_id, task_id, checked_at, status, price_minor, availability, region_code, confirmation, source) "
                "VALUES (:l, :k, :t, 'ok', 120000, 'in_stock', 'spb', 'confirmed', 'site_data') RETURNING id", l=link, k=task, t=NOW + timedelta(minutes=1))
    sign_in(client, owner)

    home = client.get("/web/").text

    assert 'id="run-errors"' not in home and 'href="/web/#run-errors"' not in home
    assert "проверено 1 из 3" in home  # итог запуска остаётся как был
    assert "В последней проверке ошибок не было." in client.get("/web/dashboard/errors").text


def test_errors_list_needs_session(client: TestClient) -> None:
    response = client.get("/web/dashboard/errors", follow_redirects=False)

    assert response.status_code == 303 and response.headers["location"] == "/web/login"
