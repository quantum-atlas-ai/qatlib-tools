import json
from pathlib import Path
import re
import tempfile
import unittest

from qatlib.verifier.queue import Queue


ROOT = Path(__file__).resolve().parents[1]


class VerificationExamples(unittest.TestCase):
    def test_both_guides_submit_the_same_recoverable_group(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "jobs.sqlite3"
            ids = []
            for guide in ("docs/verifier.md", "docs/en/verifier.md"):
                text = (ROOT / guide).read_text(encoding="utf-8")
                examples = re.findall(r"^```json\n(.*?)\n```$", text, re.M | re.S)
                self.assertEqual(len(examples), 1)
                request = json.loads(examples[0])
                self.assertRegex(request["revision"], r"^[0-9a-f]{40}$")
                job = Queue(db).submit("reader", request["key"], request["revision"], request["files"],
                                       accepted_revisions={request["revision"]})
                self.assertEqual(Queue(db).get("reader", job)["state"], "queued")
                ids.append(job)
            self.assertEqual(ids[0], ids[1])


if __name__ == "__main__":
    unittest.main()
