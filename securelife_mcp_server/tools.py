# securelife_mcp_server/tools.py
"""The SecureLife claim tools, and the database access they are built on.

Two things here are deliberate and easy to undo by accident:

1. The database path is read from SECURELIFE_DB_PATH, and its default is resolved from THIS
   FILE's location — not from the current working directory. systemd sets its own
   WorkingDirectory, so a relative path couples the code to the unit file: change one and the
   server raises FileNotFoundError at import, from a process whose output nobody is watching.
   Unset, empty, and unedited-placeholder values all fall back to that default rather than
   crashing; a real path that does not exist still raises. See resolve_database_path().

2. Every query opens its own connection. A single module-level connection shared across
   requests is not merely untidy — measured against this server, ten concurrent writes on one
   shared connection produced "cannot start a transaction within a transaction", a "bad
   parameter or other API misuse" from sqlite3, a WRONG "claim not found" for a claim that
   exists, and then a dead process. The wrong answer is the dangerous one: it surfaces as an
   unrelated query failing for a different user.
"""
import os
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

# 1. Database location — environment first, then a path relative to the repository root.
REPOSITORY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DATABASE_PATH = os.path.join(REPOSITORY_ROOT, "SecureLife_claims.db")

# Substrings that appear only in an unedited template value. `.env.example` ships
# SECURELIFE_DB_PATH commented out, but a copied-and-uncommented placeholder is by far the
# most common way this server fails to boot — a crash loop at import, with the real database
# sitting in the repository root the whole time. Deliberately narrow: no real deployment
# path contains any of these.
PLACEHOLDER_PATH_MARKERS = ("/absolute/path/to/", "/path/to/", "<", ">")


def looks_like_placeholder(candidate_path):
    """Return True when a SECURELIFE_DB_PATH value is an unedited template placeholder.

    Args:
        candidate_path: the raw value read from the environment.

    Returns:
        bool: True if the value is a template stand-in rather than a real path.
    """
    normalized_path = candidate_path.replace("\\", "/").lower()
    return any(marker in normalized_path for marker in PLACEHOLDER_PATH_MARKERS)


def resolve_database_path():
    """Return the absolute path of the claims database, or explain why there isn't one.

    Resolution order:
        1. SECURELIFE_DB_PATH, when it holds a real, non-placeholder path.
        2. SecureLife_claims.db in the repository root — resolved from THIS FILE's location,
           never from the working directory, so systemd's WorkingDirectory cannot break it.

    Unset, empty, and placeholder values all fall through to (2): each of them means "nobody
    chose a path", and the shipped database is right there. A value naming a real path that
    does not exist is a different thing — somebody chose that path deliberately — so it
    raises rather than quietly serving the repository copy instead. Same rule as `mode=rw`
    below: never answer from data nobody asked for.

    Returns:
        str: an absolute path to a file that exists.

    Raises:
        FileNotFoundError: when the configured path is missing, or when nothing is configured
            and the repository-root default is missing too.
    """
    configured_path = (os.environ.get("SECURELIFE_DB_PATH") or "").strip()

    if configured_path and not looks_like_placeholder(configured_path):
        chosen_path = os.path.abspath(os.path.expanduser(configured_path))
        if os.path.exists(chosen_path):
            return chosen_path
        raise FileNotFoundError(
            f"SECURELIFE_DB_PATH is set to {chosen_path}, but no file exists there. "
            "Correct the path, or remove SECURELIFE_DB_PATH entirely to use the database in "
            f"the repository root ({DEFAULT_DATABASE_PATH})."
        )

    if configured_path:
        # Loud, but not fatal. The server starts and the log says exactly why the value was
        # ignored — silence would leave a placeholder in .env looking like it had worked.
        print(
            f"WARNING: ignoring placeholder SECURELIFE_DB_PATH={configured_path!r}; "
            f"using {DEFAULT_DATABASE_PATH} instead.",
            file=sys.stderr,
        )

    if os.path.exists(DEFAULT_DATABASE_PATH):
        return DEFAULT_DATABASE_PATH

    raise FileNotFoundError(
        f"SecureLife_claims.db not found at {DEFAULT_DATABASE_PATH}. "
        "Set SECURELIFE_DB_PATH to its absolute path, or place it in the repository root."
    )


DATABASE_PATH = resolve_database_path()

# Open read-write but NEVER create. Plain sqlite3.connect() creates an empty database when the
# file is missing, which is the worst possible behaviour here: delete the claims database and
# the server keeps answering, cheerfully, from an empty one. With mode=rw a missing file raises
# and /health can report the truth.
DATABASE_URI = Path(DATABASE_PATH).as_uri() + "?mode=rw"

# Concurrent writers wait for the lock instead of failing immediately. Without this, two
# requests arriving together give one of them "database is locked".
CONNECTION_TIMEOUT_SECONDS = 10


@contextmanager
def database_cursor():
    """Yield a cursor on a connection of this request's own, then close it.

    Commits when the block completes, rolls back if it raises. The connection never outlives
    the request, so no two requests can ever share transaction state.
    """
    connection = sqlite3.connect(DATABASE_URI, uri=True, timeout=CONNECTION_TIMEOUT_SECONDS)
    connection.row_factory = sqlite3.Row
    try:
        yield connection.cursor()
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def query_claims(sql_statement, parameters=()):
    """Run a read query against the claims database and return plain dictionaries."""
    with database_cursor() as cursor:
        cursor.execute(sql_statement, parameters)
        return [dict(row) for row in cursor.fetchall()]


# 2. Tool registration — called by server.py to attach all tools to the MCP instance
def register_tools(mcp):
    """Register every SecureLife claim tool against the given FastMCP instance."""

    @mcp.tool()
    def fetch_claim(claim_id: str) -> dict:
        """Fetch claim with joined customer + policy + hospital."""
        rows = query_claims(
            """SELECT c.*, cu.full_name, cu.city,
                      p.policy_type, p.sum_insured, p.product_name,
                      h.name AS hospital_name, h.network_status, h.fraud_flag_count
               FROM claims c JOIN customers cu ON c.customer_id=cu.customer_id
               JOIN policies p ON c.policy_id=p.policy_id
               LEFT JOIN hospitals h ON c.hospital_id=h.hospital_id
               WHERE c.claim_id = ?""", (claim_id,))
        return rows[0] if rows else {}

    @mcp.tool()
    def verify_documents(claim_id: str) -> dict:
        """Cross-check submitted vs required documents."""
        rows = query_claims(
            """SELECT rd.doc_code, COALESCE(cd.status, 'MISSING') AS status
               FROM claims c
               JOIN required_documents rd ON c.policy_id IN
                    (SELECT policy_id FROM policies WHERE policy_type = rd.claim_type)
               LEFT JOIN claim_documents cd ON cd.claim_id = c.claim_id AND cd.doc_code = rd.doc_code
               WHERE c.claim_id = ?""", (claim_id,))
        missing = [r['doc_code'] for r in rows if r['status'] == 'MISSING']
        return {"complete": len(missing) == 0, "missing": missing,
                "submitted": [r['doc_code'] for r in rows if r['status'] == 'RECEIVED']}

    @mcp.tool()
    def calculate_fraud_score(claim_id: str) -> dict:
        """Sum the weights of all fraud_indicators for this claim."""
        rows = query_claims(
            "SELECT indicator_code, description, weight FROM fraud_indicators WHERE claim_id = ?",
            (claim_id,))
        return {"score": round(sum(r['weight'] for r in rows), 2),
                "indicators": rows, "count": len(rows)}

    @mcp.tool()
    def update_claim_status(claim_id: str, new_status: str, reason: str, actor: str = "agent:claims_pipeline") -> dict:
        """Update claims.status AND insert claim_history audit row — transactional."""
        # One connection, one transaction, for this call only. `database_cursor` commits on
        # success and rolls back on failure, so the explicit BEGIN the previous version issued
        # is not just unnecessary — on a connection that already had an implicit transaction
        # open it raised "cannot start a transaction within a transaction".
        with database_cursor() as cursor:
            cursor.execute("SELECT status FROM claims WHERE claim_id = ?", (claim_id,))
            row = cursor.fetchone()
            if not row:
                return {"error": f"claim {claim_id} not found"}
            prev = row["status"]
            cursor.execute("UPDATE claims SET status = ? WHERE claim_id = ?", (new_status, claim_id))
            cursor.execute(
                "INSERT INTO claim_history (claim_id, prev_status, new_status, actor, reason) "
                "VALUES (?, ?, ?, ?, ?)", (claim_id, prev, new_status, actor, reason))
        return {"claim_id": claim_id, "prev_status": prev, "new_status": new_status,
                "actor": actor, "audit_logged": True}

    @mcp.tool()
    def database_health() -> dict:
        """Report whether the claims database is reachable, and how many claims it holds."""
        rows = query_claims("SELECT COUNT(*) AS claim_count FROM claims")
        return {"ok": True, "database": DATABASE_PATH, "claims": rows[0]["claim_count"]}
