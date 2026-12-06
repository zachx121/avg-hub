#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
AGY_DIR="${ANTIGRAVITY_APP_DATA_DIR:-${HOME}/.gemini/antigravity-cli}"
SETTINGS_FILE="${AGY_DIR}/settings.json"

mkdir -p "${BIN_DIR}"
chmod +x "${REPO_DIR}/src/agy_hub/hub.py" "${REPO_DIR}/src/agy_hub/statusline.py"
ln -sf "${REPO_DIR}/src/agy_hub/hub.py" "${BIN_DIR}/agy-hub"
ln -sf "${REPO_DIR}/src/agy_hub/hub.py" "${BIN_DIR}/agyhub"
ln -sf "${REPO_DIR}/src/agy_hub/statusline.py" "${BIN_DIR}/agy-statusline"

echo "[1/4] Installed executables:"
echo "  ${BIN_DIR}/agy-hub        -> ${REPO_DIR}/src/agy_hub/hub.py"
echo "  ${BIN_DIR}/agyhub         -> ${REPO_DIR}/src/agy_hub/hub.py"
echo "  ${BIN_DIR}/agy-statusline -> ${REPO_DIR}/src/agy_hub/statusline.py"

# Install bundled agy-hub skill into ~/.agents/skills/agy-hub (shared by agy & Claude Code)
SKILLS_DIR="${HOME}/.agents/skills"
if [ -d "${REPO_DIR}/skills/agy-hub" ]; then
  mkdir -p "${SKILLS_DIR}"
  ln -sfn "${REPO_DIR}/skills/agy-hub" "${SKILLS_DIR}/agy-hub"
  echo "[2/4] Installed skill:"
  echo "  ${SKILLS_DIR}/agy-hub     -> ${REPO_DIR}/skills/agy-hub"
fi

# Configure Antigravity CLI statusLine in settings.json safely (preserving all existing keys)
mkdir -p "${AGY_DIR}"
python3 - "${SETTINGS_FILE}" "${BIN_DIR}/agy-statusline" <<'PY'
import json
import os
import pathlib
import shutil
import sys

settings_path = pathlib.Path(sys.argv[1])
cmd_path = sys.argv[2]

data = {}
if settings_path.is_file():
    raw = settings_path.read_text(encoding="utf-8", errors="replace").strip()
    if raw:
        data = json.loads(raw)
    backup = settings_path.with_suffix(".json.bak.agy-hub")
    shutil.copy2(settings_path, backup)

existing_sl = data.get("statusLine") if isinstance(data.get("statusLine"), dict) else {}
existing_sl.update({
    "type": "command",
    "command": cmd_path,
    "enabled": True,
})
existing_sl.setdefault("padding", 0)
existing_sl.setdefault("stack_with_default", False)
data["statusLine"] = existing_sl

tmp = settings_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
os.chmod(tmp, 0o600)
tmp.replace(settings_path)
print(f"[2/3] Configured agy statusLine in {settings_path}")
PY

# If Codex CLI config exists, configure [tui] status_line idempotently (without overwriting existing status_line)
CODEX_CFG="${CODEX_HOME:-${HOME}/.codex}/config.toml"
if [ -f "${CODEX_CFG}" ]; then
  python3 - "${CODEX_CFG}" <<'PY'
import pathlib, re, shutil, sys
try:
    import tomllib
except ImportError:
    sys.exit(0)

p = pathlib.Path(sys.argv[1])
raw = p.read_text(encoding="utf-8", errors="replace")
try:
    parsed = tomllib.loads(raw)
except Exception:
    sys.exit(0)

tui = parsed.get("tui") if isinstance(parsed.get("tui"), dict) else {}
if "status_line" in tui:
    sys.exit(0)

shutil.copy2(p, p.with_suffix(".toml.bak.agy-hub"))
block = (
    'status_line = [\n'
    '  "model-with-reasoning",\n'
    '  "context-remaining",\n'
    '  "five-hour-limit",\n'
    '  "weekly-limit",\n'
    '  "thread-title",\n'
    ']\n'
    'status_line_use_colors = true\n'
)
if re.search(r"(?m)^\[tui\]\s*$", raw):
    new_raw = re.sub(r"(?m)^\[tui\]\s*\n", "[tui]\n" + block, raw, count=1)
else:
    sep = "\n" if raw and not raw.endswith("\n") else ""
    new_raw = raw + sep + "\n[tui]\n" + block

tomllib.loads(new_raw)
tmp = p.with_suffix(".toml.tmp")
tmp.write_text(new_raw, encoding="utf-8")
tmp.replace(p)
print(f"[2/3] Configured Codex [tui] status_line in {p}")
PY
fi

if ! command -v tmux >/dev/null 2>&1; then
  echo ""
  echo "[3/3] 'tmux' not found, attempting automatic installation..."
  if [ "$(uname -s)" = "Darwin" ] && command -v brew >/dev/null 2>&1; then
    brew install tmux
  elif command -v apt-get >/dev/null 2>&1 && [ "$(id -u)" -eq 0 ]; then
    apt-get update -qq && apt-get install -y -qq tmux
  elif command -v dnf >/dev/null 2>&1 && [ "$(id -u)" -eq 0 ]; then
    dnf install -y -q tmux
  else
    echo "Could not auto-install tmux. Please install it manually (e.g., 'brew install tmux' or 'sudo apt install tmux')."
    echo "agy-hub will still work in foreground mode (--no-tmux) without tmux."
  fi
else
  echo "[3/3] tmux found: $(command -v tmux)"
fi

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    echo ""
    echo "Note: ${BIN_DIR} is not currently in your PATH. Add this to your shell rc (~/.bashrc or ~/.zshrc):"
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac

echo ""
echo "Done! Run 'agy-hub' to start."
