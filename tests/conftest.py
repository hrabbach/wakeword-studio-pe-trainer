"""Shared pytest fixtures for aiohttp test servers and clients."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer


@pytest.fixture
async def aiohttp_server() -> AsyncIterator[
    Callable[[web.Application], Coroutine[Any, Any, TestServer]]
]:
    servers: list[TestServer] = []

    async def _factory(app: web.Application) -> TestServer:
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        return server

    yield _factory

    for server in reversed(servers):
        await server.close()


@pytest.fixture
async def aiohttp_client() -> AsyncIterator[
    Callable[[web.Application], Coroutine[Any, Any, TestClient]]
]:
    clients: list[TestClient] = []

    async def _factory(app: web.Application) -> TestClient:
        client = TestClient(TestServer(app))
        await client.start_server()
        clients.append(client)
        return client

    yield _factory

    for client in reversed(clients):
        await client.close()
