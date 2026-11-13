"""Importing this package registers every built-in connector type."""

from . import chatops, chatwoot, crisp, elevenlabs, email, feeds, freescout, github, marketplace, monitoring, telegram, webwatch  # noqa: F401
from .base import REGISTRY, Connector, ConnectorContext, ConnectorSet, Delivery, register

__all__ = ["REGISTRY", "Connector", "ConnectorContext", "ConnectorSet", "Delivery", "register"]
