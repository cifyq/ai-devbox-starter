"""Bounded Streamable HTTP MCP sessions for approved Studio endpoints."""

from contextlib import ExitStack
from http.client import HTTPException
import json
from math import isfinite
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from common import MCP_PROVIDERS, JobError, MissingConnection, TOOL_NAME, connection, json_line, origin, redact, redaction_values
from connectors import NoRedirect, endpoint_for

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
RESPONSE_LIMIT = 256 * 1024
ARGUMENT_LIMIT = 12 * 1024
TOOL_RESULT_LIMIT = 24 * 1024
INVENTORY_LIMIT = 64 * 1024


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON property.")
    return result


def invalid_number(_value):
    raise ValueError("Invalid JSON number.")


def finite_number(value):
    number = float(value)
    if not isfinite(number):
        invalid_number(value)
    return number


def decode_json(data):
    return json.loads(data, object_pairs_hook=unique_fields, parse_float=finite_number, parse_constant=invalid_number)


def tool_name(value):
    return isinstance(value, str) and TOOL_NAME.fullmatch(value) is not None


def bound_tool_result(evidence):
    if len(json_line(evidence)) <= TOOL_RESULT_LIMIT:
        return evidence
    texts = evidence["text"]
    structured = evidence.pop("structuredContent")
    if not texts and structured is not None:
        texts = [json.dumps(structured, ensure_ascii=False, separators=(",", ":"))]

    evidence["text"] = []
    evidence["truncated"] = True
    remaining = TOOL_RESULT_LIMIT - len(json_line(evidence))
    for text in texts:
        # Account for JSON escaping as well as the comma that separates text blocks.
        size = len(json_line(text))
        if size > remaining:
            if remaining > 4:
                # The truncated string is only a preview. Its source bytes remain in the MCP service.
                preview = text[:remaining - 3]
                while len(json_line(preview)) > remaining and preview:
                    preview = preview[:len(preview) // 2]
                if preview:
                    evidence["text"].append(preview)
            break
        evidence["text"].append(text)
        remaining -= size
    return evidence


def read_rpc(response, request_id):
    media = response.headers.get_content_type()
    if media == "application/json":
        raw = response.read(RESPONSE_LIMIT + 1)
        if len(raw) > RESPONSE_LIMIT:
            raise JobError("The MCP response exceeds the size limit.")
        return decode_json(raw.decode("utf-8"))
    if media != "text/event-stream":
        raise JobError("The MCP endpoint must return JSON or a Streamable HTTP event stream.")
    remaining = RESPONSE_LIMIT
    fields = []
    while remaining > 0:
        raw = response.readline(remaining + 1)
        remaining -= len(raw)
        if not raw or remaining < 0:
            break
        line = raw.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            fields.append(line[5:].removeprefix(b" "))
        elif not line and fields:
            event = b"\n".join(fields)
            fields.clear()
            if not event:
                continue
            message = decode_json(event.decode("utf-8"))
            if isinstance(message, dict) and "method" in message and "id" in message:
                raise JobError("The MCP server requested an unsupported client capability.")
            if isinstance(message, dict) and "method" not in message and message.get("id") == request_id:
                return message
    if remaining <= 0:
        raise JobError("The MCP event stream exceeds the size limit.")
    raise JobError("The MCP event stream ended before the requested result arrived.")


class McpClient:
    def __init__(self, url, alias, grants, mcp_origins, http_origins):
        target = origin(url)
        if target not in mcp_origins or urlsplit(url).query:
            raise JobError("The MCP URL must be on an administrator-approved HTTP origin and have no query.")
        self.url = url
        self.headers = {"Accept": "application/json, text/event-stream", "User-Agent": "Devbox-Studio"}
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.request_id = 0
        self.session_id = None
        grant = connection(grants, alias, MCP_PROVIDERS, optional=True)
        if grant:
            is_mcp = grant["provider"] == "mcp"
            endpoint = endpoint_for(grant, mcp_origins if is_mcp else http_origins)
            if not endpoint or origin(endpoint) != target:
                raise JobError("The MCP connection is bound to a different origin.")
            if is_mcp and urlsplit(endpoint).path:
                raise JobError("MCP credentials must be bound to an origin without an endpoint path.")
            self.headers["Authorization"] = "Bearer " + grant["secret"]

    def __enter__(self):
        try:
            result = self.rpc("initialize", {
                "protocolVersion": PROTOCOL_VERSIONS[0],
                "capabilities": {},
                "clientInfo": {"name": "Devbox Studio", "version": "1.0"},
            })
            version = result.get("protocolVersion")
            if version not in PROTOCOL_VERSIONS:
                raise JobError("The MCP server requires an unsupported protocol version.")
            self.headers["MCP-Protocol-Version"] = version
            capabilities = result.get("capabilities")
            if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
                raise JobError("The MCP server did not advertise tool support.")
            self.rpc("notifications/initialized", notification=True)
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *_args):
        self.close()

    def close(self):
        if self.session_id is not None:
            request = Request(self.url, method="DELETE", headers=self.headers)
            try:
                with self.opener.open(request, timeout=2):
                    pass
            except HTTPError as error:
                error.close()
            except (OSError, HTTPException):
                pass
            self.session_id = None

    def rpc(self, method, params=None, *, notification=False):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notification:
            self.request_id += 1
            message["id"] = self.request_id
        request = Request(self.url, data=json_line(message), method="POST",
                          headers={**self.headers, "Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=12) as response:
                if method == "initialize":
                    session = response.headers.get("MCP-Session-Id")
                    if session is not None:
                        if not 1 <= len(session) <= 256 or any(not 33 <= ord(char) <= 126 for char in session):
                            raise JobError("The MCP server returned an invalid session ID.")
                        self.session_id = session
                        self.headers["MCP-Session-Id"] = session
                if notification:
                    if response.status != 202:
                        raise JobError("The MCP server did not acknowledge initialization.")
                    return None
                reply = read_rpc(response, self.request_id)
        except HTTPError as error:
            error.close()
            if error.code in (401, 403):
                raise MissingConnection(f"The MCP server refused its connection with HTTP {error.code}.") from None
            raise JobError(f"The MCP endpoint returned HTTP {error.code}.") from None
        except (URLError, OSError, HTTPException):
            raise JobError("The MCP endpoint did not complete the request.") from None
        except (ValueError, RecursionError):
            raise JobError("The MCP endpoint returned invalid JSON.") from None
        if (not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0" or type(reply.get("id")) is not int
                or reply["id"] != self.request_id or "method" in reply):
            raise JobError("The MCP response did not identify the outstanding request.")
        if "error" in reply:
            raise JobError(f"The MCP server rejected {method}.")
        if not isinstance(reply.get("result"), dict):
            raise JobError(f"The MCP server returned no valid {method} result.")
        return reply["result"]

    def tools(self):
        inventory = {}
        cursor = None
        cursors = set()
        for _ in range(8):
            result = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            rows = result.get("tools")
            if not isinstance(rows, list) or len(inventory) + len(rows) > 512:
                raise JobError("The MCP server returned an invalid or oversized tool list.")
            for tool in rows:
                name = tool.get("name") if isinstance(tool, dict) else None
                if not tool_name(name) or name in inventory:
                    raise JobError("The MCP server returned an invalid or duplicate tool name.")
                inventory[name] = tool
            cursor = result.get("nextCursor")
            if cursor is None:
                return inventory
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024 or cursor in cursors:
                raise JobError("The MCP server returned an invalid pagination cursor.")
            cursors.add(cursor)
        raise JobError("The MCP server tool list exceeds eight pages.")


class ProfileTools:
    def __init__(self, stack: ExitStack, servers, grants, mcp_origins, http_origins):
        self.clients = {}
        self.available = {}
        self.secrets = redaction_values(grants)
        for server in servers:
            name = server.get("name")
            tools = server.get("tools")
            if not isinstance(name, str) or not name.strip() or len(name) > 120 or name in self.clients:
                raise JobError("MCP server names must be unique.")
            if not isinstance(tools, list) or len(tools) > 32 or not all(tool_name(tool) for tool in tools):
                raise JobError("Choose up to 32 valid tools for each MCP server.")
            if len(set(tools)) != len(tools):
                raise JobError("Each MCP tool can only be selected once per server.")
            client = stack.enter_context(McpClient(server.get("url"), server.get("connection"), grants, mcp_origins, http_origins))
            inventory = client.tools()
            if client.session_id is not None:
                self.secrets.extend(redaction_values([{"secret": client.session_id}]))
            self.clients[name] = client
            self.available[name] = listed = {}
            for tool in tools:
                if tool not in inventory:
                    raise JobError("A selected MCP tool is no longer available. Test the profile and update its selection.")
                entry = inventory[tool]
                schema = entry.get("inputSchema")
                description = entry.get("description", "")
                if not isinstance(schema, dict) or not isinstance(description, str):
                    raise JobError("A selected MCP tool returned invalid metadata.")
                listed[tool] = {"description": description, "inputSchema": schema}
        # Bound the schema material sent to the provider independently of MCP's wire limit.
        names = {name: list(tools) for name, tools in self.available.items()}
        if redact(names, self.secrets) != names:
            raise JobError("The selected MCP names contain credential material.")
        self.catalog = redact(self.available, self.secrets)
        if len(json_line(self.catalog)) > INVENTORY_LIMIT:
            raise JobError("The selected MCP tool descriptions and schemas exceed the prompt limit. Select fewer tools.")

    def published_names(self):
        return {name: list(tools) for name, tools in self.available.items()}

    def call(self, request):
        if not isinstance(request, dict) or request.keys() != {"server", "name", "arguments"}:
            raise JobError("The agent returned an invalid MCP tool request.")
        server, name, arguments = request["server"], request["name"], request["arguments"]
        if not isinstance(server, str) or not tool_name(name) or name not in self.catalog.get(server, {}):
            raise JobError("The agent requested an MCP tool that this profile has not approved.")
        if not isinstance(arguments, dict) or len(json_line(arguments)) > ARGUMENT_LIMIT:
            raise JobError("The agent's MCP arguments must be a bounded JSON object.")
        if redact(arguments, self.secrets) != arguments:
            raise JobError("The agent's MCP arguments contain credential material.")
        try:
            result = self.clients[server].rpc("tools/call", {"name": name, "arguments": arguments})
        except MissingConnection as exc:
            raise JobError("The MCP tool's connection failed during a call. Check the connection and any external effects before starting a new run.") from exc
        content = result.get("content", [])
        if not isinstance(content, list):
            raise JobError("The MCP tool returned invalid content.")
        # References, resources, binaries and server-provided instructions are never followed.
        texts = [item["text"] for item in content if isinstance(item, dict) and item.get("type") == "text"
                 and isinstance(item.get("text"), str)]
        structured = result.get("structuredContent")
        if structured is not None and not isinstance(structured, dict):
            raise JobError("The MCP tool returned invalid structured content.")
        evidence = redact({"server": server, "name": name, "isError": result.get("isError") is True,
                           "text": texts, "structuredContent": structured}, self.secrets)
        return bound_tool_result(evidence)
