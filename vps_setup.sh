#!/bin/bash
# ============================================================
# PowerTrader Binance Edition — VPS Setup & Management Script
# ============================================================
# Usage:
#   bash vps_setup.sh install     — full first-time installation
#   bash vps_setup.sh start       — start the bot
#   bash vps_setup.sh stop        — stop the bot
#   bash vps_setup.sh restart     — restart the bot
#   bash vps_setup.sh status      — show bot status + recent logs
#   bash vps_setup.sh logs        — tail live logs
#   bash vps_setup.sh update      — pull latest code
#   bash vps_setup.sh setup-keys  — enter/update API keys
#   bash vps_setup.sh train       — run AI boundary training
#   bash vps_setup.sh mode MODE   — change engine mode

# ── Config ────────────────────────────────────────────────────
BOT_USER="powertrader"
BOT_DIR="/home/$BOT_USER/powertrader"
LOG_DIR="$BOT_DIR/logs"
SERVICE_NAME="powertrader"
PYTHON="python3"

# ── Colours ───────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'
ok()   { echo -e "${GREEN}  ✓ $1${NC}"; }
warn() { echo -e "${YELLOW}  ⚠ $1${NC}"; }
err()  { echo -e "${RED}  ✗ $1${NC}"; exit 1; }
info() { echo -e "${CYAN}  → $1${NC}"; }
step() { echo -e "\n${BOLD}  [$1]${NC}"; }

banner() {
  echo -e "${CYAN}"
  echo "╔══════════════════════════════════════════════╗"
  echo "║  PowerTrader Binance Edition — VPS Manager   ║"
  echo "╚══════════════════════════════════════════════╝"
  echo -e "${NC}"
}

require_root() {
  [ "$EUID" -eq 0 ] || err "This command requires root. Run: sudo bash vps_setup.sh $1"
}

# ── Python version check ──────────────────────────────────────
check_python() {
  PY_VER=$($PYTHON -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>/dev/null)
  if [ -z "$PY_VER" ]; then
    err "Python3 not found. Install with: apt-get install python3"
  fi
  PY_MINOR=$(echo $PY_VER | cut -d. -f2)
  if [ "$PY_MINOR" -lt 9 ]; then
    err "Python $PY_VER not supported. Need 3.9–3.11."
  fi
  if [ "$PY_MINOR" -gt 11 ]; then
    warn "Python $PY_VER — TensorFlow may have issues. Recommended: 3.9–3.11."
  else
    ok "Python $PY_VER"
  fi
}

# ── Install ───────────────────────────────────────────────────
cmd_install() {
  require_root "install"
  banner
  echo -e "${BOLD}  Full installation starting...${NC}\n"

  step "System packages"
  apt-get update -qq
  apt-get install -y -qq python3 python3-pip python3-venv git tmux curl ufw logrotate
  ok "System packages installed"

  step "Firewall (UFW)"
  ufw --force reset
  ufw default deny incoming
  ufw default allow outgoing
  ufw allow ssh
  ufw --force enable
  ok "UFW configured — only SSH allowed inbound"

  step "Dedicated user"
  if id "$BOT_USER" &>/dev/null; then
    warn "User $BOT_USER already exists"
  else
    useradd -m -s /bin/bash "$BOT_USER"
    ok "Created user: $BOT_USER"
  fi

  step "Bot directory"
  mkdir -p "$BOT_DIR" "$LOG_DIR"
  chown -R "$BOT_USER:$BOT_USER" "/home/$BOT_USER"
  ok "Directory: $BOT_DIR"

  step "Code — copy from current directory"
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ "$SCRIPT_DIR" != "$BOT_DIR" ]; then
    cp -r "$SCRIPT_DIR"/. "$BOT_DIR/"
    chown -R "$BOT_USER:$BOT_USER" "$BOT_DIR"
    ok "Files copied to $BOT_DIR"
  else
    ok "Already in $BOT_DIR"
  fi

  check_python

  step "Python dependencies"
  cd "$BOT_DIR"
  sudo -u "$BOT_USER" $PYTHON -m pip install --user -q -r requirements.txt
  ok "Python packages installed"

  step "systemd service"
  cp "$BOT_DIR/powertrader.service" /etc/systemd/system/powertrader.service
  systemctl daemon-reload
  systemctl enable "$SERVICE_NAME"
  ok "systemd service installed and enabled"

  step "Log rotation"
  cat > /etc/logrotate.d/powertrader << 'LOGEOF'
/home/powertrader/powertrader/logs/*.log {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
LOGEOF
  ok "Log rotation configured (14 days)"

  step "API credentials"
  info "Setting up API keys as user $BOT_USER"
  sudo -u "$BOT_USER" $PYTHON "$BOT_DIR/start_headless.py" --setup

  echo ""
  ok "Installation complete!"
  echo ""
  echo -e "  ${BOLD}Next steps:${NC}"
  echo -e "  1. Set engine mode:  ${CYAN}bash vps_setup.sh mode spot_live${NC}"
  echo -e "  2. Run training:     ${CYAN}bash vps_setup.sh train${NC}"
  echo -e "  3. Start the bot:    ${CYAN}bash vps_setup.sh start${NC}"
  echo -e "  4. View logs:        ${CYAN}bash vps_setup.sh logs${NC}"
  echo ""
}

# ── Mode change ───────────────────────────────────────────────
cmd_mode() {
  require_root "mode"
  banner
  MODE="${2:-}"
  VALID="spot_live spot_demo futures_live futures_demo"
  if [[ ! " $VALID " =~ " $MODE " ]]; then
    echo -e "  ${BOLD}Available modes:${NC}"
    for m in $VALID; do echo -e "  ${CYAN}$m${NC}"; done
    echo ""
    read -p "  Enter mode: " MODE
  fi
  if [[ ! " $VALID " =~ " $MODE " ]]; then
    err "Invalid mode: $MODE"
  fi

  # Update service ExecStart
  sed -i "s|--mode [a-z_]*|--mode $MODE|g" /etc/systemd/system/powertrader.service
  systemctl daemon-reload
  ok "Mode set to: $MODE"

  if systemctl is-active --quiet "$SERVICE_NAME"; then
    info "Restarting bot with new mode..."
    systemctl restart "$SERVICE_NAME"
    sleep 2
    ok "Bot restarted in [$MODE] mode"
  fi
}

# ── Start ─────────────────────────────────────────────────────
cmd_start() {
  require_root "start"
  banner
  if systemctl is-active --quiet "$SERVICE_NAME"; then
    warn "Bot is already running."
    systemctl status "$SERVICE_NAME" --no-pager -l | tail -5
    return
  fi
  systemctl start "$SERVICE_NAME"
  sleep 3
  if systemctl is-active --quiet "$SERVICE_NAME"; then
    ok "Bot started"
    info "View logs: bash vps_setup.sh logs"
  else
    err "Failed to start. Showing last 20 log lines:"
    journalctl -u "$SERVICE_NAME" --no-pager -n 20
  fi
}

# ── Stop ──────────────────────────────────────────────────────
cmd_stop() {
  require_root "stop"
  banner
  systemctl stop "$SERVICE_NAME"
  ok "Bot stopped"
}

# ── Restart ───────────────────────────────────────────────────
cmd_restart() {
  require_root "restart"
  banner
  systemctl restart "$SERVICE_NAME"
  sleep 3
  if systemctl is-active --quiet "$SERVICE_NAME"; then
    ok "Bot restarted"
  else
    err "Restart failed"
    journalctl -u "$SERVICE_NAME" --no-pager -n 20
  fi
}

# ── Status ────────────────────────────────────────────────────
cmd_status() {
  banner
  echo -e "  ${BOLD}Service:${NC}"
  systemctl status "$SERVICE_NAME" --no-pager -l
  echo ""

  # Show current mode from service file
  MODE=$(grep -oP '(?<=--mode )\S+' /etc/systemd/system/powertrader.service 2>/dev/null || echo "unknown")
  echo -e "  ${BOLD}Engine mode:${NC}  ${CYAN}$MODE${NC}"
  echo ""

  echo -e "  ${BOLD}Recent logs (last 25 lines):${NC}"
  if [ -f "$LOG_DIR/powertrader.log" ]; then
    tail -25 "$LOG_DIR/powertrader.log"
  else
    warn "No log file yet"
    journalctl -u "$SERVICE_NAME" --no-pager -n 25
  fi
}

# ── Logs ──────────────────────────────────────────────────────
cmd_logs() {
  banner
  info "Tailing live logs (Ctrl+C to stop)..."
  echo ""
  if [ -f "$LOG_DIR/powertrader.log" ]; then
    tail -f "$LOG_DIR/powertrader.log"
  else
    journalctl -u "$SERVICE_NAME" -f --no-pager
  fi
}

# ── Update ────────────────────────────────────────────────────
cmd_update() {
  require_root "update"
  banner
  step "Updating code"
  warn "Stopping bot for update..."
  was_running=false
  systemctl is-active --quiet "$SERVICE_NAME" && was_running=true && systemctl stop "$SERVICE_NAME"

  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ "$SCRIPT_DIR" != "$BOT_DIR" ]; then
    cp -r "$SCRIPT_DIR"/. "$BOT_DIR/"
    chown -R "$BOT_USER:$BOT_USER" "$BOT_DIR"
    ok "Files updated"
  else
    ok "Files already in place"
  fi

  cd "$BOT_DIR"
  sudo -u "$BOT_USER" $PYTHON -m pip install --user -q -r requirements.txt
  ok "Dependencies updated"

  $was_running && systemctl start "$SERVICE_NAME" && sleep 2 && ok "Bot restarted"
}

# ── Setup keys ────────────────────────────────────────────────
cmd_setup_keys() {
  banner
  step "API key setup"
  if [ -n "$BOT_USER" ] && id "$BOT_USER" &>/dev/null 2>&1; then
    sudo -u "$BOT_USER" $PYTHON "$BOT_DIR/start_headless.py" --setup
  else
    $PYTHON "$BOT_DIR/start_headless.py" --setup
  fi
}

# ── Train ─────────────────────────────────────────────────────
cmd_train() {
  banner
  step "AI boundary training"
  warn "Training takes 10-60 minutes on CPU depending on VPS specs."
  echo ""
  info "Starting in a tmux session named 'training'"
  echo ""
  read -p "  Start training now? (y/N): " resp
  if [[ "$resp" == "y" || "$resp" == "Y" ]]; then
    was_running=false
    systemctl is-active --quiet "$SERVICE_NAME" && was_running=true
    [ "$was_running" = true ] && warn "Stopping bot during training..." && systemctl stop "$SERVICE_NAME"

    tmux new-session -d -s training \
      "cd $BOT_DIR && sudo -u $BOT_USER $PYTHON pt_trainer.py; echo 'Training done. Press Enter.'; read"
    ok "Training started in tmux session 'training'"
    info "Attach:  tmux attach -t training"
    info "Detach:  Ctrl+B then D"

    if [ "$was_running" = true ]; then
      info "Bot will NOT auto-restart — start manually after training:"
      info "bash vps_setup.sh start"
    fi
  fi
}

# ── Router ────────────────────────────────────────────────────
banner
case "${1:-help}" in
  install)    cmd_install ;;
  start)      cmd_start ;;
  stop)       cmd_stop ;;
  restart)    cmd_restart ;;
  status)     cmd_status ;;
  logs)       cmd_logs ;;
  update)     cmd_update "$@" ;;
  setup-keys) cmd_setup_keys ;;
  train)      cmd_train ;;
  mode)       cmd_mode "$@" ;;
  *)
    echo -e "  ${BOLD}Usage:${NC} bash vps_setup.sh [command]"
    echo ""
    echo -e "  ${CYAN}install${NC}       Full first-time VPS setup"
    echo -e "  ${CYAN}start${NC}         Start the trading bot"
    echo -e "  ${CYAN}stop${NC}          Stop the trading bot"
    echo -e "  ${CYAN}restart${NC}       Restart the trading bot"
    echo -e "  ${CYAN}status${NC}        Show status + recent logs"
    echo -e "  ${CYAN}logs${NC}          Tail live log output"
    echo -e "  ${CYAN}update${NC}        Update code files"
    echo -e "  ${CYAN}setup-keys${NC}    Enter or update API keys"
    echo -e "  ${CYAN}train${NC}         Run AI boundary training"
    echo -e "  ${CYAN}mode MODE${NC}     Change engine mode"
    echo ""
    echo -e "  ${BOLD}Modes:${NC}  spot_live  spot_demo  futures_live  futures_demo"
    echo ""
    ;;
esac
