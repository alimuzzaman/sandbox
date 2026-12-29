# Diagnose a failed branch follow

Run `sb host follow status --remote R --name STACK --json` to see what happened to the last attempt. On the hosting server use `sb host follow status --here --name STACK`. Leave out `--name` to read all follows. This reads the installed owner's records and retained job evidence without starting any jobs. A successful status query has `ok: true` even when a follow failed.

The `failure` field appears for attempts recorded as `failed` or `unknown`. It gives the phase, diagnostic code, attempt and apply job IDs when available, and a bounded redacted `log_excerpt`. A prepare failure points to the follow attempt job. An apply failure points to its nested apply job and includes the exact delivery request ID when the retained job proves the link. `log_evidence` is `available`, `unavailable` if retained output is missing or unreadable, or `no_job` if the attempt never got a job. Earlier follow records use the same retained evidence when it is still available.

- For `follow_prepare_typescript_failed`, use the compiler errors to identify incompatible source or dependencies, then push compatible commits to the followed branches.
- For `stack_healthcheck_timeout` or `blue_green_side_unhealthy`, check that the new revision serves the configured HTTP path with an allowed status within the manifest's health deadline. Use `log_cmd` for the original job output and `next_cmd` for an exact server-owned delivery lookup. That lookup uses the original apply job and request IDs, so it works without the template checkout. Its result describes the original delivery, while the job log describes the failed probe. An incomplete delivery with unknown execution requires recovery evidence before retrying.
- For `follow_apply_wait_deadline`, the follow stopped waiting before the apply settled. Use the printed job-status command to check the original apply before taking further action.
- For `submission_refused`, use the refusal message to resolve the admission issue before requesting another attempt.

An existing explicit recovery command recorded by the attempt takes precedence over the suggested diagnostic command. `sb host follow kick --wait` also shows the failure phase and next step when it encounters a failed attempt. It reads the final 8 KiB of retained output within the wait budget and shows up to 15 lines. Use `log_cmd` to read the job output separately. The timer holds the same failed heads until a relevant commit changes or an operator requests `run-now` after resolving the failure.

`--max-wait` covers admission, waiting and output reads, including when using `--here`. The server uses its own job deadline. If the wait ends after admission, use the printed `resume_cmd` to wait for the original kick job. If admission is unknown, use `lookup_cmd` to look up the original `request_id` before submitting another kick.

Use `sb host status --remote R --target PROJECT/ENV --json` to read a recorded target from a directory with no matching manifest. It waits for the server's status answer, as `host status --name STACK` does.
