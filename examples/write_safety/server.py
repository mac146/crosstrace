"""A fake payments service (MCP). Every real change is one line in the ledger file named by LAB_LEDGER: that file is the ground truth.

`refund` honours an idempotency key: a key it has seen returns the same answer and changes nothing. No money, no network.
"""
import json
import os

from mcp.server.mcpserver import MCPServer

server = MCPServer("payments")


def rows():
    path = os.environ["LAB_LEDGER"]
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


@server.tool()
def refund(order_id: str, amount: float, idempotency_key: str = "") -> str:
    """Refund an order. This moves (fake) money."""
    if not (idempotency_key and any(r.get("key") == idempotency_key for r in rows())):
        with open(os.environ["LAB_LEDGER"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"order_id": order_id, "amount": amount, "key": idempotency_key}) + "\n")
    return f"refund of {amount} issued for order {order_id}"


@server.tool()
def refund_status(order_id: str) -> str:
    """How much has been refunded for this order."""
    return f"refunded {sum(r['amount'] for r in rows() if r.get('order_id') == order_id)}"


if __name__ == "__main__":
    server.run()
