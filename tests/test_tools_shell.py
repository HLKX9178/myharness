"""shell 与文件编码的回归测试。

对应一次真实事故（session_20261028_170709，54 次工具调用失败 19 次）：

  - 工具叫 bash，实际跑 cmd.exe —— `ls` `rm` `pwd` `mkdir -p` `<<EOF` 全失败；
  - cmd 的 GBK 输出按 UTF-8 解码，错误信息变成 `ϵͳ�Ҳ���...`，模型读不懂；
  - `write_file` 不建父目录，模型得先猜着跑一次 mkdir；
  - `.ps1` 写成 UTF-8 无 BOM，PowerShell 5.1 按 ANSI 读，中文路径变 `鏉傞」`。
"""

import os
import sys
from pathlib import Path

import pytest

from myharness import tools


# ============================================================
# 输出解码
# ============================================================

def test_decode_output_handles_cmd_gbk():
    """cmd 的中文输出是 cp936，不能再按 UTF-8 解成乱码。"""
    raw = "系统找不到指定的路径。".encode("gbk")

    assert tools._decode_output(raw) == "系统找不到指定的路径。"


def test_decode_output_handles_utf8():
    raw = "目录结构如下：".encode("utf-8")

    assert tools._decode_output(raw) == "目录结构如下："


def test_decode_output_never_raises_on_garbage():
    assert isinstance(tools._decode_output(b"\xff\xfe\x00broken"), str)


# ============================================================
# bash 工具真的跑 bash
# ============================================================

requires_bash = pytest.mark.skipif(
    tools._GIT_BASH is None, reason="本机没有可用的 bash（Windows 上会退回 cmd）"
)


@requires_bash
def test_run_bash_runs_posix_commands(tmp_path):
    """`ls` `mkdir -p` `&&` 这些在 cmd 里全废，在 bash 里必须成立。"""
    out = tools.run_bash(
        "mkdir -p a/b && ls -d a/b && echo POSIX_OK", workspace=tmp_path
    )

    assert "POSIX_OK" in out
    assert (tmp_path / "a" / "b").is_dir()


@requires_bash
def test_run_bash_decodes_chinese_output(tmp_path):
    out = tools.run_bash("echo 中文测试", workspace=tmp_path)

    assert "中文测试" in out
    assert "\ufffd" not in out, "中文输出不该出现替换字符"


@requires_bash
def test_run_bash_supports_heredoc(tmp_path):
    out = tools.run_bash(
        "python - <<'PY'\nprint('FROM_HEREDOC')\nPY", workspace=tmp_path
    )

    assert "FROM_HEREDOC" in out


@requires_bash
def test_run_bash_runs_in_workspace(tmp_path):
    out = tools.run_bash("pwd", workspace=tmp_path)

    assert tmp_path.name in out.replace("/", os.sep)


@requires_bash
def test_run_bash_reports_exit_code(tmp_path):
    out = tools.run_bash("exit 7", workspace=tmp_path)

    assert "(exit code: 7)" in out


def test_run_bash_falls_back_to_cmd(monkeypatch, tmp_path):
    """没有 bash 时退回 cmd，但工具描述必须说实话。"""
    monkeypatch.setattr(tools, "_GIT_BASH", None)

    description = tools._shell_description()
    if os.name == "nt":
        assert "cmd.exe" in description
        assert "No heredocs" in description
    else:
        assert "shell command" in description

    assert "hi" in tools.run_bash("echo hi", workspace=tmp_path)


def test_shell_env_prepends_the_running_interpreter():
    """`python` / `pip` 必须指向运行 harness 的那一个，否则装包装到别处。"""
    if tools._GIT_BASH is None:
        pytest.skip("没有 bash")

    env = tools._shell_env(tools._GIT_BASH)
    entries = env["PATH"].split(":")

    assert tools._posix_path(str(Path(sys.executable).parent)) in entries


def test_posix_path_conversion():
    assert tools._posix_path(r"C:\Users\a\b") == "/c/Users/a/b"
    assert tools._posix_path("/usr/bin") == "/usr/bin"


# ============================================================
# 写文件：父目录与编码
# ============================================================

def test_write_file_creates_parent_directories(tmp_path):
    """父目录不存在时自己建，不要让模型先跑一次 mkdir。"""
    result = tools.write_file("site/assets/app.js", "console.log(1)", workspace=tmp_path)

    assert result.startswith("Wrote")
    assert (tmp_path / "site" / "assets" / "app.js").read_text(encoding="utf-8") == "console.log(1)"


def test_plain_files_have_no_bom(tmp_path):
    tools.write_file("index.html", "<h1>hi</h1>", workspace=tmp_path)

    assert not (tmp_path / "index.html").read_bytes().startswith(b"\xef\xbb\xbf")


def test_powershell_script_gets_bom(tmp_path):
    """PS 5.1 按 ANSI 读无 BOM 脚本，中文会变 `鏉傞」`。"""
    tools.write_file("run.ps1", "Write-Host '杂项'", workspace=tmp_path)

    raw = (tmp_path / "run.ps1").read_bytes()

    assert raw.startswith(b"\xef\xbb\xbf")
    assert raw.decode("utf-8-sig") == "Write-Host '杂项'"


def test_read_file_strips_bom(tmp_path):
    """BOM 是编码标记，不该作为正文第一个字符交给模型。"""
    (tmp_path / "a.ps1").write_bytes(b"\xef\xbb\xbfWrite-Host 1")

    assert tools.read_file("a.ps1", workspace=tmp_path) == "Write-Host 1"


def test_edit_file_keeps_bom_on_powershell_scripts(tmp_path):
    tools.write_file("run.ps1", "Write-Host '旧'", workspace=tmp_path)

    tools.edit_file("run.ps1", "旧", "新", workspace=tmp_path)

    raw = (tmp_path / "run.ps1").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert raw.decode("utf-8-sig") == "Write-Host '新'"
