"""远程路径规范化、Windows 文件名、项目根约束与 tar 命令转义。"""
import shlex
import unittest

from train.files import FileError, RemoteFS, _norm_remote, _remote_name


class FakeConn:
    def __init__(self):
        self.commands = []
        self.mkdir_calls = []
        self.rename_calls = []

    def stream_command(self, cmd):
        self.commands.append(cmd)
        return iter([b"data"])

    def mkdir(self, path):
        self.mkdir_calls.append(path)

    def rename(self, old, new):
        self.rename_calls.append((old, new))


class NormRemoteTest(unittest.TestCase):
    def test_rejects_relative_and_dotdot(self):
        for bad in ("D:\\a\\b", "relative/path", "/root/../secret", "/root/x/.."):
            with self.assertRaises(FileError):
                _norm_remote(bad)

    def test_normalizes_trailing_slashes(self):
        self.assertEqual(_norm_remote("/root/proj/"), "/root/proj")
        self.assertEqual(_norm_remote("/"), "/")


class RemoteNameTest(unittest.TestCase):
    def test_windows_path_yields_filename_only(self):
        self.assertEqual(_remote_name("D:\\data\\model.zip"), "model.zip")
        self.assertEqual(_remote_name("/tmp/a b/c.txt"), "c.txt")


class RemoteFSTest(unittest.TestCase):
    def setUp(self):
        self.conn = FakeConn()
        self.fs = RemoteFS(self.conn, "/root/proj")

    def test_writable_inside_root_only(self):
        self.assertEqual(self.fs.check_writable("/root/proj/runs"), "/root/proj/runs")
        with self.assertRaises(FileError):
            self.fs.check_writable("/root/other")
        with self.assertRaises(FileError):
            self.fs.check_writable("/root/proj/../escape")

    def test_dir_tar_quotes_every_argument(self):
        self.fs.dir_tar("/root/proj/runs/o'b")
        cmd = self.conn.commands[0]
        self.assertEqual(cmd, "tar -czf - -C " + shlex.quote("/root/proj/runs")
                              + " " + shlex.quote("o'b"))
        # 注入串必须整体留在引号内，不能出现未转义的分号
        self.assertNotIn("; ", cmd.replace(shlex.quote("o'b"), ""))

    def test_mkdir_rejects_bad_names(self):
        for bad in ("", "a/b", "a\\b", "..", "."):
            with self.assertRaises(FileError):
                self.fs.mkdir("/root/proj", bad)
        self.fs.mkdir("/root/proj", "新建目录")
        self.assertEqual(self.conn.mkdir_calls, ["/root/proj/新建目录"])

    def test_rename_validates_target(self):
        self.fs.rename("/root/proj/a", "b")
        self.assertEqual(self.conn.rename_calls, [("/root/proj/a", "/root/proj/b")])
        with self.assertRaises(FileError):
            self.fs.rename("/root/proj/a", "../b")
        with self.assertRaises(FileError):
            self.fs.rename("/root/proj/a", "x/y")


if __name__ == "__main__":
    unittest.main()
