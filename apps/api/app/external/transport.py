"""Official MCP 1.30 Streamable HTTP, with AgentHub's OAuth boundary."""
from __future__ import annotations

from urllib.parse import urlsplit

import anyio
from fastapi import HTTPException
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.external import oauth, service
from app.external.schemas import GetOperationInput, ListProjectsInput, SubmitTaskInput
from app.orchestration_service import OrchestrationServiceError
from app.work_graph_service import WorkGraphServiceError


TOOL_SPECS = {
    "agenthub_list_projects": (ListProjectsInput, service.list_projects,
        "List only projects and actions explicitly approved for this connection.", True),
    "agenthub_submit_task": (SubmitTaskInput, service.submit_task,
        "Delegate one read-only review to the project's prepared machine. Starts at most one attempt with a bounded budget. "
        "Use the same request_key on retries. Human verification and acceptance remain required.", False),
    "agenthub_get_operation": (GetOperationInput, service.get_operation,
        "Read the status and bounded report of a task created by this connection.", True),
}


class ExternalMCPTransport:
    def __init__(self, app) -> None:
        self.app = app
        self.issuer = oauth.issuer_from_settings(app.state.settings)
        self.resource = self.issuer + "/mcp"
        self.server = Server("AgentHub", version="1.0", instructions="Use only the approved project IDs. Tasks run read-only and need human acceptance.")
        self.manager = StreamableHTTPSessionManager(
            self.server, stateless=True, json_response=True, max_request_body_size=128 * 1024,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[urlsplit(self.issuer).netloc], allowed_origins=[self.issuer],
            ),
        )

        @self.server.list_tools()
        async def list_tools():
            request = self.server.request_context.request
            await anyio.to_thread.run_sync(self._authenticate, request)
            return [types.Tool(name=name, description=description, inputSchema=model.model_json_schema(),
                annotations=types.ToolAnnotations(readOnlyHint=read_only, destructiveHint=False,
                    idempotentHint=True, openWorldHint=False))
                for name, (model, _, description, read_only) in TOOL_SPECS.items()]

        @self.server.call_tool()
        async def call_tool(name: str, arguments: dict):
            request = self.server.request_context.request
            return await anyio.to_thread.run_sync(self._call_tool, request, name, arguments)

    def run(self):
        return self.manager.run()

    def _bearer(self, request: Request) -> str:
        value = request.headers.get("authorization", "") if request is not None else ""
        if not value.lower().startswith("bearer "):
            raise oauth.OAuthError("invalid_token", status=401)
        return value.split(" ", 1)[1]

    def _authenticate(self, request: Request) -> None:
        with self.app.state.SessionLocal() as db:
            oauth.authenticate(db, self._bearer(request), self.resource)

    @staticmethod
    def _error(code: str):
        return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=code)])

    def _call_tool(self, request: Request, name: str, arguments: dict):
        spec = TOOL_SPECS.get(name)
        if spec is None:
            return self._error("EXTERNAL_TOOL_NOT_FOUND")
        model, handler, _, _ = spec
        try:
            payload = model.model_validate(arguments)
        except ValidationError:
            return self._error("EXTERNAL_TOOL_INPUT_INVALID")
        # One retry resolves only the unique operation race; it never changes its key.
        for attempt in range(2):
            with self.app.state.SessionLocal() as db:
                try:
                    principal = oauth.authenticate(db, self._bearer(request), self.resource)
                    result = handler(db, principal, payload)
                    db.commit()
                    return result
                except IntegrityError:
                    db.rollback()
                    if attempt == 0 and name == "agenthub_submit_task":
                        continue
                    return self._error("EXTERNAL_CONCURRENT_CHANGE")
                except oauth.OAuthError:
                    db.rollback()
                    return self._error("EXTERNAL_AUTHORIZATION_REVOKED")
                except HTTPException as exc:
                    db.rollback()
                    return self._error(exc.detail.get("code", "EXTERNAL_ACCESS_DENIED") if isinstance(exc.detail, dict) else "EXTERNAL_ACCESS_DENIED")
                except (OrchestrationServiceError, WorkGraphServiceError):
                    db.rollback()
                    return self._error("EXTERNAL_ENVIRONMENT_NOT_READY")
                except Exception:
                    db.rollback()
                    return self._error("EXTERNAL_OPERATION_FAILED")
        return self._error("EXTERNAL_CONCURRENT_CHANGE")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        if not self.app.state.settings.external_mcp_enabled:
            await JSONResponse({"error": "not_found"}, status_code=404)(scope, receive, send)
            return
        request = Request(scope, receive)
        try:
            await anyio.to_thread.run_sync(self._authenticate, request)
        except oauth.OAuthError:
            await JSONResponse({"error": "invalid_token"}, status_code=401, headers={
                "WWW-Authenticate": f'Bearer resource_metadata="{self.issuer}/.well-known/oauth-protected-resource"',
                "Cache-Control": "no-store",
            })(scope, receive, send)
            return
        await self.manager.handle_request(scope, receive, send)


def build_mcp_transport(app) -> ExternalMCPTransport:
    return ExternalMCPTransport(app)
