"""AutoDL 实例行 -> SSH 连接配置的字段解析。"""
import unittest

from train.runtime import parse_ssh_command, ssh_from_instance
from train.ssh import SSHConn


class FakeChannel:
    def __init__(self):
        self.sent = b""
        self.eof = False

    def sendall(self, data):
        self.sent += data

    def shutdown_write(self):
        self.eof = True

    def recv_exit_status(self):
        return 0


class FakeStream:
    def __init__(self, data, channel=None):
        self.data = data
        self.channel = channel

    def read(self):
        return self.data


class FakeClient:
    def __init__(self):
        self.channel = FakeChannel()
        self.command = None

    def exec_command(self, command, timeout=None):
        self.command = command
        return None, FakeStream(b"", self.channel), FakeStream(b"")


class FakeTransport:
    def is_active(self):
        return True


class SshConnTest(unittest.TestCase):
    def test_has_ensure_reconnect_and_probe_uses_channel_eof(self):
        conn = SSHConn({"host": "a.example", "port": 22, "user": "root", "password": "pw"})
        self.assertTrue(hasattr(conn, "ensure"))
        client = FakeClient()
        client.channel = FakeChannel()
        conn.client = client
        client.get_transport = lambda: FakeTransport()
        conn.sftp = object()
        client.exec_command = lambda cmd, timeout=None: (
            None,
            FakeStream(b"probe output", client.channel),
            FakeStream(b""),
        )
        output = conn.run_probe("print('ok')", ["arg"])
        self.assertEqual(output, "probe output")
        self.assertEqual(client.channel.sent, b"print('ok')")
        self.assertTrue(client.channel.eof)


class ParseSshCommandTest(unittest.TestCase):
    def test_full_command(self):
        self.assertEqual(parse_ssh_command("ssh -p 50762 root@region-3.autodl.com"),
                         {"host": "region-3.autodl.com", "port": 50762, "user": "root"})

    def test_defaults(self):
        self.assertEqual(parse_ssh_command("ssh region-3.autodl.com")["port"], 22)
        self.assertEqual(parse_ssh_command("ssh region-3.autodl.com")["user"], "root")

    def test_garbage(self):
        self.assertIsNone(parse_ssh_command("sleep 10"))
        self.assertIsNone(parse_ssh_command(""))
        self.assertIsNone(parse_ssh_command(None))


class SshFromInstanceTest(unittest.TestCase):
    def test_prefers_explicit_fields_over_command(self):
        row = {"uuid": "u1", "name": "inst", "ssh_command": "ssh -p 1 root@a.example",
               "proxy_host": "b.example", "ssh_port": 2, "root_password": "pw"}
        cfg = ssh_from_instance(row)
        self.assertEqual(cfg["host"], "b.example")
        self.assertEqual(cfg["port"], 2)
        self.assertEqual(cfg["password"], "pw")

    def test_falls_back_to_command(self):
        cfg = ssh_from_instance({"uuid": "u1", "ssh_command": "ssh -p 50762 root@region-3.autodl.com"})
        self.assertEqual(cfg["host"], "region-3.autodl.com")
        self.assertEqual(cfg["port"], 50762)

    def test_non_numeric_port_does_not_crash(self):
        cfg = ssh_from_instance({"uuid": "u1", "ssh_port": "abc",
                                 "ssh_command": "ssh -p 5 root@a.example"})
        self.assertEqual(cfg["port"], 5)

    def test_missing_host_returns_none(self):
        self.assertIsNone(ssh_from_instance({"uuid": "u1"}))
        self.assertIsNone(ssh_from_instance("not-a-dict"))


if __name__ == "__main__":
    unittest.main()
