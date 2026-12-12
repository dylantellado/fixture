#!/usr/bin/env bash
# Export docs/design.md's Mermaid diagrams as PNGs into docs/ms5/img/ (for the blog post, the video
# and the poster). Run it after changing a diagram in design.md. Needs Docker; nothing else.
#
# Usage, from anywhere in the repo: docs/ms5/export_diagrams.sh
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(git -C "$here" rev-parse --show-toplevel)"
# mermaid-cli 12.0.0, the version that made the committed PNGs.
image="minlag/mermaid-cli:12.0.0"

# design.md's diagrams, in the order they appear there. Add or reorder names here when a diagram is
# added or moved; the script stops if the count doesn't match.
names=(solution_architecture deployment_gke cicd_ml_gate search_pipeline live_email_flow sequence_new_email)

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# Copy each ```mermaid block out of design.md into its own .mmd file.
python3 - "$repo/docs/design.md" "$work" "${names[@]}" <<'EOF'
import re
import sys
from pathlib import Path

design, work, names = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:]
blocks = re.findall(r"```mermaid\n(.*?)```", design.read_text(), re.S)
if len(blocks) != len(names):
    sys.exit(f"design.md has {len(blocks)} Mermaid diagrams but this script names {len(names)}: "
             "update names in export_diagrams.sh")
for name, block in zip(names, blocks):
    (work / f"{name}.mmd").write_text(block)
EOF

echo '{"theme": "neutral"}' > "$work/config.json"
mkdir -p "$here/img"
for name in "${names[@]}"; do
  # White background, twice the default size so the text stays sharp in slides.
  docker run --rm -u "$(id -u):$(id -g)" -v "$work:/data" "$image" \
    -i "/data/$name.mmd" -o "/data/$name.png" -c /data/config.json -b white -s 2 >/dev/null
  cp "$work/$name.png" "$here/img/$name.png"
  echo "docs/ms5/img/$name.png"
done
