#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later
"""Measure native SIFT feature matches; this is not an authentication program."""
import importlib.util
from pathlib import Path

import cv2
import numpy as np
import usb.core
import usb.util

spec = importlib.util.spec_from_file_location(
    "bf5131_capture", Path(__file__).with_name("bf5131-vendor-test.py"))
capture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture)


def features(sample):
    def unpack(data):
        packed = np.frombuffer(data, dtype=np.uint8).astype(np.uint16).reshape(-1, 3)
        pixels = np.empty(4608, dtype=np.uint16)
        pixels[0::2] = (packed[:, 0] << 4) | (packed[:, 1] >> 4)
        pixels[1::2] = ((packed[:, 1] & 15) << 8) | packed[:, 2]
        return pixels.reshape(72, 8, 8).transpose(0, 2, 1).reshape(72, 64)

    scan = unpack(sample[:6912]).astype(np.float32)
    background = unpack(sample[6916:]).astype(np.float32)
    image = background - scan
    low, high = np.percentile(image, [2, 98])
    if high <= low:
        return [], None
    image = np.clip((image - low) * 255 / (high - low), 0, 255).astype(np.uint8)
    image = cv2.resize(image, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    return cv2.SIFT_create(contrastThreshold=0.01).detectAndCompute(image, None)


def compare(first, second):
    points_a, desc_a = first
    points_b, desc_b = second
    if desc_a is None or desc_b is None or len(desc_b) < 2:
        return 0, 0
    pairs = cv2.BFMatcher().knnMatch(desc_a, desc_b, k=2)
    good = [pair[0] for pair in pairs if len(pair) == 2 and pair[0].distance < 0.75 * pair[1].distance]
    if len(good) < 3:
        return len(good), 0
    a = np.float32([points_a[item.queryIdx].pt for item in good])
    b = np.float32([points_b[item.trainIdx].pt for item in good])
    _, mask = cv2.estimateAffinePartial2D(a, b, method=cv2.RANSAC, ransacReprojThreshold=4)
    return len(good), int(mask.sum()) if mask is not None else 0


def main():
    device = usb.core.find(idVendor=0x2f50, idProduct=0x0101)
    if device is None:
        raise RuntimeError("未找到指纹仪")
    usb.util.claim_interface(device, 0)
    try:
        scans = []
        for i in range(6):
            finger = "同一根手指" if i < 4 else "另一根手指"
            sample = capture.sample(device, f"第 {i + 1}/6 次，请按住{finger}。")
            result = features(sample)
            scans.append(result)
            print(f"检测到 {len(result[0])} 个 SIFT 特征点。", flush=True)
        for i in range(1, 6):
            matches, inliers = compare(scans[0], scans[i])
            label = "同指" if i < 4 else "异指"
            print(f"{label}比较 {i}：候选对应点 {matches}，几何一致点 {inliers}。", flush=True)
        print("这些分数用于研究，不能作为登录认证的判断。")
    finally:
        usb.util.dispose_resources(device)


if __name__ == "__main__":
    main()
