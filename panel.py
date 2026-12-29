"""Windows desktop panel. Live TCP is limited to queries. Motion frames never leave Preview."""
import ipaddress
import json
import queue
import socket
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from x30 import NAV, STATES, frame, request, reply

INK, TEAL, BG = "#172C40", "#006E68", "#F0F4F7"
TYPES = {"基础状态  1002":"state", "电池  2001":"battery", "任务  1007":"task",
         "障碍  2002":"obstacle", "电机温度  1008":"motors"}
MOTION = {16:("站立", -1), 18:("开始运动", -1), 1:("前进", .10), 2:("后退", .10),
          11:("左移", .05), 12:("右移", .05), 3:("左转", .10), 4:("右转", .10),
          6:("速度清零", -1), 14:("停止运动", -1), 15:("趴下", -1), 13:("软急停", -1)}
TCP_STATES = {**STATES, 6:"软急停", 7:"摔倒"}


def preview(command):
    title, val = MOTION[command]
    raw = frame(2, command, f"<Items><Value>{val}</Value></Items>", 0)
    units = ("rad/s" if command in (3, 4) else "m/s") if val >= 0 else "（占位值）"
    warning = {18:"可能直接从趴下起立并踏步。", 6:"清零不等于停止踏步。",
               13:"紧急保护会使机器狗趴下。此按钮没有实机急停功能。",
               14:"等待状态回读，确认已经退出踏步。"}
    tip = warning.get(command, "位移或转向需在适用状态下以 3–5 Hz 发送。" if val >= 0 else "需核对当前运动状态。")
    return (f"{title}    Value = {val} {units}\n{tip}\n\n"
            f"16 字节帧头    {raw[:16].hex(' ').upper()}\n\n" +
            raw[16:].decode().replace("><", ">\n<"))


def worker(host, kind, repeat, stop, results):
    try:
        with socket.create_connection((host, 30000), timeout=3) as sock:
            seq = 0
            while not stop.is_set():
                sock.sendall(request(kind, seq))
                row = reply(sock, kind, seq)
                results.put(("row", dict(pc_ns=time.time_ns(), host=host, query=kind, **row)))
                if not repeat or stop.wait(1):
                    break
                seq = (seq + 1) % 65536
    except Exception as exc:
        results.put(("error", str(exc)))
    finally:
        results.put(("done", None))


def textbox(parent):
    box = tk.Text(parent, font=("Consolas", 11), bg="white", fg=INK, relief="flat",
                  wrap="word", height=12, width=60, padx=16, pady=12, state="disabled")
    scroll = ttk.Scrollbar(parent, command=box.yview)
    box.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    box.pack(fill="both", expand=True)
    return box


def display(box, text):
    box.configure(state="normal")
    box.delete("1.0", "end")
    box.insert("end", text)
    box.configure(state="disabled")


class Panel:
    def __init__(self, root):
        self.root, self.sink, self.failed = root, None, False
        self.events, self.stop = queue.Queue(), threading.Event()
        root.title("绝影 X30    |    Windows 接入验证")
        root.configure(bg=BG)
        root.geometry("880x680")
        root.minsize(790, 580)
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=("Microsoft YaHei UI", 10), foreground=INK, background=BG)
        style.configure("TButton", padding=(8, 6), background="#E1EBEF")
        style.configure("TNotebook.Tab", padding=(18, 8))
        style.map("TNotebook.Tab", background=[("selected", "white")])
        tk.Label(root, text="X30    /    电脑接入验证", font=("Microsoft YaHei UI", 17, "bold"),
                 fg="white", bg=INK, anchor="w", padx=22, pady=14).pack(fill="x")
        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True, padx=18, pady=14)
        live, demo = ttk.Frame(notebook, padding=14), ttk.Frame(notebook, padding=14)
        notebook.add(live, text="实机查询  ·  只读")
        notebook.add(demo, text="运动报文  ·  仅离线")
        bar = ttk.Frame(live)
        bar.pack(fill="x")
        self.host = ttk.Entry(bar, width=16)
        self.host.insert(0, NAV)
        self.host.pack(side="left")
        ttk.Label(bar, text=" : 30000    ").pack(side="left")
        self.choice = ttk.Combobox(bar, state="readonly", values=list(TYPES), width=17)
        self.choice.current(0)
        self.choice.pack(side="left")
        self.once = ttk.Button(bar, text="读取一次", command=lambda:self.start(False))
        self.repeat = ttk.Button(bar, text="连续读取", command=lambda:self.start(True))
        self.end = ttk.Button(bar, text="停止读取", command=self.stop.set, state="disabled")
        for b in (self.once, self.repeat, self.end):
            b.pack(side="left", padx=4)
        line = ttk.Frame(live)
        line.pack(fill="x", pady=10)
        self.save = tk.BooleanVar()
        self.check = ttk.Checkbutton(line, text="保存 JSONL", variable=self.save)
        self.check.pack(side="right")
        self.status = ttk.Label(line, text="等待查询。启动窗口不会连接机器狗。", foreground=TEAL)
        self.status.pack(side="left")
        self.summary = ttk.Label(live, text="尚未收到数据", font=("Microsoft YaHei UI", 13, "bold"))
        self.summary.pack(anchor="w", pady=(0, 10))
        self.box = textbox(live)
        display(self.box, "连接尾部调试网口或机器狗 Wi-Fi 后，先点「读取一次」。\n\n"
                "本页只发送状态查询。显示的是最后一次应答，请核对时间。\n"
                "停止读取只关闭查询，无法停止机器狗。")
        ttk.Label(demo, text="仅生成报文，不发送。这里的任何按钮都无法控制或急停实机。",
                  foreground="#943A17", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
        buttons = ttk.Frame(demo)
        buttons.pack(fill="x", pady=10)
        for i, (command, (label, _)) in enumerate(MOTION.items()):
            buttons.columnconfigure(i % 6, weight=1)
            ttk.Button(buttons, text=label, command=lambda c=command:display(self.demo, preview(c))).grid(
                row=i//6, column=i%6, padx=2, pady=2, sticky="ew")
        self.demo = textbox(demo)
        display(self.demo, preview(6))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(80, self.poll)

    def busy(self, active):
        for obj in (self.once, self.repeat, self.host, self.check):
            obj.configure(state="disabled" if active else "normal")
        self.choice.configure(state="disabled" if active else "readonly")
        self.end.configure(state="normal" if active else "disabled")

    def start(self, repeat):
        try:
            addr = ipaddress.IPv4Address(self.host.get().strip())
            if not addr.is_private or addr.is_multicast or addr.is_unspecified:
                raise ValueError("请填写机器人局域网 IPv4 地址")
            if self.save.get():
                path = filedialog.asksaveasfilename(defaultextension=".jsonl",
                            initialfile=time.strftime("x30-%Y%m%d-%H%M%S.jsonl"))
                if not path:
                    return
                self.sink = open(path, "x", encoding="utf-8")
        except (ValueError, OSError) as exc:
            messagebox.showerror("请检查地址或选择新文件", str(exc))
            return
        self.busy(True)
        self.failed = False
        self.stop.clear()
        self.status.configure(text="正在等待回复…", foreground=TEAL)
        self.summary.configure(text="等待有效数据")
        display(self.box, "")
        threading.Thread(target=worker, daemon=True, args=(str(addr), TYPES[self.choice.get()],
                         repeat, self.stop, self.events)).start()

    def poll(self):
        while not self.events.empty():
            tag, row = self.events.get_nowait()
            if tag == "done":
                self.busy(False)
                if self.sink:
                    self.sink.close()
                    self.sink = None
                if not self.failed:
                    self.status.configure(text="查询结束。以下仅保留最后一次应答。")
            elif tag == "error":
                self.failed = True
                self.status.configure(text="查询失败。检查网段、服务及协议版本。", foreground="#943A17")
                self.summary.configure(text="无有效实时数据")
                display(self.box, row)
            else:
                d = row["items"]
                label = "已收到查询结果"
                if row["query"] == "state":
                    state = TCP_STATES.get(int(float(d["MotionState"])), "未知")
                    loc = {"0":"定位正常", "1":"定位丢失"}.get(d.get("Location"), "定位未知")
                    label = f'{state}    电量 {d["Electricity"]}%    前向 {d.get("Speed", "—")} m/s    {loc}'
                stamp = time.strftime("%H:%M:%S", time.localtime(row["pc_ns"]/1e9))
                self.summary.configure(text=stamp + "    " + label)
                self.status.configure(text="查询成功，数据以应答时间为准。", foreground=TEAL)
                display(self.box, json.dumps(row, indent=2, ensure_ascii=False))
                if self.sink:
                    try:
                        self.sink.write(json.dumps(row, ensure_ascii=False) + "\n")
                        self.sink.flush()
                    except OSError as err:
                        self.failed = True
                        self.stop.set()
                        self.status.configure(text="保存失败，请检查磁盘。", foreground="#943A17")
                        display(self.box, str(err))
        self.root.after(80, self.poll)

    def close(self):
        self.stop.set()
        if self.sink:
            self.sink.close()
        self.root.destroy()


if __name__ == "__main__":
    window = tk.Tk()
    Panel(window)
    window.mainloop()
