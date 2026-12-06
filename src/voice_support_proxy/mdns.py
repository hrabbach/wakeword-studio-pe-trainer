"""Optional mDNS advertiser matching Home Assistant's Voice Support integration."""

from __future__ import annotations

import logging
import socket

from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from . import API_VERSION, NAME, __version__

_LOGGER = logging.getLogger(__name__)

SERVICE_TYPE = "_voice-support._tcp.local."


class Advertiser:
    """Advertises the proxy over mDNS on the local network while running."""

    def __init__(self, port: int, name: str | None = None) -> None:
        self.port = port
        self._hostname = socket.gethostname()
        self._name = name or f"{NAME} ({self._hostname})"
        self._zeroconf: AsyncZeroconf | None = None
        self._info: AsyncServiceInfo | None = None

    async def start(self) -> None:
        """Register the mDNS service, ignoring failures when host networking is unavailable."""
        try:
            self._zeroconf = AsyncZeroconf(ip_version=IPVersion.V4Only)
            self._info = AsyncServiceInfo(
                SERVICE_TYPE,
                f"{self._name}.{SERVICE_TYPE}",
                port=self.port,
                server=f"{self._hostname}.local.",
                properties={
                    "version": __version__,
                    "api_version": str(API_VERSION),
                },
            )
            await self._zeroconf.async_register_service(self._info)
        except OSError as err:
            _LOGGER.debug("Not advertising on mDNS (%s)", err)
            await self.stop()
            return
        _LOGGER.info("Advertising mDNS service %s on port %d", self._name, self.port)

    async def stop(self) -> None:
        """Unregister the mDNS service and close Zeroconf."""
        if self._zeroconf is not None and self._info is not None:
            try:
                await self._zeroconf.async_unregister_service(self._info)
            except OSError:
                pass
        if self._zeroconf is not None:
            await self._zeroconf.async_close()
        self._zeroconf = None
        self._info = None
