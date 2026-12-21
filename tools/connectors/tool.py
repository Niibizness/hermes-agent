#!/usr/bin/env python3
"""Connection lifecycle tool for hosted gateway accounts and plain MCP servers.

Disconnecting hosted accounts remains a portal-only user decision; plain MCP servers
can be installed, inspected, enabled, disabled, authorized, and removed behind user consent.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Optional

from tools.connectors.catalog_tool import MANAGE_CATALOG_SCHEMA, manage_catalog
from tools.connectors.gateway import config as gateway_config
from tools.connectors.managed import run_managed_action
from tools.connectors.mcp import run_mcp_operation
from tools.connectors.mcp_ops import build_mcp_status_rows
from tools.connectors.targets import (
    ALIAS_PATTERN,
    ALL_ACTIONS,
    HostedTarget,
    MCP_ACTIONS,
    MCP_NAME_PATTERN,
    McpTarget,
    STATUS_KINDS,
    STATUS_STATES,
    normalize_targets,
    parse_status_filter,
    status_query_matches,
    validate_action,
)
from tools.registry import registry, tool_error


def _filter_hosted_rows(rows: list[dict[str, Any]], *, state: Optional[str], query: Optional[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        name = str(row.get("connector") or row.get("name") or "")
        connected = bool(row.get("connected"))
        if state == "connected" and not connected:
            continue
        if state in ("needs_auth", "not_connected") and connected:
            continue
        if state in ("disabled", "error"):
            continue
        if query and not status_query_matches(query, name):
            continue
        out.append(row)
    return out


def _unified_status(
    managed: list[HostedTarget],
    mcp_targets: list[McpTarget],
    args: dict[str, Any],
    *,
    client_factory: Optional[Callable[[], Any]],
    session_id: Optional[str],
    tool_call_id: Optional[str],
    turn_id: Optional[str],
    connection_callback: Optional[Callable[[dict[str, Any]], Optional[str]]],
    connectors_available: Optional[Callable[[], bool]],
    card_surface: bool,
) -> str:
    flt, filter_error = parse_status_filter(args)
    if filter_error:
        return tool_error(filter_error)

    want_mcp = flt.kind in ("all", "mcp") or bool(mcp_targets)
    want_hosted = flt.kind in ("all", "hosted") and not (mcp_targets and not managed and flt.kind == "all")
    hosted_ready = True if connectors_available is None else bool(connectors_available())

    if flt.kind == "hosted" and not hosted_ready:
        return tool_error(
            "Hosted connectors are not available in this session (sign in to Nous Portal). "
            "Plain MCP servers can be checked with kind='mcp'."
        )

    payload: dict[str, Any] = {}
    if want_hosted and hosted_ready:
        raw_hosted = run_managed_action(
            "status", managed, args,
            client_factory=client_factory, session_id=session_id, tool_call_id=tool_call_id, turn_id=turn_id,
            connection_callback=connection_callback, connectors_available=connectors_available,
            card_surface=card_surface,
        )
        parsed = json.loads(raw_hosted)
        if "error" in parsed and not want_mcp:
            return raw_hosted
        if "error" in parsed:
            payload["hosted_error"] = parsed["error"]
        else:
            hosted_rows = parsed.get("connectors") or []
            if flt.state or flt.query:
                hosted_rows = _filter_hosted_rows(hosted_rows, state=flt.state, query=flt.query)
            payload["connectors"] = hosted_rows
            if parsed.get("unknown"):
                payload["unknown"] = parsed["unknown"]
            if parsed.get("hint"):
                payload["hint"] = parsed["hint"]
    elif want_hosted:
        payload["hosted_available"] = False

    if want_mcp:
        mcp_filter_names = [t.name for t in mcp_targets] or ([t.name for t in managed] if flt.kind == "mcp" else [])
        payload["mcp_servers"] = build_mcp_status_rows(mcp_filter_names, flt)
        payload.setdefault(
            "hint",
            "Use action 'install' with url or command to add a plain MCP server, "
            "'enable'/'disable'/'remove' to manage configured ones, or 'authorize' for OAuth.",
        )

    return json.dumps(payload, ensure_ascii=False)


def manage_connections(
    args: dict[str, Any],
    *,
    client_factory: Optional[Callable[[], Any]] = None,
    mcp_backend: Optional[Any] = None,
    session_id: Optional[str] = None,
    tool_call_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    connection_callback: Optional[Callable[[dict[str, Any]], Optional[str]]] = None,
    connectors_available: Optional[Callable[[], bool]] = None,
    card_surface: bool = False,
    client_redirect_uri: Optional[str] = None,
) -> str:
    action = str(args.get("action") or "status").strip().lower()
    managed, mcp_targets, target_error = normalize_targets(args.get("connectors"))
    if target_error:
        return tool_error(target_error)
    action_error = validate_action(action, managed, mcp_targets)
    if action_error:
        return tool_error(action_error)

    if action == "status":
        return _unified_status(
            managed, mcp_targets, args,
            client_factory=client_factory, session_id=session_id, tool_call_id=tool_call_id, turn_id=turn_id,
            connection_callback=connection_callback, connectors_available=connectors_available,
            card_surface=card_surface,
        )

    if action in MCP_ACTIONS:
        return run_mcp_operation(
            mcp_targets, action, backend=mcp_backend,
            connection_callback=connection_callback, session_id=session_id, tool_call_id=tool_call_id,
            client_redirect_uri=client_redirect_uri,
        )

    return run_managed_action(
        action, managed, args,
        client_factory=client_factory, session_id=session_id, tool_call_id=tool_call_id, turn_id=turn_id,
        connection_callback=connection_callback, connectors_available=connectors_available,
        card_surface=card_surface,
    )


MANAGE_CONNECTIONS_SCHEMA: dict[str, Any] = {
    "name": "manage_connections",
    "description": (
        "Check cached status for hosted accounts (Nous Portal) and plain MCP servers. "
        "Hosted: display, connect, reconnect, rename. Disconnect via portal/desktop only. "
        "Plain MCP (mcp:true): install/update via url or stdio command, enable, disable, remove, authorize. "
        "Use env_keys and ${VAR} for secrets. Never raw tokens or mcp-remote. Excludes plugin servers. "
        "Connector's tools present? Use them, no setup offer. Task clearly needs one disconnected app: call "
        "'connect' directly; card is not consent. Advice: explain tradeoffs, no card. Skipped row stays skipped. "
        "Changes need explicit consent. Cron/headless is read-only. Use connected tools via "
        "tool_describe/tool_call. After a skip or timeout, ask again only at user request."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(ALL_ACTIONS),
                "description": "Use hosted slugs for accounts and mcp:true targets for plain servers.",
                "default": "status",
            },
            "connectors": {
                "type": "array",
                "items": {
                    "anyOf": [
                        {"type": "string"},
                        {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "mcp": {
                                    "type": "boolean",
                                    "description": "True for plain MCP. False, omitted or bare slug means hosted.",
                                },
                                "url": {
                                    "type": "string",
                                    "description": "Remote HTTPS endpoint or http://localhost.",
                                },
                                "command": {
                                    "type": "string",
                                    "description": "Local stdio executable.",
                                },
                                "args": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Stdio arguments.",
                                },
                                "cwd": {
                                    "type": "string",
                                    "description": "Stdio working directory.",
                                },
                                "headers": {
                                    "type": "object",
                                    "additionalProperties": {"type": "string"},
                                    "description": "Remote HTTP headers. Use ${VAR} for secrets.",
                                },
                                "env": {
                                    "type": "object",
                                    "additionalProperties": {"type": "string"},
                                    "description": "Non-secret stdio environment.",
                                },
                                "env_keys": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Secret variable names for masked collection into .env.",
                                },
                                "auth": {
                                    "type": "string",
                                    "enum": ["oauth", "none"],
                                    "description": "Remote: 'oauth' for OAuth 2.1 PKCE.",
                                },
                                "alias": {
                                    "type": "string",
                                    "description": (
                                        "Hosted only: the account's name. One aliased target per call."
                                    ),
                                },
                                "to": {
                                    "type": "string",
                                    "pattern": ALIAS_PATTERN,
                                    "description": "Hosted rename only: the new account name.",
                                },
                            },
                            "required": ["name"],
                            "additionalProperties": False,
                        },
                    ]
                },
                "description": (
                    "Targets. Required for every action except status and display "
                    f"(plain MCP names match {MCP_NAME_PATTERN})."
                ),
            },
            "kind": {
                "type": "string",
                "enum": list(STATUS_KINDS),
                "description": "Status only. Default all.",
            },
            "state": {
                "type": "string",
                "enum": list(STATUS_STATES),
                "description": "Status only. Filter by state.",
            },
            "query": {
                "type": "string",
                "description": "Status only. Case-insensitive name substring.",
            },
            "force": {
                "type": "boolean",
                "description": "Reconnect only. Reauthorize even if connected to switch accounts.",
            },
        },
        "required": [],
    },
}


registry.register(
    name="manage_connections",
    toolset="connections",
    schema=MANAGE_CONNECTIONS_SCHEMA,
    handler=lambda args, **kw: manage_connections(
        args, session_id=kw.get("session_id"), tool_call_id=kw.get("tool_call_id"),
        connectors_available=gateway_config.connectors_available,
    ),
    emoji="🔗",
)

# Registry dispatch has no card callback, so it answers with the CLI pointer.
registry.register(
    name="manage_catalog",
    toolset="catalog",
    schema=MANAGE_CATALOG_SCHEMA,
    handler=lambda args, **kw: manage_catalog(args, session_id=kw.get("session_id")),
    emoji="🧩",
)
