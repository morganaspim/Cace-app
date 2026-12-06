# Progress-based text completion

A live production reply made 75 real text updates before the old fixed 120-second response timer stopped it. Short replies completed through the restored qualified model route. This scoped repair lets a single text-only response continue while accepted non-whitespace text arrives. It removes the separate 180-second work clock for that one-response route. The configured limit of at most 120 seconds now recovers inactivity in that route. Role, usage, whitespace and heartbeat frames do not extend it.

The ordinary multi-step/tool route retains its existing request and work deadlines. Cancellation closes the current connection without resubmitting a prompt. Byte, frame, text, token, CPU, memory and one-job limits remain. Text-only output is capped at 384 tokens. No paid API, downloaded model or additional worker is introduced. A separate Lean postcheck retains its eight-second bound.

The installer pins the original Studio release 7c4854d574dcf875e495cd32a16c4be62ff41fb6, all 140 canonical source blobs, the actual running Python binary, exact original server arguments, and the two reviewed replacement files. It creates a source-only candidate revision, preserves the original release and data paths, and changes only the Studio service override. Model, relay and literature process identities must remain unchanged. Existing model qualification is checked separately through the authenticated relay.

The installer queries every original Studio run registry read-only before preparation and immediately before restart. It does not submit, cancel or recover any user job. A read-only query cannot atomically prevent a new request racing a restart; this limitation is explicit. A failed activation triggers one owned-file rollback attempt. If new work blocks rollback, it retains the candidate rather than cancelling that work and reports that restoration did not complete. It never deletes a drop-in written or changed by someone else.

## Validation and deployment

Run the focused installer tests and the patch stream/engine tests first. The existing cace-oci-a1 runner performs these checks again before installation. The workflow's recovery limit applies to the brief deployment operation, not to product creation or ongoing model generation. This is one reviewed activation, with no automatic deployment retry.

Record the exact source commit, workflow result, fresh qualification receipt, and a real completed reply after activation. Tests with simulated time establish the timeout semantics; only a real reply establishes the live path. Do not call synthetic regression tests a live model benchmark.

## Recovery

The scoped override is /etc/systemd/system/merlin-production-studio.service.d/zz-qualified-text-progress.conf. Candidate source lives under /opt/merlin-production-studio/progress-releases/<commit>. A manual rollback must first verify there is no active/queued work, verify ownership and the recorded hash of this override, remove only it, reload systemd and restart only Studio, then verify the actual previous command and readiness. Preserve source and state evidence. Never rerun an older broad Studio installation script.

Product completion remains based on usefulness and acceptance checks, with saved checkpoints and continuation across sessions. This does not establish natural singing quality, cinematic video quality, mathematical proof, or deployed Titan protection. Public/synthetic work continues through each available capability.
