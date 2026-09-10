"""
根据 NDVI 伪彩图（RGBA TIFF）生成变量作业处方图（伪彩 TIFF）

原理：
  1. 从伪彩颜色反推近似 NDVI 等级
  2. 反转：高 NDVI → 低作业量，低 NDVI → 高作业量
  3. 聚类分区（K-Means 或分位数）
  4. 用处方图专用配色渲染
"""

"""
从 NDVI 伪彩图反推植被等级 → 反转逻辑生成作业处方 → 聚类分区 → 渲染处方伪彩图。

整体思路
NDVI 伪彩图（RGBA）
    ↓ ① 颜色反推
伪 NDVI 值（0~1 连续）
    ↓ ② 反转：低 NDVI → 高作业量
处方连续值
    ↓ ③ 聚类分区（K-Means / 分位数）
处方等级（Zone 0~N）
    ↓ ④ 处方配色渲染
处方伪彩图（RGBA TIFF）
核心逻辑：NDVI 高的地方植被已经很好，不需要多作业；NDVI 低的地方需要重点投入。分区后农机可以按 Zone 执行变量作业。

处方图配色含义
Zone	含义	配色	对应原 NDVI
Zone 0	背景/无数据	透明	—
Zone 1	低作业量	🟢 深绿	原高 NDVI（植被好，少施肥/少灌溉）
Zone 2	中低作业量	🟢 浅绿	原中高 NDVI
Zone 3	中等作业量	🟡 黄色	原中等 NDVI
Zone 4	中高作业量	🟠 橙色	原中低 NDVI
Zone 5	高作业量	🔴 红色	原低 NDVI（植被差，重点投入）
逻辑：NDVI 高 → 植被已健康 → 少投入；NDVI 低 → 需要改善 → 多投入。这是精准农业中最常见的处方逻辑。

两种分区方法对比
方法	特点	适用场景
K-Means	自适应聚类，边界更贴合数据分布	地块内部差异明显，需要精准分区
分位数 (quantile)	每区面积大致相等，简单可控	需要均衡各作业区面积，方便农机调度

效果示意
原 NDVI 伪彩图                      处方图
┌─────────────────┐              ┌─────────────────┐
│  🔴 红（高NDVI） │              │  🟢 绿（低作业量）│
│  🟢 绿（中高）   │     ──→      │  🟡 黄（中等）    │
│  🟡 黄（中低）   │              │  🟠 橙（中高）    │
│  🔵 蓝（低NDVI） │              │  🔴 红（高作业量）│
└─────────────────┘              └─────────────────┘
"""

import cv2
import numpy as np
import argparse
from sklearn.cluster import KMeans
from collections import Counter
import rasterio

# ============================================================
# 处方图配色方案（作业量从低到高）
# ============================================================
# Zone 0: 背景/无数据 — 透明
# Zone 1: 低作业量（原高 NDVI）— 深绿
# Zone 2: 中低作业量 — 浅绿/黄绿
# Zone 3: 中等作业量 — 黄色
# Zone 4: 中高作业量 — 橙色
# Zone 5: 高作业量（原低 NDVI）— 红色
PRESCRIPTION_COLORS_RGB = [
    (0, 0, 0),        # Zone 0: 背景/无数据 → 黑色/透明
    (34, 139, 34),    # Zone 1: 深绿（低作业量）
    (144, 238, 144),  # Zone 2: 浅绿
    (255, 255, 0),    # Zone 3: 黄色（中等）
    (255, 165, 0),    # Zone 4: 橙色
    (255, 0, 0),      # Zone 5: 红色（高作业量）
]


def pseudo_ndvi_from_hsv(hsv):
    """
    从 HSV 颜色空间反推伪 NDVI 值（0~1）。
    基于常见 NDVI 伪彩色带：蓝→黄→绿→红 对应 NDVI 低→高。

    参数:
        hsv: float32, shape (H, W, 3), 范围 H[0-179], S[0-255], V[0-255]
    返回:
        ndvi: float32, shape (H, W), 范围 0~1
    """
    h = hsv[:, :, 0]
    s = hsv[:, :, 1]
    v = hsv[:, :, 2]

    ndvi = np.zeros_like(h, dtype=np.float32)

    # 低饱和度/低亮度 → 背景或极低 NDVI
    low_sat_mask = s < 30
    low_val_mask = v < 30
    ndvi[low_sat_mask | low_val_mask] = 0.0

    # 有效颜色区域
    valid = (~low_sat_mask) & (~low_val_mask)

    # 色相分段映射到 NDVI
    # 蓝色 (H: 100-140) → 低 NDVI: 0.0-0.25
    blue_mask = valid & (h >= 100) & (h < 140)
    ndvi[blue_mask] = 0.0 + (h[blue_mask] - 100) / 40.0 * 0.25

    # 青色 (H: 80-100) → 中低 NDVI: 0.25-0.35
    cyan_mask = valid & (h >= 80) & (h < 100)
    ndvi[cyan_mask] = 0.25 + (h[cyan_mask] - 80) / 20.0 * 0.10

    # 黄绿 (H: 50-80) → 中等 NDVI: 0.35-0.55
    yellow_green_mask = valid & (h >= 50) & (h < 80)
    ndvi[yellow_green_mask] = 0.35 + (h[yellow_green_mask] - 50) / 30.0 * 0.20

    # 绿色 (H: 35-50) → 中高 NDVI: 0.55-0.75
    green_mask = valid & (h >= 35) & (h < 50)
    ndvi[green_mask] = 0.55 + (h[green_mask] - 35) / 15.0 * 0.20

    # 黄色/橙色 (H: 15-35) → 中高 NDVI: 0.60-0.80
    orange_mask = valid & (h >= 15) & (h < 35)
    ndvi[orange_mask] = 0.60 + (h[orange_mask] - 15) / 20.0 * 0.20

    # 红色 (H: 0-15 或 160-180) → 高 NDVI: 0.80-1.0
    red_mask1 = valid & (h >= 0) & (h < 15)
    red_mask2 = valid & (h >= 160) & (h <= 180)
    ndvi[red_mask1] = 0.80 + h[red_mask1] / 15.0 * 0.20
    ndvi[red_mask2] = 0.80 + (h[red_mask2] - 160) / 20.0 * 0.20

    # 未分类的像素，用饱和度+亮度估算
    unclassified = valid & (ndvi == 0.0)
    if np.any(unclassified):
        ndvi[unclassified] = np.clip(s[unclassified] / 255.0 * 0.5 + v[unclassified] / 255.0 * 0.3, 0, 1)

    return np.clip(ndvi, 0, 1)


def cluster_zones(values, mask, n_zones=5, method='kmeans'):
    """
    将连续值聚类为离散分区。

    参数:
        values: 连续值数组 (H, W)
        mask:   有效像素掩膜
        n_zones: 分区数量（不含背景 Zone 0）
        method: 'kmeans' 或 'quantile'
    返回:
        zones: 整数分区图 (H, W)，0 为背景，1~n_zones 为有效分区
    """
    zones = np.zeros_like(values, dtype=np.uint8)
    valid_vals = values[mask]

    if len(valid_vals) == 0:
        return zones

    if method == 'kmeans':
        # K-Means 聚类
        data = valid_vals.reshape(-1, 1)
        kmeans = KMeans(n_clusters=n_zones, random_state=42, n_init=10)
        labels = kmeans.fit_predict(data)
        # 按聚类中心排序，确保 Zone 编号与值的大小一致
        centers = kmeans.cluster_centers_.flatten()
        order = np.argsort(centers)
        remap = {old: new + 1 for new, old in enumerate(order)}
        labels = np.array([remap[l] for l in labels])
        zones[mask] = labels

    elif method == 'quantile':
        # 分位数分区
        percentiles = np.linspace(0, 100, n_zones + 1)[1:-1]
        thresholds = np.percentile(valid_vals, percentiles)
        for i, thresh in enumerate(thresholds):
            zones[mask & (values > thresh)] = i + 1
        # 确保最低值也有分区
        zones[mask & (zones == 0)] = 1

    return zones


def render_prescription(zones, alpha_mask, colors):
    """
    根据分区图渲染处方伪彩图。

    参数:
        zones:       整数分区图 (H, W)
        alpha_mask:  有效像素掩膜 (H, W)
        colors:      RGB 颜色列表，索引 0~N 对应 Zone 0~N
    返回:
        rgba: uint8 RGBA 图像 (H, W, 4)
    """
    h, w = zones.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)

    for zone_id, (r, g, b) in enumerate(colors):
        mask = zones == zone_id
        rgba[mask, 0] = b  # BGR → RGB
        rgba[mask, 1] = g
        rgba[mask, 2] = r
        rgba[mask, 3] = 255 if zone_id > 0 else 0  # Zone 0 透明

    # 有效区域设为不透明
    rgba[alpha_mask & (zones > 0), 3] = 255

    return rgba


def generate_prescription_map(
    image_path,
    output_path,
    n_zones=5,
    method='kmeans',
    custom_colors=None,
):
    """
    主函数：从 NDVI 伪彩图生成处方图。

    参数:
        image_path:    输入 NDVI 伪彩图路径（RGBA TIFF）
        output_path:   输出处方图路径
        n_zones:       分区数量（3~6 推荐）
        method:        聚类方法 'kmeans' 或 'quantile'
        custom_colors: 自定义配色列表 [(R,G,B), ...]，长度 = n_zones+1
    """
    # 1. 读取图像
    # img = cv2.imread(image_path, cv2.IMREAD_UNCHANGED)
    # if img is None:
    #     raise FileNotFoundError(f"无法读取图像: {image_path}")

    # if img.shape[2] == 4:
    #     bgr = img[:, :, :3]
    #     alpha = img[:, :, 3]
    #     alpha_mask = alpha > 0
    # else:
    #     bgr = img
    #     alpha_mask = np.ones(bgr.shape[:2], dtype=bool)

    # 保留 GeoTIFF 地理标签，可以用 rasterio 替代 cv2.imread
    with rasterio.open(image_path) as src:
        bgr = src.read([3, 2, 1])  # RGBA → BGR
        bgr = np.transpose(bgr, (1, 2, 0))
        alpha = src.read(4)
        alpha_mask = alpha > 0
        profile = src.profile

    # 2. 转换 HSV 并反推伪 NDVI
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    pseudo_ndvi = pseudo_ndvi_from_hsv(hsv)

    # 3. 反转：高 NDVI → 低作业量，低 NDVI → 高作业量
    prescription_values = 1.0 - pseudo_ndvi
    prescription_values[~alpha_mask] = 0

    # 4. 聚类分区
    colors = custom_colors if custom_colors else PRESCRIPTION_COLORS_RGB
    if len(colors) < n_zones + 1:
        # 自动扩展配色
        extra = n_zones + 1 - len(colors)
        for i in range(extra):
            t = (i + 1) / (extra + 1)
            colors.append((
                int(255 * t),
                int(165 + 90 * (1 - t)),
                int(255 * (1 - t)),
            ))

    zones = cluster_zones(prescription_values, alpha_mask, n_zones, method)

    # 5. 渲染处方图
    result = render_prescription(zones, alpha_mask, colors[:n_zones + 1])

    # 6. 保存
    # cv2.imwrite(output_path, result)

    # 保存时保留地理信息
    profile.update(dtype='uint8', count=4)
    with rasterio.open(output_path, 'w', **profile) as dst:
        dst.write(result[:, :, 2], 1)  # R
        dst.write(result[:, :, 1], 2)  # G
        dst.write(result[:, :, 0], 3)  # B
        dst.write(result[:, :, 3], 4)  # Alpha

    # 7. 统计信息
    total_valid = np.sum(alpha_mask)
    print(f"\n{'='*50}")
    print(f"处方图生成完成: {output_path}")
    print(f"分区方法: {method}, 分区数: {n_zones}")
    print(f"{'='*50}")
    print(f"{'Zone':<8} {'含义':<16} {'像素数':>10} {'占比':>10} {'配色':>10}")
    print(f"{'-'*50}")
    for zone_id in range(1, n_zones + 1):
        count = np.sum(zones == zone_id)
        pct = count / total_valid * 100 if total_valid > 0 else 0
        r, g, b = colors[zone_id]
        desc = ["", "低作业量", "中低作业量", "中等作业量", "中高作业量", "高作业量"][min(zone_id, 5)]
        print(f"Zone {zone_id:<3} {desc:<16} {count:>10} {pct:>9.1f}%   RGB({r},{g},{b})")
    print(f"{'='*50}\n")

    return zones, prescription_values


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="从 NDVI 伪彩图生成变量作业处方图",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 默认 5 区 K-Means
  python ndvi_to_prescription.py ndvi.tif prescription.tif

  # 3 区分位数
  python ndvi_to_prescription.py ndvi.tif prescription.tif --n_zones 3 --method quantile

  # 自定义配色（6区：背景+5个作业区）
  python ndvi_to_prescription.py ndvi.tif prescription.tif --n_zones 5
        """
    )
    parser.add_argument("input", help="输入 NDVI 伪彩图路径（RGBA TIFF）")
    parser.add_argument("output", help="输出处方图路径（RGBA TIFF）")
    parser.add_argument("--n_zones", type=int, default=5,
                        help="分区数量（默认 5，推荐 3~6）")
    parser.add_argument("--method", choices=['kmeans', 'quantile'], default='kmeans',
                        help="聚类方法: kmeans（自适应）或 quantile（面积均衡）")
    args = parser.parse_args()

    generate_prescription_map(args.input, args.output, args.n_zones, args.method)
