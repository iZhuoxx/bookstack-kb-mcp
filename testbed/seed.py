"""Fill the local test BookStack with sample content, users, a restricted book,
API tokens and a webhook, then write config/keys.json.

Dev only. Run after `docker compose -f docker-compose.yml -f docker-compose.testbed.yml up -d`:
    python testbed/seed.py
"""
from __future__ import annotations

import hashlib
import io
import json
import secrets
import subprocess
import sys
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
BOOKSTACK = "http://localhost:6875"
DB_CONTAINER = "kb-mcp-bookstack-db-1"
DB_PASS = "bookstack-dev-pass"
WEBHOOK_URL = "http://kb-mcp:8080/webhook?secret=dev-webhook-secret"


def sql(query: str) -> str:
    r = subprocess.run(["docker", "exec", "-i", DB_CONTAINER, "mariadb", "-ubookstack", f"-p{DB_PASS}",
                        "bookstack", "-N", "-e", query], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def bcrypt(secret: str) -> str:
    return subprocess.run(["php", "-r", f"echo password_hash('{secret}', PASSWORD_BCRYPT);"],
                          capture_output=True, text=True, check=True).stdout


def make_token(user_id: int, name: str) -> dict:
    tid, sec = secrets.token_hex(12), secrets.token_hex(16)
    sql(f"INSERT INTO api_tokens (name, token_id, secret, user_id, expires_at, created_at, updated_at) "
        f"VALUES ('{name}', '{tid}', '{bcrypt(sec)}', {user_id}, '2099-01-01', NOW(), NOW())")
    return {"token_id": tid, "token_secret": sec}


admin_tok = json.loads((ROOT / "config/.seed-admin-token.json").read_text())
api = httpx.Client(base_url=f"{BOOKSTACK}/api", timeout=30,
                   headers={"Authorization": f"Token {admin_tok['token_id']}:{admin_tok['token_secret']}"})


def call(method: str, path: str, **kw) -> dict:
    r = api.request(method, path, **kw)
    if r.status_code >= 400:
        sys.exit(f"{method} {path} -> {r.status_code} {r.text[:300]}")
    return r.json() if r.content else {}


if call("GET", "/books")["total"]:
    sys.exit("BookStack already has books; reset the testbed volumes to reseed.")


def png(label: str, w=640, h=360) -> bytes:
    im = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(im)
    d.rectangle([20, 20, w - 20, h - 20], outline="black", width=4)
    for i, name in enumerate(["PLC-01", "SW-CORE", "HMI-02"]):
        x = 60 + i * 190
        d.rectangle([x, 120, x + 150, 220], outline="navy", width=3)
        d.text((x + 40, 160), name, fill="navy")
    d.text((40, 40), label, fill="black")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def upload(page_id: int, kind: str, name: str, data: bytes) -> dict:
    return call("POST", "/image-gallery", data={"type": kind, "uploaded_to": str(page_id), "name": name},
                files={"image": (f"{name}.png", data, "image/png")})


# ---------------------------------------------------------------- books & pages
ops = call("POST", "/books", json={"name": "Operations Manual",
                                   "description": "How the controls team runs and maintains plant systems."})
std = call("POST", "/books", json={"name": "Engineering Standards",
                                   "description": "Naming, network and documentation standards."})
cli = call("POST", "/books", json={"name": "Client Projects",
                                   "description": "Restricted: client site notes."})
ch_backup = call("POST", "/chapters", json={"book_id": ops["id"], "name": "Backups"})
ch_alarm = call("POST", "/chapters", json={"book_id": ops["id"], "name": "Alarm Handling"})

backup = call("POST", "/pages", json={"chapter_id": ch_backup["id"], "name": "PLC Program Backup Procedure",
    "tags": [{"name": "system", "value": "PLC"}],
    "html": """
<h2>Backup schedule</h2>
<p>All PLC programs are backed up every Friday before 17:00 to the engineering NAS share <code>\\\\nas01\\plc-backups</code>.</p>
<p>Each backup file is named <strong>ProjectNo_Station_YYYYMMDD</strong>, for example 24017_ST03_20261204.</p>
<h2>Steps</h2>
<ol>
<li>Go online with the controller in TIA Portal or Studio 5000 and upload the running program.</li>
<li>Compare the uploaded program with the last backup and note every difference in the change log.</li>
<li>Archive the project and copy the archive to the NAS share.</li>
<li>Record the backup in the maintenance log with the controller firmware version.</li>
</ol>
<p class="callout warning">Never download a program to a running controller during production without approval from the shift supervisor.</p>
<h2>Retention</h2>
<table>
<thead><tr><th>Backup type</th><th>Keep for</th></tr></thead>
<tbody><tr><td>Weekly</td><td>12 weeks</td></tr><tr><td>Before a change</td><td>2 years</td></tr><tr><td>Commissioning baseline</td><td>Life of the plant</td></tr></tbody>
</table>
<h2>Verify the archive</h2>
<pre><code class="language-bash">sha256sum 24017_ST03_20261204.zap17 &gt; 24017_ST03_20261204.sha256
sha256sum -c 24017_ST03_20261204.sha256</code></pre>
"""})

restore = call("POST", "/pages", json={"chapter_id": ch_backup["id"], "name": "Restoring a PLC from Backup",
    "html": """
<h2>Before you start</h2>
<p>Restoring a program stops the controller. Agree a maintenance window with operations first.</p>
<h2>Restore steps</h2>
<ol>
<li>Take the latest archive from the NAS share and check its SHA-256 checksum.</li>
<li>Put the controller in STOP mode and download the program.</li>
<li>Run the I/O check sheet before returning the line to production.</li>
</ol>
<p>The backup schedule and naming rules are repeated below for reference.</p>
"""})

alarms = call("POST", "/pages", json={"chapter_id": ch_alarm["id"], "name": "SCADA Alarm Priorities",
    "tags": [{"name": "system", "value": "SCADA"}],
    "html": """
<p>Alarm priority decides how fast an operator must respond.</p>
<table>
<thead><tr><th>Priority</th><th>Response time</th><th>Example</th></tr></thead>
<tbody>
<tr><td>1 - Critical</td><td>Within 1 minute</td><td>Boiler drum level low-low</td></tr>
<tr><td>2 - High</td><td>Within 5 minutes</td><td>Pump trip on the cooling loop</td></tr>
<tr><td>3 - Medium</td><td>Within 30 minutes</td><td>Filter differential pressure high</td></tr>
<tr><td>4 - Low</td><td>Next shift</td><td>Instrument air dryer maintenance due</td></tr>
</tbody></table>
<p class="callout info">Priority 1 alarms are also sent to the on-call engineer by SMS.</p>
"""})

shelving = call("POST", "/pages", json={"chapter_id": ch_alarm["id"], "name": "Alarm Shelving Rules",
    "html": """
<p>Shelving hides a nuisance alarm for a limited time. Only shift supervisors may shelve alarms.</p>
<ul><li>Maximum shelving time is 8 hours.</li><li>Priority 1 alarms can never be shelved.</li>
<li>Every shelved alarm must have a work order number.</li></ul>
"""})

vlan = call("POST", "/pages", json={"book_id": std["id"], "name": "Network VLAN Standard",
    "html": """
<p>Every plant network uses the same VLAN plan so that firewall rules can be reused.</p>
<table><tbody>
<tr><td colspan="2"><strong>Control network</strong></td></tr>
<tr><td>VLAN 10</td><td>PLCs and remote I/O</td></tr>
<tr><td>VLAN 20</td><td>HMIs and SCADA servers</td></tr>
<tr><td colspan="2"><strong>Business network</strong></td></tr>
<tr><td>VLAN 100</td><td>Office PCs</td></tr>
</tbody></table>
<p>Traffic between VLAN 10 and VLAN 100 is never allowed directly; it must pass through the DMZ historian.</p>
"""})

naming = call("POST", "/pages", json={"book_id": std["id"], "name": "Tag Naming Convention",
    "markdown": """## Format

Tags follow **Area_Equipment_Signal**, for example `B01_P101_RUN`.

## Rules

- Area codes are three characters: B01 for boiler house, C02 for cooling.
- Signal suffixes: RUN, FLT, SPD, POS.
- Never reuse a tag name after the device is removed.

## Examples

| Tag | Meaning |
| --- | --- |
| B01_P101_RUN | Boiler feed pump 101 running |
| C02_V204_POS | Cooling valve 204 position |
"""})

project = call("POST", "/pages", json={"book_id": cli["id"], "name": "Project Falcon Site Notes",
    "html": """
<h2>Access</h2>
<p>Site access for Project Falcon needs a client badge from the gatehouse at least 48 hours in advance.</p>
<h2>Commercial</h2>
<p>The client contract value is confidential and must not be shared with contractors.</p>
"""})

# images: one gallery image on the backup page, one draw.io diagram on the VLAN page
img = upload(backup["id"], "gallery", "Backup network overview", png("Backup network: PLC -> switch -> NAS"))
page = call("GET", f"/pages/{backup['id']}")
call("PUT", f"/pages/{backup['id']}", json={
    "html": page["raw_html"] + f'<h2>Network overview</h2>{img["content"]["html"]}'})
dio = upload(vlan["id"], "drawio", "VLAN diagram", png("VLAN plan"))
page = call("GET", f"/pages/{vlan['id']}")
call("PUT", f"/pages/{vlan['id']}", json={"html": page["raw_html"] + dio["content"]["html"]})

# a page include: the restore page shows the backup schedule section
page = call("GET", f"/pages/{backup['id']}")
first_anchor = page["raw_html"].split('id="', 2)[2].split('"', 1)[0]   # the first paragraph
page = call("GET", f"/pages/{restore['id']}")
call("PUT", f"/pages/{restore['id']}", json={
    "html": page["raw_html"] + f"<p>{{{{@{backup['id']}#{first_anchor}}}}}</p>"})

# ---------------------------------------------------------------- roles & users
VIEW = ["bookshelf-view-all", "book-view-all", "chapter-view-all", "page-view-all", "access-api"]
contractor_role = call("POST", "/roles", json={"display_name": "Contractor", "permissions": VIEW})
indexer_role = call("POST", "/roles", json={"display_name": "KB Indexer", "permissions": VIEW})
contractor = call("POST", "/users", json={"name": "Casey Contractor", "email": "contractor@example.com",
                                          "roles": [contractor_role["id"]], "password": secrets.token_urlsafe(16)})
indexer = call("POST", "/users", json={"name": "kb-indexer", "email": "kb-indexer@example.com",
                                       "roles": [indexer_role["id"]], "password": secrets.token_urlsafe(16)})
# Client Projects: hidden from contractors
call("PUT", f"/content-permissions/book/{cli['id']}", json={"role_permissions": [
    {"role_id": contractor_role["id"], "view": False, "create": False, "update": False, "delete": False}]})

# ---------------------------------------------------------------- tokens, keys, webhook
tokens = {"indexer": make_token(indexer["id"], "kb-indexer"),
          "agent-admin": make_token(1, "kb-agent-admin"),
          "agent-contractor": make_token(contractor["id"], "kb-agent-contractor"),
          # a client without confirmation boxes that asks before every tool call (LibreChat toolApproval)
          "agent-approval": make_token(1, "kb-agent-approval")}
mcp_keys = {name: "kb_" + secrets.token_urlsafe(24) for name in ("agent-admin", "agent-contractor", "agent-approval")}
keys = {"indexer": tokens["indexer"],
        "clients": [{"name": n, "key_sha256": hashlib.sha256(k.encode()).hexdigest(), **tokens[n],
                     **({"client_approval": True} if n == "agent-approval" else {})}
                    for n, k in mcp_keys.items()]}
(ROOT / "config/keys.json").write_text(json.dumps(keys, indent=2))
(ROOT / "config/dev-mcp-keys.json").write_text(json.dumps(mcp_keys, indent=2))

sql("INSERT INTO webhooks (name, active, endpoint, timeout, created_at, updated_at) "
    f"VALUES ('kb-sync', 1, '{WEBHOOK_URL}', 5, NOW(), NOW())")
wid = sql("SELECT id FROM webhooks WHERE name='kb-sync'")
sql(f"INSERT INTO webhook_tracked_events (webhook_id, event, created_at, updated_at) VALUES ({wid}, 'all', NOW(), NOW())")

print(json.dumps({"books": {"ops": ops["id"], "standards": std["id"], "client": cli["id"]},
                  "pages": {"backup": backup["id"], "restore": restore["id"], "alarms": alarms["id"],
                            "shelving": shelving["id"], "vlan": vlan["id"], "naming": naming["id"],
                            "project": project["id"]},
                  "images": {"gallery": img["id"], "drawio": dio["id"]}}, indent=1))
print("MCP keys written to config/dev-mcp-keys.json (dev only)")
