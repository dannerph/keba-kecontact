"""Tests for KebaKeContact.close()."""

import asyncio
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest

from keba_kecontact.connection import KebaKeContact


@pytest.fixture(autouse=True)
def reset_singleton() -> Iterator[None]:
    """Reset the Singleton between tests so each gets a fresh instance."""
    KebaKeContact._instance = None
    yield
    KebaKeContact._instance = None


@pytest.fixture
def keba() -> KebaKeContact:
    """Return a fresh KebaKeContact instance on its own event loop."""
    loop = asyncio.new_event_loop()
    return KebaKeContact(loop=loop, timeout=3)


def _mock_station() -> MagicMock:
    station = MagicMock()
    station.stop_periodic_request = MagicMock()
    return station


def test_close_stops_all_charging_stations(keba: KebaKeContact) -> None:
    """close() calls stop_periodic_request() on every registered station."""
    s1, s2 = _mock_station(), _mock_station()
    keba._charging_stations = {"192.168.1.1": s1, "192.168.1.2": s2}
    keba._stream = MagicMock()

    keba.close()

    s1.stop_periodic_request.assert_called_once()
    s2.stop_periodic_request.assert_called_once()


def test_close_clears_charging_stations(keba: KebaKeContact) -> None:
    """close() empties the charging stations registry."""
    keba._charging_stations = {"192.168.1.1": _mock_station()}
    keba._stream = MagicMock()

    keba.close()

    assert keba._charging_stations == {}


def test_close_closes_stream_and_sets_none(keba: KebaKeContact) -> None:
    """close() calls close() on the stream and sets _stream to None."""
    mock_stream = MagicMock()
    keba._stream = mock_stream

    keba.close()

    mock_stream.close.assert_called_once()
    assert keba._stream is None


def test_close_without_stream_does_not_raise(keba: KebaKeContact) -> None:
    """close() is a no-op for the stream when _stream is already None."""
    keba._stream = None

    keba.close()

    assert keba._stream is None


def test_close_allows_socket_reinit(keba: KebaKeContact) -> None:
    """After close(), _stream is None so init_socket() will rebind on next call."""
    keba._stream = MagicMock()

    keba.close()

    assert keba._stream is None
