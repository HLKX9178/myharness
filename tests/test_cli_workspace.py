"""`--workspace` 的启动期行为。

这一类问题的共同点是**看起来像工具报错，其实进程根本没跑起来**：
路径不合法时 CLI 只打印一行红字就 return，退出码却是 0，外层脚本
把这次没发生的运行记成成功；中文路径被控制台编码破坏时，报错又是
「目录不存在」，用户只会以为自己路径写错了，反复重试同一条命令。
"""

import sys
from pathlib import Path

import pytest

from myharness import cli
from myharness.config import repair_mojibake_path


@pytest.fixture
def no_input(monkeypatch):
    """把交互输入变成立即 EOF：测试只关心启动阶段，不进入对话循环。"""

    def _raise(*_args, **_kwargs):
        raise EOFError

    monkeypatch.setattr("builtins.input", _raise)


def _run_main(monkeypatch, capsys, *argv: str) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["myharness", *argv])
    code = cli.main()
    return code, capsys.readouterr().out


# ============================================================
# 合法路径
# ============================================================

def test_valid_workspace_is_reported_and_exits_zero(tmp_path, monkeypatch, capsys, no_input):
    """合法目录：打印的 workdir 就是用户指定的那个，退出码 0。"""
    code, out = _run_main(monkeypatch, capsys, "-w", str(tmp_path))

    assert code == 0
    assert f"workdir={tmp_path}" in out


# ============================================================
# 非法路径
# ============================================================

def test_missing_workspace_exits_nonzero(tmp_path, monkeypatch, capsys, no_input):
    """目录不存在必须非零退出，否则脚本无法区分「跑了」和「没跑」。"""
    missing = tmp_path / "does_not_exist"
    code, out = _run_main(monkeypatch, capsys, "-w", str(missing))

    assert code == 2
    assert "工作目录不存在" in out
    # 报错必须给下一步，不能只说「不存在」
    assert "-w ." in out


def test_missing_workspace_does_not_start_a_session(tmp_path, monkeypatch, capsys, no_input):
    """启动失败不该留下会话壳子，也不该打印 workdir 头。"""
    code, out = _run_main(monkeypatch, capsys, "-w", str(tmp_path / "nope"))

    assert code == 2
    assert "workdir=" not in out
    assert "session_id=" not in out


# ============================================================
# 被编码破坏的中文路径
# ============================================================

def _mojibake(text: str) -> str:
    """模拟「UTF-8 路径被按 GBK 解」：杂项 → 鏉傞」。

    只有字节能被 GBK 完整解释的名字才会这样坏掉（`目` 的 UTF-8 末字节
    0xAE 单独出现就不合法），所以这里只用能复现该现象的名字。
    """
    return text.encode("utf-8").decode("gbk")


def test_mojibake_workspace_is_repaired(tmp_path, monkeypatch, capsys, no_input):
    """`杂项` 被粘成 `鏉傞」` 时，仍应落到用户真正指定的目录。"""
    target = tmp_path / "杂项"
    target.mkdir()
    broken = str(tmp_path / _mojibake("杂项"))
    assert not Path(broken).exists()

    code, out = _run_main(monkeypatch, capsys, "-w", broken)

    assert code == 0
    assert "编码破坏" in out
    assert f"workdir={target}" in out


def test_repair_returns_none_for_plain_typo(tmp_path):
    """普通拼写错误的路径还原不出来，必须交回调用方报错，不能猜。"""
    assert repair_mojibake_path(str(tmp_path / "typo_xyz")) is None


def test_repair_returns_none_when_repaired_dir_missing(tmp_path):
    """能还原成字符串、但目录并不存在时同样返回 None。"""
    broken = _mojibake("杂项")
    assert repair_mojibake_path(str(tmp_path / broken)) is None
