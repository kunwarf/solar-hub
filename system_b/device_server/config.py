"""
Configuration for the Device Server.

Provides settings for TCP server, connection handling,
device identification, polling, and storage integration.
"""
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import List, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class TCPServerSettings(BaseSettings):
    """TCP server configuration."""

    model_config = SettingsConfigDict(
        env_prefix="DEVICE_SERVER_",
        env_file=".env",
        extra="ignore",
    )

    host: str = Field(default="0.0.0.0", description="Server bind address")
    port: int = Field(default=8502, description="Server port for data loggers")
    max_connections: int = Field(default=1000, description="Maximum concurrent connections")
    backlog: int = Field(default=100, description="Connection backlog size")


class ConnectionSettings(BaseSettings):
    """Connection handling configuration."""

    model_config = SettingsConfigDict(
        env_prefix="DEVICE_CONNECTION_",
        env_file=".env",
        extra="ignore",
    )

    timeout: float = Field(default=30.0, description="Connection timeout in seconds")
    keepalive: float = Field(default=60.0, description="Keepalive interval in seconds")
    read_timeout: float = Field(default=10.0, description="Read timeout in seconds")
    write_timeout: float = Field(default=10.0, description="Write timeout in seconds")
    reconnect_delay: float = Field(default=5.0, description="Delay before reconnection attempt")
    max_reconnect_attempts: int = Field(default=10, description="Maximum reconnection attempts")


class IdentificationSettings(BaseSettings):
    """Device identification configuration."""

    model_config = SettingsConfigDict(
        env_prefix="DEVICE_IDENTIFICATION_",
        env_file=".env",
        extra="ignore",
    )

    timeout: float = Field(default=10.0, description="Timeout per protocol attempt")
    max_retries: int = Field(default=3, description="Maximum identification retries")
    retry_delay: float = Field(default=1.0, description="Delay between retries")


class PollingSettings(BaseSettings):
    """Telemetry polling configuration."""

    model_config = SettingsConfigDict(
        env_prefix="DEVICE_POLLING_",
        env_file=".env",
        extra="ignore",
    )

    default_interval: int = Field(default=10, description="Default poll interval (seconds)")  # 10 seconds
    idle_interval: int = Field(default=60, description="Inverter poll interval while nobody is watching (seconds); 0 = always use the normal interval")
    min_interval: int = Field(default=5, description="Minimum poll interval (seconds)")
    max_interval: int = Field(default=300, description="Maximum poll interval (seconds)")
    poll_timeout: float = Field(default=30.0, description="Timeout for each poll operation (seconds)")
    failure_backoff: bool = Field(default=True, description="Enable exponential backoff on failure")
    max_consecutive_failures: int = Field(default=5, description="Failures before device goes offline")
    backoff_multiplier: float = Field(default=2.0, description="Backoff multiplier")
    max_backoff: float = Field(default=60.0, description="Maximum backoff time (seconds)")


class SystemAClientSettings(BaseSettings):
    """System A API client configuration."""

    model_config = SettingsConfigDict(
        env_prefix="SYSTEM_A_",
        env_file=".env",
        extra="ignore",
    )

    base_url: str = Field(default="http://localhost:8000/api/v1", description="System A API URL")
    api_key: Optional[str] = Field(default=None, description="API key for authentication")
    timeout: float = Field(default=10.0, description="Request timeout")
    max_retries: int = Field(default=3, description="Maximum retry attempts")
    retry_delay: float = Field(default=1.0, description="Delay between retries")


class StorageSettings(BaseSettings):
    """Storage configuration for telemetry data."""

    model_config = SettingsConfigDict(
        env_prefix="TIMESCALE_",
        env_file=".env",
        extra="ignore",
    )

    # TimescaleDB connection (uses same env vars as main app: TIMESCALE_*)
    host: str = Field(default="localhost", description="TimescaleDB host")
    port: int = Field(default=5432, description="TimescaleDB port")
    name: str = Field(default="solar_hub_telemetry", description="TimescaleDB database name")
    user: str = Field(default="postgres", description="TimescaleDB user")
    password: str = Field(default="postgres", description="TimescaleDB password")

    # Batching settings (use DEVICE_STORAGE_ prefix for these)
    batch_size: int = Field(default=100, description="Batch size for bulk writes")
    flush_interval: float = Field(default=1.0, description="Flush interval in seconds")
    buffer_max_size: int = Field(default=10000, description="Maximum buffer size before force flush")


class RedisCacheSettings(BaseSettings):
    """Redis cache configuration for real-time telemetry sharing with System A."""

    model_config = SettingsConfigDict(
        env_prefix="REDIS_",
        env_file=".env",
        extra="ignore",
    )

    host: str = Field(default="localhost", description="Redis host")
    port: int = Field(default=6379, description="Redis port")
    db: int = Field(default=0, description="Redis database (shared with System A)")
    password: Optional[str] = Field(default=None, description="Redis password")
    ssl: bool = Field(default=False, description="Use SSL connection")

    # Cache TTL settings (in seconds).
    # Set to 240s (4 minutes) so a device that reconnects on a ~2-minute
    # cadence (observed floor for ESP32 dataloggers) is never expunged
    # from Redis between the old socket dying and the new socket producing
    # its first telemetry write.  Prior default of 120s put the TTL right
    # at the average reconnect gap, which caused sensors to flap
    # Unavailable in HA for the 15-30s window between reconnect and first
    # poll.
    telemetry_ttl: int = Field(default=240, description="TTL for telemetry cache (4 minutes — covers reconnect gaps)")
    status_ttl: int = Field(default=240, description="TTL for device status cache (4 minutes — covers reconnect gaps)")

    @property
    def url(self) -> str:
        """Build Redis URL."""
        auth = f":{self.password}@" if self.password else ""
        protocol = "rediss" if self.ssl else "redis"
        return f"{protocol}://{auth}{self.host}:{self.port}/{self.db}"


class DeviceRegistryDBSettings(BaseSettings):
    """PostgreSQL settings for querying the device registry (uses same DB as TimescaleDB)."""

    model_config = SettingsConfigDict(
        env_prefix="TIMESCALE_",
        env_file=".env",
        extra="ignore",
    )

    host: str = Field(default="localhost", description="PostgreSQL host")
    port: int = Field(default=5432, description="PostgreSQL port")
    name: str = Field(default="solar_hub_telemetry", description="Database name")
    user: str = Field(default="postgres", description="Database user")
    password: str = Field(default="postgres", description="Database password")

    @property
    def url(self) -> str:
        """Build async PostgreSQL URL."""
        return f"postgresql+asyncpg://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"


class DeviceServerSettings(BaseSettings):
    """Main configuration for Device Server."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    app_name: str = Field(default="Solar Hub Device Server")
    debug: bool = Field(default=False)
    log_level: str = Field(default="INFO")

    # Multi-process pipeline (Phase 4)
    # When True, the main process skips direct TimescaleDB writes and lets the
    # StorageWorker (solarhub-storage-worker.service) handle them via the Redis Stream.
    # Redis cache writes always remain in the main process as a safety net.
    # Set STORAGE_WORKER_ENABLED=true in .env to activate after starting the service.
    storage_worker_enabled: bool = Field(default=False, description="Enable StorageWorker cutover")

    # Multi-process polling (Phase 5)
    # When True, the embedded Device Server inside uvicorn is disabled — the
    # solarhub-polling-manager.service runs N independent Device Server processes
    # instead, each bound to port 8502 via SO_REUSEPORT.
    # Set DEVICE_SERVER_EXTERNAL=true in .env after starting the polling manager.
    device_server_external: bool = Field(default=False, description="Disable embedded Device Server (polling manager runs it)")

    # Number of polling worker processes spawned by solarhub-polling-manager.service.
    # Each process gets ~1/N device connections and runs on its own CPU core.
    # Recommended: number of inverters / 2, capped at physical core count.
    polling_workers: int = Field(default=4, description="Number of polling worker processes")

    # Paths
    config_dir: Path = Field(
        default=Path(__file__).parent.parent / "config",
        description="Path to config directory",
    )
    register_maps_dir: Path = Field(
        default=Path(__file__).parent.parent.parent / "register_maps",
        description="Path to register maps directory",
    )

    # Sub-settings
    server: TCPServerSettings = Field(default_factory=TCPServerSettings)
    connection: ConnectionSettings = Field(default_factory=ConnectionSettings)
    identification: IdentificationSettings = Field(default_factory=IdentificationSettings)
    polling: PollingSettings = Field(default_factory=PollingSettings)
    system_a: SystemAClientSettings = Field(default_factory=SystemAClientSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    redis: RedisCacheSettings = Field(default_factory=RedisCacheSettings)
    device_registry_db: DeviceRegistryDBSettings = Field(default_factory=DeviceRegistryDBSettings)

    @property
    def protocols_file(self) -> Path:
        """Path to protocols.yaml configuration file."""
        return self.config_dir / "protocols.yaml"

    def validate_paths(self) -> List[str]:
        """
        Validate that required paths exist.

        Returns:
            List of error messages for missing paths.
        """
        errors = []

        if not self.config_dir.exists():
            errors.append(f"Config directory not found: {self.config_dir}")

        if not self.register_maps_dir.exists():
            errors.append(f"Register maps directory not found: {self.register_maps_dir}")

        if not self.protocols_file.exists():
            errors.append(f"Protocols file not found: {self.protocols_file}")

        return errors


@lru_cache()
def get_device_server_settings() -> DeviceServerSettings:
    """
    Get cached device server settings.

    Uses LRU cache to avoid re-reading environment variables on every access.
    """
    # Find .env file location
    cwd = Path.cwd()
    env_file = cwd / ".env"

    logger.info(f"Device Server config loading...")
    logger.info(f"  Current working directory: {cwd}")
    logger.info(f"  Looking for .env at: {env_file}")
    logger.info(f"  .env exists: {env_file.exists()}")

    settings = DeviceServerSettings()

    # Log storage/DB settings (mask password)
    storage = settings.storage
    password_display = "***" if storage.password else "(empty)"
    logger.info(f"  TimescaleDB settings:")
    logger.info(f"    Host: {storage.host}")
    logger.info(f"    Port: {storage.port}")
    logger.info(f"    Database: {storage.name}")
    logger.info(f"    User: {storage.user}")
    logger.info(f"    Password: {password_display}")

    # Log relevant env vars
    logger.info(f"  Environment variables (TIMESCALE_*):")
    for key in sorted(os.environ.keys()):
        if key.startswith("TIMESCALE_"):
            value = os.environ[key]
            if "PASSWORD" in key.upper():
                value = "***"
            logger.info(f"    {key}={value}")

    return settings


# Convenience accessor
settings = get_device_server_settings()
