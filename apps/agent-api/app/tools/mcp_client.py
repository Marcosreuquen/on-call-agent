import asyncio
import json
import sys

from langchain_core.tools import StructuredTool
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.config.settings import MCP_SERVER
from app.domain.incidents import Alert, Evidence
from app.observability.redaction import redact, redact_data


async def collect(alert: Alert, emit, seconds: float) -> list[Evidence]:
    requested = {
        "get_service_info": {"service_name": alert.service},
        "get_incident_logs": {"incident_id": alert.alert_id},
        "get_runbook": {"service_name": alert.service},
        "search_previous_incidents": {"query": alert.summary},
    }
    server = StdioServerParameters(command=sys.executable, args=[str(MCP_SERVER)], env={})
    evidence = []
    async with asyncio.timeout(seconds), stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            discovered = {tool.name: tool for tool in (await session.list_tools()).tools}
            emit("mcp_discovered", transport="stdio", server="incident-context", tools=sorted(discovered))
            for name, arguments in requested.items():
                meta = discovered[name]

                def wrap(remote_name):
                    async def call(**kwargs):
                        response = await session.call_tool(remote_name, kwargs)
                        if response.isError:
                            raise RuntimeError("MCP reported a tool error")
                        if response.structuredContent is not None:
                            return response.structuredContent["result"]
                        payload = [json.loads(item.text) for item in response.content if item.type == "text"]
                        if len(payload) == 1 and isinstance(payload[0], list):
                            return payload[0]
                        return payload
                    return call

                tool = StructuredTool(name=name, description=meta.description or name,
                                      args_schema=meta.inputSchema, coroutine=wrap(name))
                entries = await tool.ainvoke(arguments)
                emit("tool_called", tool=name, transport="mcp_stdio", count=len(entries))
                for item in entries:
                    contents = item["text"]
                    if name == "get_incident_logs":
                        contents = json.dumps(redact_data(json.loads(contents)))
                    else:
                        contents = redact(contents)
                    if len(contents) <= 4000:
                        evidence.append(Evidence(ref=item["ref"], text=contents, source=name))
    return evidence
