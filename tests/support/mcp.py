"""An MCP client that starts `navis mcp` the way AI tools do."""

import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters, stdio_client
from mcp.types import TextContent

NAVIS = str(Path(sys.executable).with_name("navis"))


@asynccontextmanager
async def tools(environment: dict[str, str], errors: Path) -> AsyncGenerator[Client]:
    """`errors` receives what the server writes to its standard error."""
    command = StdioServerParameters(command=NAVIS, args=["mcp"], env=environment)
    with errors.open("a") as log:
        async with Client(stdio_client(command, errlog=log)) as client:
            yield client


async def ask(client: Client, tool: str, **arguments: Any) -> Any:
    """What the tool returned. Fails if it reported an error."""
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    return result.structured_content


async def ask_in_vain(client: Client, tool: str, **arguments: Any) -> str:
    """The message of the error that the tool reported."""
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    assert result.structured_content is None
    (content,) = result.content
    assert isinstance(content, TextContent)
    return content.text
