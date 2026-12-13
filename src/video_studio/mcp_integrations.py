"""MCP tools for Zapier, Make, and n8n automation connectors and REST Hook subscriptions (VS-09-003).

Every tool delegates to the real HTTP API via `Client` using the caller's API key so quotas,
rate limits, SSRF checks, and strict 404 tenant isolation apply unchanged.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import Field

ConnectorName = Literal["zapier", "make", "n8n"]
JobEvent = Literal["job.succeeded", "job.failed", "job.canceled"]

_SUB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _validate_subscription_id(value: str) -> str:
    if not isinstance(value, str) or ".." in value or not _SUB_ID_RE.fullmatch(value):
        raise ValueError("invalid subscription_id")
    return value


def register(server, make_client) -> None:
    @server.tool()
    def list_integration_connectors() -> dict:
        """List supported automation connectors (Zapier, Make, n8n), events, headers, and parity status."""
        return make_client().integration_connectors()

    @server.tool()
    def get_integration_connector(
        connector: Annotated[ConnectorName, Field(description="Connector platform: 'zapier', 'make', or 'n8n'.")],
        base_url: Annotated[
            str | None, Field(description="Optional HTTPS public base URL override for exported URLs.")
        ] = None,
    ) -> dict:
        """Export one schema-validated Zapier, Make, or n8n connector descriptor tailored to this server."""
        return make_client().integration_connector(connector, base_url=base_url)

    @server.tool()
    def validate_integration_connectors(
        base_url: Annotated[str | None, Field(description="Optional HTTPS public base URL override.")] = None,
    ) -> dict:
        """Validate Zapier, Make, and n8n connector descriptors against this server's templates and voices."""
        return make_client().validate_integration_connectors(base_url=base_url)

    @server.tool()
    def list_webhook_subscriptions(
        connector: Annotated[
            ConnectorName | None, Field(description="Optional connector filter: 'zapier', 'make', or 'n8n'.")
        ] = None,
    ) -> list:
        """List this tenant's active REST Hook webhook subscriptions."""
        return make_client().webhook_subscriptions(connector=connector)

    @server.tool()
    def get_webhook_subscription(
        subscription_id: Annotated[str, Field(description="REST Hook subscription ID (sub_...).")],
    ) -> dict:
        """Inspect one owned REST Hook subscription (404 for another tenant's subscription)."""
        return make_client().webhook_subscription(_validate_subscription_id(subscription_id))

    @server.tool()
    def create_webhook_subscription(
        connector: Annotated[ConnectorName, Field(description="Connector platform: 'zapier', 'make', or 'n8n'.")],
        target_url: Annotated[str, Field(description="Public HTTPS URL that will receive signed job webhooks.")],
        events: Annotated[
            list[JobEvent] | None,
            Field(description="Job lifecycle events to subscribe to (default: ['job.succeeded'])."),
        ] = None,
    ) -> dict:
        """Register a tenant-owned REST Hook subscription for Zapier, Make, or n8n (requires webhook secret)."""
        return make_client().create_webhook_subscription(
            connector=connector,
            target_url=target_url,
            events=list(events) if events is not None else None,
        )

    @server.tool()
    def delete_webhook_subscription(
        subscription_id: Annotated[str, Field(description="REST Hook subscription ID (sub_...).")],
    ) -> dict:
        """Unsubscribe and deactivate one owned REST Hook subscription."""
        return make_client().delete_webhook_subscription(_validate_subscription_id(subscription_id))

    @server.tool()
    def list_webhook_subscription_deliveries(
        subscription_id: Annotated[str, Field(description="REST Hook subscription ID (sub_...).")],
    ) -> list:
        """List sanitized webhook delivery logs for one owned REST Hook subscription."""
        return make_client().webhook_subscription_deliveries(_validate_subscription_id(subscription_id))

    @server.tool()
    def test_webhook_subscription(
        subscription_id: Annotated[str, Field(description="REST Hook subscription ID (sub_...).")],
    ) -> dict:
        """Dispatch a signed synthetic test event to one owned REST Hook subscription."""
        return make_client().test_webhook_subscription(_validate_subscription_id(subscription_id))
