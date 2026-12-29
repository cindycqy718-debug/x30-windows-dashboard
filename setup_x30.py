"""Install pinned wheels into a local venv and save the chosen adapter. No device I/O."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parent
PY=ROOT/".venv"/"Scripts"/"python.exe"


def configure():
    # Let the wizard repair malformed configuration files too.
    from runpy import run_path
    validate=run_path(str(ROOT/"x30_settings.py"),run_name="__main__")["validate"]
    local=ROOT/"x30.local.json"
    existing={}
    if local.is_file():
        try:
            raw=json.loads(local.read_text(encoding="utf-8-sig"))
            validate(raw)
            existing=raw
        except ValueError:
            print("原有文件无法解析，请重新配置。")
    print("请输入专用于这台机器狗的网络信息。此步骤不会修改网卡，不要输入密码。")
    subprocess.run(["powershell.exe","-NoProfile","-Command",
                    "Get-NetAdapter -Physical | Where-Object InterfaceType -eq 71 | Format-Table Name, Status, InterfaceDescription"],
                   check=False)
    def field(key,name,default=""):
        old=existing.get(key,default)
        return input(name+(" ["+old+"]" if old else "")+" > ").strip() or old
    while True:
        config={"adapter":field("adapter","机器人网卡的 Name，例如 Wi-Fi 2","WLAN 2"),
                "ssid":field("ssid","机身热点的完整名称（SSID）"),
                "pc_ip":field("pc_ip","当前电脑独占且未被使用的 IPv4","192.168.1.124")}
        try:
            validate(config)
        except ValueError as exc:
            print(exc)
            continue
        temp=local.with_suffix(".tmp")
        temp.write_text(json.dumps(config,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        temp.replace(local)
        print("已保存 x30.local.json。请连接机身热点，再运行 X30-WiFi.cmd。")
        return


def install():
    if sys.version_info < (3,10) or sys.maxsize <= 2**32 or os.name!="nt":
        raise SystemExit("请使用 Windows x64 和 64 位 Python 3.10 或更新版本")
    os.chdir(ROOT)
    tmp=ROOT/".runtime"
    tmp.mkdir(exist_ok=True)
    os.environ.update(TEMP=str(tmp),TMP=str(tmp),PIP_DISABLE_PIP_VERSION_CHECK="1",
                      PIP_NO_CACHE_DIR="1",PYTHONDONTWRITEBYTECODE="1",
                      PYTHONIOENCODING="utf-8",PIP_PROGRESS_BAR="off")
    if not PY.is_file():
        subprocess.run([sys.executable,"-m","venv",str(ROOT/".venv")],check=True)
    extra=["--no-index","--find-links",".wheels"] if (ROOT/".wheels").is_dir() else []
    subprocess.run([str(PY),"-X","utf8","-m","pip","install","--only-binary=:all:","--no-deps",
                    "--require-hashes","--no-compile",*extra,"-r","requirements.txt"],check=True)
    subprocess.run([str(PY),"-B","-X","utf8","-c",
                    "import serial, camera_hub, subprocess; subprocess.run([camera_hub._decoder(),'-version'],stdout=subprocess.DEVNULL,check=True)"],check=True)
    print("Python 环境及摄像头解码器自检通过。")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    group=parser.add_mutually_exclusive_group()
    group.add_argument("--install-only",action="store_true")
    group.add_argument("--config-only",action="store_true")
    args=parser.parse_args()
    if not args.config_only: install()
    if not args.install_only: configure()
