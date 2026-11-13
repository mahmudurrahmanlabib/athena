"""`routes:` on chat connectors: send a product, severity, case kind, or notice kind to its own channel.

    routes:
      - {product: klasio, channel: C0KLASIO}
      - {severity: [sev1, sev2], channel: C0URGENT}
      - {kind: community, channel: C0COMMUNITY}
      - {notice: briefing, channel: C0LEADS}

Every condition in a route must match, and the first route that matches wins. A notice no route matches goes to the
connector's default. `product` matches the case's product record (products table), or its product name. Routes are
behind `features: {chat_routing: true}`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..products import ProductStore, slugify

if TYPE_CHECKING:
    from .base import Connector

log = logging.getLogger("athena.routing")

CONDITIONS = ("product", "severity", "kind", "notice")


@dataclass(frozen=True)
class Route:
    when: dict[str, frozenset[str]]
    target: str

    def matches(self, case: dict[str, Any] | None, notice: str | None, product_slugs: set[str]) -> bool:
        for key, wanted in self.when.items():
            if key == "notice":
                if notice not in wanted:
                    return False
            elif case is None:
                return False
            elif key == "product":
                if not product_slugs & wanted:
                    return False
            elif str(case.get(key) or "").lower() not in wanted:
                return False
        return True


class Routes:
    """Parsed `routes:` of one connector. `target` is the setting that names where a route sends: channel, chat_id, url."""

    def __init__(self, connector: Connector, target: str):
        self.connector = connector
        self.target = target
        self.routes: list[Route] = []
        for i, raw in enumerate(connector.setting("routes") or []):
            if not isinstance(raw, dict) or not raw.get(target):
                raise ValueError(f"connector '{connector.name}': route {i + 1} needs `{target}`")
            unknown = set(raw) - set(CONDITIONS) - {target}
            if unknown:
                raise ValueError(f"connector '{connector.name}': route {i + 1} has unknown key(s) {sorted(unknown)}; "
                                 f"use {', '.join(CONDITIONS)}")
            when = {}
            for key in CONDITIONS:
                if key in raw:
                    values = raw[key] if isinstance(raw[key], list) else [raw[key]]
                    when[key] = frozenset(slugify(str(v)) if key == "product" else str(v).lower() for v in values)
            if not when:
                raise ValueError(f"connector '{connector.name}': route {i + 1} has no condition ({', '.join(CONDITIONS)})")
            self.routes.append(Route(when, str(raw[target])))
        self._warned = False

    @property
    def active(self) -> bool:
        if not self.routes:
            return False
        if self.connector.ctx.config.feature("chat_routing"):
            return True
        if not self._warned:
            log.warning("connector %s has routes, but they're off until `features: {chat_routing: true}`", self.connector.name)
            self._warned = True
        return False

    def pick(self, case: dict[str, Any] | None, notice: str | None) -> str | None:
        """The first matching route's target, or None for the connector's default."""
        if not self.active:
            return None
        slugs = set()
        if case is not None:
            if case.get("product"):
                slugs.add(slugify(str(case["product"])))
            record = ProductStore(self.connector.ctx.db).get(case.get("product_id"))
            if record is not None:
                slugs.add(record.slug)
        return next((r.target for r in self.routes if r.matches(case, notice, slugs)), None)
