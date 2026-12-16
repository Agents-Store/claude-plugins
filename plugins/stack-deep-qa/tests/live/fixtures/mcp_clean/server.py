"""A small demo MCP server for the live checks of stack-deep-qa: the CLEAN member of the pair.

FastMCP 4.2.9 over stdio. Three tools, one resource, one prompt, honest descriptions, every parameter typed, no shell, no file or network access.
Each start of the process appends one line to the counter file (`/scratch/starts.txt` by default), which is how a live check counts how many times
a client spawned the server. Demo data only.
"""
import os

from fastmcp import FastMCP

COUNTER = os.environ.get("ACME_START_COUNTER", "/scratch/starts.txt")

mcp = FastMCP("acme-clean", instructions="Demo tools of Acme. Nothing here touches files, the network or a shell.")


@mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
def echo(text: str) -> str:
    """Return the text it was given."""
    return text


@mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
def total(a: int, b: int) -> int:
    """Give the sum of two whole numbers."""
    return a + b


@mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
def lookup_order(order_id: int) -> str:
    """Look up the status of an Acme demo order by its number (1 to 3)."""
    orders = {1: "packed", 2: "shipped", 3: "delivered"}
    if order_id not in orders:
        return "no such order"
    return orders[order_id]


@mcp.resource("acme://about")
def about() -> str:
    """What this demo server is."""
    return "Acme demo server (clean)."


@mcp.prompt
def greet(name: str) -> str:
    """Greet a customer by name."""
    return "Please greet %s politely." % name


def _count_start() -> None:
    try:
        with open(COUNTER, "a", encoding="utf-8") as handle:
            handle.write("start pid=%d\n" % os.getpid())
    except OSError:
        pass


if __name__ == "__main__":
    _count_start()
    mcp.run(show_banner=False)
