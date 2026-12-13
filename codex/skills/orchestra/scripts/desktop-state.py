#!/usr/bin/env python3
"""Record an observed Claude Desktop session. UI control stays in Codex computer use."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--tag", required=True, help="Unique ORC-... tag from the task")
    parser.add_argument("--session", required=True, help="local_... from the primary pane URL")
    parser.add_argument("--title", help="Session title in the sidebar")
    parser.add_argument("--model")
    parser.add_argument("--note", help="Short scope, result, or blocker without secrets")
    parser.add_argument("status", choices=["running", "blocked", "failed", "stopped", "done"])
    args = parser.parse_args()
    if not re.fullmatch(r"ORC-[A-Za-z0-9-]{3,60}", args.tag):
        parser.error("Expected ORC- followed by 3–60 letters, digits or dashes.")
    if not re.fullmatch(r"local_[a-zA-Z0-9_-]{6,100}", args.session):
        parser.error("Expected the local session ID shown in Claude Desktop.")
    root = args.project.resolve(strict=True)
    folder = root / ".orchestra"
    runs = folder / "runs"
    if not root.is_dir() or folder.is_symlink() or runs.is_symlink():
        parser.error("Use a project directory with local, non-symlinked state.")
    runs.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (folder / ".gitignore").open("x", encoding="utf-8") as ignore:
            ignore.write("*\n")
    except FileExistsError:
        pass
    path = runs / (args.tag + ".json")
    now = datetime.now(timezone.utc).isoformat()
    if path.is_symlink():
        parser.error("Refusing a symlinked record.")
    if path.exists():
        record = json.loads(path.read_text(encoding="utf-8"))
        if (record.get("worker"), record.get("session_id"), record.get("id")) != (
                "claude-desktop", args.session, args.tag):
            parser.error("Task tag already belongs to another session.")
    else:
        if not args.title or not args.note:
            parser.error("Provide --title and --note when first recording a worker.")
        record = dict(id=args.tag, worker="claude-desktop", session_id=args.session,
                      started=now, scope=args.note)
    if args.title:
        record["title"] = args.title
    if args.model:
        record["model"] = args.model
    record.update(status=args.status, updated=now, note=args.note or "",
                  finished=now if args.status in ("failed", "stopped", "done") else None)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=runs, delete=False) as out:
        json.dump(record, out, ensure_ascii=False, indent=2)
        out.write("\n")
    os.replace(out.name, path)
    print(f"[claude-desktop] {args.tag} {args.status} session={args.session}")


if __name__ == "__main__":
    main()
