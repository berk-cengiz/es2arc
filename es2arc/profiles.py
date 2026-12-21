"""Field profiles: which field of an ES document goes to which core column.

For each core column, field paths are given to try in order; the first one found is used.
Paths are resolved in both nested (`{"source": {"ip": ...}}`) and flat (`{"source.ip": ...}`) form.
"""

from __future__ import annotations

from .i18n import _

# Core columns (excluding ts and es_*). The order is the order in the Parquet schema.
CORE_FIELDS = (
    "app", "host", "level", "src_ip", "user", "action",
    "url", "status", "trace_id", "message",
)

PROFILES: dict[str, dict[str, list[str]]] = {
    # Elastic Common Schema (Filebeat, Elastic APM, ecs-logging libraries)
    "ecs": {
        "app": ["service.name", "labels.app", "app"],
        "host": ["host.name", "host.hostname"],
        "level": ["log.level", "level"],
        "src_ip": ["source.ip", "client.ip", "client.address"],
        "user": ["user.name", "user.id"],
        "action": ["event.action"],
        "url": ["url.original", "url.path"],
        "status": ["http.response.status_code"],
        "trace_id": ["trace.id"],
        "message": ["message"],
    },
    # Serilog Elasticsearch sink (.NET): properties under `fields.*`, `messageTemplate`, `renderings`
    "serilog": {
        "app": ["fields.Application", "fields.ApplicationName", "fields.AppName"],
        "host": ["fields.MachineName", "fields.Host"],
        "level": ["level"],
        "src_ip": ["fields.IpAddress", "fields.ClientIp", "fields.RemoteIpAddress"],
        "user": ["fields.UserName", "fields.User", "fields.UserId"],
        "action": ["fields.ActionName", "fields.EventId.Name"],
        "url": ["fields.RequestPath", "fields.Path", "fields.Uri"],
        "status": ["fields.StatusCode"],
        "trace_id": ["fields.RequestId", "fields.TraceId", "fields.CorrelationId"],
        "message": ["message"],
    },
    # Common field names for hand-written application logs
    "generic": {
        "app": ["app", "application", "service", "appName"],
        "host": ["host", "hostname", "machineName"],
        "level": ["level", "severity", "logLevel", "loglevel"],
        "src_ip": ["ip", "client_ip", "clientIp", "remote_addr", "src_ip", "ipAddress"],
        "user": ["user", "username", "userName", "user_id", "userId"],
        "action": ["action", "event", "operation"],
        "url": ["url", "path", "uri", "requestPath"],
        "status": ["status", "status_code", "statusCode"],
        "trace_id": ["trace_id", "traceId", "correlation_id", "correlationId"],
        "message": ["message", "msg"],
    },
}


def resolve_mapping(profile: str, overrides: dict[str, list[str]] | None = None) -> dict[str, list[str]]:
    if profile not in PROFILES:
        raise KeyError(_("unknown profile: {profile} (available: {available})",
                         profile=profile, available=", ".join(PROFILES)))
    mapping = {k: list(v) for k, v in PROFILES[profile].items()}
    for col, paths in (overrides or {}).items():
        if col not in CORE_FIELDS:
            raise KeyError(_("unknown core column: {col} (available: {available})",
                             col=col, available=", ".join(CORE_FIELDS)))
        # Source-specific paths are tried first; profile paths remain as fallback.
        mapping[col] = list(paths) + [p for p in mapping.get(col, []) if p not in paths]
    return mapping
