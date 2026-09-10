import os
import json

import cv2
import numpy as np
import argparse
import rasterio

"""
将一张 NDVI 伪彩图中的高植被区域（红/绿色系）调整为低植被或中等植被的颜色（黄/蓝/棕色系），从而模拟出“植被指数变差”的效果。
由于没有原始 NDVI 数值，我们只能对颜色本身进行变换。一个简单有效的方法是：在 HSV 空间中做色相偏移，同时适度降低饱和度，让图像看起来更“干枯”。

核心思路是用掩膜分别定位绿色和红色区域，各自做不同的退化处理：
绿色区域（H: 35–85）：色相向黄色（约 15-35）偏移 + 降低饱和度
红色区域（H: 0–10 和 160–180）：主要降低饱和度，让红色变淡、变灰，模拟植被活力下降

常用参数组合
场景	命令	效果
默认（推荐）	不额外加参数	绿色变黄绿 + 红色明显变淡
红色更淡	--red_sat 0.3	红色几乎变成灰粉，接近裸土色调
红色也偏黄	--red_hue_shift -10 --red_sat 0.5	红色先向橙色偏再降饱和，整体更暖更枯
绿色大幅退化	--green_hue_shift -50 --green_sat 0.5	绿色直接变成黄褐/蓝色调
轻度退化	--green_sat 0.85 --red_sat 0.7	微调，保持一定植被感

效果说明
原始颜色	处理后
鲜绿色（高 NDVI）	→ 黄绿色或黄色，饱和度降低
深绿色（中高 NDVI）	→ 黄褐色，显干枯
鲜红色（极高 NDVI）	→ 淡粉/淡橙，饱和度大幅降低
黄色、蓝色、黑色（低 NDVI）	保持不变
核心逻辑是：只动高植被的颜色（绿+红），低值区的黄/蓝/黑原封不动，这样退化后的图像在空间分布上仍然合理——原本植被好的地方变差了，原本就差的地方维持原样。
"""

def degrade_ndvi_colors(image_path, 
                        output_path,
                        green_hue_shift=-30, 
                        green_sat_scale=0.7,
                        red_sat_scale=0.5, 
                        red_hue_shift=0):
    """
    将 NDVI 伪彩图中的绿色和红色高植被区域进行退化：
    - 绿色：色相向黄色偏移 + 降低饱和度
    - 红色：降低饱和度（变淡）+ 可选色相偏移

    参数:
        image_path       : 输入 RGBA TIFF 路径
        output_path      : 输出 RGBA TIFF 路径
        green_hue_shift  : 绿色区域色相偏移量（OpenCV H 范围 0-179）
        green_sat_scale  : 绿色区域饱和度缩放因子，<1 降低饱和度
        red_sat_scale    : 红色区域饱和度缩放因子，<1 使红色变淡
        red_hue_shift    : 红色区域色相偏移量（0 表示只降饱和，不改色相）
    """
    # # 读取图像（保留 Alpha 通道）
    # img = cv2.imread(image_path, cv2.IMREAD_UNCHANGED)
    # if img is None:
    #     raise FileNotFoundError(f"无法读取图像: {image_path}")

    # # 分离通道
    # if img.shape[2] == 4:
    #     bgr = img[:, :, :3]
    #     alpha = img[:, :, 3]
    # else:
    #     bgr = img
    #     alpha = None

    # ================================================
    # 1. 用 rasterio 读取，保留 profile
    # ================================================
    with rasterio.open(image_path) as src:
        profile = src.profile.copy()
        count = src.count  # 波段数
        height = src.height
        width = src.width

        if count == 4:
            # RGBA: 波段 1=R, 2=G, 3=B, 4=Alpha
            # 读取 BGR 顺序给 OpenCV
            bgr = src.read([3, 2, 1])                # shape: (3, H, W)
            bgr = np.transpose(bgr, (1, 2, 0))       # shape: (H, W, 3)
            alpha = src.read(4)                      # shape: (H, W)
        elif count == 3:
            bgr = src.read([3, 2, 1])
            bgr = np.transpose(bgr, (1, 2, 0))
            alpha = None
        else:
            raise ValueError(f"不支持的波段数: {count}，需要 3 或 4 波段")

    # ================================================
    # 2. 转换为 HSV（float32 便于计算）
    # ================================================
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

    # ---- ⚠️ 关键：在修改色相之前，用原始色相定义掩膜
    # 绿色掩膜：H 在 35~85 之间
    green_mask = (h >= 35) & (h <= 85)

    # 红色掩膜：H 在 0~10 或 160~180
    red_mask = (h <= 10) | (h >= 160)

    # 绿色区域：色相偏移 + 降饱和 ----
    h[green_mask] = (h[green_mask] + green_hue_shift) % 180
    s[green_mask] = np.clip(s[green_mask] * green_sat_scale, 0, 255)

    # 红色区域：降饱和（变淡）+ 可选色相偏移
    if red_hue_shift != 0:
        h[red_mask] = (h[red_mask] + red_hue_shift) % 180
    s[red_mask] = np.clip(s[red_mask] * red_sat_scale, 0, 255)

    # 合并回 HSV 并转 BGR
    hsv = np.stack([h, s, v], axis=2).astype(np.uint8)
    result_bgr = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)  # shape: (H, W, 3)

    # # 合并 Alpha 通道
    # if alpha is not None:
    #     result = cv2.merge([result_bgr, alpha])
    # else:
    #     result = result_bgr

    # # 保存
    # cv2.imwrite(output_path, result)
    # print(f"处理完成，保存至: {output_path}")
    # print(f"  绿色区域: hue_shift={green_hue_shift}, sat_scale={green_sat_scale}")
    # print(f"  红色区域: hue_shift={red_hue_shift}, sat_scale={red_sat_scale}")

    # ================================================
    # 3. 转回 rasterio 格式并写入
    # ================================================
    # 转回 (bands, H, W) 格式
    result_bgr = np.transpose(result_bgr, (2, 0, 1))  # (3, H, W)

    # 更新 profile（确保数据类型正确）
    profile.update(
        dtype='uint8',
        count=count,
        compress='lzw',          # 可选：压缩
        predictor=2,             # 可选：对整数类型水平差分压缩
    )

    with rasterio.open(output_path, 'w', **profile) as dst:
        # 写入 BGR → 对应波段 1=R, 2=G, 3=B
        dst.write(result_bgr[2], 1)  # Red    ← result_bgr[2] 是 R 通道
        dst.write(result_bgr[1], 2)  # Green  ← result_bgr[1] 是 G 通道
        dst.write(result_bgr[0], 3)  # Blue   ← result_bgr[0] 是 B 通道
        if alpha is not None:
            dst.write(alpha, 4)       # Alpha

    print(f"处理完成，保存至: {output_path}")
    print(f"  地理信息已保留（CRS、Transform、分辨率等）")
    print(f"  绿色区域: hue_shift={green_hue_shift}, sat_scale={green_sat_scale}")
    print(f"  红色区域: hue_shift={red_hue_shift}, sat_scale={red_sat_scale}")


def main():
    parser = argparse.ArgumentParser(description="NDVI 伪彩图植被退化（绿色→黄色 + 红色变淡）")
    parser.add_argument("input", help="输入 TIFF 文件路径")
    parser.add_argument("output", help="输出 TIFF 文件路径")
    parser.add_argument("--green_hue_shift", type=int, default=-30,
                        help="绿色色相偏移，默认 -30（绿色→黄色）")
    parser.add_argument("--green_sat", type=float, default=0.7,
                        help="绿色饱和度缩放，默认 0.7")
    parser.add_argument("--red_sat", type=float, default=0.5,
                        help="红色饱和度缩放，默认 0.5（越小越淡）")
    parser.add_argument("--red_hue_shift", type=int, default=0,
                        help="红色色相偏移，默认 0（只降饱和不改色相）")
    args = parser.parse_args()

    degrade_ndvi_colors(
        args.input, args.output,
        green_hue_shift=args.green_hue_shift,
        green_sat_scale=args.green_sat,
        red_sat_scale=args.red_sat,
        red_hue_shift=args.red_hue_shift,
    )


if "__main__" == __name__:
    main()
