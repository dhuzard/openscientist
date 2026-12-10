# Control a discovery job

Open the job's **Research Log** to change how a discovery run proceeds. These controls are available to the job owner, including for discovery runs launched from an OSAI plan.

- **Pause** stops a running investigation, including one awaiting feedback. Findings and other evidence already saved stay with the job. Work still in the current turn may be lost.
- **Resume** queues a paused job to continue in a fresh container from its first unfinished iteration. A paused job survives application restarts.
- **Reduce iterations** sets a lower maximum for a pending, queued, running, paused or feedback-waiting investigation. The new limit must be at least one and at least the current iteration. Discovery observes it between turns and writes a report when it reaches the limit.
- **Stop and report** ends a running, paused or feedback-waiting investigation and requests a report from its saved evidence. Confirming this action ends the remaining discovery iterations.

Resume and early report require permission to start jobs and use the scheduler's budget and concurrency checks. If no slot is free, the job waits in the queue.

## HTTP API

Use an authenticated owner API key for these endpoints. A successful pause, resume or early-report request returns HTTP 204.

| Method | Endpoint | Effect |
| --- | --- | --- |
| POST | `/api/v1/jobs/{job_id}/pause` | Pause discovery |
| POST | `/api/v1/jobs/{job_id}/resume` | Queue the paused run |
| PATCH | `/api/v1/jobs/{job_id}/iterations` | Apply a lower iteration limit |
| POST | `/api/v1/jobs/{job_id}/stop-and-report` | Queue an early report |

For example, send `{"max_iterations": 4}` to the iterations endpoint. Its response includes the persisted `current_iteration` and `max_iterations`.
