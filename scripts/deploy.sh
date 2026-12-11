#!/usr/bin/env bash
set -euo pipefail

case ${1:-} in
  '') dry_run=false ;;
  --dry-run) dry_run=true ;;
  *) printf 'Usage: %s [--dry-run]\n' "$0" >&2; exit 2 ;;
esac
if (( $# > 1 )); then
  printf 'Usage: %s [--dry-run]\n' "$0" >&2
  exit 2
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

print_command() {
  printf '+'
  printf ' %q' "$@"
  printf '\n'
}

run() {
  print_command "$@"
  if ! "$dry_run"; then "$@"; fi
}

wait_healthy() {
  local service=$1 container state
  local deadline=$((SECONDS + 120))
  if "$dry_run"; then
    print_command docker compose ps -q "$service"
    print_command docker inspect --format '{{.State.Health.Status}}' "<$service-container>"
    printf '# Wait up to 120 seconds for %s to become healthy\n' "$service"
    return
  fi
  while (( SECONDS < deadline )); do
    container=$(docker compose ps -q "$service") || return 1
    if [[ -n "$container" ]]; then
      state=$(docker inspect --format '{{.State.Health.Status}}' "$container" 2>/dev/null) || state=unknown
      if [[ "$state" == healthy ]]; then return; fi
    fi
    sleep 2
  done
  printf '%s did not become healthy within 120 seconds; stopping rollout.\n' "$service" >&2
  return 1
}

if ! "$dry_run"; then
  # The host runs the rollout from a single Compose project directory.
  exec 9<.
  flock -n 9 || { printf 'Another rollout is running.\n' >&2; exit 1; }
fi

run docker compose build
run docker compose run --rm --no-deps release

# Provision the peer before stopping the original replica on a first rollout.
bootstrapped=false
if "$dry_run"; then
  printf '# On first rollout, start web2 and wait for it before replacing web.\n'
  print_command docker compose ps -q web2
  run docker compose up -d --no-deps web2
  wait_healthy web2
else
  peer=$(docker compose ps -q web2)
  if [[ -z "$peer" ]]; then
    run docker compose up -d --no-deps web2
    bootstrapped=true
  fi
  wait_healthy web2
fi

run docker compose up -d --no-deps --force-recreate web
wait_healthy web

if ! "$bootstrapped"; then
  if "$dry_run"; then printf '# On subsequent rollouts, replace web2 after web is healthy.\n'; fi
  run docker compose up -d --no-deps --force-recreate web2
  wait_healthy web2
fi

run docker compose up -d --no-deps --force-recreate scheduler book-index
if "$dry_run"; then
  printf '# If auth-mail is enabled or running:\n'
  print_command docker compose config --services
  print_command docker compose --profile auth-mail ps -q auth-mail
  run docker compose up -d --no-deps --force-recreate auth-mail
else
  services=$(docker compose config --services)
  auth_mail=$(docker compose --profile auth-mail ps -q auth-mail)
  if [[ -n "$auth_mail" ]] || grep -qx auth-mail <<< "$services"; then
    run docker compose up -d --no-deps --force-recreate auth-mail
  fi
fi
