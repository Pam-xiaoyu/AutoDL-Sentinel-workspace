"""回传的排除规则、增量跳过判定与实验名校验。"""
import os
import threading
import time
import unittest
from pathlib import Path

from train import sync
from train.routes import train_sync_download_tar, train_sync_run


class ExcludedTest(unittest.TestCase):
    def test_base_rules(self):
        self.assertTrue(sync._excluded("last.pt", True))
        self.assertTrue(sync._excluded("checkpoint.TMP", True))
        self.assertTrue(sync._excluded("download.part", True))
        self.assertFalse(sync._excluded("best.pt", True))
        self.assertTrue(sync._excluded("best.pt", False))
        self.assertFalse(sync._excluded("metrics.json", False))


class SameLocalTest(unittest.TestCase):
    def test_size_and_mtime_tolerance(self):
        # 沙箱里新建的子目录写不进去，直接写一个预建的临时目录
        directory = Path(__file__).resolve().parent.parent / ".tmp-sync-test"
        directory.mkdir(exist_ok=True)
        try:
            path = directory / "f.bin"
            path.write_bytes(b"x" * 10)
            mtime = os.path.getmtime(path)
            self.assertTrue(sync._same_local(str(path), 10, mtime))
            self.assertTrue(sync._same_local(str(path), 10, mtime + 1.5))
            self.assertFalse(sync._same_local(str(path), 11, mtime))
            self.assertFalse(sync._same_local(str(path), 10, mtime + 5.0))
            self.assertFalse(sync._same_local(str(path.parent / "nope"), 10, mtime))
        finally:
            try:
                (directory / "f.bin").unlink()
            except OSError:
                pass


class PauseTest(unittest.TestCase):
    def test_pause_point_toggles_status_and_waits(self):
        job = {"status": "running", "log": []}
        event = threading.Event()
        event.set()
        # 检查暂停信号会同步停在 while 里，所以用后台线程验证
        th = threading.Thread(target=sync._pause_point, args=(job, event), daemon=True)
        th.start()
        for _ in range(100):
            if job["status"] == "paused":
                break
            time.sleep(0.02)
        self.assertEqual(job["status"], "paused")
        event.clear()
        th.join(timeout=2)
        self.assertEqual(job["status"], "running")
        self.assertFalse(th.is_alive())

    def test_pause_job_not_found_and_terminal(self):
        self.assertIsNone(sync.pause_job("nope"))
        sync.JOBS["donejob"] = {"status": "done", "started_at": 0}
        try:
            self.assertEqual(sync.pause_job("donejob")["status"], "done")
        finally:
            sync.JOBS.pop("donejob", None)

    def test_pause_job_running_sets_pausing(self):
        sync.JOBS["runjob"] = {"status": "running", "started_at": 0, "log": []}
        sync._controls["runjob"] = threading.Event()
        try:
            out = sync.pause_job("runjob")
            self.assertEqual(out["status"], "pausing")
            self.assertTrue(sync._controls["runjob"].is_set())
            sync.JOBS["runjob"]["status"] = "paused"
            out = sync.pause_job("runjob")
            self.assertEqual(out["status"], "running")
            self.assertFalse(sync._controls["runjob"].is_set())
        finally:
            sync.JOBS.pop("runjob", None)
            sync._controls.pop("runjob", None)


class NameValidationTest(unittest.TestCase):
    def test_sync_run_rejects_traversal(self):
        for bad in (["../evil"], ["a\\b"], ["x/y"], [""], ["..."]):
            response = train_sync_run({"runs": bad})
            self.assertEqual(response.status_code, 400, bad)

    def test_sync_download_tar_rejects_injection(self):
        for bad in ("x'; touch /tmp/pwned; echo '", "../x", "a b"):
            response = train_sync_download_tar(bad)
            self.assertEqual(response.status_code, 400, bad)

    def test_typical_run_names_pass_validation(self):
        # 名字合法时才继续往下走（没有连接 -> 502），不应被 400 拦下
        response = train_sync_download_tar("2026-01-15_mymodel_cv2_f1_s0")
        self.assertEqual(response.status_code, 502)


if __name__ == "__main__":
    unittest.main()
