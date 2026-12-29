"""The pretend accounting system as a separate server.   python examples/books_server.py 9000"""
import sys

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings

from neverpaytwice.oldbooks import OldBooks

books = OldBooks()
books.faults = {"INV-LOST": "error after saving"}            # try paying this one
app = books.server.streamable_http_app(stateless_http=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
uvicorn.run(app, host="0.0.0.0", port=int(sys.argv[1]), log_level="warning")
