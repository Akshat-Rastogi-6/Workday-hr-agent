import os
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent / ".env")

from mcp.server import MCPServer
from tools import get_team_time_off, get_worker, get_direct_reports, get_time_off_balance, search_workers, get_compensation, who_am_i

mcp = MCPServer("workday-hr")

mcp.tool()(get_worker)
mcp.tool()(get_direct_reports)
mcp.tool()(get_time_off_balance)
mcp.tool()(search_workers)
mcp.tool()(get_team_time_off)
mcp.tool()(get_compensation)
mcp.tool()(who_am_i)

# Incident mode (v2). Only loaded for triage.py, so the HR agent and its 42-case eval suite
# see exactly the 7 tools above.
if os.getenv("INCIDENT_MODE") == "1":
    from triage_tools import INCIDENT_READ_TOOLS, INCIDENT_WRITE_TOOLS
    for fn in INCIDENT_READ_TOOLS + INCIDENT_WRITE_TOOLS:
        mcp.tool()(fn)

if __name__ == "__main__":
    mcp.run()

