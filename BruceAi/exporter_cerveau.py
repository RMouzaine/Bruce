"""
Copies the Obsidian graph (note titles and links only, never note text) to the clipboard,
to paste into the BRUCE_GRAPH variable on Render. Never commit the output: the repo is public.

    python3 BruceAi/exporter_cerveau.py ~/Me
"""
import json
import re
import subprocess
import sys
from pathlib import Path


def graphe(coffre):
    coffre = Path(coffre).expanduser()
    fichiers = sorted((p for p in coffre.rglob("*.md") if not any(x.startswith(".") for x in p.relative_to(coffre).parts)
                       and p.relative_to(coffre).parts[0] not in ("raw", "outputs")),   # captures and daily plans would flood the brain
                      key=lambda p: (p.parent.relative_to(coffre).as_posix(), p.stem))
    index = {p.stem.lower(): i for i, p in enumerate(fichiers)}
    liens = set()
    for i, p in enumerate(fichiers):
        for cible in re.findall(r"\[\[([^\]|#]+)", p.read_text(encoding="utf-8", errors="ignore")):
            j = index.get(cible.strip().split("/")[-1].lower())
            if j is not None and j != i:
                liens.add((min(i, j), max(i, j)))
    notes = [[p.stem, "" if p.parent == coffre else p.relative_to(coffre).parts[0]] for p in fichiers]
    return {"notes": notes, "liens": sorted(liens)}


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).expanduser().is_dir():
        sys.exit(__doc__)
    g = graphe(sys.argv[1])
    subprocess.run(["pbcopy"], input=json.dumps(g, ensure_ascii=False, separators=(",", ":")).encode(), check=True)
    print(f"{len(g['notes'])} notes et {len(g['liens'])} liens copiés. Collez dans BRUCE_GRAPH sur Render.")
