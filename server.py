"""
Google Drive MCP server using Application Default Credentials (no key file).
Locally: authenticates as your gcloud user (after `gcloud auth application-default login`).
On Cloud Run: authenticates as the attached service account automatically.
"""

import os
import io
from google.auth import default as default_credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from mcp.server.fastmcp import FastMCP
from docx import Document
from docx.oxml.ns import qn

# --- Auth ---
# google.auth.default() returns whatever credentials are available in the current environment:
# - Local: credentials from `gcloud auth application-default login`
# - Cloud Run: the service account attached to the running service
# We don't write any auth code — Google's library handles it.
credentials, _ = default_credentials(
    scopes=["https://www.googleapis.com/auth/drive.readonly"]
)
drive = build("drive", "v3", credentials=credentials, cache_discovery=False)

# --- MCP server with three tools ---
mcp = FastMCP("google-drive-reader", host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))

@mcp.tool()
def list_files(folder_id: str | None = None, name_contains: str | None = None) -> list[dict]:
    """List files in Drive. If folder_id is given, lists that folder's contents.
    If name_contains is given, filters to files whose name contains that string.
    Returns a list of {id, name, mimeType, modifiedTime}."""
    q_parts = ["trashed = false"]
    if folder_id:
        q_parts.append(f"'{folder_id}' in parents")
    if name_contains:
        safe = name_contains.replace("'", "\\'")
        q_parts.append(f"name contains '{safe}'")
    query = " and ".join(q_parts)

    resp = drive.files().list(
        q=query,
        pageSize=50,
        fields="files(id, name, mimeType, modifiedTime)",
    ).execute()
    return resp.get("files", [])

@mcp.tool()
def read_file(file_id: str) -> str:
    """Fetch the contents of any supported Drive file as text. Works for
    Microsoft Word (.docx), Google Docs, Google Sheets, Google Slides, and
    plain text / JSON / CSV / other UTF-8 text formats.

    Format handling:
    - Microsoft Word (.docx): paragraphs extracted; hyperlinks preserved as
      markdown [text](url) so clients render them as clickable links.
    - Google Docs / Slides: exported as plain text.
    - Google Sheets: exported as CSV.
    - Text / JSON / other text mime types: decoded as UTF-8.
    - Anything else (images, PDFs, unsupported binaries): a short placeholder
      describing the file is returned instead of raw bytes.
    """
    meta = drive.files().get(fileId=file_id, fields="name, mimeType").execute()
    mime = meta["mimeType"]

    export_map = {
        "application/vnd.google-apps.document": "text/plain",
        "application/vnd.google-apps.spreadsheet": "text/csv",
        "application/vnd.google-apps.presentation": "text/plain",
    }

    if mime in export_map:
        data = drive.files().export(fileId=file_id, mimeType=export_map[mime]).execute()
        return data.decode("utf-8") if isinstance(data, bytes) else data

    request = drive.files().get_media(fileId=file_id)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    raw = buf.getvalue()

    if mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        return _docx_to_markdown(raw)

    if mime.startswith("text/") or mime == "application/json":
        return raw.decode("utf-8", errors="replace")
    return f"[Binary file: {meta['name']} ({mime}, {len(raw)} bytes). Add a parser for this type if needed.]"


def _docx_to_markdown(raw: bytes) -> str:
    """Render a .docx as plain text, rewriting hyperlinks to markdown links."""
    doc = Document(io.BytesIO(raw))
    lines = []
    for p in doc.paragraphs:
        parts = []
        for child in p._element.iterchildren():
            if child.tag == qn("w:hyperlink"):
                anchor = "".join(t.text or "" for t in child.iter(qn("w:t")))
                rid = child.get(qn("r:id"))
                url = p.part.rels[rid].target_ref if rid and rid in p.part.rels else None
                parts.append(f"[{anchor}]({url})" if url and anchor else anchor)
            elif child.tag == qn("w:r"):
                parts.append("".join(t.text or "" for t in child.iter(qn("w:t"))))
        lines.append("".join(parts))
    return "\n".join(lines)

@mcp.tool()
def search_files(query: str) -> list[dict]:
    """Full-text search across all files shared with the service account.
    Returns up to 20 matches with {id, name, mimeType, modifiedTime}."""
    safe = query.replace("'", "\\'")
    resp = drive.files().list(
        q=f"fullText contains '{safe}' and trashed = false",
        pageSize=20,
        fields="files(id, name, mimeType, modifiedTime)",
    ).execute()
    return resp.get("files", [])

if __name__ == "__main__":
    mcp.run(transport="streamable-http")