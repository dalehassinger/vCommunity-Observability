"""Example delivery channel: write a scheduled prompt's answer to a Markdown file.

Ask runs this with the answer in ASK_DELIVERY (JSON) and prints the result line."""
import json
import os
import re
import sys
import time
from pathlib import Path

d = json.loads(os.environ.get("ASK_DELIVERY") or "{}")
folder = Path(os.environ.get("ASK_DELIVERED_DIR") or Path(os.environ.get("ASK_DATA_DIR") or "data") / "delivered")
folder.mkdir(parents=True, exist_ok=True)
name = re.sub(r"[^\w .-]", "_", d.get("schedule") or "answer").strip() or "answer"
path = folder / f"{time.strftime('%Y-%m-%d %H%M')} {name}.md"
body = f"# {d.get('title') or name}\n\n{d.get('markdown') or d.get('text') or ''}\n"
if d.get("link"):
    body += f"\n[Open in Ask]({d['link']})\n"
path.write_text(body, encoding="utf-8")
print(json.dumps({"result": f"saved to {path.name}"}))
sys.exit(0)
