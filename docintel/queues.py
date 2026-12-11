"""Job queue: Amazon SQS in AWS, and a SQLite stand-in with the same rules for local runs and tests.

Shared rules (as SQS works):
  * a received message is hidden for `visibility` seconds; if the worker does not delete it, it comes back;
  * every receive adds one to the message's receive count;
  * when the count would go past `max_receives`, the message moves to the dead-letter queue instead of being delivered.
Messages carry only ids (job, document, organisation), never document contents.
"""
import json
import time
import uuid

MAX_RECEIVES = 3
VISIBILITY = 120


class Message:
    def __init__(self, body, receipt, receive_count, msg_id):
        self.body, self.receipt, self.receive_count, self.msg_id = body, receipt, receive_count, msg_id


class LocalQueue:
    kind = "local"

    def __init__(self, con, name="jobs", max_receives=MAX_RECEIVES, visibility=VISIBILITY, clock=time.time):
        self.con, self.name, self.dlq = con, name, name + "-dlq"
        self.max_receives, self.visibility, self.clock = max_receives, visibility, clock

    def send(self, body, delay=0):
        now = self.clock()
        with self.con:
            self.con.execute("INSERT INTO queue_messages (msg_id, queue, body, visible_at, created_at) VALUES (?,?,?,?,?)",
                             (uuid.uuid4().hex, self.name, json.dumps(body), now + delay, now))

    def receive(self):
        """One visible message, or None. Moves over-received messages to the dead-letter queue."""
        while True:
            now = self.clock()
            with self.con:
                r = self.con.execute("SELECT * FROM queue_messages WHERE queue=? AND visible_at<=? ORDER BY created_at LIMIT 1",
                                     (self.name, now)).fetchone()
                if not r:
                    return None
                if r["receive_count"] >= self.max_receives:
                    self.con.execute("UPDATE queue_messages SET queue=?, visible_at=?, receipt=NULL WHERE msg_id=? AND queue=?",
                                     (self.dlq, now, r["msg_id"], self.name))
                    continue
                receipt = uuid.uuid4().hex
                n = self.con.execute("""UPDATE queue_messages SET visible_at=?, receive_count=receive_count+1, receipt=?
                                        WHERE msg_id=? AND queue=? AND visible_at<=?""",
                                     (now + self.visibility, receipt, r["msg_id"], self.name, now)).rowcount
                if n:
                    return Message(json.loads(r["body"]), receipt, r["receive_count"] + 1, r["msg_id"])

    def delete(self, receipt):
        with self.con:
            self.con.execute("DELETE FROM queue_messages WHERE receipt=? AND queue=?", (receipt, self.name))

    def change_visibility(self, receipt, seconds):
        with self.con:
            self.con.execute("UPDATE queue_messages SET visible_at=? WHERE receipt=? AND queue=?",
                             (self.clock() + seconds, receipt, self.name))

    def drop_dead_letters(self, job_id):
        """After a manual retry, the old dead letter for that job is no longer needed (local queue only)."""
        with self.con:
            for r in self.con.execute("SELECT msg_id, body FROM queue_messages WHERE queue=?", (self.dlq,)).fetchall():
                if json.loads(r["body"]).get("job_id") == job_id:
                    self.con.execute("DELETE FROM queue_messages WHERE msg_id=?", (r["msg_id"],))

    def stats(self):
        now = self.clock()
        q = lambda sql, *a: self.con.execute(sql, a).fetchone()[0]  # noqa: E731
        oldest = q("SELECT MIN(created_at) FROM queue_messages WHERE queue=?", self.name)
        return {"backend": "local", "waiting": q("SELECT COUNT(*) FROM queue_messages WHERE queue=? AND visible_at<=?", self.name, now),
                "in_flight_or_delayed": q("SELECT COUNT(*) FROM queue_messages WHERE queue=? AND visible_at>?", self.name, now),
                "dead_letters": q("SELECT COUNT(*) FROM queue_messages WHERE queue=?", self.dlq),
                "oldest_message_seconds": round(now - oldest) if oldest else 0,
                "max_receives": self.max_receives, "visibility_seconds": self.visibility}


class SqsQueue:
    kind = "sqs"

    def __init__(self, url, dlq_url=None, client=None, region=None, wait_seconds=10):
        import boto3
        self.url, self.dlq_url, self.wait = url, dlq_url, wait_seconds
        self.sqs = client or boto3.client("sqs", region_name=region)

    def send(self, body, delay=0):
        self.sqs.send_message(QueueUrl=self.url, MessageBody=json.dumps(body), DelaySeconds=min(int(delay), 900))

    def receive(self):
        r = self.sqs.receive_message(QueueUrl=self.url, MaxNumberOfMessages=1, WaitTimeSeconds=self.wait,
                                     MessageSystemAttributeNames=["ApproximateReceiveCount"])
        for m in r.get("Messages", []):
            return Message(json.loads(m["Body"]), m["ReceiptHandle"], int(m["Attributes"]["ApproximateReceiveCount"]), m["MessageId"])
        return None

    def delete(self, receipt):
        self.sqs.delete_message(QueueUrl=self.url, ReceiptHandle=receipt)

    def change_visibility(self, receipt, seconds):
        self.sqs.change_message_visibility(QueueUrl=self.url, ReceiptHandle=receipt, VisibilityTimeout=int(seconds))

    def drop_dead_letters(self, job_id):
        pass        # SQS cannot delete one chosen message without receiving it; a stale dead letter is harmless (idempotent jobs)

    def stats(self):
        names = ["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible", "ApproximateNumberOfMessagesDelayed"]
        a = self.sqs.get_queue_attributes(QueueUrl=self.url, AttributeNames=names + ["RedrivePolicy", "VisibilityTimeout"])["Attributes"]
        dead = 0
        if self.dlq_url:
            dead = int(self.sqs.get_queue_attributes(QueueUrl=self.dlq_url, AttributeNames=["ApproximateNumberOfMessages"])
                       ["Attributes"]["ApproximateNumberOfMessages"])
        redrive = json.loads(a.get("RedrivePolicy", "{}"))
        return {"backend": "sqs", "waiting": int(a["ApproximateNumberOfMessages"]),
                "in_flight_or_delayed": int(a["ApproximateNumberOfMessagesNotVisible"]) + int(a["ApproximateNumberOfMessagesDelayed"]),
                "dead_letters": dead, "max_receives": int(redrive.get("maxReceiveCount", 0)) or None,
                "visibility_seconds": int(a["VisibilityTimeout"])}
