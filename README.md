# agy-hub

Lightweight, zero-dependency terminal companion toolkit for **Antigravity CLI (`agy`)**:

1. **`agy-hub`** — Full-screen TUI multi-conversation dashboard (inspired by Claude Code's `agents` view) backed by `tmux` grouped sessions:
   - Live **Working / Completed** list with auto-refresh (2s) and latest renamed titles (reads `annotations/*.pbtxt` + `conversation_summaries.db`)
   - Multi-terminal isolation via `tmux` grouped sessions: different terminal tabs operate independently, while opening the same conversation shares the live session
   - Seamless navigation: `→` / `Enter` enters a conversation, `←` on an empty prompt (or `F12` / `Ctrl-b h`) jumps right back to Hub
   - Instant `new session` (`n` / `Tab`) with full cursor movement & multi-line wrapping
   - Fast name search (`Ctrl+F` / `/`, supports `n:` prefix and `all:` full-text) and inline rename (`r` / `F2`)
2. **`agy-statusline`** — Custom `/statusline` script displaying active model, execution mode (`auto` / `plan` / `accept-edits`), Context window bar, and 5h / 1-week quota bars with reset countdowns (auto-selects `gemini-*` vs `3p-*` buckets).

```text
Gemini 4 Neon (Medium) · auto │ Ctx ▓░░░░░░░ 17% (180k/1.0M) │ 5h ░░░░░░ 6% ↺4h49m │ 1w ▓░░░░░ 19% ↺6d1h
```

---

## Installation

Zero third-party Python dependencies (Python 3.9+ stdlib only; `tmux` recommended for background multi-session persistence).

### Option A: `uv tool install` (recommended)
```bash
# From local clone
uv tool install /path/to/agy-hub

# Or directly from a git URL once pushed
uv tool install git+https://your-git-host/your-org/agy-hub.git
```

### Option B: `pip` / `pipx`
```bash
pipx install /path/to/agy-hub
# or
pip install --user /path/to/agy-hub
```

### Option C: Zero-tool symlink (`install.sh`)
```bash
git clone <your-repo-url> agy-hub
cd agy-hub
./install.sh
```

---

## Usage

### 1. Multi-conversation TUI (`agy-hub`)
```bash
agy-hub              # Launch TUI (auto-managed in tmux grouped sessions)
agy-hub --list       # Print Working / Completed summary and exit
agy-hub --cwd        # Show only conversations in the current directory
agy-hub --no-tmux    # Foreground mode without tmux
```

#### Shortcuts
| Key | Action |
| :--- | :--- |
| `↑` / `↓` or `j` / `k` | Navigate conversations |
| `Enter` / `→` / `l` | Open or switch to highlighted conversation |
| `←` (empty prompt) / `F12` / `Ctrl-b h` | Return to `agy-hub` from inside any `agy` conversation |
| `n` / `Tab` | Start a new `agy` session from the bottom prompt |
| `Ctrl+F` / `/` | Search conversations by title (`all:<q>` for full-text) |
| `r` / `F2` | Rename highlighted conversation |
| `w` / `a` | Toggle current-directory filter / archived conversations |
| `x` | Close the background tmux window (keeps conversation history) |
| `q` / `Ctrl+C` | Detach back to your shell (keeps background conversations alive) |
| `Q` | Exit the hub TUI process |

### 2. Status Bar (`agy-statusline`)
Run once inside any `agy` conversation (persisted globally to `~/.gemini/antigravity-cli/settings.json`):

```text
/statusline ~/.local/bin/agy-statusline
```
*(If installed via `uv tool install`, check exact path with `which agy-statusline`.)*

To revert to the built-in statusline:
```text
/statusline reset
```
