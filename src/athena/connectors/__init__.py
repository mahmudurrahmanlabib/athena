"""Importing this package registers every built-in connector type."""

from . import (  # noqa: F401
    chatops,
    chatwoot,
    crisp,
    discord,
    elevenlabs,
    email,
    feeds,
    freescout,
    github,
    marketplace,
    mattermost,
    monitoring,
    slack,
    telegram,
    webwatch,
)
from .base import REGISTRY, Connector, ConnectorContext, ConnectorSet, Delivery, WebhookReply, register

__all__ = ["REGISTRY", "Connector", "ConnectorContext", "ConnectorSet", "Delivery", "WebhookReply", "register"]
