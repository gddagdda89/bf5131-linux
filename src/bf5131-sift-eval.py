#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later
"""BF5131 SIFT 评估工具。

capture  采集原始帧，计算质量指标并按门控保存到数据集目录。
evaluate 离线比较数据集中全部样本，输出配对明细（CSV）与分数汇总。

原始帧只在本地数据集目录中保存，采集和评估都应以普通用户运行。
"""
import argparse
import csv
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import sys
from collections import namedtuple
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 64, 72
FRAME_SIZE = WIDTH * HEIGHT * 3 // 2
SAMPLE_GAP = 4
DIRECTION = namedtuple("Direction", "candidates inliers ratio coverage angle scale")
EMPTY = DIRECTION(0, 0, 0.0, 0.0, None, None)
FIELDS = (
    "sample_a", "sample_b", "finger_a", "finger_b", "session_a", "session_b",
    "same_session", "label", "kp_a", "kp_b",
    "cand_ab", "inl_ab", "ratio_ab", "cov_ab", "angle_ab", "scale_ab",
    "cand_ba", "inl_ba", "ratio_ba", "cov_ba", "angle_ba", "scale_ba",
    "score_best", "score_min",
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_private(path, data):
    """以 0600 权限原子写入文件。"""
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    os.replace(temporary, path)


def write_json(path, value):
    write_private(path, json.dumps(value, ensure_ascii=False, indent=2,
                                   sort_keys=True).encode("utf-8"))


def unpack(packed):
    """按 12-bit 打包格式解包，并还原每个 8 字节行的 bank 排列。"""
    data = np.frombuffer(packed, dtype=np.uint8).astype(np.int32).reshape(-1, 3)
    pixels = np.empty(WIDTH * HEIGHT, dtype=np.int32)
    pixels[0::2] = (data[:, 0] << 4) | (data[:, 1] >> 4)
    pixels[1::2] = ((data[:, 1] & 0x0F) << 8) | data[:, 2]
    return pixels.reshape(HEIGHT, 8, 8).transpose(0, 2, 1).reshape(HEIGHT, WIDTH)


def correct(scan, background):
    """与 libfprint 驱动 make_image 的像素顺序和顶行修复保持一致。"""
    corrected = (unpack(background) - unpack(scan)).astype(np.int32)
    corrected[0, 0] = corrected[1, 0]
    for x in range(8, WIDTH, 8):
        corrected[0, x] = (corrected[0, x - 1] + corrected[1, x]) // 2
    for x in range(1, WIDTH, 8):
        corrected[0, x] = (corrected[0, x + 1] + corrected[1, x]) // 2
    return corrected


def preprocess(scan, background, mode):
    """返回 8-bit 图像和质量指标；driver 模式复现 C 驱动，experiment 模式复现已有的实验脚本。"""
    if mode == "driver":
        corrected = correct(scan, background)
        low, high = int(corrected.min()), int(corrected.max())
        if high <= low:
            return None, None
        image = ((corrected - low) * 255 // (high - low)).astype(np.uint8)
        info = {"raw_min": low, "raw_max": high}
    else:
        image = unpack(background).astype(np.float32) - unpack(scan).astype(np.float32)
        low, high = np.percentile(image, [2, 98])
        if high <= low:
            return None, None
        image = np.clip((image - low) * 255 / (high - low), 0, 255).astype(np.uint8)
        info = {"raw_min": float(low), "raw_max": float(high)}

    info.update({
        "contrast": float(np.percentile(image, 95) - np.percentile(image, 5)),
        "gradient": float(np.mean(np.abs(cv2.Laplacian(image, cv2.CV_32F)))),
        "saturated": float(np.mean((image == 0) | (image == 255))),
    })
    return image, info


def features(image, scale, sift_contrast):
    scaled = image if scale == 1.0 else cv2.resize(
        image, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    keypoints, descriptors = cv2.SIFT_create(
        contrastThreshold=sift_contrast).detectAndCompute(scaled, None)
    points = np.float32([point.pt for point in keypoints]) if keypoints \
        else np.empty((0, 2), np.float32)
    return {
        "points": points,
        "descriptors": descriptors,
        "keypoints": len(keypoints),
        "area": scaled.shape[0] * scaled.shape[1],
    }


def match_direction(source, target, ratio, ransac_threshold):
    """单向匹配：ratio test 后用相似变换 RANSAC 统计内点和覆盖范围。"""
    if source["descriptors"] is None or target["descriptors"] is None:
        return EMPTY
    if len(source["descriptors"]) < 2 or len(target["descriptors"]) < 2:
        return EMPTY

    pairs = cv2.BFMatcher().knnMatch(
        source["descriptors"], target["descriptors"], k=2)
    good = [pair[0] for pair in pairs
            if len(pair) == 2 and pair[0].distance < ratio * pair[1].distance]
    if len(good) < 3:
        return DIRECTION(len(good), 0, 0.0, 0.0, None, None)

    source_points = source["points"][[match.queryIdx for match in good]]
    target_points = target["points"][[match.trainIdx for match in good]]
    matrix, mask = cv2.estimateAffinePartial2D(
        source_points, target_points, method=cv2.RANSAC,
        ransacReprojThreshold=ransac_threshold, maxIters=2000, confidence=0.99)
    if matrix is None or mask is None:
        return DIRECTION(len(good), 0, 0.0, 0.0, None, None)

    inlier_mask = mask.ravel().astype(bool)
    inliers = int(inlier_mask.sum())
    coverage = 0.0
    if inliers >= 3:
        hull = cv2.convexHull(source_points[inlier_mask])
        coverage = float(cv2.contourArea(hull)) / source["area"]
    angle = float(math.degrees(math.atan2(matrix[1, 0], matrix[0, 0])))
    scale = float(math.hypot(matrix[0, 0], matrix[1, 0]))
    return DIRECTION(len(good), inliers, inliers / len(good), coverage, angle, scale)


def compare(source, target, ratio, ransac_threshold):
    forward = match_direction(source["feature"], target["feature"],
                              ratio, ransac_threshold)
    backward = match_direction(target["feature"], source["feature"],
                               ratio, ransac_threshold)
    record = {
        "sample_a": source["id"], "sample_b": target["id"],
        "finger_a": source["finger"], "finger_b": target["finger"],
        "session_a": source["session"], "session_b": target["session"],
        "same_session": source["session"] == target["session"],
        "label": "genuine" if source["finger"] == target["finger"] else "impostor",
        "kp_a": source["feature"]["keypoints"],
        "kp_b": target["feature"]["keypoints"],
        "cand_ab": forward.candidates, "inl_ab": forward.inliers,
        "ratio_ab": forward.ratio, "cov_ab": forward.coverage,
        "angle_ab": forward.angle, "scale_ab": forward.scale,
        "cand_ba": backward.candidates, "inl_ba": backward.inliers,
        "ratio_ba": backward.ratio, "cov_ba": backward.coverage,
        "angle_ba": backward.angle, "scale_ba": backward.scale,
    }
    record["score_best"] = max(record["inl_ab"], record["inl_ba"])
    record["score_min"] = min(record["inl_ab"], record["inl_ba"])
    return record


def sample_id(finger, session, index):
    return f"finger-{finger}/session-{session}/{index:03d}"


def next_index(session_dir):
    indexes = [int(path.name) for path in session_dir.iterdir()
               if path.is_dir() and re.fullmatch(r"\d{3,4}", path.name)]
    return max(indexes, default=0) + 1


def existing_hashes(session_dir):
    hashes = {}
    for path in session_dir.glob("*/meta.json"):
        meta = json.loads(path.read_text(encoding="utf-8"))
        hashes[meta["scan"]["sha256"]] = path.parent.name
    return hashes


def load_capture():
    spec = importlib.util.spec_from_file_location(
        "bf5131_capture", Path(__file__).with_name("bf5131-vendor-test.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capture(args):
    import usb.core
    import usb.util

    dataset = Path(args.dataset).resolve()
    dataset.mkdir(parents=True, exist_ok=True, mode=0o700)
    session = args.session or datetime.now().strftime("%Y%m%dT%H%M%S")
    session_dir = dataset / f"finger-{args.finger}" / f"session-{session}"
    session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(session_dir.parent, 0o700)
    os.chmod(session_dir, 0o700)

    start = next_index(session_dir)
    seen = existing_hashes(session_dir)
    module = load_capture()

    device = usb.core.find(idVendor=0x2F50, idProduct=0x0101)
    if device is None:
        raise RuntimeError("未找到 BF5131 指纹仪")
    try:
        usb.util.claim_interface(device, 0)
    except usb.core.USBError as error:
        raise RuntimeError(
            f"无法访问指纹仪：{error}。若为权限问题，请参考 README 的 setfacl 命令。") from error

    print(f"数据集：{dataset}", flush=True)
    print(f"手指 {args.finger}，场次 {session}，计划采集 {args.count} 次。", flush=True)

    accepted = 0
    attempts = 0
    try:
        while accepted < args.count:
            attempts += 1
            if attempts > args.count + args.retries:
                raise RuntimeError(
                    f"质量门控失败次数超过上限（重试 {args.retries} 次），停止采集")

            prompt = f"第 {accepted + 1}/{args.count} 次：请按住手指（{args.finger}）。"
            try:
                raw = module.sample(device, prompt)
            except RuntimeError as error:
                print(f"采集失败：{error}，请重试。", file=sys.stderr, flush=True)
                continue
            if len(raw) != FRAME_SIZE + SAMPLE_GAP + FRAME_SIZE:
                print("采集数据长度异常，请重试。", file=sys.stderr, flush=True)
                continue

            scan = raw[:FRAME_SIZE]
            background = raw[FRAME_SIZE + SAMPLE_GAP:]
            image, info = preprocess(scan, background, args.preprocess)
            if image is None:
                print("背景与按压帧没有差异（可能没有接触），请重试。",
                      file=sys.stderr, flush=True)
                continue

            feature = features(image, args.scale, args.sift_contrast)
            quality = dict(info, keypoints=feature["keypoints"])
            print(f"质量：关键点 {quality['keypoints']}，对比度 {quality['contrast']:.1f}，"
                  f"梯度 {quality['gradient']:.1f}，饱和 {quality['saturated']:.1%}",
                  flush=True)

            if not args.no_gate and (
                    quality["keypoints"] < args.min_keypoints or
                    quality["contrast"] < args.min_contrast):
                print(f"未保存：关键点需 >= {args.min_keypoints} 且对比度需 >= "
                      f"{args.min_contrast:.1f}，请调整按压力度/位置后重试。",
                      file=sys.stderr, flush=True)
                continue

            scan_hash = digest(scan)
            if scan_hash in seen:
                print(f"与本次会话的 {seen[scan_hash]} 相同，设备可能返回了旧帧，请重试。",
                      file=sys.stderr, flush=True)
                continue

            index = start + accepted
            sample_dir = session_dir / f"{index:03d}"
            sample_dir.mkdir(mode=0o700)
            write_private(sample_dir / "scan.raw", scan)
            write_private(sample_dir / "background.raw", background)
            write_json(sample_dir / "meta.json", {
                "schema": 1,
                "finger": args.finger,
                "session": session,
                "index": index,
                "captured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "device": "2f50:0101",
                "note": args.note,
                "pressure": args.pressure,
                "moisture": args.moisture,
                "quality": quality,
                "preprocess": {
                    "mode": args.preprocess,
                    "scale": args.scale,
                    "sift_contrast": args.sift_contrast,
                },
                "scan": {"file": "scan.raw", "bytes": len(scan), "sha256": scan_hash},
                "background": {
                    "file": "background.raw",
                    "bytes": len(background),
                    "sha256": digest(background),
                },
            })
            seen[scan_hash] = f"{index:03d}"
            accepted += 1
            print(f"已保存 {sample_id(args.finger, session, index)}（{accepted}/{args.count}）。",
                  flush=True)
    finally:
        usb.util.dispose_resources(device)

    script = Path(__file__).resolve()
    try:
        script = script.relative_to(ROOT)
    except ValueError:
        pass
    print(f"完成。用下面的命令评估：\n  .venv/bin/python {script} "
          f"evaluate --dataset {dataset}", flush=True)


def load_samples(dataset, args):
    samples = []
    for meta_path in sorted(dataset.rglob("meta.json")):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        base = meta_path.parent
        scan = (base / meta["scan"]["file"]).read_bytes()
        background = (base / meta["background"]["file"]).read_bytes()
        if len(scan) != FRAME_SIZE or len(background) != FRAME_SIZE:
            raise RuntimeError(f"{base} 的帧长度异常")
        if digest(scan) != meta["scan"]["sha256"] or \
                digest(background) != meta["background"]["sha256"]:
            raise RuntimeError(f"{base} 的帧校验失败")

        image, _ = preprocess(scan, background, args.preprocess)
        if image is None:
            print(f"跳过 {base}：背景与按压帧没有差异。", file=sys.stderr)
            continue
        samples.append({
            "id": sample_id(meta["finger"], meta["session"], meta["index"]),
            "finger": meta["finger"],
            "session": meta["session"],
            "index": meta["index"],
            "meta": meta,
            "hash": meta["scan"]["sha256"],
            "feature": features(image, args.scale, args.sift_contrast),
        })
    samples.sort(key=lambda sample: (sample["finger"], sample["session"], sample["index"]))
    return samples


def score_of(record, mode):
    return record["score_best"] if mode == "best" else record["score_min"]


def stats_line(label, values):
    if not values:
        return f"{label}: n=0"
    values = np.asarray(values, dtype=float)
    q = np.percentile(values, [0, 5, 50, 95, 100])
    return (f"{label}: n={values.size} min={q[0]:.2f} p5={q[1]:.2f} "
            f"中位数={q[2]:.2f} p95={q[3]:.2f} max={q[4]:.2f}")


def eer_point(genuine, impostor):
    if not len(genuine) or not len(impostor):
        return None
    genuine = np.asarray(genuine, dtype=float)
    impostor = np.asarray(impostor, dtype=float)
    best = None
    for threshold in np.unique(np.concatenate([genuine, impostor])):
        fmr = float(np.mean(impostor >= threshold))
        fnmr = float(np.mean(genuine < threshold))
        gap = abs(fmr - fnmr)
        if best is None or gap < best["gap"]:
            best = {"threshold": threshold, "fmr": fmr, "fnmr": fnmr, "gap": gap}
    return (best["fmr"] + best["fnmr"]) / 2, best


def bootstrap_eer(genuine, impostor, rounds, seed):
    if len(genuine) < 2 or len(impostor) < 2:
        return None
    random = np.random.default_rng(seed)
    values = []
    for _ in range(rounds):
        sample_genuine = random.choice(genuine, len(genuine), replace=True)
        sample_impostor = random.choice(impostor, len(impostor), replace=True)
        values.append(eer_point(sample_genuine, sample_impostor)[0])
    return tuple(np.percentile(values, [2.5, 97.5]))


def threshold_rows(genuine, impostor, limit=20):
    thresholds = sorted(set(np.asarray(genuine).tolist()) |
                        set(np.asarray(impostor).tolist()), reverse=True)
    if len(thresholds) > limit:
        indexes = np.linspace(0, len(thresholds) - 1, limit).astype(int)
        thresholds = [thresholds[index] for index in sorted(set(indexes))]
    rows = []
    for threshold in thresholds:
        false_accept = int(np.sum(np.asarray(impostor) >= threshold))
        false_reject = int(np.sum(np.asarray(genuine) < threshold))
        rows.append((threshold, false_accept, false_reject))
    return rows


def describe_pair(record, mode):
    score = score_of(record, mode)
    return (f"{record['sample_a']} ↔ {record['sample_b']}  分数={score}  "
            f"候选={record['cand_ab']}/{record['cand_ba']}  "
            f"内点={record['inl_ab']}/{record['inl_ba']}  "
            f"覆盖={record['cov_ab']:.2f}/{record['cov_ba']:.2f}")


def evaluate(args):
    dataset = Path(args.dataset).resolve()
    if not dataset.is_dir():
        raise RuntimeError(f"数据集不存在：{dataset}")
    samples = load_samples(dataset, args)
    if len(samples) < 2:
        raise RuntimeError("数据集中至少需要两个样本")

    records = []
    total = len(samples) * (len(samples) - 1) // 2
    done = 0
    for i in range(len(samples)):
        for j in range(i + 1, len(samples)):
            records.append(compare(samples[i], samples[j], args.ratio, args.ransac))
            done += 1
            if done % 2000 == 0:
                print(f"\r已比较 {done}/{total} 对", end="", flush=True)
    if total >= 2000:
        print(f"\r已比较 {done}/{total} 对", flush=True)

    by_hash = {}
    for sample in samples:
        by_hash.setdefault(sample["hash"], []).append(sample["id"])
    duplicates = [ids for ids in by_hash.values() if len(ids) > 1]
    genuine = [record for record in records if record["label"] == "genuine"]
    impostor = [record for record in records if record["label"] == "impostor"]
    same_session = [record for record in genuine if record["same_session"]]
    cross_session = [record for record in genuine if not record["same_session"]]

    genuine_scores = [score_of(record, args.score) for record in genuine]
    impostor_scores = [score_of(record, args.score) for record in impostor]
    cross_scores = [score_of(record, args.score) for record in cross_session]

    output = ROOT / "data" / "reports" / (
        f"{dataset.name}-{datetime.now().strftime('%Y%m%dT%H%M%S')}")
    if args.out:
        output = Path(args.out).resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)

    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    for record in records:
        writer.writerow({
            key: ("" if record[key] is None else
                  f"{record[key]:.4f}" if isinstance(record[key], float) else record[key])
            for key in FIELDS
        })
    write_private(output / "pairs.csv", buffer.getvalue().encode("utf-8"))

    lines = [
        "BF5131 SIFT 评估",
        f"数据集: {dataset}",
        f"参数: preprocess={args.preprocess} scale={args.scale} "
        f"ratio={args.ratio} ransac={args.ransac} score={args.score}",
        f"样本: {len(samples)}（手指 {len({s['finger'] for s in samples})}，"
        f"场次 {len({(s['finger'], s['session']) for s in samples})}）",
        f"配对: genuine {len(genuine)}（同场次 {len(same_session)} / "
        f"跨场次 {len(cross_session)}），impostor {len(impostor)}",
        f"重复扫描帧: {len(duplicates)} 组",
    ]
    for ids in duplicates[:5]:
        lines.append("  " + ", ".join(ids))
    lines.extend([
        "",
        "分数分布（接受条件 score >= 阈值）",
        stats_line(f"genuine/{args.score}", genuine_scores),
        stats_line("genuine/跨场次", cross_scores),
        stats_line("impostor", impostor_scores),
        "",
        "诊断量（每对取两个方向中较大的一个）",
        stats_line("候选匹配数/genuine",
                   [max(r["cand_ab"], r["cand_ba"]) for r in genuine]),
        stats_line("候选匹配数/impostor",
                   [max(r["cand_ab"], r["cand_ba"]) for r in impostor]),
        stats_line("内点比例/genuine",
                   [max(r["ratio_ab"], r["ratio_ba"]) for r in genuine]),
        stats_line("内点比例/impostor",
                   [max(r["ratio_ab"], r["ratio_ba"]) for r in impostor]),
        stats_line("内点覆盖率/genuine",
                   [max(r["cov_ab"], r["cov_ba"]) for r in genuine]),
        stats_line("内点覆盖率/impostor",
                   [max(r["cov_ab"], r["cov_ba"]) for r in impostor]),
        "",
    ])

    if genuine_scores and impostor_scores:
        result = eer_point(genuine_scores, impostor_scores)
        value, point = result
        lines.append(f"近似 EER: {value:.4f}（阈值 {point['threshold']:.0f}，"
                     f"FMR={point['fmr']:.4f}，FNMR={point['fnmr']:.4f}）")
        interval = bootstrap_eer(genuine_scores, impostor_scores,
                                 args.bootstrap, args.seed) if args.bootstrap > 0 else None
        if interval:
            lines.append(f"EER bootstrap 95% 区间: {interval[0]:.4f} – {interval[1]:.4f}"
                         f"（{args.bootstrap} 次重采样）")
        lines.append("")
        lines.append("阈值扫描（样本较少时仅为诊断用）")
        lines.append(f"{'阈值':>6}  {'FAR (FP/impostor)':>20}  {'FRR (FN/genuine)':>18}")
        for threshold, false_accept, false_reject in threshold_rows(
                genuine_scores, impostor_scores):
            lines.append(
                f"{threshold:>6.0f}  {false_accept:>8}/{len(impostor):<10}  "
                f"{false_reject:>8}/{len(genuine):<8}")
        lines.append("")
        lines.append("操作点")
        high = max(impostor_scores)
        low = min(genuine_scores)
        lines.append(f"阈值 {high + 1:.0f}（高于最强异指）: "
                     f"FAR=0/{len(impostor)}，"
                     f"FRR={sum(value < high + 1 for value in genuine_scores)}/{len(genuine)}")
        lines.append(f"阈值 {low:.0f}（不高于最弱同指）: "
                     f"FMR={sum(value >= low for value in impostor_scores)}/{len(impostor)}，"
                     f"FRR=0/{len(genuine)}")
        lines.append("")

        if high >= low:
            lines.append("警告：同指与异指分数重叠，当前规则无法在零误拒下拒绝所有异指。")
        if len(genuine) < 30 or len(impostor) < 100:
            lines.append("警告：同指对或异指对数量太少，FAR/FRR 与 EER 只能作为趋势参考。")
        weak = sum(1 for record in genuine
                   if max(record["cand_ab"], record["cand_ba"]) < 5)
        if weak:
            lines.append(f"提示：{weak}/{len(genuine)} 个同指对的候选匹配少于 5，"
                         "问题可能出在描述子匹配而不是几何验证。")
        if duplicates:
            lines.append(f"警告：发现 {len(duplicates)} 组重复扫描帧，"
                         "会重复计入配对统计。")
        lines.append("")
        lines.append("最弱同指对")
        for record in sorted(genuine, key=lambda item: (
                score_of(item, args.score), item["cand_ab"] + item["cand_ba"]))[:5]:
            lines.append("  " + describe_pair(record, args.score))
        lines.append("")
        lines.append("最强异指对")
        for record in sorted(impostor, key=lambda item: -score_of(item, args.score))[:5]:
            lines.append("  " + describe_pair(record, args.score))
    else:
        lines.append("样本不足，无法计算同指/异指分布。")

    write_private(output / "summary.txt",
                  "\n".join(lines).encode("utf-8") + b"\n")
    print(f"已写入 {output / 'pairs.csv'}")
    print(f"已写入 {output / 'summary.txt'}")
    print("\n".join(lines[:12]))


def add_preprocess_arguments(parser):
    parser.add_argument("--dataset", type=Path, default=ROOT / "data" / "sift",
                        help="数据集目录（默认 data/sift）")
    parser.add_argument("--preprocess", choices=("driver", "experiment"),
                        default="driver",
                        help="driver 复现 libfprint 驱动，experiment 复现旧实验脚本")
    parser.add_argument("--scale", type=float, default=2.0,
                        help="送入 SIFT 前的放大倍数（默认 2.0）")
    parser.add_argument("--sift-contrast", type=float, default=0.01,
                        help="SIFT 对比度阈值（默认 0.01）")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        description="采集 BF5131 原始帧并离线评估 SIFT 匹配分数。")
    commands = parser.add_subparsers(dest="command", required=True)

    capture_parser = commands.add_parser("capture", help="采集样本并保存到数据集")
    add_preprocess_arguments(capture_parser)
    capture_parser.add_argument("--finger", required=True,
                                help="手指标识，例如 1 或 left-index")
    capture_parser.add_argument("--session",
                                help="场次标识（默认当前时间，如 20261130T221500）")
    capture_parser.add_argument("--count", type=int, default=10,
                                help="要保存的样本数（默认 10）")
    capture_parser.add_argument("--retries", type=int, default=20,
                                help="质量门控失败后的额外重试次数（默认 20）")
    capture_parser.add_argument("--min-keypoints", type=int, default=8,
                                help="保存所需的最少 SIFT 关键点数（默认 8）")
    capture_parser.add_argument("--min-contrast", type=float, default=25.0,
                                help="保存所需的最少对比度（默认 25）")
    capture_parser.add_argument("--no-gate", action="store_true",
                                help="不启用质量门控，全部保存")
    capture_parser.add_argument("--pressure", default="unknown",
                                choices=("unknown", "light", "normal", "firm"),
                                help="本次采集的主观按压力度")
    capture_parser.add_argument("--moisture", default="unknown",
                                choices=("unknown", "dry", "normal", "wet"),
                                help="本次采集的主观手指干湿")
    capture_parser.add_argument("--note", default="", help="备注")

    evaluate_parser = commands.add_parser("evaluate", help="离线比较数据集中的全部样本")
    add_preprocess_arguments(evaluate_parser)
    evaluate_parser.add_argument("--ratio", type=float, default=0.75,
                                 help="Lowe ratio test 阈值（默认 0.75）")
    evaluate_parser.add_argument("--ransac", type=float, default=4.0,
                                 help="RANSAC 重投影阈值（放大后像素，默认 4.0）")
    evaluate_parser.add_argument("--score", choices=("best", "min"), default="best",
                                 help="配对分数取两个方向的最大值或最小值")
    evaluate_parser.add_argument("--out", type=Path,
                                 help="输出目录（默认 data/reports/<数据集>-<时间>）")
    evaluate_parser.add_argument("--bootstrap", type=int, default=2000,
                                 help="EER bootstrap 重采样次数，0 表示关闭（默认 2000）")
    evaluate_parser.add_argument("--seed", type=int, default=0,
                                 help="bootstrap 随机种子（默认 0）")

    args = parser.parse_args()
    if args.command == "capture":
        capture(args)
    else:
        evaluate(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyboardInterrupt) as error:
        if str(error):
            print(f"已中止：{error}", file=sys.stderr)
        sys.exit(1)
