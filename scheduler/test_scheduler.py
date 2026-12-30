import unittest, urllib.error
from unittest import mock
import scheduler as s


def vm(created=0, online=2, busy=0, lit=0):
    return {"created": created, "lit": lit, "online": online, "busy": busy}


class Decide(unittest.TestCase):
    def test_nothing_to_do(self):
        self.assertIsNone(s.decide(0, 0, {}, {}))

    def test_a_queued_job_starts_the_first_vm(self):
        self.assertEqual(s.decide(0, 1, {}, {}), ("resize", 1))

    def test_a_booting_vm_counts_as_free_slots(self):
        self.assertIsNone(s.decide(60, 2, {"a": vm(online=0)}, {}))
        self.assertEqual(s.decide(60, 3, {"a": vm(online=0)}, {}), ("resize", 2))

    def test_a_burst_asks_for_every_vm_it_needs_at_once(self):
        self.assertEqual(s.decide(0, 3, {}, {}), ("resize", 2))
        self.assertEqual(s.decide(0, 50, {}, {}), ("resize", s.MAX_VMS))

    def test_never_above_the_maximum(self):
        self.assertIsNone(s.decide(0, 50, {"a": vm(busy=2), "b": vm(busy=2)}, {}))

    def test_an_idle_vm_goes_only_after_the_limit(self):
        idle = {}
        self.assertIsNone(s.decide(100, 0, {"a": vm()}, idle))
        self.assertIsNone(s.decide(100 + s.IDLE - 1, 0, {"a": vm()}, idle))
        self.assertEqual(s.decide(100 + s.IDLE, 0, {"a": vm()}, idle), ("delete", "a"))

    def test_work_resets_the_idle_clock(self):
        idle = {}
        s.decide(0, 0, {"a": vm()}, idle)
        s.decide(200, 0, {"a": vm(busy=1)}, idle)
        self.assertIsNone(s.decide(s.IDLE + 10, 0, {"a": vm()}, idle))

    def test_the_newest_idle_vm_goes_first(self):
        vms = {"old": vm(created=1), "new": vm(created=2)}
        self.assertEqual(s.decide(s.IDLE, 0, vms, {"old": 0, "new": 0}), ("delete", "new"))

    def test_a_vm_that_never_registers_is_deleted(self):
        self.assertEqual(s.decide(s.DARK_LIMIT + 1, 1, {"a": vm(online=0)}, {}), ("delete", "a"))

    def test_an_old_vm_between_jobs_is_kept(self):
        now = s.DARK_LIMIT * 4
        self.assertIsNone(s.decide(now, 1, {"a": vm(online=0, lit=now - 20)}, {}))

    def test_a_vm_that_vanished_is_forgotten(self):
        idle = {"gone": 0}
        self.assertEqual(s.decide(10, 1, {}, idle), ("resize", 1))
        self.assertEqual(idle, {})


class QueuedJobs(unittest.TestCase):
    def waiting(self, event, branch, *labels):
        def github(path):
            if "/jobs" in path:
                return {"jobs": [{"status": "queued", "labels": list(x)} for x in labels]}
            return {"workflow_runs": [{"id": 1, "event": event, "head_branch": branch}] if "queued" in path else []}
        real, s.github = s.github, github
        try:
            return s.queued_jobs()
        finally:
            s.github = real

    def test_only_a_push_to_main_counts_for_trusted_machines(self):
        plain, trusted = (g["label"] for g in s.GROUPS.values())
        self.assertEqual(list(self.waiting("push", "main", [plain], [trusted]).values()), [1, 1])
        self.assertEqual(list(self.waiting("pull_request", "main", [plain], [trusted]).values()), [1, 0])
        self.assertEqual(list(self.waiting("push", "other", [plain], [trusted]).values()), [1, 0])

    def test_a_job_that_also_wants_another_label_is_not_ours(self):
        plain = next(iter(s.GROUPS.values()))["label"]
        self.assertEqual(list(self.waiting("push", "main", [plain, "gpu"]).values()), [0, 0])


class DeleteVm(unittest.TestCase):
    """GitHub has two runners on the VM "a". `answer` is what it does when asked to remove one."""
    def delete(self, answer):
        s.draining.clear()
        asked = []

        def github(path, method="GET", body=None):
            if method == "GET":
                return {"runners": [{"id": 1, "name": "a-1"}, {"id": 2, "name": "a-2"}, {"id": 3, "name": "b-1"}]}
            self.assertIn("a", s.draining)  # the broker must already be refusing it
            asked.append(path.rsplit("/", 1)[1])
            if answer:
                raise answer
        with mock.patch.multiple(s, github=github, google_token=lambda: "t"), mock.patch.object(s, "call") as google:
            s.delete_vm("ci-untrusted", "a", "url-of-a")
        return google.called, "a" in s.draining, asked

    def http(self, code):
        return urllib.error.HTTPError("", code, "", None, None)

    def test_runners_go_first_and_only_its_own(self):
        self.assertEqual(self.delete(None), (True, True, ["1", "2"]))

    def test_a_runner_that_is_already_gone_is_fine(self):
        self.assertEqual(self.delete(self.http(404)), (True, True, ["1", "2"]))

    def test_a_vm_that_just_took_a_job_stays_in_use(self):
        self.assertEqual(self.delete(self.http(422)), (False, False, ["1"]))

    def test_a_vm_stays_in_use_when_github_does_not_answer(self):
        self.assertEqual(self.delete(TimeoutError()), (False, False, ["1"]))
        self.assertEqual(self.delete(urllib.error.URLError("no network")), (False, False, ["1"]))


if __name__ == "__main__":
    unittest.main()
