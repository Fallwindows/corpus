"""FINDING-305: corpus.common.db.is_connection_death classifier (pure unit test, no DB)."""
from __future__ import annotations

import asyncio

import asyncpg
import pytest

from corpus.common.db import is_connection_death


def ctx(outer, inner):
    outer.__context__ = inner
    return outer


@pytest.mark.parametrize("e", [
    asyncpg.AdminShutdownError("terminating connection due to unexpected postmaster exit"),
    asyncpg.CrashShutdownError("x"),
    asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
    asyncpg.ClientCannotConnectError("x"),
    asyncpg.ConnectionRejectionError("x"),
    asyncpg.TooManyConnectionsError("x"),
    asyncpg.CannotConnectNowError("x"),
    asyncpg.InterfaceError("cannot call Transaction.__aexit__(): the underlying connection is closed"),
    asyncpg.InterfaceError("pool is closing"),
    asyncpg.InternalClientError("cannot switch to state 12; another operation (2) is in progress"),
    asyncpg.InternalClientError("not connected"),
    ctx(asyncpg.InterfaceError("odd"), asyncpg.AdminShutdownError("x")),
    ctx(asyncpg.InternalClientError("odd"), ctx(ValueError("mid"), OSError("deep"))),
    ConnectionResetError(), ConnectionRefusedError(), BrokenPipeError(), OSError(),
    TimeoutError(), asyncio.TimeoutError(),
])
def test_death(e):
    assert is_connection_death(e)


@pytest.mark.parametrize("e", [
    RuntimeError("connection is closed"),               # message alone on an unrelated type
    ValueError("x"), KeyError("x"), AssertionError(),
    asyncpg.DataError("invalid input"),                 # InterfaceError subclass: programming error
    asyncpg.ClientConfigurationError("x"),
    asyncpg.InterfaceError("cannot perform operation: another operation is in progress"),
    asyncpg.InternalClientError("PoolConnectionHolder.acquire() called twice"),
    asyncpg.QueryCanceledError("x"),                    # OperatorIntervention, but not death
    asyncpg.UniqueViolationError("x"),
    ctx(KeyError("bug"), ConnectionResetError()),       # chain only honoured for asyncpg client errors
])
def test_not_death(e):
    assert not is_connection_death(e)


def test_cyclic_context_terminates():
    a = asyncpg.InterfaceError("odd")
    b = ValueError("b")
    a.__context__ = b
    b.__context__ = a
    assert not is_connection_death(a)
