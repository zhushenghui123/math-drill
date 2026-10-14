"""tests/test_go_redirect.py —— 「一键入口」的 token 读取必须**容忍轮转**（缺陷-09 的连带）。

背景：`/root/dsh-math.log` 现在每天被 logrotate 用 copytruncate 轮一次，轮转后**当前文件里
没有 token 行**（它在 `.1` 里）。旧实现只读当前文件 ⇒ 轮转后入口 503，一直等到下次 dsh-math 重启。
"""

from __future__ import annotations

import gzip
import importlib.util
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "deploy" / "dsh-math" / "go-redirect.py"

spec = importlib.util.spec_from_file_location("go_redirect_under_test", SCRIPT)
go_redirect = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(go_redirect)

TOKEN_A = "tok-aaaaaaaaaaaaaaaa"
TOKEN_B = "tok-bbbbbbbbbbbbbb"


class GoRedirectTokenCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.log = Path(self._tmp.name) / "dsh-math.log"
        self._orig = go_redirect.LOG_PATH
        go_redirect.LOG_PATH = str(self.log)
        self.addCleanup(lambda: setattr(go_redirect, "LOG_PATH", self._orig))

    def test_reads_the_last_token_of_the_current_log(self) -> None:
        self.log.write_text(f"dsh web: http://127.0.0.1:39195/?token={TOKEN_A}\n"
                            f"dsh web: http://127.0.0.1:39195/?token={TOKEN_B}\n")
        self.assertEqual(go_redirect.latest_token(), TOKEN_B, "取最后一条（与旧行为同口径）")

    def test_falls_back_to_rotated_file(self) -> None:
        """轮转后当前文件为空/无 token ⇒ 去 `.1` 找（这是本次修的回归点）。"""
        self.log.write_text("dsh web: http://127.0.0.1:39195/?token=\n")   # copytruncate 之后的样子
        Path(str(self.log) + ".1").write_text(f"…token={TOKEN_A}\n")
        self.assertEqual(go_redirect.latest_token(), TOKEN_A)

    def test_falls_back_to_compressed_rotations(self) -> None:
        self.log.write_text("（未重启，还没有新 token 行）\n")
        with gzip.open(str(self.log) + ".2.gz", "wt", encoding="utf-8") as fh:
            fh.write(f"…token={TOKEN_B}\n")
        self.assertEqual(go_redirect.latest_token(), TOKEN_B)

    def test_empty_when_nothing_has_a_token(self) -> None:
        self.log.write_text("没有任何 token\n")
        self.assertEqual(go_redirect.latest_token(), "")


if __name__ == "__main__":
    unittest.main()
