"""测试 MCP server 握手和工具列表"""
import asyncio
from mcp.client.streamable_http import streamablehttp_client
from mcp import ClientSession


async def main():
    async with streamablehttp_client("http://127.0.0.1:8002/mcp") as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("=== MCP 连接成功，可用工具 ===")
            for t in tools.tools:
                print(f"  - {t.name}: {t.description[:80]}")


asyncio.run(main())
