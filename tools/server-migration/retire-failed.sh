#!/usr/bin/env bash
# Clear a failed delivery record so the next `sb host apply` is admitted again.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
  cat <<'EOF'
Usage: retire-failed.sh --project-dir DIR --environment ENV --remote NAME
                        (--original-request-id REQ | --job-id JOB) --confirm

After a failed durable apply, the next apply refuses with required_evidence_missing
or operation_busy. This runs:
  sb host retire-delivery --project-dir DIR --environment ENV --remote NAME \
    --original-request-id REQ --confirm --json
With --job-id the request id is read from `sb job-status JOB --json`.

On a joined remote sb answers with the receipt of a server job. The script then waits
for that job (sb job-status JOB --remote NAME --wait) and reads its answer
(sb job-output JOB --remote NAME --stream stdout).

Exit status: 0 retired, 75 submitted to a joined remote but not confirmed (the
commands that show the result are printed), anything else is a refusal or an error.

Only retire a delivery whose job has ended (failed, timed_out, cancelled,
interrupted). Read `sb job-output JOB` first: the record is the evidence of what failed.

Options:
  --dry-run   print the commands, run nothing
  --confirm   required
  --yes       skip the interactive prompt
  -h, --help  this help
EOF
}

# The last line of stdin that is a JSON object, or nothing. With an operation, only
# an object that names it.
last_json() { # [operation]
  "$PYTHON" -c '
import json, sys
found = ""
for line in sys.stdin:
    try:
        value = json.loads(line)
    except ValueError:
        continue
    if isinstance(value, dict) and (len(sys.argv) < 2 or value.get("operation") == sys.argv[1]):
        found = line.strip()
if found:
    print(found)
' "$@"
}

PROJECT_DIR="" ENVIRONMENT="" REMOTE="" REQUEST_ID="" JOB_ID=""
while [ $# -gt 0 ]; do
  common_flag "$1" && { shift; continue; }
  case $1 in
    -h | --help) usage; exit 0 ;;
    --project-dir) require_value "$1" "${2:-}"; PROJECT_DIR=$2; shift 2 ;;
    --environment) require_value "$1" "${2:-}"; ENVIRONMENT=$2; shift 2 ;;
    --remote) require_value "$1" "${2:-}"; REMOTE=$2; shift 2 ;;
    --original-request-id) require_value "$1" "${2:-}"; REQUEST_ID=$2; shift 2 ;;
    --job-id) require_value "$1" "${2:-}"; JOB_ID=$2; shift 2 ;;
    *) usage_error "unknown argument: $1" ;;
  esac
done
require_set --project-dir "$PROJECT_DIR"
require_set --environment "$ENVIRONMENT"
require_set --remote "$REMOTE"
[ -n "$REQUEST_ID" ] || [ -n "$JOB_ID" ] || usage_error "give --original-request-id or --job-id"

if [ -z "$REQUEST_ID" ]; then
  if [ "$DRY_RUN" = 1 ]; then
    run "$SB" job-status "$JOB_ID" --json
    REQUEST_ID="<request_id from job-status>"
  else
    status_json=$("$SB" job-status "$JOB_ID" --json) || die "sb job-status $JOB_ID failed"
    lifecycle=$(printf '%s' "$status_json" | json_field lifecycle)
    case $lifecycle in
      failed | timed_out | cancelled | interrupted) ;;
      *) die "job $JOB_ID is '${lifecycle:-unknown}', not ended; refusing to retire a live delivery" ;;
    esac
    REQUEST_ID=$(printf '%s' "$status_json" | json_field request_id)
    [ -n "$REQUEST_ID" ] || die "job $JOB_ID has no request_id"
  fi
fi

confirm_or_die "retire delivery $REQUEST_ID for $ENVIRONMENT on $REMOTE"
if [ "$DRY_RUN" = 1 ]; then
  run "$SB" host retire-delivery --project-dir "$PROJECT_DIR" --environment "$ENVIRONMENT" \
    --remote "$REMOTE" --original-request-id "$REQUEST_ID" --confirm --json
  exit 0
fi
set +e
out=$("$SB" host retire-delivery --project-dir "$PROJECT_DIR" --environment "$ENVIRONMENT" \
  --remote "$REMOTE" --original-request-id "$REQUEST_ID" --confirm --json 2>&1)
rc=$?
set -e
printf '%s\n' "$out"
# Only parsed top-level fields decide below: a request id or a detail may hold any text.
reply=$(printf '%s\n' "$out" | last_json retire-delivery)
[ -n "$reply" ] || reply=$(printf '%s\n' "$out" | last_json)
field() { printf '%s' "$reply" | json_field "$1"; }

# A joined remote answers with the receipt of its own job: accepted, not yet retired.
retire_job=""
if [ "$rc" = 0 ] && [ "$(field operation)" != retire-delivery ]; then retire_job=$(field job_id); fi
if [ -n "$retire_job" ]; then
  log "waiting for job $retire_job on $REMOTE"
  waited=0
  "$SB" job-status "$retire_job" --remote "$REMOTE" --wait --json >/dev/null 2>&1 || waited=$?
  reply=""
  if [ "$waited" != 75 ]; then
    reply=$("$SB" job-output "$retire_job" --remote "$REMOTE" --stream stdout 2>/dev/null | last_json retire-delivery) || reply=""
  fi
  if [ -z "$reply" ]; then
    {
      printf '%s\n' "the retirement of $REQUEST_ID was submitted as job $retire_job but is not confirmed. See its result with:"
      printf '  %s\n' "$(quote_argv "$SB" job-status "$retire_job" --remote "$REMOTE" --wait)" \
        "$(quote_argv "$SB" job-output "$retire_job" --remote "$REMOTE")"
    } >&2
    exit 75
  fi
  printf '%s\n' "$reply"
  [ "$waited" = 0 ] || rc=1
fi
ok=$(field ok)
# Only the command's own ok: true means retired.
if [ "$rc" = 0 ] && [ "$ok" != True ]; then rc=1; fi
cleanup=$(field host_state_cleanup)
if [ "$cleanup" = pending ]; then
  if [ -n "$(field next_command)" ]; then
    next="run the next_command above"
  else
    # An sb without next_command has committed the retirement and answers every later
    # call with delivery_terminal_conflict, so a repeat never reaches the cleanup.
    next="this sb is too old to finish that, and running it again cannot clear it. Update sb (on a joined remote, the server's) and retire once more, or apply again; if that refuses with unproven_staged_revision, retire that apply's request id"
  fi
  printf '%s\n' "delivery $REQUEST_ID is retired, but host state still fences the target; $next" >&2
elif [ "$ok" = True ]; then
  if [ "$cleanup" != completed ] && [ "$(field already_retired)" = True ]; then
    # The retire that clears a stale staged revision only runs on a fresh record, so
    # let the next apply refuse, then retire that request instead.
    printf '%s\n' "delivery $REQUEST_ID was already retired; if the next apply refuses with unproven_staged_revision, retire that apply's request id" >&2
  fi
elif [ "$(field code)" = delivery_terminal_conflict ]; then
  # An older sb gives this answer for a second retire too.
  die "delivery $REQUEST_ID already has a final outcome; nothing to retire, apply again; if that refuses with unproven_staged_revision, retire that apply's request id"
fi
exit $rc
