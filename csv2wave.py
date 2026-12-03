# -*- coding: utf-8 -*-
r"""独立波形网页

用法：
    双击 WaveformViewer.bat                                        # 空界面，文件在页面里自己选
    python Utility\WaveformViewer\csv2wave.py                      # 取 PixelTables 里最新的 CSV 生成并打开
    python Utility\WaveformViewer\csv2wave.py PixelTables\MusicShow.csv              # 指定 CSV
    python Utility\WaveformViewer\csv2wave.py xxx.blf              # BLF 先解码成宽表再画
    python Utility\WaveformViewer\csv2wave.py a.csv -c b.blf       # 两张表叠在一起对比
    python Utility\WaveformViewer\csv2wave.py xxx.csv -o out.html  # 保存网页文件

"""
import argparse
import glob
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
VIEWER = os.path.join(HERE, "waveform_viewer.html")

_PIXEL_TABLES = os.path.abspath(os.path.join(HERE, "..", "..", "PixelTables"))
DEFAULT_CSV_DIR = os.environ.get("CSV2WAVE_CSV_DIR") or (
    _PIXEL_TABLES if os.path.isdir(_PIXEL_TABLES) else HERE)

DUST_PYTHON = os.environ.get(
    "CSV2WAVE_DUST_PYTHON", r"E:\Automation\DUST\scripting\39\python.exe")
BLF2CSV = os.environ.get("CSV2WAVE_BLF2CSV", os.path.join(HERE, "blf2csv.py"))
# DBC 必须按 CANoe 通道绑定（@1 / @2）：这条总线上不同网络会复用同一个 frame id
# （0x110 在内部 CAN 上是 ZCUDBodyExpoFr79，在 body-exposed 上是 Fr03），
DBC_SPECS = [s for s in os.environ.get("CSV2WAVE_DBC", "").split(os.pathsep) if s] or [
    r"D:\01_Simulation_TOZCU\HCM3_Simulation_v5_25R3_IMU\Databases"
    r"\***_FX11_A2_ZCUInternalCAN_v2.dbc@1",
    r"D:\01_Simulation_TOZCU\HCM3_Simulation_v5_25R3_IMU\Databases"
    r"\EEA35_***_E281_ASDM4_BodyExposedCAN_251215.dbc@2",
]

BLF2CSV_ARGS = ["--format", "transition"]
# 转换产物的去处
CONVERTED_DIR = os.environ.get("CSV2WAVE_CONVERTED") or os.path.join(DEFAULT_CSV_DIR, "Converted")


class ConvertError(Exception):
    """输入 / 配置的问题。命令行下打出来就退出，服务里回给页面，不能拖垮服务"""


def newest_csv(folder):
    files = glob.glob(os.path.join(folder, "*.csv"))
    if not files:
        raise ConvertError("在 %s 下没有找到 CSV" % folder)
    return max(files, key=os.path.getmtime)


def _dbc_file(spec):
    """'x.dbc@2' -> 'x.dbc'；@N 是通道绑定，不是路径的一部分"""
    head, sep, tail = spec.rpartition("@")
    return head if sep and tail.isdigit() else spec


def converted_csv(blf_name):
    """BLF 文件名 -> 它在 Converted/ 下的产物路径"""
    return os.path.join(CONVERTED_DIR,
                        os.path.splitext(os.path.basename(blf_name))[0] + ".csv")


def cached_csv(blf_name, blf_mtime):
    """已经转过且比日志新的产物路径，没有就 None。
    服务侧靠它在落地几百 MB 的上传副本之前先命中缓存"""
    target = converted_csv(blf_name)
    if os.path.isfile(target) and os.path.getmtime(target) >= blf_mtime:
        return target
    return None


def blf_to_csv(blf_path):
    """BLF -> 宽表 CSV，返回产物路径。已经转过且比日志新就直接复用。"""
    target = converted_csv(blf_path)
    if cached_csv(blf_path, os.path.getmtime(blf_path)):
        print("复用已转换的 %s" % target)
        return target

    if not os.path.isfile(DUST_PYTHON):
        raise ConvertError("找不到解码用的 python：%s\n"
                           "  需要 can / cantools，系统 python 上没有。\n"
                           "CSV2WAVE_DUST_PYTHON" % DUST_PYTHON)
    if not os.path.isfile(BLF2CSV):
        raise ConvertError("找不到 blf2csv.py：%s\n  改常量 BLF2CSV 或设环境变量 CSV2WAVE_BLF2CSV"
                           % BLF2CSV)
    if not DBC_SPECS:
        raise ConvertError("没有配 DBC，BLF 解不出信号。\n"
                           "  改 csv2wave.py 里的 DBC_SPECS，或设环境变量 CSV2WAVE_DBC"
                           "（多个用 %s 分隔，用 @通道号 绑定）" % os.pathsep)
    missing = [s for s in DBC_SPECS if not os.path.isfile(_dbc_file(s))]
    if missing:
        # DBC 放在各人自己的仿真工程下，换机器必然要改，所以把话说清楚
        raise ConvertError("这些 DBC 不在：\n    %s\n  改 csv2wave.py 里的 DBC_SPECS，"
                           "或设环境变量 CSV2WAVE_DBC" % "\n    ".join(missing))

    os.makedirs(CONVERTED_DIR, exist_ok=True)
    command = [DUST_PYTHON, BLF2CSV, blf_path, "-o", target] + list(BLF2CSV_ARGS)
    for spec in DBC_SPECS:
        command += ["--dbc", spec]
    # flush：子进程直接写控制台，这行不刷出去会排到它的输出后面
    print("解码 %s ...（首次较慢，产物会留在 %s）"
          % (os.path.basename(blf_path), CONVERTED_DIR), flush=True)
    code = subprocess.call(command)          # 输出直通，大日志能看到 blf2csv 自己的进度
    if code != 0:
        raise ConvertError("blf2csv 转换失败（退出码 %d），原因见上面的输出" % code)
    if not os.path.isfile(target):
        raise ConvertError("blf2csv 跑完了但没有产出 %s" % target)
    return target


def as_table(path, what):
    """输入统一成一张能画的 CSV：BLF 先解码，CSV 原样用"""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise ConvertError("找不到%s：%s" % (what, path))
    return blf_to_csv(path) if path.lower().endswith(".blf") else path


def _call(fn, csv_path):
    with open(csv_path, encoding="utf-8-sig") as f:
        text = f.read()
    return "%s(%s,%s);" % (fn, json.dumps(text), json.dumps(os.path.basename(csv_path)))


def render(csv_path=None, compare_path=None, token=None):
    """查看器 + 内嵌数据 -> 一整份 HTML 文本。csv_path 为空就是不装表的空界面。

    token 非空时再多注入一行，页面据此知道自己是服务提供的、可以把 BLF 传回来解码；
    存档用的那份不带 token —— 服务停了以后它按下去也没人接。
    """
    with open(VIEWER, encoding="utf-8") as f:
        html = f.read()

    if token:
        # 进 head：查看器自己那段脚本在 body 里，读 window.CSV2WAVE 时它得已经在了
        html = html.replace("</head>",
                            '<script>window.CSV2WAVE={token:%s};</script></head>'
                            % json.dumps(token))

    # 主表用 load，对比表用 loadCompare；顺序不能反，loadCompare 靠主表定列序
    calls = _call("load", csv_path) if csv_path else ""
    if csv_path and compare_path:
        calls += _call("loadCompare", compare_path)
    if not calls:
        return html
    boot = '<script>window.addEventListener("load",function(){%s});</script>' % calls
    return html.replace("</body>", boot + "</body>")


def build(csv_path, out_path, compare_path=None):
    directory = os.path.dirname(out_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(render(csv_path, compare_path))
    return out_path


# ---------------- 本地服务 ----------------
TOKEN_HEADER = "X-Csv2Wave-Token"
UPLOAD_LIMIT = 1 * 1024 ** 3        # 1 GB
PORT = int(os.environ.get("CSV2WAVE_PORT") or 38471)


def _blf_from_upload(data, name, mtime):
    """上传上来的 BLF 字节 -> 宽表 CSV 文本。命中缓存就不落地这份副本。"""
    hit = cached_csv(name, mtime)
    if hit:
        print("复用已转换的 %s" % hit)
        target = hit
    else:
        # blf2csv 只认磁盘上的文件；副本按原名放临时目录，时间戳对齐浏览器报的
        # lastModified，这样 blf_to_csv 的「产物比日志新就复用」对上传件同样成立
        tmp = os.path.join(tempfile.mkdtemp(prefix="csv2wave_"), os.path.basename(name))
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            os.utime(tmp, (mtime, mtime))
            target = blf_to_csv(tmp)
        finally:
            shutil.rmtree(os.path.dirname(tmp), ignore_errors=True)
    with open(target, encoding="utf-8-sig") as f:
        return f.read()


def make_handler(html, token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "csv2wave"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass                     # 每次请求刷一行访问日志只会淹掉 blf2csv 的进度

        def _send(self, code, body, ctype):
            body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if urllib.parse.urlparse(self.path).path in ("/", "/index.html"):
                self._send(200, html, "text/html")
            else:
                self._send(404, "no such page", "text/plain")

        def do_POST(self):
            if urllib.parse.urlparse(self.path).path != "/api/blf":
                self._send(404, "no such endpoint", "text/plain")
                return
            if self.headers.get(TOKEN_HEADER) != token:
                self._send(403, "令牌不对：这个页面不是本服务开的", "text/plain")
                return
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= UPLOAD_LIMIT:
                self._send(400, "上传大小不合适：%d 字节" % size, "text/plain")
                return
            name = urllib.parse.unquote(self.headers.get("X-Blf-Name") or "upload.blf")
            name = os.path.basename(name.replace("\\", "/")) or "upload.blf"
            try:                     # 浏览器给的是毫秒；拿不到就当此刻，即强制重转
                mtime = float(self.headers.get("X-Blf-Mtime") or 0) / 1000.0 or time.time()
            except ValueError:
                mtime = time.time()

            data = self.rfile.read(size)
            try:
                csv_text = _blf_from_upload(data, name, mtime)
            except ConvertError as e:
                self._send(500, str(e), "text/plain")
            except Exception as e:   # 解码器炸了也只回这一次请求，服务接着用
                self._send(500, "解码 %s 时出错：%r" % (name, e), "text/plain")
            else:
                self._send(200, csv_text, "text/csv")

    return Handler


def serve(html, token, open_browser=True):
    """起服务并阻塞，Ctrl+C 结束。端口占了（多开一个实例）就换系统随便挑的一个。"""
    handler = make_handler(html, token)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", PORT), handler)
    except OSError:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        print("端口 %d 被占了（多开了一个？），改用 %d" % (PORT, httpd.server_address[1]))
    url = "http://127.0.0.1:%d/" % httpd.server_address[1]
    print("服务已启动：%s" % url)
    print("页面里的「打开 CSV/BLF」「对比 CSV/BLF」现在可以选 BLF。按 Ctrl+C 结束（关掉后只剩 CSV 能开）")
    if open_browser:
        threading.Timer(0.3, webbrowser.open, (url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已结束")
    finally:
        httpd.server_close()


def temp_html(csv_path, compare_path):
    """缺省产物名：按输入取名放临时目录，同样的输入重跑就覆盖，不会越积越多"""
    name = os.path.splitext(os.path.basename(csv_path))[0]
    if compare_path:
        name += "_vs_" + os.path.splitext(os.path.basename(compare_path))[0]
    return os.path.join(tempfile.gettempdir(), "csv2wave_%s.html" % name)


def main():
    ap = argparse.ArgumentParser(description="CSV / BLF -> 独立波形网页")
    ap.add_argument("csv", nargs="?",
                    help="输入 CSV 或 BLF，缺省取 PixelTables 中最新的 CSV")
    ap.add_argument("-c", "--compare", help="对比用的 CSV 或 BLF，叠在主表上一起看")
    ap.add_argument("-o", "--out", help="输出 HTML 路径，缺省写到临时目录")
    ap.add_argument("--empty", action="store_true",
                    help="不装任何文件，直接开一个空界面，文件在页面里自己选")
    ap.add_argument("--no-serve", action="store_true",
                    help="不起本地服务，页面走 file://，那两个按钮就只收 CSV")
    ap.add_argument("--no-open", action="store_true", help="生成后不自动打开浏览器")
    a = ap.parse_args()

    csv_path = cmp_path = None
    if not a.empty:
        csv_path = as_table(a.csv, "文件") if a.csv else newest_csv(DEFAULT_CSV_DIR)
        cmp_path = as_table(a.compare, "对比文件") if a.compare else None

    # --empty 只有服务这一种用法（不然就是个空文件）；其余情况不开浏览器就没人来连，
    # 起服务没有意义，照旧只生成文件
    if a.empty and a.no_serve:
        raise ConvertError("--empty 要靠本地服务，不能和 --no-serve 一起用")
    do_serve = a.empty or not (a.no_serve or a.no_open)

    # -o 的存档件照写：它是发给别人的，不带令牌，服务停了也不会留个按不动的按钮
    if csv_path and (a.out or not do_serve):
        out = os.path.abspath(a.out) if a.out else temp_html(csv_path, cmp_path)
        build(csv_path, out, cmp_path)
        print("已生成 %s" % out)
        if not do_serve:
            if not a.no_open:
                webbrowser.open("file:///" + out.replace("\\", "/"))
            return

    token = secrets.token_urlsafe(16)
    serve(render(csv_path, cmp_path, token), token, open_browser=not a.no_open)


if __name__ == "__main__":
    try:
        main()
    except ConvertError as e:
        sys.exit(str(e))
