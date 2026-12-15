"""Per-request context, filled by the request middleware and read by the
audit writer so business code does not have to pass request metadata around."""

from contextvars import ContextVar

request_id: ContextVar[str] = ContextVar("request_id", default="")
client_ip: ContextVar[str] = ContextVar("client_ip", default="")
user_agent: ContextVar[str] = ContextVar("user_agent", default="")
