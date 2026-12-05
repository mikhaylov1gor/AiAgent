"""Install the Windows hitsai command for the current user."""
import os
from pathlib import Path


def main():
    if os.name != "nt":
        raise SystemExit("This installer requires Windows.")
    import winreg

    root = Path(__file__).resolve().parents[1]
    directory = Path(os.environ["LOCALAPPDATA"]) / "HitsAI" / "bin"
    directory.mkdir(parents=True, exist_ok=True)
    # Keep the checkout path out of cmd quoting and the active console code page.
    script = (
        "import runpy, sys\n"
        f"sys.path.insert(0, {ascii(str(root))})\n"
        "runpy.run_module('interfaces.cli.main', run_name='__main__')\n"
    )
    (directory / "launch.py").write_text(script + "\n", encoding="ascii")
    (directory / "hitsai.cmd").write_text(
        '@echo off\npython -I "%~dp0launch.py"\n', encoding="ascii"
    )
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            path, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            path, kind = "", winreg.REG_EXPAND_SZ
        if directory not in [Path(os.path.expandvars(p)) for p in path.split(";") if p]:
            winreg.SetValueEx(key, "Path", 0, kind, path.rstrip(";") + (";" if path else "") + str(directory))
    import ctypes
    ctypes.windll.user32.SendMessageTimeoutW(0xffff, 0x001A, 0, "Environment", 2, 1000, None)
    print(f"Installed in {directory}. Open a new terminal and run hitsai.")


if __name__ == "__main__":
    main()