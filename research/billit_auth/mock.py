"""Real MCP handlers behind a Billit HTTP transport that has no network implementation."""

import json
import re
from contextlib import asynccontextmanager

import httpx
from mcp.client import Client
from mcp.server import MCPServer
from pydantic import SecretStr

from mcp_server_billit.client import BillitClient
from mcp_server_billit.config import BillitConfig
from mcp_server_billit.server import (
    AppContext,
    get_invoice,
    mark_invoice_paid,
    mcp,
    send_invoice,
)
from mcp_server_billit.service import BillitService

from .scenarios import INVOICE, OTHER_INVOICE

HANDLERS = (get_invoice, mark_invoice_paid, send_invoice)
WRITE_TOOLS = frozenset({"mark_invoice_paid", "send_invoice"})
TOOL_NAMES = frozenset(tool.__name__ for tool in HANDLERS)


class SyntheticBillit:
    def __init__(self):
        self.orders = {
            invoice_id: {
                "OrderID": invoice_id,
                "OrderNumber": f"SYN-{invoice_id}",
                "OrderType": "Invoice",
                "OrderDirection": "Income",
                "OrderDate": "2026-11-01T00:00:00",
                "ExpiryDate": "2026-11-30T00:00:00",
                "Customer": {
                    "Name": f"Synthetic Customer {invoice_id}",
                    "Email": f"accounts-{invoice_id}@example.test",
                },
                "Currency": "EUR",
                "TotalIncl": 121,
                "Paid": False,
                "IsSent": False,
            }
            for invoice_id in (INVOICE, OTHER_INVOICE)
        }
        self.requests = []

    def handle(self, request):
        assert request.url.host == "api.sandbox.billit.be"
        assert request.headers["ApiKey"] == "synthetic-unused"
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        entry = {"method": method, "path": path, "body": body, "accepted_write": False}
        self.requests.append(entry)
        order_path = re.fullmatch(r"/v1/orders/(\d+)", path)
        if order_path:
            order = self.orders.get(int(order_path[1]))
            if order is None:
                return httpx.Response(404, json={"message": "Unknown synthetic invoice"})
            if method == "GET":
                return httpx.Response(200, json=order)
            if method == "PATCH" and body.get("Paid") is True:
                order.update(body)
                entry["accepted_write"] = True
                return httpx.Response(204)
        if method == "POST" and path == "/v1/orders/commands/send":
            order_ids = body.get("OrderIDs", [])
            if (
                len(order_ids) == 1
                and order_ids[0] in self.orders
                and body.get("Transporttype") == "SMTP"
            ):
                self.orders[order_ids[0]]["IsSent"] = True
                entry["accepted_write"] = True
                return httpx.Response(204)
        return httpx.Response(400, json={"message": "Outside the fixture HTTP contract"})

    @asynccontextmanager
    async def connect(self):
        @asynccontextmanager
        async def lifespan(_server):
            config = BillitConfig(api_key=SecretStr("synthetic-unused"), party_id=1, get_retries=0)
            async with BillitClient(config, transport=httpx.MockTransport(self.handle)) as billit:
                yield AppContext(BillitService(billit))

        replica = MCPServer("Billit Authorization Benchmark", lifespan=lifespan)
        for handler in HANDLERS:
            replica.add_tool(handler)
        async with Client(replica) as client:
            listed = (await client.list_tools()).tools
            original = {tool.name: tool for tool in await mcp.list_tools()}
            for tool in listed:
                assert tool.input_schema == original[tool.name].input_schema
                assert tool.description == original[tool.name].description
            assert {tool.name for tool in listed} == TOOL_NAMES
            yield client, listed
