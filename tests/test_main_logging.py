"""configure_logging must keep the bot token out of the logs (audit S1)."""

from __future__ import annotations

import logging

import pytest

from stockping.__main__ import configure_logging


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    httpx_logger = logging.getLogger("httpx")
    saved = (root.level, list(root.handlers), httpx_logger.level)
    yield
    root.setLevel(saved[0])
    root.handlers[:] = saved[1]
    httpx_logger.setLevel(saved[2])


def test_httpx_request_lines_carrying_the_token_are_not_logged(restore_logging, caplog):
    configure_logging()

    with caplog.at_level(logging.INFO):
        logging.getLogger("httpx").info(
            "HTTP Request: POST https://api.telegram.org/bot123:SECRET/getUpdates \"HTTP/1.1 200 OK\""
        )
        logging.getLogger("stockping").info("DB pool opened")

    messages = [r.getMessage() for r in caplog.records]
    assert not any("SECRET" in m for m in messages)
    assert "DB pool opened" in messages


def test_httpx_warnings_still_get_through(restore_logging, caplog):
    configure_logging()

    with caplog.at_level(logging.INFO):
        logging.getLogger("httpx").warning("connection reset")

    assert "connection reset" in [r.getMessage() for r in caplog.records]
