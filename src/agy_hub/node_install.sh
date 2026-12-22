#!/usr/bin/env bash
# AGY Hub edge node installer, served by the Hub at <HUB_URL>/api/node/install.sh
# Usage (the AGY Hub 设置 -> 节点 page generates this line):
#   export ABOX_TOKEN=...   # Abox API token (MyBox Settings / abox-cli login)
#   curl -fsSL -H "Authorization: Bearer $ABOX_TOKEN" "$HUB_URL/api/node/install.sh" \
#     | HUB_URL=... NODE_ID=mac NODE_TOKEN=... bash
# Re-running it is safe: it refreshes the code, config and service in place.
set -euo pipefail

: "${HUB_URL:?HUB_URL missing}"
: "${NODE_ID:?NODE_ID missing}"
: "${NODE_TOKEN:?NODE_TOKEN missing}"
: "${ABOX_TOKEN:?请先 export ABOX_TOKEN=<你的 Abox API token> 再运行}"
HUB_URL="${HUB_URL%/}"

DATA_DIR="$HOME/.agy-hub"
REPO_DIR="$DATA_DIR/node-repo"
APP_DIR="$DATA_DIR/node-app"
PKG="$APP_DIR/agy_hub"
LOG="$DATA_DIR/node.log"
PY="$(command -v python3 || true)"

[ -n "$PY" ] || { echo "需要 python3 (>=3.9)"; exit 1; }
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || { echo "python3 版本需 >= 3.9: $("$PY" -V)"; exit 1; }
command -v git >/dev/null || { echo "需要 git"; exit 1; }

echo "==> 从 Git 仓库拉取 agy-hub 源码"
mkdir -p "$DATA_DIR" "$APP_DIR"
if [ -d "$REPO_DIR/.git" ]; then
  git -C "$REPO_DIR" fetch --depth 1 origin main && git -C "$REPO_DIR" reset --hard origin/main
else
  rm -rf "$REPO_DIR"
  CLONED=0
  for U in ${REPO_URL:+"$REPO_URL"} "git@code.byted.org:tong.zhou1/agy-hub.git" "https://github.com/zachx121/avg-hub.git"; do
    echo "    尝试: $U"
    if git clone --depth 1 "$U" "$REPO_DIR"; then
      CLONED=1
      break
    fi
  done
  [ "$CLONED" = "1" ] || { echo "拉取 agy-hub 源码失败，请确认本机 git SSH/网络权限或指定 REPO_URL"; exit 1; }
fi
if [ -d "$PKG" ] && [ ! -L "$PKG" ]; then
  rm -rf "$PKG"
fi
ln -sfn "$REPO_DIR/src/agy_hub" "$PKG"
touch "$DATA_DIR/.node-git-managed"   # marks a managed git install: allows git self-update

echo "==> 写入节点配置 $DATA_DIR/node.json (权限 600)"
( umask 077
  HUB_URL="$HUB_URL" NODE_ID="$NODE_ID" NODE_TOKEN="$NODE_TOKEN" ABOX_TOKEN="$ABOX_TOKEN" "$PY" - "$DATA_DIR/node.json" <<'PYEOF'
import json, os, sys
cfg = {k.lower(): os.environ[k] for k in ("HUB_URL", "NODE_ID", "NODE_TOKEN", "ABOX_TOKEN")}
with open(sys.argv[1], "w") as f:
    json.dump(cfg, f, indent=2)
PYEOF
)

BIN="$HOME/.local/bin"
mkdir -p "$BIN"
if [ -e "$BIN/agy-hub" ] && ! grep -q "agy-hub-node-wrapper" "$BIN/agy-hub" 2>/dev/null \
   && head -c 400 "$BIN/agy-hub" | grep -q "agy-hub: Lightweight terminal multi-conversation manager"; then
  mv "$BIN/agy-hub" "$BIN/agy-hub.bak-$(date +%Y%m%d%H%M%S)"
  echo "==> 旧版单文件 agy-hub 已备份为 $BIN/agy-hub.bak-*"
fi
if [ ! -e "$BIN/agy-hub" ] || grep -q "agy-hub-node-wrapper" "$BIN/agy-hub" 2>/dev/null; then
  printf '#!/bin/sh\n# agy-hub-node-wrapper\nexec "%s" "%s/hub.py" "$@"\n' "$PY" "$PKG" > "$BIN/agy-hub"
  chmod +x "$BIN/agy-hub"
  echo "==> CLI: $BIN/agy-hub (agy-hub list / send / new)"
else
  echo "==> 已存在非本脚本生成的 $BIN/agy-hub, 未覆盖; 可用: $PY $PKG/hub.py"
fi

SKILL_SRC=""
if [ -f "$REPO_DIR/skills/agy-hub/SKILL.md" ]; then
  SKILL_SRC="$REPO_DIR/skills/agy-hub/SKILL.md"
elif [ -f "$PKG/SKILL.md" ]; then
  SKILL_SRC="$PKG/SKILL.md"
fi
if [ -n "$SKILL_SRC" ]; then
  SKILL_STAGE="$DATA_DIR/skill"
  mkdir -p "$SKILL_STAGE"
  ln -sfn "$SKILL_SRC" "$SKILL_STAGE/SKILL.md"
  for SBASE in "$HOME/.agents/skills" "$HOME/.claude/skills"; do
    mkdir -p "$SBASE"
    if [ -L "$SBASE/agy-hub" ] || [ ! -e "$SBASE/agy-hub" ]; then
      ln -sfn "$SKILL_STAGE" "$SBASE/agy-hub"
      echo "==> Skill: $SBASE/agy-hub -> $SKILL_STAGE"
    else
      echo "==> 已存在自定义目录 $SBASE/agy-hub, 跳过覆盖"
    fi
  done
fi

command -v tmux >/dev/null || echo "!! 未找到 tmux: AGY / Codex 对话需要它 (brew install tmux); CC 对话不受影响"

if [ "$(uname -s)" = "Darwin" ]; then
  LABEL="com.agy-hub.node"
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>$PKG/hub.py</string><string>node</string><string>connect</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$BIN:$HOME/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:$PATH</string>
    <key>LANG</key><string>en_US.UTF-8</string>
  </dict>
  <key>WorkingDirectory</key><string>$HOME</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "==> 已注册 launchd 常驻服务 $LABEL (开机自启, 崩溃自拉起)"
  echo "    停止: launchctl bootout gui/$(id -u)/$LABEL"
else
  SUP="$DATA_DIR/node-supervisor.sh"
  PIDF="$DATA_DIR/node-supervisor.pid"
  cat > "$SUP" <<EOF
#!/usr/bin/env bash
set -u
DATA_DIR="$DATA_DIR"
PY="$PY"
PKG="$PKG"
LOG="$LOG"
PIDF="$PIDF"
export PATH="$BIN:\$HOME/.npm-global/bin:\$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:\$PATH"

is_running() {
  [ -f "\$PIDF" ] && kill -0 "\$(cat "\$PIDF" 2>/dev/null)" 2>/dev/null
}

case "\${1:-}" in
  --stop)
    if is_running; then
      SPID="\$(cat "\$PIDF" 2>/dev/null)"
      pkill -P "\$SPID" 2>/dev/null || true
      kill "\$SPID" 2>/dev/null || true
    fi
    pkill -f "\$PKG/hub.py node connect" 2>/dev/null || true
    rm -f "\$PIDF"
    exit 0
    ;;
  --run-loop)
    echo \$\$ > "\$PIDF"
    trap 'pkill -P \$\$ 2>/dev/null || true; rm -f "\$PIDF"; exit 0' TERM INT
    while true; do
      "\$PY" "\$PKG/hub.py" node connect >> "\$LOG" 2>&1
      RC=\$?
      echo "\$(date '+%F %T') [supervisor] node exited (code=\$RC), restarting in 5s..." >> "\$LOG"
      sleep 5
    done
    ;;
  --ensure|"")
    is_running && exit 0
    nohup "\$0" --run-loop >/dev/null 2>&1 < /dev/null &
    ;;
esac
EOF
  chmod +x "$SUP"

  if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    "$SUP" --stop 2>/dev/null || true
    UNIT_DIR="$HOME/.config/systemd/user"
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/agy-hub-node.service" <<EOF
[Unit]
Description=AGY Hub Edge Node ($NODE_ID)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$HOME
Environment=PATH=$BIN:$HOME/.npm-global/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$PY $PKG/hub.py node connect
Restart=always
RestartSec=5
StandardOutput=append:$LOG
StandardError=append:$LOG

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now agy-hub-node.service
    command -v loginctl >/dev/null 2>&1 && loginctl enable-linger "$USER" 2>/dev/null || true
    echo "==> 已注册 systemd --user 常驻服务 agy-hub-node.service (开机自启, 崩溃自拉起)"
    echo "    停止: systemctl --user disable --now agy-hub-node.service"
  else
    "$SUP" --stop 2>/dev/null || true
    "$SUP"
    AUTO_MODES="崩溃自拉起 (supervisor)"
    if command -v crontab >/dev/null 2>&1; then
      CRON_TAG="# agy-hub-node-keepalive"
      CUR_CRON="$(crontab -l 2>/dev/null | grep -vF "$CRON_TAG" || true)"
      {
        [ -n "$CUR_CRON" ] && printf '%s\n' "$CUR_CRON"
        printf '@reboot %s --ensure %s\n' "$SUP" "$CRON_TAG"
        printf '*/2 * * * * %s --ensure %s\n' "$SUP" "$CRON_TAG"
      } | crontab - 2>/dev/null && AUTO_MODES="$AUTO_MODES + crontab 开机/巡检保活" || true
    fi
    if [ -f "$HOME/.abox/setup.sh" ] && ! grep -qF "$SUP" "$HOME/.abox/setup.sh" 2>/dev/null; then
      printf '\n# agy-hub-node auto-start\n[ -x "%s" ] && "%s" --ensure\n' "$SUP" "$SUP" >> "$HOME/.abox/setup.sh"
      AUTO_MODES="$AUTO_MODES + ~/.abox/setup.sh"
    fi
    echo "==> 已后台启动 ($AUTO_MODES), 日志 $LOG"
    echo "    停止: $SUP --stop"
  fi
fi

sleep 5
echo "==> 最近日志 ($LOG):"
tail -n 5 "$LOG" 2>/dev/null || true

if [ "${SKIP_TOOLS:-0}" != "1" ]; then
  "$PY" "$PKG/hub.py" tools install || echo "!! 部分 CLI 安装失败（不影响节点运行），可稍后重跑: agy-hub tools install"
fi
