#!/bin/bash
# Link pr-digest's Herdr mods into Herdr and put their link handlers first.
#
# Each folder here is a Herdr mod. It is symlinked into ~/.config/herdr-app/mods/<name>, and
# its name goes to the front of `link_handlers` in the Herdr layout (default `avetta`), so its
# Cmd-click rules win over the general file-viewer. Herdr applies both changes live.
# Re-run after moving the repo.
#
#   herdr-mods/install.sh [layout]
#
# review-page: Cmd-clicking a drafts-html/<name>.html link shows code_reviews/<name>.md in
# Herdr's file-viewer, since Herdr can't render the HTML page itself.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
MODS="$HOME/.config/herdr-app/mods"
LAYOUT="$HOME/.config/herdr-app/layouts/${1:-avetta}.json"

[ -f "$LAYOUT" ] || { echo "no Herdr layout at $LAYOUT" >&2; exit 1; }
mkdir -p "$MODS"

names=()
for dir in "$HERE"/*/; do
  name="$(basename "$dir")"
  [ -f "$dir/mod.json" ] || continue
  target="$MODS/$name"
  if [ -e "$target" ] && [ ! -L "$target" ]; then
    echo "$target exists and isn't a link; move it aside first" >&2; exit 1
  fi
  ln -sfn "${dir%/}" "$target"
  names+=("$name")
  echo "linked $target -> ${dir%/}"
done

python3 - "$LAYOUT" "${names[@]}" <<'EOF'
import json, sys
from pathlib import Path
path, names = Path(sys.argv[1]), sys.argv[2:]
layout = json.loads(path.read_text())
handlers = [h for h in layout.get("link_handlers", []) if h not in names]
layout["link_handlers"] = names + handlers
path.write_text(json.dumps(layout, indent=2, ensure_ascii=False) + "\n")
print("link_handlers:", layout["link_handlers"])
EOF
