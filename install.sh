#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"

mkdir -p "${BIN_DIR}"
chmod +x "${REPO_DIR}/src/agy_hub/hub.py" "${REPO_DIR}/src/agy_hub/statusline.py"
ln -sf "${REPO_DIR}/src/agy_hub/hub.py" "${BIN_DIR}/agy-hub"
ln -sf "${REPO_DIR}/src/agy_hub/statusline.py" "${BIN_DIR}/agy-statusline"

echo "Installed:"
echo "  ${BIN_DIR}/agy-hub        -> ${REPO_DIR}/src/agy_hub/hub.py"
echo "  ${BIN_DIR}/agy-statusline -> ${REPO_DIR}/src/agy_hub/statusline.py"
echo ""
echo "Next steps:"
echo "  1. Ensure ${BIN_DIR} is in your PATH"
echo "  2. Run 'agy-hub' to open the multi-conversation dashboard"
echo "  3. Inside any agy session, run once to enable the status bar:"
echo "       /statusline ${BIN_DIR}/agy-statusline"
