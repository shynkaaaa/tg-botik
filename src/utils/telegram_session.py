from aiohttp import ClientSession
from aiogram.client.session.aiohttp import AiohttpSession


class SystemProxySession(AiohttpSession):
    """Respect environment/Windows proxy settings without an extra SOCKS package."""

    async def create_session(self):
        if self._should_reset_connector:
            await self.close()
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                connector=self._connector_type(**self._connector_init),
                headers={"User-Agent": "tg-botik"},
                trust_env=True,
            )
            self._should_reset_connector = False
        return self._session
