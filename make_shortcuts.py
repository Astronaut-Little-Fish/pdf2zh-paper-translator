# -*- coding: utf-8 -*-
"""生成桌面 /「发送到」菜单的拖放快捷方式。

纯 Python 写标准 .lnk 二进制（pylnk3），不调用 COM，因此在应用控制策略下也能用。
先不带参数运行做自检，加 --install 才真正写到桌面。
"""
import os
import sys
from pathlib import Path

import pylnk3

BASE = Path(__file__).resolve().parent
BAT = BASE / "drop_translate.bat"
ICO = BASE / "pdf-translate.ico"
CMD = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "cmd.exe"
DESKTOP = Path.home() / "Desktop"
SENDTO = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "SendTo"
# 关键：pylnk3 从零拼出的 .lnk，用系统 ShellExecuteEx 实测打不开（返回 False）。
# 系统自带的「命令提示符」快捷方式结构能被 Shell 正常解析，因此以它为模板克隆，
# 再改写参数、工作目录与图标。
TEMPLATE = (Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu"
            / "Programs" / "System Tools" / "Command Prompt.lnk")
ARGS = f"/c {BAT}"


def build(dest: Path):
    if not TEMPLATE.exists():
        raise RuntimeError(f"找不到系统模板快捷方式，无法生成可用的 .lnk: {TEMPLATE}")
    lnk = pylnk3.Lnk(str(TEMPLATE))
    # 不要打开 HasLinkInfo：系统模板用 ExpString + ForceNoLinkInfo 指定目标，
    # 强制写 LinkInfo 会因 volume_label=None 崩溃，且生成的链接 Shell 打不开。
    for flag in ("HasName", "HasWorkingDir", "HasArguments", "IsUnicode"):
        lnk.link_flags[flag] = True
    # 图标是可选的：仓库里不分发二进制 .ico，缺失时用系统默认图标。
    lnk.link_flags["HasIconLocation"] = ICO.exists()
    lnk.description = "拖入 PDF 或文件夹，自动生成逐句双语对照 PDF / HTML"
    lnk.work_dir = str(BASE)
    lnk.arguments = ARGS
    if ICO.exists():
        lnk.icon = str(ICO)
        lnk.icon_index = 0
    lnk.save(str(dest))

    # 读回校验，避免写出一个 Shell 打不开的坏快捷方式
    chk = pylnk3.Lnk(str(dest))
    # 系统模板用 ExpString 指定目标（ForceNoLinkInfo），此时 local_base_path 为空
    target = str(getattr(chk, "path", "") or chk.link_info.local_base_path)
    assert chk.arguments == ARGS, f"arguments mismatch: {chk.arguments!r}"
    if ICO.exists():
        assert chk.icon == str(ICO), f"icon mismatch: {chk.icon!r}"
    assert chk.work_dir == str(BASE), f"workdir mismatch: {chk.work_dir!r}"
    assert target.lower().replace("/", "\\").endswith("cmd.exe"), \
        f"target mismatch: {target!r}"
    return chk


def main():
    for p in (BAT, CMD):
        if not p.exists():
            print(f"缺少文件: {p}")
            return 1
    if not ICO.exists():
        print(f"[提示] 无图标文件 {ICO.name}，快捷方式使用系统默认图标")

    test = BASE / "_droptest" / "selftest.lnk"
    test.parent.mkdir(parents=True, exist_ok=True)
    chk = build(test)
    print(f"自检通过: {test}")
    print(f"  target   = {chk.link_info.local_base_path}")
    print(f"  arguments= {chk.arguments}")
    print(f"  icon     = {chk.icon}")

    if "--install" in sys.argv:
        if not DESKTOP.is_dir():
            print(f"桌面目录不存在: {DESKTOP}")
            return 1
        d = DESKTOP / "PDF拖入翻译.lnk"
        if d.exists():
            print(f"已存在同名快捷方式，未覆盖: {d}")
        else:
            build(d)
            print(f"桌面快捷方式: {d}")
        if SENDTO.is_dir():
            s = SENDTO / "逐句双语翻译.lnk"
            if s.exists():
                print(f"已存在同名项，未覆盖: {s}")
            else:
                build(s)
                print(f"发送到菜单: {s}")
        else:
            print(f"发送到目录不存在，跳过: {SENDTO}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
