"""Keeps the background services running: one that ends on its own is started again."""

import asyncio
import logging
from typing import Protocol

from app.crud import activity_crud
from app.db.database import get_db_context
from app.models.enum_model import ActivityType

logger = logging.getLogger(__name__)

RESTART_SECONDS = 60
# A service that ran this long before it ended is a new incident for the activity log.
STEADY_SECONDS = 3600


class Service(Protocol):
    """A background service: `start` runs until `stop`."""

    async def start(self) -> None:
        """Run until stopped."""

    async def stop(self) -> None:
        """Stop, and let `start` be called again."""


class ServiceSupervisor:
    """Runs the background services and knows which of them are running."""

    def __init__(self) -> None:
        """Start with no services."""
        self.running: dict[str, bool] = {}
        self._services: dict[str, Service] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = asyncio.Event()

    def start(self, name: str, service: Service) -> None:
        """Run a service in the background until `stop`."""
        logger.info("Starting service", extra={"service": name})
        self._services[name] = service
        self.running[name] = True
        self._tasks.append(asyncio.create_task(self._keep_running(name), name=name))

    async def stop(self) -> None:
        """Stop every service for good."""
        self._stopping.set()
        for service in self._services.values():
            await service.stop()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _keep_running(self, name: str) -> None:
        """Run one service, and start it again after a pause whenever it ends."""
        service = self._services[name]
        clock = asyncio.get_running_loop().time
        reported = False
        while not self._stopping.is_set():
            self.running[name] = True
            started = clock()
            try:
                await service.start()
            except Exception as e:
                logger.exception(
                    "Background service failed",
                    extra={"service": name, "error_type": type(e).__name__},
                )
            self.running[name] = False
            if self._stopping.is_set():
                return
            logger.error(
                "Background service ended; starting it again",
                extra={"service": name, "restart_seconds": RESTART_SECONDS},
            )
            if clock() - started >= STEADY_SECONDS:
                reported = False
            if not reported:
                reported = await self._report(name)
            try:
                await service.stop()
            except Exception as e:
                logger.exception(
                    "Could not clean up after a service",
                    extra={"service": name, "error_type": type(e).__name__},
                )
            await asyncio.sleep(RESTART_SECONDS)

    async def _report(self, name: str) -> bool:
        """Write the end of a service to the activity log. False when that failed."""
        try:
            async with get_db_context() as db:
                await activity_crud.log(
                    db,
                    activity_type=ActivityType.ERROR,
                    message=f"The {name} service stopped on its own and is being started again",
                    details={"service": name},
                )
        except Exception as e:
            logger.exception(
                "Could not write to the activity log",
                extra={"service": name, "error_type": type(e).__name__},
            )
            return False
        return True
