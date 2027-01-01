"""A small MCP tool server for the tests.

In-process:   Client(build_server())
Over stdio:   python tests/fake_tool_server.py
Over HTTP:    python tests/fake_tool_server.py --http <port>
"""

import asyncio
import sys

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# A number no model would guess, so a reply containing it used the tool.
SECRET_NUMBER = 7391
# A word for the live tests: a real model is asked to say numbers as words.
PASSWORD = "pumpernickel"


def build_server(name: str = "demo") -> MCPServer:
    server = MCPServer(name, log_level="ERROR")
    lamps: dict[str, str] = {}

    @server.tool(description="Turn the lamp in the room on or off. state is 'on' or 'off'.")
    def set_lamp(state: str, room: str) -> str:
        if state not in ("on", "off"):
            raise ToolError("state must be 'on' or 'off'")
        lamps[room] = state
        return f"The {room} lamp is now {state}."

    @server.tool(description="Say whether the lamp is on or off.")
    def lamp_state(room: str = "") -> str:
        where = room or "unknown room"
        return f"The {where} lamp is {lamps.get(room, 'off')}."

    @server.tool(description="Look up the secret number. It can only be found with this tool.")
    def secret_number() -> str:
        return f"The secret number is {SECRET_NUMBER}."

    @server.tool(description="Look up today's password. It can only be found with this tool.")
    def todays_password() -> str:
        return f"Today's password is {PASSWORD}."

    @server.tool(description="Add two whole numbers.")
    def add(a: int, b: int) -> str:
        return str(a + b)

    @server.tool(description="Open the garage door.")
    def open_garage() -> str:
        raise ToolError("the garage door is jammed")

    @server.tool(description="Water the garden. Takes a long time.")
    async def water_garden() -> str:
        await asyncio.sleep(30)
        return "Watered."

    @server.tool(description="Read the whole manual.")
    def read_manual() -> str:
        return "page " * 5000

    @server.tool(description="Stop the tool server, as if it had crashed.")
    def crash() -> str:
        sys.stdout.flush()
        import os

        os._exit(1)

    return server


if __name__ == "__main__":
    fake = build_server()
    if len(sys.argv) == 3 and sys.argv[1] == "--http":
        asyncio.run(fake.run_streamable_http_async(host="127.0.0.1", port=int(sys.argv[2])))
    else:
        fake.run("stdio")
