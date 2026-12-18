"""项目档案：默认值、覆盖、路径归一、划分取数规则，以及解耦守卫。"""
import json
import re
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from train import config, tasks


class ProfileDefaultsTest(unittest.TestCase):
    def setUp(self):
        config.use_profile()

    def tearDown(self):
        config.use_profile()

    def test_neutral_defaults(self):
        self.assertEqual(config.project_root(), "/root/autodl-tmp")
        self.assertEqual(config.runs_subdir(), "runs")
        self.assertEqual(config.runs_dir(), "/root/autodl-tmp/runs")
        self.assertEqual(config.local_runs_dir(), config.ROOT / "runs")
        self.assertIsNone(config.splits_dir())
        self.assertIsNone(config.venv_python())

    def test_instance_value_takes_precedence(self):
        self.assertEqual(config.runs_dir("/root/other"), "/root/other/runs")
        self.assertEqual(config.project_root("/root/other"), "/root/other")

    def test_override_and_path_normalization(self):
        with tempfile.TemporaryDirectory() as directory:
            config.use_profile({
                "project_root": "/root/autodl-tmp/proj",
                "runs_subdir": "out/runs",
                "local_runs_dir": "downloads",           # 相对仓库根
                "local_splits_dir": str(directory),      # 绝对路径
                "cloud_venv_python": ".venv/bin/python",  # 相对云端项目根
            })
            self.assertEqual(config.project_root(), "/root/autodl-tmp/proj")
            self.assertEqual(config.runs_dir(), "/root/autodl-tmp/proj/out/runs")
            self.assertEqual(config.local_runs_dir(), config.ROOT / "downloads")
            self.assertEqual(config.splits_dir(), Path(directory))
            self.assertEqual(config.venv_python(),
                             "/root/autodl-tmp/proj/.venv/bin/python")

    def test_home_expansion_and_bad_type_fallback(self):
        with unittest.mock.patch.object(config, "log_event") as logged:
            config.use_profile({"local_runs_dir": "~", "runs_subdir": 123})
        logged.assert_called_once()
        home = Path.home().resolve()
        local = config.local_runs_dir()
        self.assertTrue(local == home or local == Path.home())
        self.assertEqual(config.runs_subdir(), "runs")   # 非字符串回默认

    def test_profile_info_shape(self):
        info = config.profile_info()
        self.assertEqual(set(info), {"name", "project_root", "cloud_runs_dir", "local_runs_dir"})


class SplitCountsTest(unittest.TestCase):
    """_split_image_counts 的四条取数路径（只看文件结构，不看名字）。"""

    def setUp(self):
        config.use_profile()

    def tearDown(self):
        config.use_profile()

    @staticmethod
    def _write_cv4(directory):
        def images(nv, nt):
            return {"val": [f"v{i}" for i in range(nv)], "test": [f"t{i}" for i in range(nt)]}
        payload = {"folds": [{"images": images(4, 16)}, {"images": images(5, 20)}]}
        (Path(directory) / "cv4.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_flat_split_without_fold(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "seq.json").write_text(json.dumps(
                {"images": {"val": list("ab"), "test": list("cde")}}), encoding="utf-8")
            config.use_profile({"local_splits_dir": directory})
            self.assertEqual(tasks._split_image_counts("seq", None), (2, 3))

    def test_nested_folds_with_base_name(self):
        with tempfile.TemporaryDirectory() as directory:
            self._write_cv4(directory)
            config.use_profile({"local_splits_dir": directory})
            self.assertEqual(tasks._split_image_counts("cv4", 1), (4, 16))
            self.assertEqual(tasks._split_image_counts("cv4", 2), (5, 20))

    def test_fold_suffix_falls_back_to_base_file(self):
        with tempfile.TemporaryDirectory() as directory:
            self._write_cv4(directory)
            config.use_profile({"local_splits_dir": directory})
            self.assertEqual(tasks._split_image_counts("cv4_f1", 1), (4, 16))
            self.assertEqual(tasks._split_image_counts("cv4_f2", 2), (5, 20))
            # 折号与 fold 对不上、也没有对应文件 -> None
            self.assertIsNone(tasks._split_image_counts("cv4_f2", 3))

    def test_unconfigured_dir_returns_none(self):
        self.assertIsNone(tasks._split_image_counts("anything", 1))


class LoadProfileTest(unittest.TestCase):
    def test_missing_file_uses_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "profile.json"
            with unittest.mock.patch.object(config, "PROFILE_FILE", fake):
                profile = config.load_profile()
        self.assertEqual(profile["project_root"], config._DEFAULTS["project_root"])

    def test_broken_json_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "profile.json"
            fake.write_text("{not json", encoding="utf-8")
            with unittest.mock.patch.object(config, "PROFILE_FILE", fake):
                with self.assertRaises(json.JSONDecodeError):
                    config.load_profile()
        config.use_profile()   # 恢复，别把坏状态留给后面的测试


class DecoupleGuardTest(unittest.TestCase):
    """守卫：代码与界面不再出现具体项目的名字，旧常量名不再出现在任何代码里。"""

    @staticmethod
    def _files():
        out = []
        for pattern in ("train/*.py", "tests/test_train_*.py",
                        "static/*.js", "static/*.html", "static/*.css"):
            out.extend(config.ROOT.glob(pattern))
        out.append(config.ROOT / "app.py")
        return sorted(p for p in out if p.name != "test_train_profile.py")

    def _hits(self, pattern):
        pat = re.compile(pattern)
        bad = []
        for path in self._files():
            for i, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if pat.search(line):
                    bad.append(f"{path.relative_to(config.ROOT).as_posix()}:{i}")
        return bad

    def test_no_project_names(self):
        # 曾经绑定的项目名拆开写，守卫文件自身不出现这些词
        names = ("ls" + "c", "he" + "gd")
        self.assertEqual(self._hits(r"\b(%s)\b|center" % "|".join(names) + "line"), [])

    def test_no_legacy_constants(self):
        self.assertEqual(self._hits(
            r"\b(DEFAULT_PROJECT_ROOT|RUNS_SUBDIR|LOCAL_RUNS_DIR|SPLITS_DIR)\b"), [])
