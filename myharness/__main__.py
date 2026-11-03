"""`python -m myharness` 的入口。"""

import sys


def _run() -> None:
    # 延迟到函数内，好让 config 的启动期校验落在下面的 try 里
    from myharness.cli import main

    # 把 CLI 的退出码交给外层：`--workspace` 填错却返回 0，
    # 脚本会当成「正常跑完」，把一次没发生的运行记成成功
    sys.exit(main())


if __name__ == "__main__":
    try:
        _run()
    except Exception as exc:
        if type(exc).__name__ != "ConfigError":
            raise
        print(f"\n[配置错误] {exc}\n", file=sys.stderr)
        sys.exit(2)
