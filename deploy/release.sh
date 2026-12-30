#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
base=/opt/signin-panel-releases
mkdir -p "$base"
exec 9>"$base/.publish"
flock -n 9 || exit 1
rev=$(git rev-parse --verify "${2:-HEAD}^{commit}")
dest="$base/$rev"
if [[ ! -d "$dest" ]]; then
  stage=$(mktemp -d "$base/build.XXXXXXXX")
  git archive "$rev" | tar -x -C "$stage"
  test -s "$stage/static/app/index.html"
  test -s "$stage/deploy/rolling.py"
  if [[ -d "$base/active/static/app/assets" ]]; then
    if ! cmp -s "$base/active/requirements.txt" "$stage/requirements.txt"; then
      echo "Warning: requirements.txt differs from active release; continuing (publish check_lock validates lower bounds against requirements.lock)." >&2
    fi
    cp -an "$base/active/static/app/assets/." "$stage/static/app/assets/"
  fi
  mv "$stage" "$dest"
  if id odai >/dev/null 2>&1; then
    if ! chown -R odai:odai "$dest"; then
      echo "Failed to chown release $dest to odai:odai; publish aborted." >&2
      exit 1
    fi
  fi
fi
case ${1:-stage} in
  stage) echo "$dest" ;;
  init) ln -sT "$dest" "$base/active" ;;
  publish)
    data_dir="${SIGNIN_PANEL_DATA_DIR:-/opt/signin-panel/data}"
    if [[ -e "$data_dir/postgres.required" || -e "$data_dir/postgres.dsn" ]]; then
      if [[ ! -s "$dest/app/pg.py" || ! -s "$dest/deploy/postgres.sql" ]]; then
        echo "Release lacks PostgreSQL support. A SQLite-only worker would fork live data." >&2
        exit 1
      fi
    fi
    if [[ -n "${ODAI_VENV_DIR:-}" ]]; then
      venv_dir="$ODAI_VENV_DIR"
    elif [[ -n "${ODAI_VENV_PYTHON:-}" ]]; then
      venv_dir=$(python3 -c 'import os,sys; print(os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[1]))))' "$ODAI_VENV_PYTHON")
    else
      venv_dir=/opt/signin-panel/.venv
    fi
    lock_python="${ODAI_VENV_PYTHON:-$venv_dir/bin/python}"
    test -L "$base/active"
    prev_target=$(readlink -f "$base/active" 2>/dev/null || readlink "$base/active")
    prev_rev=$(basename "$prev_target")
    rollback=0
    if [[ "$rev" != "$prev_rev" ]] && git merge-base --is-ancestor "$rev" "$prev_rev" 2>/dev/null; then
      rollback=1
    fi
    venv_label=publish
    if (( rollback )); then venv_label=rollback; fi
    venv_args=(
      --venv "$venv_dir"
      --python "$lock_python"
      --lock "$dest/requirements.lock"
      --requirements "$dest/requirements.txt"
      --checker "$dest/deploy/check_lock.py"
      --label "$venv_label"
    )
    if [[ -z "${ODAI_VENV_PYTHON:-}" && -z "${ODAI_VENV_DIR:-}" && ! -e "$venv_dir" && ! -L "$venv_dir" && ! -e "$(dirname "$venv_dir")" ]]; then
      venv_args+=(--allow-missing)
    fi
    if [[ -n "${ODAI_VENV_PYTHON:-}" && ! -L "$venv_dir" ]]; then
      venv_args+=(--allow-non-symlink)
    fi
    # check_venv.py runs the target release's checker with the venv interpreter, equivalent to:
    # "$lock_python" "$dest/deploy/check_lock.py" --lock "$dest/requirements.lock" --requirements "$dest/requirements.txt"
    if ! python3 deploy/check_venv.py "${venv_args[@]}"; then
      echo "Venv/lock validation failed for $dest ($rev); publish aborted before reload." >&2
      if (( rollback )); then
        echo "Rollback blocked: release $rev is older than active $prev_rev and its requirements.lock does not match the current venv." >&2
        echo "Switch $venv_dir to a versioned venv matching $dest/requirements.lock, restart signin-panel.service so the rolling parent uses it, then retry:" >&2
        echo "  sudo ln -sfnT $(dirname "$venv_dir")/<matching-venv> $venv_dir" >&2
        echo "  sudo systemctl restart signin-panel.service" >&2
        echo "  bash deploy/release.sh publish $rev" >&2
      else
        echo "Publish blocked: ensure $venv_dir is a symlink to a versioned venv matching $dest/requirements.lock (or update requirements.lock), restart signin-panel.service if the venv changed, then retry:" >&2
        echo "  sudo ln -sfnT $(dirname "$venv_dir")/<matching-venv> $venv_dir" >&2
        echo "  sudo systemctl restart signin-panel.service" >&2
        echo "  bash deploy/release.sh publish $rev" >&2
      fi
      exit 1
    fi
    if [[ -e "$base/.draining" ]]; then echo "Previous worker draining" >&2; exit 1; fi
    [[ $(readlink "$base/active") != "$dest" ]] || exit 0
    wait_sec="${ODAI_PUBLISH_WAIT_SEC:-180}"
    if ! [[ "$wait_sec" =~ ^[0-9]+$ ]] || (( wait_sec <= 0 )); then
      echo "Invalid ODAI_PUBLISH_WAIT_SEC: $wait_sec" >&2
      exit 2
    fi
    gate_python="${ODAI_GATE_PYTHON:-${ODAI_VENV_PYTHON:-$venv_dir/bin/python}}"
    if [[ ! -x "$gate_python" ]]; then
      if command -v "$gate_python" >/dev/null 2>&1; then
        gate_python=$(command -v "$gate_python")
      else
        echo "Gate python not found at $gate_python; publish aborted." >&2
        exit 1
      fi
    fi
    gate_packages=/opt/signin-panel/.gate-packages
    gate_env=(env "ODAI_RELEASE_VENV_CHECKED=1")
    if [[ -e "$gate_packages" ]]; then
      gate_env=(env "ODAI_RELEASE_VENV_CHECKED=1" "PYTHONPATH=${gate_packages}${PYTHONPATH:+:$PYTHONPATH}")
    fi
    if ! "${gate_env[@]}" "$gate_python" "$dest/deploy/check_release.py" --root "$dest"; then
      echo "Release gate failed for $dest; publish aborted before reload." >&2
      exit 1
    fi
    ln -sfnT "$dest" "$base/candidate"
    systemctl reload signin-panel.service
    for ((i=0;i<wait_sec*10;i++)); do
      if [[ $(readlink "$base/active") == "$dest" ]]; then
        python3 deploy/cleanup_releases.py --base "$base" --keep "${ODAI_RELEASE_KEEP:-10}" || {
          echo "Warning: release cleanup failed; publish succeeded" >&2
          true
        }
        python3 deploy/cleanup_backups.py --base /root/odai-backups --keep "${ODAI_BACKUP_KEEP:-10}" || {
          echo "Warning: backup cleanup failed; publish succeeded" >&2
          true
        }
        echo "active $rev"
        echo "healthz check: curl -fsS http://127.0.0.1:${ODAI_HEALTH_PORT:-18081}/healthz"
        echo "rollback: bash deploy/release.sh publish $prev_rev"
        echo "rollback venv: ensure $venv_dir matches $base/$prev_rev/requirements.lock (switch symlink and restart signin-panel.service if needed)"
        exit 0
      fi
      sleep .1
    done
    echo "Switch unconfirmed. Check active and journalctl -u signin-panel." >&2
    echo "healthz check: curl -fsS http://127.0.0.1:${ODAI_HEALTH_PORT:-18081}/healthz" >&2
    echo "Not rolling back automatically; inspect active and healthz first." >&2
    echo "rollback: bash deploy/release.sh publish $prev_rev" >&2
    echo "rollback venv: ensure $venv_dir matches $base/$prev_rev/requirements.lock (switch symlink and restart signin-panel.service if needed)" >&2
    exit 1 ;;
  *) exit 2 ;;
esac
