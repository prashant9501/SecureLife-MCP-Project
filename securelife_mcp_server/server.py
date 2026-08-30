# securelife_mcp_server/server.py
"""The SecureLife claims MCP server: a thin entrypoint over the tools in tools.py.

Run it directly from anywhere:

    SECURELIFE_DB_PATH=/abs/path/SecureLife_claims.db python securelife_mcp_server/server.py

Endpoints:
    GET  /health   readiness probe — queries the database, not just the process
    POST /mcp      MCP over Streamable HTTP
"""
import os
import sys

from dotenv import load_dotenv
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

SERVER_DIRECTORY = os.path.dirname(os.path.abspath(__file__))
REPOSITORY_ROOT = os.path.dirname(SERVER_DIRECTORY)

# Load .env BEFORE importing tools, which reads SECURELIFE_DB_PATH at import time. The client
# calls load_dotenv() and the server did not, so anything set in .env for the server — the
# database path, the bind address, the port — was silently ignored. The systemd units set no
# EnvironmentFile either, so .env was the only place those could have come from.
load_dotenv(os.path.join(REPOSITORY_ROOT, ".env"))

# `python server.py` puts this directory on sys.path, but `python securelife_mcp_server/
# server.py` from the repo root does not put it anywhere useful for a bare `import tools`.
# Adding it explicitly makes the entrypoint work from every working directory.
sys.path.insert(0, SERVER_DIRECTORY)

from tools import DATABASE_PATH, query_claims, register_tools   # noqa: E402

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))

# Initialize FastMCP Server and attach all claim tools from tools.py
mcp = FastMCP("securelife-claims")
register_tools(mcp)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    """Readiness probe for nginx, systemd and the client's startup wait.

    Queries the database rather than merely reporting that the process is alive: a server that
    is running but cannot reach its data is not healthy, and a check that cannot tell the
    difference answers the one question nobody needed to ask.
    """
    try:
        # Count a real table. `SELECT 1` proves only that sqlite3 handed back a connection —
        # it never reads the data, so it passes against a database with no tables at all.
        rows = query_claims("SELECT COUNT(*) AS claim_count FROM claims")
        return JSONResponse({"status": "ok", "database": DATABASE_PATH,
                             "claims": rows[0]["claim_count"]})
    except Exception as failure:
        # 503 so a load balancer takes this instance out of rotation. The body names the path
        # it could not open, because "unhealthy" alone sends you reading logs.
        return JSONResponse(
            {"status": "degraded", "database": DATABASE_PATH, "error": str(failure)},
            status_code=503)


if __name__ == "__main__":
    print(f"Starting SecureLife MCP server on http://{HOST}:{PORT}/mcp")
    print(f"  database : {DATABASE_PATH}")
    print(f"  health   : http://{HOST}:{PORT}/health")
    mcp.run(transport="streamable-http", host=HOST, port=PORT)
