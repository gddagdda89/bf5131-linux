#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later

import base64
import hashlib
import os
from pathlib import Path
import select
import shutil
import struct
import subprocess
import sys
import time

import usb.core
import usb.util

ROOT = Path(__file__).resolve().parents[1]
WINDOWS_FILES = ROOT / ".build/windows"
PREFIX = ROOT / ".build/wine-prefix"
DLL_HASHES = {
    "SYNOEngineAdapter.dll": "dcdd32125a191671bec43853677ce36899847fa726a0fe5deb8819700d041c27",
    "byd_5131.dll": "7fd07eb6b996877774a46a412a82e547b5115b2c6f4259543a3840b4978341d9",
}
FRAME_SIZE = 6912
TEMPLATE_SIZE = 640000
VENDOR_THRESHOLD = 60
REPLY = struct.Struct("<iI")


def response(device, command, mode=None):
    argument = b"" if mode is None else bytes([mode])
    request = bytes([0xEF, 1, command, 0, len(argument), 0])
    if device.write(1, request, timeout=1500) != len(request):
        raise RuntimeError("USB 请求发送不完整")
    if argument and device.write(1, argument, timeout=1500) != len(argument):
        raise RuntimeError("USB 参数发送不完整")
    header = bytes(device.read(0x81, 4, timeout=1500))
    if len(header) != 4 or header[:2] != bytes([command, 0]):
        raise RuntimeError("设备返回了意外的 USB 响应头")
    length = int.from_bytes(header[2:], "little")
    if length > 6935:
        raise RuntimeError("设备返回的长度超出范围")
    data = bytes(device.read(0x81, length, timeout=1500)) if length else b""
    if len(data) != length:
        raise RuntimeError("设备返回的数据不完整")
    return data


def read_frame(device):
    data = response(device, 0xFE, 1)
    if data == b"\x01":
        return None
    if len(data) != FRAME_SIZE + 1 or data[-1]:
        raise RuntimeError(f"设备返回了意外的采集响应（{len(data)} 字节）")
    return data[:FRAME_SIZE]


def sample(device, prompt, driver=False):
    deadline = time.monotonic() + 30
    if not driver:
        print("请先松开指纹仪。", flush=True)
    while read_frame(device) is not None:
        if time.monotonic() > deadline:
            raise RuntimeError("等待松开手指超时")
        time.sleep(0.10)

    background = response(device, 0xFE, 0xF5)
    if len(background) != 6935 or background[-1]:
        raise RuntimeError("没有取得空白参考帧，请松开指纹仪后重试")

    print("N" if driver else prompt, flush=True)
    deadline = time.monotonic() + 30
    while True:
        frame = read_frame(device)
        if frame is not None:
            time.sleep(0.20)
            stable_frame = read_frame(device)
            if stable_frame is not None:
                print("P" if driver else "已采集，请松开。", flush=True)
                return stable_frame + bytes(4) + background[:FRAME_SIZE]
            if not driver:
                print("请再按一次，保持接触直到提示松开。", flush=True)
        if time.monotonic() > deadline:
            raise RuntimeError("等待手指按压超时")
        time.sleep(0.08)


def read_response(worker, length):
    data = bytearray()
    deadline = time.monotonic() + 30
    while len(data) < length:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([worker.stdout], [], [], remaining)[0]:
            raise RuntimeError("厂商算法进程没有按时回复")
        chunk = os.read(worker.stdout.fileno(), length - len(data))
        if not chunk:
            raise RuntimeError(f"厂商算法进程提前退出（{worker.poll()}）")
        data.extend(chunk)
    return bytes(data)


def read_reply(worker):
    return REPLY.unpack(read_response(worker, REPLY.size))


def request_worker(worker, data):
    worker.stdin.write(data)
    worker.stdin.flush()
    return read_reply(worker)


def self_test(worker):
    if read_reply(worker) != (0, 1):
        raise RuntimeError("厂商算法库加载失败")
    flat_frame = bytes((0x80, 0x08, 0)) * (FRAME_SIZE // 3)
    result, count = request_worker(worker, b"E" + flat_frame + bytes(4) + flat_frame)
    if result == 0 or count:
        raise RuntimeError("空白帧被意外接受")
    print(f"厂商库已加载，空白帧被拒绝（返回值 {result}）。")
    return 0


def run_driver(worker, device, mode):
    if read_reply(worker) != (0, 1):
        raise RuntimeError("厂商算法库加载失败")
    if mode == "--driver-verify":
        template = base64.b64decode(sys.stdin.buffer.readline(900000), validate=False)
        if len(template) != TEMPLATE_SIZE:
            raise RuntimeError("模板长度错误")
        if request_worker(worker, b"L" + template) != (0, TEMPLATE_SIZE):
            raise RuntimeError("厂商算法库没有接收模板")
        score, _ = request_worker(worker, b"V" + sample(device, "", driver=True))
        if not 0 <= score <= 100:
            raise RuntimeError("厂商匹配返回值异常")
        print(f"V {score}", flush=True)
        return 0

    accepted = 0
    for _ in range(15):
        _, count = request_worker(worker, b"E" + sample(device, "", driver=True))
        if count == accepted:
            print("R", flush=True)
            continue
        if count != accepted + 1:
            raise RuntimeError("厂商录入进度错误")
        accepted = count
        print(f"E {accepted}", flush=True)
        if accepted == 5:
            break
    if accepted != 5 or request_worker(worker, b"D") != (0, TEMPLATE_SIZE):
        raise RuntimeError("厂商算法未能导出模板")
    template = read_response(worker, TEMPLATE_SIZE)
    sys.stdout.buffer.write(b"T " + base64.b64encode(template) + b"\n")
    sys.stdout.buffer.flush()
    return 0


def run(worker, device):
    if read_reply(worker) != (0, 1):
        raise RuntimeError("厂商算法库加载失败")
    print("厂商算法库已加载。", flush=True)
    accepted = 0
    for _ in range(12):
        worker.stdin.write(b"E" + sample(device, "录入：请按住选定的手指。"))
        worker.stdin.flush()
        result, count = read_reply(worker)
        if count > accepted:
            accepted = count
            print(f"录入已接受 {accepted}/5 次。", flush=True)
        else:
            print(f"这次没有加入录入模板（厂商返回值 {result}），请继续使用同一根手指重试。", flush=True)
        if accepted == 5:
            break
    if accepted != 5:
        raise RuntimeError("厂商算法未能完成五次录入")

    results = []
    for prompt, expect_match in (
        ("同指验证：请再次按住刚才录入的同一根手指。", True),
        ("同指复测：再次按住刚才录入的同一根手指。", True),
        ("异指验证：现在换一根没有录入过的手指。", False),
        ("异指复测：继续使用刚才那根未录入的手指。", False),
    ):
        worker.stdin.write(b"V" + sample(device, prompt))
        worker.stdin.flush()
        score, _ = read_reply(worker)
        if not 0 <= score <= 100:
            raise RuntimeError(f"厂商匹配返回值异常（{score}）")
        matched = score >= VENDOR_THRESHOLD
        print(f"厂商分数 {score}/100，接受阈值 {VENDOR_THRESHOLD}：{'已匹配' if matched else '未匹配'}。", flush=True)
        results.append(matched == expect_match)

    passed = all(results)
    print("本次匹配测试通过。" if passed else "本次匹配测试未通过。", flush=True)
    return 0 if passed else 1


def main():
    for filename, digest in DLL_HASHES.items():
        if hashlib.sha256((WINDOWS_FILES / filename).read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"厂商文件校验失败：{filename}")

    wine = shutil.which(os.environ.get("BF5131_WINE", "wine"))
    if wine is None:
        raise RuntimeError("找不到 Wine。请准备 Wine 或设置 BF5131_WINE。")

    environment = os.environ.copy()
    for name in ("DISPLAY", "WAYLAND_DISPLAY"):
        environment.pop(name, None)
    environment.update(
        WINEPREFIX=str(PREFIX),
        WINEDEBUG="-all",
        WINEDLLOVERRIDES="mscoree,mshtml=",
    )
    adjacent_wineserver = Path(wine).parent / "wineserver"
    if adjacent_wineserver.is_file():
        environment["WINESERVER"] = str(adjacent_wineserver)

    command = [wine, str(WINDOWS_FILES / "bf5131-vendor-worker.exe")]
    with subprocess.Popen(command, cwd=WINDOWS_FILES, env=environment, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as worker:
        device = None
        try:
            if "--self-test" in sys.argv[1:]:
                return self_test(worker)

            device = usb.core.find(idVendor=0x2F50, idProduct=0x0101)
            if device is None:
                raise RuntimeError("未找到 BF5131 指纹仪")
            usb.util.claim_interface(device, 0)
            mode = sys.argv[1] if len(sys.argv) == 2 else None
            if mode in ("--driver-enroll", "--driver-verify"):
                return run_driver(worker, device, mode)
            return run(worker, device)
        finally:
            if device is not None:
                usb.util.dispose_resources(device)
            worker.stdin.close()
            try:
                worker.wait(timeout=5)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError) as error:
        print(f"测试中止：{error}", file=sys.stderr)
        sys.exit(1)
