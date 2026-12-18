"""Use only the session-scoped T3 MCP connection supplied by the ACP client."""

import asyncio
import json
import os
from contextlib import asynccontextmanager


@asynccontextmanager
async def connect(spec):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    if spec.get("name") != "t3-code" or "acp-mcp-bridge" not in spec.get("args", []):
        raise ValueError("Expected T3 session bridge")
    env = {
        item["name"]: item["value"]
        for item in spec.get("env", [])
        if item["name"].startswith("T3_ACP_MCP_") or item["name"] == "ELECTRON_RUN_AS_NODE"
    }
    env.update(TMPDIR=os.environ["TMPDIR"], ELECTRON_RUN_AS_NODE="1")
    params = StdioServerParameters(command=spec["command"], args=spec["args"], env=env)
    with open(os.devnull, "w") as devnull:
        async with stdio_client(params, errlog=devnull) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                yield client


async def invoke(spec, tool, args, model, request_id):
    async with asyncio.timeout(45):
        async with connect(spec) as client:
            allowed = {tool.name for tool in (await client.list_tools()).tools}
            if tool not in allowed:
                return False, "This T3 session does not offer " + tool
            if tool == "delegate_task":
                params = {
                    "task": args["task"],
                    "title": str(args.get("title", "AGY task"))[:80],
                    "mode": "async",
                    "isolation": "shared",
                    "clientRequestId": request_id,
                    "target": {"providerInstanceId": "agy-at-home", "model": model},
                }
            elif tool == "orchestrator_capabilities":
                params = {"search": "neon"}
            else:
                raise ValueError("Unsupported T3 tool")
            result = await client.call_tool(tool, params)
            if result.is_error:
                return False, "T3 refused the request. Check the T3 activity panel."
            data = result.structured_content
            if data is None:
                data = json.loads(result.content[0].text)
            if tool == "delegate_task":
                return (
                    True,
                    str(data.get("link") or "Task accepted by T3") + "\n" + str(data.get("next", "")),
                )
            return (
                True,
                json.dumps(
                    {
                        "canDelegate": "delegate_task" in allowed,
                        "availableProviders": [
                            item["providerInstanceId"] for item in data.get("providers", [])
                        ],
                    }
                ),
            )
