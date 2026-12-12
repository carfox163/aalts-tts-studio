# -*- coding: utf-8 -*-
"""
CreativeLearner TTS 配音坊 —— 无黑框窗口版启动器
用 pythonw.exe 运行，全程不弹命令行黑框：
  1) 后台拉起本地语音服务（若未运行）
  2) 等服务就绪后用 Edge 的 --app 模式打开独立窗口（无地址栏/标签栏，观感接近原生软件）
  3) 所有状态写入同目录「启动器日志.txt」，便于排错

用法（一般由 bat 调用）：
  pythonw launcher.py          启动 + 开窗口
  pythonw launcher.py stop     停止后台服务
  pythonw launcher.py status   查询服务状态（写入日志）
"""
import os
import sys
import time
import subprocess
import urllib.request
import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8765
BASE = "http://127.0.0.1:%d" % PORT
LOG = os.path.join(HERE, "启动器日志.txt")
PIDFILE = os.path.join(HERE, ".tts_service.pid")


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def find_app():
    """server.py 要么在本目录（本地仓库版），要么在本目录/app（绿色版）。"""
    for d in (HERE, os.path.join(HERE, "app")):
        if os.path.isfile(os.path.join(d, "server.py")):
            return d
    return None


def find_edge():
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    cands = [
        os.path.join(pf86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\Edge\Application\msedge.exe"),
    ]
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return None


def port_alive():
    try:
        with urllib.request.urlopen(BASE + "/health", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def start_service():
    app = find_app()
    if not app:
        log("错误：找不到 server.py，请检查安装是否完整")
        return False
    pyw = sys.executable  # 本脚本即由 pythonw 启动
    lf = open(LOG, "a", encoding="utf-8")
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | \
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    try:
        p = subprocess.Popen(
            [pyw, os.path.join(app, "server.py"), "--port", str(PORT)],
            cwd=app, stdout=lf, stderr=subprocess.STDOUT,
            creationflags=flags, close_fds=True,
        )
    except Exception as e:
        log("启动服务失败：%r" % e)
        return False
    try:
        with open(PIDFILE, "w") as f:
            f.write(str(p.pid))
    except Exception:
        pass
    log("服务已拉起 pid=%d（目录 %s）" % (p.pid, app))
    return True


def open_window():
    edge = find_edge()
    if not edge:
        log("错误：未找到 Microsoft Edge，请手动打开 " + BASE + "/")
        return
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    try:
        subprocess.Popen(
            [edge, "--app=" + BASE + "/", "--window-size=1480,940", "--start-maximized"],
            creationflags=flags, close_fds=True,
        )
        log("已打开 Edge 独立窗口（--app 模式）")
    except Exception as e:
        log("打开窗口失败：%r" % e)


def listen_pids():
    pids = set()
    try:
        if os.path.isfile(PIDFILE):
            pids.add(int(open(PIDFILE).read().strip()))
    except Exception:
        pass
    try:
        raw = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, timeout=12).stdout
        out = raw.decode("utf-8", "replace") if raw else ""
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(":%d" % PORT) \
                    and parts[3].upper() == "LISTENING":
                try:
                    pids.add(int(parts[-1]))
                except ValueError:
                    pass
    except Exception as e:
        log("netstat 查询失败：%r" % e)
    return pids


def stop_service():
    killed = []
    for pid in listen_pids():
        if pid <= 0 or pid == os.getpid():
            continue
        try:
            r = subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
            if r.returncode == 0:
                killed.append(pid)
                log("已停止服务 pid=%d" % pid)
        except Exception as e:
            log("停止 pid=%d 失败：%r" % (pid, e))
    try:
        os.remove(PIDFILE)
    except Exception:
        pass
    if not killed:
        log("没有正在运行的服务（或已停止）")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "start"
    if cmd == "stop":
        stop_service()
        return
    if cmd == "status":
        log("状态：服务" + ("运行中" if port_alive() else "未运行"))
        return
    log("=== 启动 ===")
    if port_alive():
        log("服务已在运行，直接开窗口")
    else:
        if not start_service():
            return
        for i in range(30):
            time.sleep(1)
            if port_alive():
                log("服务就绪（等待 %d 秒）" % (i + 1))
                break
        else:
            log("错误：服务 30 秒内未就绪，请查看本日志与 server 输出")
            return
    open_window()


if __name__ == "__main__":
    main()
