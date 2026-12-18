"""预计完成时间的各阶段取值、中位数回退、复测判定与配置解析。"""
import json
import statistics
import tempfile
import unittest
from pathlib import Path

from train import config, probe, tasks


RUNS = "/root/proj/runs"


def csv_text(rows):
    out = ["epoch,lr,train_loss,val_hit@2,val_mae,seconds"]
    for no, seconds in rows:
        out.append(f"{no},0.001,0.01,0.4,10.0,{seconds}")
    return "\n".join(out) + "\n"


class FakeLogConn:
    """只为 fetch_log 服务：从内存字典读 train_log.csv。"""

    def __init__(self, logs):
        self.cfg = {"project_root": "/root/proj"}
        self.logs = logs

    def stat(self, path):
        return {"size": len(self.logs[path]), "mtime": 1.0}

    def read_file(self, path, max_bytes=None):
        return self.logs[path]


def heartbeat(epoch, epochs, steps, step, epoch_s=None, step_s=None, val_s=None,
              phase="train", age=5.0):
    return {"phase": phase, "epoch": epoch, "epochs": epochs, "steps": steps, "step": step,
            "epoch_s": epoch_s, "step_s": step_s, "val_s": val_s, "train_loss": 0.01,
            "updated": 0.0, "pid": 1}


class EtaTest(unittest.TestCase):
    def setUp(self):
        config.use_profile()      # 钉死中性默认，测试结果不依赖本机档案
        tasks._log_cache.clear()

    def tearDown(self):
        config.use_profile()

    def item(self, name="run-a", status=None, age=5.0, config_data=None, has_metrics=False):
        return {"name": name, "status": status, "status_age_s": age, "has_metrics": has_metrics,
                "has_last": True, "config": config_data, "log_size": 1, "log_last_line": None}

    def conn(self, rows):
        return FakeLogConn({f"{RUNS}/run-a/train_log.csv": csv_text(rows).encode()})

    def test_steady_state_uses_median_and_includes_validation(self):
        conn = self.conn([(i, 90.0) for i in range(1, 6)])
        item = self.item(status=heartbeat(6, 100, 82, 40, epoch_s=90.0, val_s=8.0))
        eta = tasks.compute_eta(item, "running", None, conn)
        s = 90.0 / 82
        expected = (82 - 40) * s + (100 - 6) * 90.0 + (100 - 6 + 1) * 8.0
        self.assertEqual(eta["kind"], "heartbeat")
        self.assertFalse(eta["lower_bound"])
        self.assertAlmostEqual(eta["eta_s"], expected, delta=0.1)
        self.assertIn("预计训练结束", eta["text"])

    def test_val_phase_counts_remaining_validation(self):
        conn = self.conn([(i, 90.0) for i in range(1, 6)])
        item = self.item(status=heartbeat(6, 100, 82, 40, epoch_s=90.0, val_s=8.0, phase="val"))
        eta = tasks.compute_eta(item, "running_val", None, conn)
        expected = (100 - 6) * 90.0 + (100 - 6 + 1) * 8.0
        self.assertAlmostEqual(eta["eta_s"], expected, delta=0.1)

    def test_first_epoch_reports_lower_bound(self):
        conn = self.conn([])
        item = self.item(status=heartbeat(1, 100, 53, 5, step_s=0.134, val_s=None))
        eta = tasks.compute_eta(item, "running", None, conn)
        self.assertTrue(eta["lower_bound"])
        self.assertIn("至少", eta["text"])
        self.assertIn("未含验证", eta["text"])
        self.assertAlmostEqual(eta["eta_s"], (53 - 5) * 0.134 + 99 * (0.134 * 53), delta=0.1)

    def test_slow_epoch_does_not_inflate_estimate(self):
        conn = self.conn([(1, 10.0), (2, 10.0), (3, 10.0), (4, 10.0), (5, 3000.0)])
        item = self.item(status=heartbeat(6, 20, 10, 5, epoch_s=10.0, val_s=5.0))
        eta = tasks.compute_eta(item, "running", None, conn)
        expected = (10 - 5) * 1.0 + (20 - 6) * 10.0 + (20 - 6 + 1) * 5.0
        self.assertAlmostEqual(eta["eta_s"], expected, delta=0.1)

    def test_test_phase_scales_by_image_counts(self):
        item = self.item(status=heartbeat(1, 100, 10, 10, val_s=2.0, phase="test", age=5.0),
                         config_data={"split": "cv4", "fold": 1})
        counts = (40, 160)
        with tempfile.TemporaryDirectory() as directory:
            splits = Path(directory)
            (splits / "cv4.json").write_text(json.dumps(
                {"folds": [{"images": {"val": [f"v{i}" for i in range(counts[0])],
                                       "test": [f"t{i}" for i in range(counts[1])]}}]}),
                encoding="utf-8")
            config.use_profile({"local_splits_dir": str(splits)})
            eta = tasks.compute_eta(item, "running_test", None, None)
        self.assertEqual(eta["kind"], "test_est")
        self.assertAlmostEqual(eta["eta_s"], 2.0 * counts[1] / counts[0], delta=0.1)

    def test_recheck_while_eval_net_reruns(self):
        # split 带 _f1 折号而划分文件只有基名 cv4.json：验证后缀回退取数
        with tempfile.TemporaryDirectory() as directory:
            splits = Path(directory)
            (splits / "cv4.json").write_text(json.dumps(
                {"folds": [{"images": {"val": [f"v{i}" for i in range(40)],
                                       "test": [f"t{i}" for i in range(160)]}}]}),
                encoding="utf-8")
            config.use_profile({"local_splits_dir": str(splits)})
            item = self.item(status=heartbeat(1, 100, 10, 10, val_s=2.0, phase="test"), age=400.0,
                             config_data={"split": "cv4_f1", "fold": 1}, has_metrics=True)
            proc = {"pid": 5, "cmd": "python -X utf8 -m scripts.eval_net --run run-a --fold 1",
                    "elapsed_s": 30.0}
            row = tasks.build_task_row(item, [proc], 0.0, None)
        self.assertEqual(row["status"], "recheck")
        self.assertEqual(row["eta"]["kind"], "test_est")

    def test_completed_run_without_processes_is_done(self):
        item = self.item(has_metrics=True, age=400.0,
                         status=heartbeat(1, 100, 10, 10, phase="done"))
        self.assertEqual(tasks.build_task_row(item, [], 0.0, None)["status"], "done")

    def test_fallback_survives_duplicated_resume_rows(self):
        rows = [(i, 10.0) for i in range(1, 101)] + [(1, 10.0), (2, 10.0)]
        conn = self.conn(rows)
        item = self.item(config_data={"train": {"epochs": 100}})
        proc = {"pid": 7, "cmd": "python -m scripts.train --run run-a", "elapsed_s": 60.0}
        eta = tasks.compute_eta(item, "running_fallback", proc, conn)
        self.assertEqual(eta["kind"], "fallback")
        self.assertGreaterEqual(eta["eta_s"], 0.0)
        self.assertAlmostEqual(eta["eta_s"], 10.0, delta=0.1)

    def test_fallback_reports_unreliable_when_far_behind(self):
        rows = [(i, 10.0) for i in range(1, 101)]
        conn = self.conn(rows)
        item = self.item(config_data={"train": {"epochs": 100}})
        proc = {"pid": 7, "cmd": "python -m scripts.train --run run-a", "elapsed_s": 100000.0}
        eta = tasks.compute_eta(item, "running_fallback", proc, conn)
        self.assertEqual(eta["kind"], "none")
        self.assertIn("估算中", eta["text"])


def parse_config_text(text):
    """截取探测脚本里的 parse_config（连同 CONFIG_KEYS）在本地执行。"""
    source = probe.PROBE_SCRIPT
    namespace = {}
    exec(source[source.index("CONFIG_KEYS = "):source.index("def runs():")], namespace)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "config.resolved.yaml"
        path.write_text(text, encoding="utf-8")
        return namespace["parse_config"](str(path))


class ParseConfigTest(unittest.TestCase):
    def test_nested_model_and_integer_fold(self):
        result = parse_config_text(
            "run: r1\nmodel:\n  name: my_model\n  params_m: 0.118\n"
            "split: cv4_f1\nfold: 1\ndate: '2026-01-04'\n"
            "train:\n  epochs: 100\n  seed: 0\n")
        self.assertEqual(result["model"], "my_model")
        self.assertEqual(result["fold"], 1)
        self.assertEqual(result["split"], "cv4_f1")
        self.assertEqual(result["train"], {"epochs": 100, "seed": 0})

    def test_top_level_model_and_null_fold(self):
        result = parse_config_text(
            "model: my_model\nsplit: seq_v1\nfold: null\ndate: '2026-01-03'\n")
        self.assertEqual(result["model"], "my_model")
        self.assertIsNone(result["fold"])
        self.assertEqual(result["split"], "seq_v1")


if __name__ == "__main__":
    unittest.main()
