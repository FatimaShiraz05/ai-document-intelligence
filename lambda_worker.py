"""AWS Lambda entry point for the processing worker, triggered by SQS (event source mapping with
ReportBatchItemFailures). Same Worker code as local runs.

For each record: done / permanently failed / duplicate -> success (SQS deletes it).
retry -> reported as a failure after its visibility is set to the back-off, so SQS delivers it again later.
dead  -> reported as a failure; with maxReceiveCount = MAX_ATTEMPTS the queue moves it to the dead-letter queue.
busy  -> reported as a failure; another worker holds the job, the message comes back after the visibility timeout.
"""
import json

import app

RETRY_AGAIN = {"retry", "dead", "busy"}


def handler(event, context=None):
    failures = []
    for rec in event.get("Records", []):
        try:
            count = int(rec.get("attributes", {}).get("ApproximateReceiveCount", "1"))
            outcome = app.WORKER.handle(json.loads(rec["body"]), count)
        except Exception:                                   # noqa: BLE001 - let SQS deliver it again
            outcome = "retry"
        if outcome in RETRY_AGAIN:
            if outcome == "retry" and rec.get("receiptHandle"):
                delay = app.WORKER.backoff[min(count, len(app.WORKER.backoff)) - 1]
                try:
                    app.QUEUE.change_visibility(rec["receiptHandle"], delay)
                except Exception:                           # noqa: BLE001 - the default visibility timeout still applies
                    pass
            failures.append({"itemIdentifier": rec["messageId"]})
    return {"batchItemFailures": failures}
