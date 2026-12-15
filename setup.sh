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

echo "[1/5] Installed executables:"
echo "  ${BIN_DIR}/agy-hub        -> ${REPO_DIR}/src/agy_hub/hub.py"
echo "  ${BIN_DIR}/agyhub         -> ${REPO_DIR}/src/agy_hub/hub.py"
echo "  ${BIN_DIR}/agy-statusline -> ${REPO_DIR}/src/agy_hub/statusline.py"

# Install bundled agy-hub skill into ~/.agents/skills/agy-hub & ~/.claude/skills/agy-hub
if [ -d "${REPO_DIR}/skills/agy-hub" ]; then
  echo "[2/5] Installed skill:"
  for SKILLS_DIR in "${HOME}/.agents/skills" "${HOME}/.claude/skills"; do
    mkdir -p "${SKILLS_DIR}"
    if [ -L "${SKILLS_DIR}/agy-hub" ] || [ ! -e "${SKILLS_DIR}/agy-hub" ]; then
      ln -sfn "${REPO_DIR}/skills/agy-hub" "${SKILLS_DIR}/agy-hub"
      echo "  ${SKILLS_DIR}/agy-hub -> ${REPO_DIR}/skills/agy-hub"
    fi
  done
else
  echo "[2/5] Bundled skill directory not found, skipped."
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
print(f"[3/5] Configured agy statusLine in {settings_path}")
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
print(f"[3/5] Configured Codex [tui] status_line in {p}")
PY
fi

if ! command -v tmux >/dev/null 2>&1; then
  echo ""
  echo "[4/5] 'tmux' not found, attempting automatic installation..."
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
  echo "[4/5] tmux found: $(command -v tmux)"
fi

# Register AGY Hub WebApp in ~/.wsh/apps.yaml when running on ABox / wsh (idempotent)
WSH_DIR="${HOME}/.wsh"
WSH_APPS="${WSH_DIR}/apps.yaml"
if [ -d "${WSH_DIR}" ] || command -v wsh >/dev/null 2>&1; then
  DEFAULT_CWD="${HOME}"
  if [ -d "/root/workspace" ]; then
    DEFAULT_CWD="/root/workspace"
  fi
  mkdir -p "${WSH_DIR}"
  python3 - "${WSH_APPS}" "${REPO_DIR}" "${DEFAULT_CWD}" <<'PY'
import pathlib, re, shutil, sys

apps_path = pathlib.Path(sys.argv[1])
repo_dir = sys.argv[2]
default_cwd = sys.argv[3]

existing = apps_path.read_text(encoding="utf-8", errors="replace") if apps_path.is_file() else ""
if re.search(r"(?m)^agy-hub\s*:", existing):
    print(f"[5/5] ABox WebApp 'agy-hub' already configured in {apps_path} (kept existing)")
    sys.exit(0)

if apps_path.is_file():
    shutil.copy2(apps_path, apps_path.with_suffix(".yaml.bak.agy-hub"))

entry = (
    "agy-hub:\n"
    f"  command: python3 {repo_dir}/src/agy_hub/web.py --cwd {default_cwd}\n"
    "  type: web\n"
    "  access: private\n"
    "  stripPrefix: true\n"
    "  healthCheck: /api/meta\n"
    "  startupTimeout: 20s\n"
    "  timeout: 24h\n"
    "  title: AGY Hub\n"
    "  icon: layers\n"
    "  description: 多会话控制台：实时查看与操控 AGY / Codex / Claude Code 对话，支持对话流与 WebSocket 实时终端\n"
    f"  cwd: {repo_dir}\n"
    "  env:\n"
    "    PYTHONUNBUFFERED: \"1\"\n"
)

sep = ""
if existing:
    sep = "\n" if existing.endswith("\n") else "\n\n"
new_content = existing + sep + entry

tmp = apps_path.with_suffix(".yaml.tmp")
tmp.write_text(new_content, encoding="utf-8")
tmp.replace(apps_path)
print(f"[5/5] Registered ABox WebApp 'agy-hub' in {apps_path}")
PY
else
  echo "[5/5] wsh not detected, skipped ABox WebApp registration (run 'agy-hub web' to launch WebApp locally)"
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
echo "Done! Run 'agy-hub' for TUI, or 'agy-hub web' (or open AGY Hub in ABox) for WebApp."
