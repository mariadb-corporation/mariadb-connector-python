# SPDX-License-Identifier: LGPL-2.1-or-later
# Copyright (c) 2020-2025 MariaDB Corporation Ab

"""
Advanced Connection Pool Implementation
"""

import threading
import asyncio
import time
import collections
import contextlib
from dataclasses import dataclass
from types import TracebackType
from typing import (Any, AsyncGenerator, Callable, Dict, Generator, Optional,
                    Literal, Tuple, Union, TYPE_CHECKING)
from contextlib import contextmanager, asynccontextmanager

# mariadb_shared ships with this package (see pyproject.toml), so these are
# plain imports: no standalone fallback to keep in sync.
from mariadb_shared.exceptions import PoolError
from mariadb_shared.constants.STATUS import IN_TRANS

if TYPE_CHECKING:
    # Shared ABCs implemented by BOTH pure-Python and C connections; a pool may
    # hand out either, so these (real types) are the honest connection types.
    from mariadb_shared.sync_connection_common import SyncConnectionCommon
    from mariadb_shared.async_connection_common import AsyncConnectionCommon


# The module's public surface. Spelled out because PoolError is imported rather
# than defined here, and a name merely imported into a module of a py.typed
# package is not treated as re-exported from it.
__all__ = [
    'ConnectionPool',
    'AsyncConnectionPool',
    'PooledConnection',
    'AsyncPooledConnection',
    'PoolConfig',
    'PoolError',
    'POOL_OPTIONS',
    'POOL_OPTION_NAMES',
    'MAINTENANCE_INTERVAL_SECONDS',
]

MAINTENANCE_INTERVAL_SECONDS = 30.0

_TRUE_STRINGS = frozenset({'1', 'true', 'yes', 'on'})
_FALSE_STRINGS = frozenset({'0', 'false', 'no', 'off'})


def _to_bool(value: Any, option: str) -> bool:
    """
    Interpret a pool option as a boolean.

    A URI query string and an option file deliver values as text, so
    ``?reset_connection=false`` has to become ``False`` rather than the truthy
    string it literally is.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE_STRINGS:
            return True
        if lowered in _FALSE_STRINGS:
            return False
        raise PoolError(
            f"Invalid value {value!r} for pool option {option!r}: expected a "
            "boolean")
    return bool(value)


def _to_number(value: Any, option: str, kind: Callable[[Any], Any]) -> Any:
    """
    Convert a numeric pool option, naming the option if it cannot be.

    A bool is accepted: the generic URI parser turns ``min_size=0`` into
    ``False`` before it reaches here, and ``int(False)`` recovers the 0 the
    caller wrote.
    """
    try:
        return kind(value)
    except (TypeError, ValueError) as exc:
        raise PoolError(
            f"Invalid value {value!r} for pool option {option!r}: {exc}") from exc


def _to_int(value: Any, option: str) -> int:
    return int(_to_number(value, option, int))


def _to_float(value: Any, option: str) -> float:
    return float(_to_number(value, option, float))


# Pool options: name -> (PoolConfig attribute, converter). This is the single
# place where a pool option is named and typed, so every entry point --
# create_pool(), the ConnectionPool compatibility classes, a URI query string --
# accepts the same set and interprets it identically. A ``None`` attribute marks
# an option reconciled by hand in from_options(). Names not listed here are
# connection arguments.
POOL_OPTIONS: 'Dict[str, Tuple[Optional[str], Callable[[Any, str], Any]]]' = {
    'min_size': ('min_size', _to_int),
    'max_size': ('max_size', _to_int),
    'max_idle_time': ('max_idle_time', _to_float),
    'max_lifetime': ('max_lifetime', _to_float),
    'acquire_timeout': ('acquire_timeout', _to_float),
    'ping_threshold': ('ping_threshold', _to_float),
    'enable_health_check': ('enable_health_check', _to_bool),
    'reset_connection': ('reset_connection', _to_bool),
    # 1.1 spellings, accepted everywhere the canonical name is
    'pool_size': (None, _to_int),
    'pool_reset_connection': ('reset_connection', _to_bool),
    # 1.1's pool_validation_interval is the borrow-time ping threshold, which is
    # ping_threshold here -- not the maintenance sweep period
    'pool_validation_interval': ('ping_threshold', _to_float),
}

# Everything in here configures the pool; anything else is a connection argument.
POOL_OPTION_NAMES: 'frozenset[str]' = frozenset(POOL_OPTIONS)


@dataclass
class PoolConfig:
    """
    Configuration for connection pool


    Attributes:
        min_size: Minimum number of connections in the pool
        max_size: Maximum number of connections in the pool (0 = unlimited)
        max_idle_time: Maximum time (seconds) a connection can be idle before being closed
        max_lifetime: Maximum lifetime (seconds) of a connection
        ping_threshold: When a connection is taken from the pool, ping it only
            if it has been idle longer than this (milliseconds, 0 = always
            ping). This is 1.1's pool_validation_interval, and Connector/J's
            poolValidMinDelay.
        acquire_timeout: Timeout (seconds) when acquiring a connection
        enable_health_check: Run the background sweep at all
        reset_connection: Reset a connection before returning it to the pool
    """
    min_size: int = 10
    max_size: int = 10
    max_idle_time: float = 600.0  # 10 minutes
    max_lifetime: float = 3600.0  # 1 hour
    ping_threshold: float = 500.0  # 1.1's pool_validation_interval default, ms
    acquire_timeout: float = 30.0  # 30 seconds
    enable_health_check: bool = True
    reset_connection: bool = False

    @property
    def ping_threshold_seconds(self) -> float:
        """ping_threshold in seconds, for comparing against time.time()."""
        return self.ping_threshold / 1000.0

    @classmethod
    def from_options(cls, **options: Any) -> 'PoolConfig':
        """
        Build a PoolConfig from pool options in any accepted spelling.

        Values may be strings, since a URI query string or an option file
        provides them that way; they are converted here. Options whose value is
        ``None`` are treated as not supplied and keep their default.

        ``pool_size`` sets min_size and max_size together; an explicitly given
        min_size or max_size wins over it. Giving only one of the two bounds
        makes a fixed-size pool. ``pool_validation_interval`` is 1.1's name for
        ``ping_threshold``, and ``pool_reset_connection`` for
        ``reset_connection``.
        """
        unknown = sorted(set(options) - POOL_OPTION_NAMES)
        if unknown:
            raise PoolError(
                f"Unknown pool option(s): {', '.join(unknown)}. Valid options: "
                f"{', '.join(sorted(POOL_OPTION_NAMES))}")

        given = {name: value for name, value in options.items()
                 if value is not None}

        config = cls()
        for name, value in given.items():
            attribute, convert = POOL_OPTIONS[name]
            if attribute is not None:
                setattr(config, attribute, convert(value, name))

        has_min = 'min_size' in given
        has_max = 'max_size' in given
        if 'pool_size' in given:
            pool_size = _to_int(given['pool_size'], 'pool_size')
            if not has_min:
                config.min_size = pool_size
            if not has_max:
                config.max_size = pool_size
        elif has_min and not has_max:
            config.max_size = config.min_size
        elif has_max and not has_min:
            config.min_size = config.max_size

        return config


class BasePooledConnection:
    """
    Base wrapper for a pooled connection

    Tracks connection metadata and lifecycle
    """

    connection: Any
    pool: Any
    created_at: float
    last_used: float
    use_count: int
    in_use: bool

    def __init__(self, connection: Any, pool: Any):
        self.connection = connection
        self.pool = pool
        self.created_at = time.time()
        self.last_used = time.time()
        self.use_count = 0
        self.in_use = False

    def mark_in_use(self) -> None:
        """Mark connection as in use"""
        self.in_use = True
        self.use_count += 1
        self.last_used = time.time()

    def mark_idle(self) -> None:
        """Mark connection as idle"""
        self.in_use = False
        self.last_used = time.time()

    def is_expired(self, max_lifetime: float, max_idle_time: float) -> bool:
        """Check if connection has expired"""
        now = time.time()
        age = now - self.created_at
        idle_time = now - self.last_used

        return age > max_lifetime or (not self.in_use and idle_time > max_idle_time)


class PooledConnection(BasePooledConnection):
    """Sync pooled connection wrapper"""

    if TYPE_CHECKING:
        connection: 'SyncConnectionCommon[Any]'

    def is_healthy(self) -> bool:
        """
        Check if connection is healthy
        """
        try:
            self.connection.ping()
            return True
        except Exception:
            return False

    def return_to_pool(self) -> None:
        """Return this connection to the pool"""
        self.pool.release(self)

    def closeSilently(self) -> None:
        with contextlib.suppress(Exception):
            self.connection._set_pooled_connection(None)  # pyright: ignore[reportPrivateUsage]  # hook the interfaces declare for the pool
            self.connection.close()

    def __getattr__(self, name: str) -> Any:
        """Proxy attribute access to underlying connection"""
        return getattr(self.connection, name)


class AsyncPooledConnection(BasePooledConnection):
    """Async pooled connection wrapper"""

    if TYPE_CHECKING:
        connection: 'AsyncConnectionCommon[Any]'

    async def is_healthy(self) -> bool:
        """
        Check if connection is healthy
        """
        try:
            await self.connection.ping()
            return True
        except Exception:
            return False

    async def return_to_pool(self) -> None:
        """Return this connection to the pool"""
        await self.pool.release(self)

    async def closeSilently(self) -> None:
        with contextlib.suppress(Exception):
            self.connection._set_pooled_connection(None)  # pyright: ignore[reportPrivateUsage]  # hook the interfaces declare for the pool
            await self.connection.close()

    def __getattr__(self, name: str) -> Any:
        """Proxy attribute access to underlying connection"""
        return getattr(self.connection, name)



class ConnectionPool:
    """
    Advanced connection pool for MariaDB

    Provides dynamic pool sizing, health checking, and connection lifecycle management.
    """

    def __init__(
        self,
        connection_factory: Callable[..., Any],
        config: Optional[PoolConfig] = None,
        **connection_params: Any
    ) -> None:
        """
        Initialize connection pool

        Args:
            connection_factory: Callable that creates new connections
            config: Pool configuration
            **connection_params: Parameters to pass to connection factory
        """
        self.connection_factory = connection_factory
        self.connection_params = connection_params
        self.config = config or PoolConfig()

        # Use Condition + deque like async pool for consistency
        self._cond: threading.Condition = threading.Condition(threading.RLock())
        self._free: collections.deque[PooledConnection] = collections.deque(maxlen=self.config.max_size or None)
        self._used: set[PooledConnection] = set()
        self._acquiring: int = 0
        self._all_connections: list[PooledConnection] = []
        self._closed: bool = False
        self._shutdown_event: threading.Event = threading.Event()  # For immediate thread shutdown
        self._maintenance_thread: Optional[threading.Thread] = None

        if (len(connection_params) > 0):
            self._set_config(**connection_params)

    def _set_config(self, **kwargs: Any) -> None:
        """
        Set pool configuration

        Args:
            **kwargs: Connection parameters to update
        """
        # Update connection parameters
        self.connection_params.update(kwargs)

        # Only initialize connections if we have connection parameters
        # Check for essential connection parameters (at least one of: host, user, database)
        has_connection_params = any(key in self.connection_params
                                   for key in ['host', 'user', 'database', 'unix_socket'])

        if has_connection_params:
            self._ensure_min_connections()
            # Start background maintenance thread
            if self.config.enable_health_check and not self._maintenance_thread:
                self._maintenance_thread = threading.Thread(
                    target=self._maintenance_loop,
                    daemon=True
                )
                self._maintenance_thread.start()

    def _create_connection_unlocked(self) -> PooledConnection:
        """Create a new pooled connection (must be called with _cond held)"""
        if len(self._all_connections) >= self.config.max_size:
            raise PoolError(f"Pool has reached maximum size of {self.config.max_size}")

        try:
            conn = self.connection_factory(**self.connection_params)
            pooled_conn = PooledConnection(conn, self)
            conn._set_pooled_connection(pooled_conn)

            self._all_connections.append(pooled_conn)
            return pooled_conn
        except Exception as e:
            raise PoolError(f"Failed to create connection: {e}") from e

    def _create_connection(self) -> PooledConnection:
        """Create a new pooled connection (legacy method)"""
        with self._cond:
            return self._create_connection_unlocked()

    def _ensure_min_connections(self) -> None:
        """Ensure minimum number of connections exist"""
        with self._cond:
            current_count = len(self._all_connections)
            for _ in range(self.config.min_size - current_count):
                try:
                    pooled_conn = self._create_connection_unlocked()
                    pooled_conn.mark_idle()
                    if self._closed:
                        pooled_conn.closeSilently()
                    else:
                        self._free.append(pooled_conn)
                        self._cond.notify()
                except Exception:
                    break

    def _maintenance_loop(self) -> None:
        """Background thread for pool maintenance"""
        while not self._closed:
            self._cleanup_expired_connections()
            self._ensure_min_connections()
            # Use event.wait() instead of time.sleep() for immediate shutdown
            if self._shutdown_event.wait(
                    timeout=MAINTENANCE_INTERVAL_SECONDS):
                break  # Event was set, exit immediately

    def _fill_free_pool(self, override_min: bool = False) -> None:
        """Fill free pool with connections (MUST be called with _cond held)

        Args:
            override_min: If True, always try to create connections up to min_size
        """
        # Fill up to min_size if override_min is True
        if override_min:
            while len(self._all_connections) < self.config.min_size:
                if self._acquiring > 0:
                    return
                self._acquiring += 1
                try:
                    conn = self.connection_factory(**self.connection_params)
                    pooled_conn = PooledConnection(conn, self)
                    conn._set_pooled_connection(pooled_conn)
                    self._all_connections.append(pooled_conn)
                    pooled_conn.mark_idle()
                    self._free.append(pooled_conn)
                    self._cond.notify()
                except Exception:
                    break
                finally:
                    self._acquiring -= 1

        # If no free connections and we can create more, create one
        if not self._free and (not self.config.max_size or len(self._all_connections) < self.config.max_size):
            if self._acquiring > 0:
                return
            self._acquiring += 1
            # A connection could not be created right now; swallow the error so the
            # pool keeps operating with whatever capacity it has, while the finally
            # clause still restores the _acquiring counter.
            try:
                conn = self.connection_factory(**self.connection_params)
                pooled_conn = PooledConnection(conn, self)
                conn._set_pooled_connection(pooled_conn)
                self._all_connections.append(pooled_conn)
                pooled_conn.mark_idle()
                self._free.append(pooled_conn)
                self._cond.notify()
            except Exception:  # nosec B110
                pass
            finally:
                self._acquiring -= 1

    def _cleanup_expired_connections(self) -> None:
        """Remove expired connections from pool"""
        with self._cond:
            # Clean up expired connections from free pool
            n = 0
            free_size = len(self._free)
            while n < free_size:
                pool_conn = self._free[-1]
                if pool_conn.is_expired(self.config.max_lifetime, self.config.max_idle_time):
                    self._free.pop()
                    pool_conn.closeSilently()
                    if pool_conn in self._all_connections:
                        self._all_connections.remove(pool_conn)
                else:
                    self._free.rotate()
                n += 1

    def acquire(self, timeout: Optional[float] = None) -> 'SyncConnectionCommon[Any]':
        return self._acquire(timeout).connection

    def _acquire(self, timeout: Optional[float] = None) -> PooledConnection:
        """
        Acquire a connection from the pool (optimized with threading.Condition)

        Args:
            timeout: Timeout in seconds (uses config default if None)

        Returns:
            Database connection object
        """
        if self._closed:
            raise PoolError("Pool is closed")

        if timeout is None:
            timeout = self.config.acquire_timeout

        deadline = time.time() + timeout if timeout else None

        with self._cond:
            while True:
                # Only fill pool on first call or if we have capacity and no one else is acquiring
                # This avoids holding the lock during I/O on every acquire
                if len(self._all_connections) < self.config.min_size and self._acquiring == 0:
                    self._fill_free_pool(override_min=True)

                if self._free:
                    # Get connection from free pool
                    pooled_conn = self._free.popleft()

                    # Selective health check: only ping if connection has been idle too long
                    if (self.config.ping_threshold == 0 or time.time() - pooled_conn.last_used
                            > self.config.ping_threshold_seconds):
                        # Connection idle too long, verify it's still alive
                        if not pooled_conn.is_healthy():
                            # Connection dead, close and try again
                            pooled_conn.closeSilently()
                            if pooled_conn in self._all_connections:
                                self._all_connections.remove(pooled_conn)
                            continue

                    # Mark as in use and return
                    self._used.add(pooled_conn)
                    pooled_conn.mark_in_use()
                    return pooled_conn

                # Try to create a new connection if we're under max_size
                if self.config.max_size and len(self._all_connections) < self.config.max_size:
                    before = len(self._all_connections)
                    self._fill_free_pool()
                    if self._free or len(self._all_connections) > before:
                        continue

                # No free connection (pool exhausted, or one could not be created
                # right now) -- wait for a release, bounded by the acquire timeout.
                if deadline:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise PoolError(f"Timeout acquiring connection from pool (timeout={timeout}s)")
                    if not self._cond.wait(timeout=remaining):
                        raise PoolError(f"Timeout acquiring connection from pool (timeout={timeout}s)")
                else:
                    self._cond.wait()

    def _as_pooled(self, conn: Union[PooledConnection, 'SyncConnectionCommon[Any]']) -> PooledConnection:
        """Return the pool's wrapper for a connection handed out by acquire()"""
        if isinstance(conn, PooledConnection):
            return conn
        pooled = getattr(conn, '_pooled_connection', None)
        if not isinstance(pooled, PooledConnection) or pooled.pool is not self:
            raise PoolError("Connection does not belong to this pool")
        return pooled

    def release(self, pool_conn: Union[PooledConnection, 'SyncConnectionCommon[Any]']) -> None:
        """
        Release a connection back to the pool (optimized with threading.Condition)

        Args:
            pool_conn: Connection to release, as returned by acquire()
        """
        if self._closed:
            return
        pool_conn = self._as_pooled(pool_conn)

        # Mark idle and remove from used set under lock to ensure atomicity
        with self._cond:
            if pool_conn in self._used:
                self._used.remove(pool_conn)
            pool_conn.mark_idle()

        # Reset or rollback connection before returning to pool
        try:
            conn = pool_conn.connection

            _client = getattr(conn, "_client", None)
            if _client is not None:
                _active = getattr(_client, "_active_streaming_result", None)
                if _active is not None:
                    try:
                        _active.fetch_remaining()
                    finally:
                        _client._active_streaming_result = None

            # Reset connection if reset_connection is enabled
            if self.config.reset_connection:
                conn.reset()
            # Or rollback if in transaction
            elif (conn.server_status & IN_TRANS) > 0:
                conn.rollback()
        except Exception:
            # If reset/rollback fails, close the connection
            pool_conn.closeSilently()
            with self._cond:
                if pool_conn in self._all_connections:
                    self._all_connections.remove(pool_conn)
            return

        # Check if connection should be kept and return to pool under lock
        with self._cond:
            if pool_conn.is_expired(self.config.max_lifetime, self.config.max_idle_time):
                pool_conn.closeSilently()
                if pool_conn in self._all_connections:
                    self._all_connections.remove(pool_conn)
            else:
                # Return to free pool and notify waiters
                if pool_conn not in self._free:
                    self._free.append(pool_conn)
                    self._cond.notify()

    @contextmanager
    def connection(self, timeout: Optional[float] = None) -> Generator['SyncConnectionCommon[Any]', None, None]:
        """
        Context manager for acquiring and releasing connections

        Args:
            timeout: Timeout in seconds

        Example:
            with pool.connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT 1")
        """
        pool_conn = self._acquire(timeout=timeout)
        try:
            yield pool_conn.connection
        finally:
            self.release(pool_conn)

    def close(self) -> None:
        """Close the pool and all connections"""
        self._closed = True

        # Signal maintenance thread to stop immediately
        self._shutdown_event.set()

        # Wait for maintenance thread to finish
        if self._maintenance_thread and self._maintenance_thread.is_alive():
            self._maintenance_thread.join(timeout=5.0)
            self._maintenance_thread = None

        with self._cond:
            for pooled_conn in self._all_connections:
                pooled_conn.closeSilently()
            self._all_connections.clear()
            self._free.clear()
            self._used.clear()

    def __enter__(self) -> 'ConnectionPool':
        """Context manager entry"""
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> Literal[False]:
        """Context manager exit"""
        self.close()
        return False


class AsyncConnectionPool:
    """
    Advanced async connection pool for MariaDB

    Provides dynamic pool sizing, health checking, and connection lifecycle management.

    Usage:
        pool = AsyncConnectionPool(host="localhost", user="root", database="test")
        await pool.open()

        # Use the pool
        async with pool.connection() as conn:
            ...

        await pool.close()
    """

    def __init__(
        self,
        connection_factory: Callable[..., Any],
        config: Optional[PoolConfig] = None,
        **connection_params: Any
    ) -> None:
        """
        Initialize async connection pool (call open() to establish connections)

        Args:
            connection_factory: Async callable that creates new connections
            config: Pool configuration
            **connection_params: Parameters to pass to connection factory
        """
        self.connection_factory = connection_factory
        self.connection_params = connection_params
        self.config = config or PoolConfig()

        # Use Condition + deque for better performance
        self._cond: asyncio.Condition = asyncio.Condition()
        # Tasks waiting for a connection, oldest first. release() hands a
        # connection straight to the first pending waiter instead of parking
        # it in _free and notifying, so no wake-up is wasted on a connection a
        # newer acquire() has already taken, and waiters are served in order.
        self._waiters: collections.deque[asyncio.Future[Optional[AsyncPooledConnection]]] = collections.deque()
        self._free: collections.deque[AsyncPooledConnection] = collections.deque(maxlen=self.config.max_size or None)
        self._used: set[AsyncPooledConnection] = set()
        self._acquiring: int = 0
        self._all_connections: list[AsyncPooledConnection] = []
        self._closed: bool = False
        self._maintenance_task: Optional[asyncio.Task[None]] = None
        self._opened: bool = False

    async def open(self) -> None:
        """
        Open the pool and establish initial connections.

        This method must be called before using the pool.
        """
        if self._opened:
            return

        # Only initialize connections if we have connection parameters
        has_connection_params = any(key in self.connection_params
                                   for key in ['host', 'user', 'database', 'unix_socket'])

        if has_connection_params:
            await self._ensure_min_connections()
            # Start background maintenance task
            if self.config.enable_health_check and not self._maintenance_task:
                self._maintenance_task = asyncio.create_task(self._maintenance_loop())

        self._opened = True

    async def _create_connection_unlocked(self) -> AsyncPooledConnection:
        """Create a new pooled connection (must be called with lock held)"""
        if len(self._all_connections) >= self.config.max_size:
            raise PoolError(f"Pool has reached maximum size of {self.config.max_size}")

        try:
            conn = await self.connection_factory(**self.connection_params)
            pooled_conn = AsyncPooledConnection(conn, self)
            conn._set_pooled_connection(pooled_conn)

            self._all_connections.append(pooled_conn)
            return pooled_conn
        except Exception as e:
            raise PoolError(f"Failed to create connection: {e}") from e

    async def _create_connection(self) -> AsyncPooledConnection:
        """Create a new pooled connection (legacy method, not used with Condition pattern)"""
        async with self._cond:
            return await self._create_connection_unlocked()

    async def _ensure_min_connections(self) -> None:
        """Ensure minimum number of connections exist"""
        async with self._cond:
            current_count = len(self._all_connections)
            for _ in range(self.config.min_size - current_count):
                try:
                    pooled_conn = await self._create_connection_unlocked()
                    pooled_conn.mark_idle()
                    self._hand_off_or_free(pooled_conn)
                except Exception:
                    break

    async def _maintenance_loop(self) -> None:
        """Background task for pool maintenance"""
        while not self._closed:
            await asyncio.sleep(MAINTENANCE_INTERVAL_SECONDS)
            await self._cleanup_expired_connections()
            await self._ensure_min_connections()

    async def _fill_free_pool(self, override_min: bool = False) -> None:
        """Fill free pool with connections (MUST be called with _cond held)

        This checks if we need connections and fills up to min_size.
        For aiomysql compatibility, this does I/O while holding the lock.

        Args:
            override_min: If True, always try to create connections up to min_size
        """
        # Fill up to min_size if override_min is True
        if override_min:
            while len(self._all_connections) < self.config.min_size:
                if self._acquiring > 0:
                    return
                self._acquiring += 1
                try:
                    conn = await self.connection_factory(**self.connection_params)
                    pooled_conn = AsyncPooledConnection(conn, self)
                    conn._set_pooled_connection(pooled_conn)
                    self._all_connections.append(pooled_conn)
                    pooled_conn.mark_idle()
                    self._hand_off_or_free(pooled_conn)
                except Exception:
                    break
                finally:
                    self._acquiring -= 1

        # If no free connections and we can create more, create one
        if not self._free and (not self.config.max_size or len(self._all_connections) < self.config.max_size):
            if self._acquiring > 0:
                return
            self._acquiring += 1
            # A connection could not be created right now; swallow the error so the
            # pool keeps operating with whatever capacity it has, while the finally
            # clause still restores the _acquiring counter.
            try:
                conn = await self.connection_factory(**self.connection_params)
                pooled_conn = AsyncPooledConnection(conn, self)
                conn._set_pooled_connection(pooled_conn)
                self._all_connections.append(pooled_conn)
                pooled_conn.mark_idle()
                self._hand_off_or_free(pooled_conn)
            except Exception:  # nosec B110
                pass
            finally:
                self._acquiring -= 1

    async def _cleanup_expired_connections(self) -> None:
        """Remove expired connections from pool"""
        async with self._cond:
            # Clean up expired connections from free pool
            n = 0
            free_size = len(self._free)
            while n < free_size:
                pool_conn = self._free[-1]
                if pool_conn.is_expired(self.config.max_lifetime, self.config.max_idle_time):
                    self._free.pop()
                    await pool_conn.closeSilently()
                    if pool_conn in self._all_connections:
                        self._all_connections.remove(pool_conn)
                else:
                    self._free.rotate()
                n += 1

    async def acquire(self, timeout: Optional[float] = None) -> 'AsyncConnectionCommon[Any]':
        pooled_conn = await self._acquire(timeout)
        return pooled_conn.connection

    def _checkout(self, pooled_conn: AsyncPooledConnection) -> AsyncPooledConnection:
        self._used.add(pooled_conn)
        pooled_conn.mark_in_use()
        return pooled_conn

    def _hand_off_or_free(self, pooled_conn: AsyncPooledConnection) -> None:
        """Give an idle connection to the oldest waiter, or park it in _free."""
        waiters = self._waiters
        while waiters:
            fut = waiters.popleft()
            if not fut.done():
                fut.set_result(pooled_conn)
                return
        if pooled_conn not in self._free:
            self._free.append(pooled_conn)

    def _wake_one_waiter(self) -> None:
        """A slot opened up (a connection was dropped): let one waiter retry,
        so it can create a replacement instead of waiting for a release."""
        waiters = self._waiters
        while waiters:
            fut = waiters.popleft()
            if not fut.done():
                fut.set_result(None)
                return

    def _forget_waiter(self, fut: 'asyncio.Future[Optional[AsyncPooledConnection]]') -> None:
        """A waiter is leaving (timeout / cancellation). If a connection was
        already handed to it, pass that connection on instead of leaking it."""
        try:
            self._waiters.remove(fut)
        except ValueError:
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                pooled_conn = fut.result()
                if pooled_conn is not None:
                    self._hand_off_or_free(pooled_conn)

    async def _acquire(self, timeout: Optional[float] = None) -> AsyncPooledConnection:
        """
        Acquire a connection from the pool.

        Free connections are taken directly; when the pool is exhausted the
        task queues a future that release() resolves with the next returned
        connection (direct hand-off, FIFO). The condition lock is only held
        while creating connections.

        Args:
            timeout: Timeout in seconds (uses config default if None)

        Returns:
            Database connection object
        """
        if self._closed:
            raise PoolError("Pool is closed")

        if timeout is None:
            timeout = self.config.acquire_timeout
        cfg = self.config
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if timeout else None

        while True:
            if self._free:
                pooled_conn = self._free.popleft()

                # Selective health check: only ping if connection has been idle too long
                if (cfg.ping_threshold == 0 or time.time() - pooled_conn.last_used
                        > cfg.ping_threshold_seconds):
                    if not await pooled_conn.is_healthy():
                        # Connection dead, close and try again
                        await pooled_conn.closeSilently()
                        if pooled_conn in self._all_connections:
                            self._all_connections.remove(pooled_conn)
                        continue
                return self._checkout(pooled_conn)

            # Nothing free: grow the pool if allowed (creation is serialised
            # under the lock with the maintenance sweep)
            if not cfg.max_size or len(self._all_connections) < cfg.max_size:
                async with self._cond:
                    before = len(self._all_connections)
                    await self._fill_free_pool(override_min=len(self._all_connections) < cfg.min_size)
                if self._free or len(self._all_connections) > before:
                    continue

            # Pool exhausted: wait for release() to hand a connection over,
            # bounded by the acquire timeout.
            fut: asyncio.Future[Optional[AsyncPooledConnection]] = loop.create_future()
            self._waiters.append(fut)
            timed_out = False
            timer: Optional[asyncio.TimerHandle] = None
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    self._waiters.remove(fut)
                    raise PoolError(f"Timeout acquiring connection from pool (timeout={timeout}s)")

                def _on_timeout() -> None:
                    nonlocal timed_out
                    timed_out = True
                    fut.cancel()
                timer = loop.call_later(remaining, _on_timeout)
            try:
                handed = await fut
            except asyncio.CancelledError:
                self._forget_waiter(fut)
                if timed_out:
                    raise PoolError(f"Timeout acquiring connection from pool (timeout={timeout}s)") from None
                raise
            except BaseException:
                self._forget_waiter(fut)
                raise
            finally:
                if timer is not None:
                    timer.cancel()
            if handed is None:
                continue  # a slot opened up: retry (create a connection)
            # (close() fails every pending waiter with PoolError before closing
            # the connections, so a hand-off never delivers a closed connection)
            return self._checkout(handed)

    def _as_pooled(self, conn: Union[AsyncPooledConnection, 'AsyncConnectionCommon[Any]']) -> AsyncPooledConnection:
        """Return the pool's wrapper for a connection handed out by acquire()"""
        if isinstance(conn, AsyncPooledConnection):
            return conn
        pooled = getattr(conn, '_pooled_connection', None)
        if not isinstance(pooled, AsyncPooledConnection) or pooled.pool is not self:
            raise PoolError("Connection does not belong to this pool")
        return pooled

    async def release(self, pool_conn: Union[AsyncPooledConnection, 'AsyncConnectionCommon[Any]']) -> None:
        """
        Release a connection back to the pool.

        Args:
            pool_conn: Connection to release, as returned by acquire()
        """
        if self._closed:
            return
        pool_conn = self._as_pooled(pool_conn)

        self._used.discard(pool_conn)
        pool_conn.mark_idle()

        # Reset or rollback connection before returning to pool. The
        # connection is still ours here, so no lock is needed around the I/O.
        try:
            conn = pool_conn.connection

            # Proactively drain any unconsumed streaming result (pure-Python
            # client) before reset/rollback. A cursor returned without being
            # fully read leaves result data on the wire; execute() would only
            # drain it lazily on the next command, and with reset_connection off
            # nothing would drain it at all — desyncing the next pool user.
            # Draining first also makes reset() far less likely to fail (and so
            # the connection less likely to be dropped from the pool). The C
            # extension has no such attribute and relies on reset() instead.
            _client = getattr(conn, "_client", None)
            if _client is not None:
                _active = getattr(_client, "_active_streaming_result", None)
                if _active is not None:
                    try:
                        await _active.fetch_remaining()
                    finally:
                        _client._active_streaming_result = None

            # Reset connection if reset_connection is enabled
            if self.config.reset_connection:
                await conn.reset()
            # Or rollback if in transaction
            elif (conn.server_status & IN_TRANS) > 0:
                await conn.rollback()
        except Exception:
            # If reset/rollback fails, close the connection
            await self._drop(pool_conn)
            return

        if pool_conn.is_expired(self.config.max_lifetime, self.config.max_idle_time):
            await self._drop(pool_conn)
            return

        # Hand it to the oldest waiter, or park it as free. No await between
        # the bookkeeping steps, so no lock is needed.
        self._hand_off_or_free(pool_conn)

    async def _drop(self, pool_conn: AsyncPooledConnection) -> None:
        """Close a connection that must not go back to the pool."""
        await pool_conn.closeSilently()
        if pool_conn in self._all_connections:
            self._all_connections.remove(pool_conn)
        # capacity freed: a waiter can create a replacement
        self._wake_one_waiter()

    @asynccontextmanager
    async def connection(self, timeout: Optional[float] = None) -> AsyncGenerator['AsyncConnectionCommon[Any]', None]:
        """
        Async context manager for acquiring and releasing connections

        Args:
            timeout: Timeout in seconds

        Example:
            async with pool.connection() as conn:
                cursor = conn.cursor()
                await cursor.execute("SELECT 1")
        """
        pool_conn = await self._acquire(timeout=timeout)
        try:
            yield pool_conn.connection
        finally:
            await self.release(pool_conn)

    async def close(self) -> None:
        """Close the pool and all connections"""
        self._closed = True

        # Tasks still waiting for a connection get PoolError instead of hanging
        while self._waiters:
            fut = self._waiters.popleft()
            if not fut.done():
                fut.set_exception(PoolError("Pool is closed"))

        # Cancel maintenance task
        if self._maintenance_task:
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except asyncio.CancelledError:
                pass

        async with self._cond:
            for pooled_conn in self._all_connections:
                await pooled_conn.closeSilently()
            self._all_connections.clear()
            self._free.clear()
            self._used.clear()

    async def __aenter__(self) -> 'AsyncConnectionPool':
        """Async context manager entry"""
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> bool:
        """Async context manager exit"""
        await self.close()
        return False
