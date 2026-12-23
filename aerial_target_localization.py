import os
import sys
import re
import time
import argparse
from collections import defaultdict, OrderedDict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
import itertools

import cv2
import torch
import numpy as np
import open3d as o3d
from scipy.spatial.transform import Rotation
from pyproj import CRS, Transformer

# from boxmot import create_tracker, BotSort, BotSortConfig, ByteTrack, OcSort  
# from boxmot.trackers import TrackerSpec

from ultralytics import YOLO
from ultralytics.engine.results import Boxes
from ultralytics.utils import YAML, IterableSimpleNamespace
from ultralytics.utils.checks import check_yaml
from ultralytics.trackers.bot_sort import BOTSORT
from ultralytics.trackers.byte_tracker import BYTETracker

from utils.geo_util import *
from bake_osgbs import *
from bake_3dtiles import *


def parse_srt(srt_path):
    """
    解析 DJI SRT，返回 {frame: {'framecnt': int, 'timecode': str, 'datetime': str, 'info': {...}}}
    """
    with open(srt_path, 'r', encoding='utf-8') as f:
        content = f.read()

    blocks = re.split(r'\n\s*\n', content.strip())
    data = {}

    for i, block in enumerate(blocks):
        m = re.search(r'FrameCnt:\s*(\d+)', block)
        if not m:
            continue
        framecnt = int(m.group(1))

        dt_str = None
        tm = re.search(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+)', block)
        if tm:
            dt_str = tm.group(1)

        tc = re.search(r'(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})', block)
        timecode = f'{tc.group(1)} --> {tc.group(2)}' if tc else None

        info = {}
        for bracket in re.findall(r'\[([^\]]+)\]', block):
            for k, v in re.findall(r'(\w+):\s*([-+]?\d*\.?\d+)', bracket):
                try:
                    info[k] = float(v)
                except ValueError:
                    info[k] = v

        # data[framecnt] = {'framecnt': framecnt, 'timecode': timecode, 'datetime': dt_str, 'info': info}
        data[i] = {'framecnt': framecnt, 'timecode': timecode, 'datetime': dt_str, 'info': info}

    return data


# =========================================================
# 畸变校正
# =========================================================
def _distort_normalized(x, y, k1, k2, p1, p2, k3, k4=0.0, k5=0.0, k6=0.0):
    """由理想归一化坐标生成畸变后的归一化坐标（手写模型，用于迭代反解）"""
    r2 = x * x + y * y
    r4 = r2 * r2
    r6 = r4 * r2

    num = 1.0 + k1 * r2 + k2 * r4 + k3 * r6
    den = 1.0 + k4 * r2 + k5 * r4 + k6 * r6
    radial = num / den

    x_d = x * radial + 2.0 * p1 * x * y + p2 * (r2 + 2.0 * x * x)
    y_d = y * radial + p1 * (r2 + 2.0 * y * y) + 2.0 * p2 * x * y

    return x_d, y_d


def undistort_pixel_to_normalized(
        u, v, K, dist, use_opencv=True, max_iter=20, tol=1e-12
    ):
    """
    输入畸变像素 (u, v)，返回去畸变后归一化平面坐标 (x_n, y_n)。

    dist: 长度 4/5/8/12/14 的畸变系数
        - 4:  [k1, k2, p1, p2]
        - 5:  [k1, k2, p1, p2, k3]
        - 8:  [k1, k2, p1, p2, k3, k4, k5, k6]
    """
    K = np.asarray(K, dtype=float)
    dist = np.asarray(dist, dtype=float).ravel()

    fx, fy = K[0, 0], K[1, 1]
    cx, cy = K[0, 2], K[1, 2]

    if use_opencv:
        pts = np.array([[[float(u), float(v)]]], dtype=np.float64)
        # P=None -> 输出归一化坐标 (x, y)，即 z=1 平面
        und = cv2.undistortPoints(pts, K, dist, P=None)
        return und.reshape(2)

    # ---- 手写迭代反解 ----
    k1 = dist[0] if dist.size > 0 else 0.0
    k2 = dist[1] if dist.size > 1 else 0.0
    p1 = dist[2] if dist.size > 2 else 0.0
    p2 = dist[3] if dist.size > 3 else 0.0
    k3 = dist[4] if dist.size > 4 else 0.0
    k4 = dist[5] if dist.size > 5 else 0.0
    k5 = dist[6] if dist.size > 6 else 0.0
    k6 = dist[7] if dist.size > 7 else 0.0

    # 畸变后的归一化坐标
    x_d = (u - cx) / fx
    y_d = (v - cy) / fy

    # 初值：直接取畸变后坐标
    x, y = x_d, y_d
    for _ in range(max_iter):
        xp, yp = _distort_normalized(x, y, k1, k2, p1, p2, k3, k4, k5, k6)
        ex, ey = xp - x_d, yp - y_d
        if ex * ex + ey * ey < tol:
            break
        x -= ex
        y -= ey

    return np.array([x, y], dtype=float)


def pixel_to_camera_ray(u, v, K, dist=None):
    """
    像素 -> 相机坐标下的单位射线。
    相机坐标约定：x 右, y 下, z 前 (OpenCV)
    """
    if dist is None or np.allclose(dist, 0):
        Kinv = np.linalg.inv(np.asarray(K, dtype=float))
        p = Kinv @ np.array([u, v, 1.0], dtype=float)
    else:
        x_n, y_n = undistort_pixel_to_normalized(u, v, K, dist)
        p = np.array([x_n, y_n, 1.0], dtype=float)
    return p / np.linalg.norm(p)


def check_ray_parameters(X, C_list, d_list):
    """
    检查三角测量得到的 X 对每条射线的符合程度。

    对第 i 条射线（起点 C_i，单位方向 d_i）：
        t_i = (X - C_i) · d_i           # X 在射线上的投影参数（米）(N,)
        P_i = C_i + t_i * d_i           # 射线上离 X 最近的点 (N, 3)
        e_i = ||X - P_i||               # X 到射线的垂直距离（残差，米）(N,)

    所有 t_i > 0, 代表目标在相机平面前方，说明姿态定义正确。
    若 t_i <= 0, 说明目标在该相机后方，通常表示匹配错误或姿态/坐标定义有误。

    返回：
        ts: 每条射线的参数 t_i (N,) 
        rs: 每条射线的垂直残差 e_i (N,) 
    """
    # ts, rs = [], []

    # for i, (C, d) in enumerate(zip(C_list, d_list)):
    #     C = np.asarray(C, dtype=float).reshape(3)
    #     d = np.asarray(d, dtype=float).reshape(3)
    #     d = d / np.linalg.norm(d)
    #     assert abs(d @ r) < 1e-6, "残差与射线不垂直，说明公式/单位化有问题"

    #     t = float((X - C) @ d)           # 沿射线的投影
    #     P = C + t * d                    # 射线上离 X 最近的点
    #     e = float(np.linalg.norm(X - P)) # 垂直距离

    #     ts.append(t); rs.append(e)

    C_list = C_list.reshape(-1, 3)
    d_list = d_list.reshape(-1, 3)
    d_list /= np.linalg.norm(d_list, axis=1, keepdims=True)

    ts = np.sum((X - C_list) * d_list, axis=1)
    pts = C_list + ts.reshape(-1, 1) * d_list
    rs = np.linalg.norm(X - pts, axis=1)

    return ts, rs


def reproject_error(X, C, R, K, dist, uv):
    """
    计算重投影误差。

    X, C: 目标点，相机位置
    R, K, dist: 世界 -> 相机旋转矩阵，相机内参，畸变系数
    uv: 像素点
    """

    if (X == C).all():
        return np.nan

    X_cam = R @ (X - C)
    x, y, _ = X_cam / X_cam[2]
    x_d, y_d = _distort_normalized(x, y, *dist)
    u_hat, v_hat, _ = K @ [x_d, y_d, 1]
    u, v = uv
    e = np.hypot(u_hat - u, v_hat - v) 
    
    return e


def xyxy_to_xywh(xyxy):
    if isinstance(xyxy, torch.Tensor):
        xywh = torch.empty_like(xyxy)
    else:
        xyxy = np.asarray(xyxy)
        xywh = np.empty_like(xyxy)

    xywh[..., 0] = (xyxy[..., 0] + xyxy[..., 2]) / 2
    xywh[..., 1] = (xyxy[..., 1] + xyxy[..., 3]) / 2
    xywh[..., 2] = xyxy[..., 2] - xyxy[..., 0]
    xywh[..., 3] = xyxy[..., 3] - xyxy[..., 1]

    return xywh


def xywh_to_xyxy(xywh):
    if isinstance(xywh, torch.Tensor):
        xyxy = torch.empty_like(xywh)
    else:
        xywh = np.asarray(xywh)
        xyxy = np.empty_like(xywh)

    xyxy[..., 0] = xywh[..., 0] - xywh[..., 2] / 2
    xyxy[..., 1] = xywh[..., 1] - xywh[..., 3] / 2
    xyxy[..., 2] = xywh[..., 0] + xywh[..., 2] / 2
    xyxy[..., 3] = xywh[..., 1] + xywh[..., 3] / 2

    return xyxy


class UltraTracker:
    """
    kind = "botsort"     : ByteTrack + 相机运动补偿(GMC) [+ 可选 ReID]，航拍首选
    kind = "bytetrack"   : 纯运动关联，最快，不需要图像
    """

    def __init__(self, kind: str = "botsort", **overrides):
        yaml_name = f"{kind}.yaml"
        args = self._build_args(yaml_name, **overrides)
        cls = {"botsort": BOTSORT, "bytetrack": BYTETracker}[kind]
        self.kind = kind
        self.tracker = cls(args)

        # # boxmot 库
        # config = BotSortConfig(
        #     track_high_thresh=0.25,
        #     track_low_thresh=0.1,
        #     new_track_thresh=0.25,
        #     match_thresh=0.8,
        #     proximity_thresh=0.5,
        #     appearance_thresh=0.8,
        #     use_embeddings=False,
        #     second_match_thresh=0.8,
        #     unconfirmed_match_thresh=0.8,
        #     det_thresh=0.1,
        #     min_hits=1,
        # )
        # tracker = BotSort(config=config)

    def reset(self):
        self.tracker.reset()

    def update(self, xyxy, conf, cls, img=None, shape=None, empty_policy="update"):
        """
        xyxy  : (N,4) float, 像素坐标, xyxy 格式
        conf  : (N,)  float
        cls   : (N,)  int     类别 id
        img   : (H,W,3) BGR 当前帧 —— BoT-SORT 的 GMC 和 ReID 需要；BYTETracker 可传 None
        shape : (H,W)，当 img=None 时告诉 tracker 图像尺寸（IoU/尺寸归一化要用）
        empty_policy:
            "update" → 空检测也推进一帧（轨迹按 track_buffer 自然老化，推荐）
            "reset"  → 视作场景切换，清空所有轨迹
            "skip"   → 直接跳过该帧

        return: (M,8) ndarray -> [x1, y1, x2, y2, track_id, score, cls, det_idx]
                det_idx 为 -1 表示该轨迹本帧未匹配到检测（由缓存/预测给出）
        """
        xyxy = np.asarray(xyxy, dtype=np.float32).reshape(-1, 4)
        conf = np.asarray(conf, dtype=np.float32).reshape(-1)
        cls = np.asarray(cls, dtype=np.float32).reshape(-1)

        if img is not None:
            h, w = img.shape[:2]
        elif shape is not None:
            h, w = shape
        else:
            raise ValueError("需要 img 或 shape 以提供 orig_shape")

        if len(xyxy) == 0:
            if empty_policy == "reset":
                self.reset()
                return np.zeros((0, 8), dtype=np.float32)
            if empty_policy == "skip":
                return np.zeros((0, 8), dtype=np.float32)
            data = np.zeros((0, 6), dtype=np.float32)
        else:
            data = np.concatenate([xyxy, conf[:, None], cls[:, None]], axis=1)

        det = Boxes(data, orig_shape=(h, w))    # 关键：伪装成 ultralytics 原生检测结果
        tracks = self.tracker.update(det, img)  # 返回 (M,8) 或空数组

        # # boxmot 库
        # tracks = self.tracker.update(data, img)

        return np.asarray(tracks, dtype=np.float32).reshape(-1, 8)

    def _build_args(self, yaml_name: str = "botsort.yaml", **overrides):
        """读 ultralytics 自带的 tracker yaml，再用 overrides 覆盖参数。"""
        cfg = YAML.load(check_yaml(yaml_name))      # -> dict
        cfg.update(overrides)
        return IterableSimpleNamespace(**cfg)       # -> 支持属性访问的参数对象


_frame_id_gen = itertools.count()


@dataclass
class Pose:
    """位姿"""
    lat: float
    lon: float
    alt: float
    yaw: float
    pitch: float
    roll: float
    # id: int = field(default_factory=lambda: next(_frame_id_gen)) # 帧号，默认递增


@dataclass
class BBox:
    """检测框"""
    id: int  # 跟踪id
    x: float # 中心点 x 像素
    y: float # 中心点 y 像素
    w: float # 检测框宽度
    h: float # 检测框高度


@dataclass
class Location:
    """定位结果"""
    lat: float
    lon: float
    alt: float
    depths: list[float] # 各帧相机到目标沿射线的距离
    rperrs: list[float] # 各帧重投影误差


class TargetLocalizer:
    """目标定位器"""

    N_FRAME = 30 # 保留最近30帧轨迹

    # 相机（右下前） -> 云台(前右下)
    R_GB_CAM = np.array([
        [0, 0, 1],
        [1, 0, 0],
        [0, 1, 0]
    ], dtype=float)

    def __init__(
            self, 
            K: list,                   # 相机内参矩阵 3x3
            dist: list,                # 畸变系数 4/5/8
            data_path: str = None,     # 3D 数据路径
            data_format: str = None,   # 3D 数据格式 ply/osgb/glb
            ref: tuple = None,         # 3D 数据参考点(纬度， 经度， 高度)
            output_dir: str = "localization" # 输出目录
        ):
        self.K = np.array(K, dtype=float)
        self.dist = np.array(dist, dtype=float)
        self.data_path = data_path
        self.data_format = data_format
        self.ref = ref
        self.output_dir = output_dir
        self.use_raycast = False
        self.reset()

        if isinstance(data_path, str) and os.path.exists(data_path):
            # 加载 3D 数据
            self.load_data(data_path, data_format, ref)
            self.use_raycast = True

        os.makedirs(output_dir, exist_ok=True)
    
    def load_data(
            self,
            data_path: str,    # 3D 数据路径
            data_format: str,  # 3D 数据格式 ply/osgb/glb
            ref: tuple = None, # 3D 数据参考点(纬度， 经度， 高度)
        ):
        """加载 3D 数据"""
        if "ply" == data_format:
            if ref is None:
                raise RuntimeError(f"{data_path} 参考点未知!")
            mesh, self.ref = data_path, ref
        elif "osgb" == data_format:
            # 合成 mesh
            print("合成 mesh ...")
            mesh, self.ref = bake_osgbs(data_path, self.output_dir)
            print("合成 mesh 完成")
        elif "glb" == data_format:
            # 合成 mesh
            print("合成 mesh ...")
            mesh, self.ref = bake_3dtiles(data_path, out_path=f"{self.output_dir}/baked.ply")
            print("合成 mesh 完成")
        else:
            raise RuntimeError(f"三维数据格式 {data_format} 不支持!")

        # 构建 mesh 场景
        print("构建 mesh 场景...")
        self.scene = self.build_mesh_scene(mesh)
        print("构建 mesh 场景完成")

    def build_mesh_scene(self, mesh, T_model_to_ref=None):
        """
        加载 mesh 并构建 raycasting 场景。
        T_model_to_ref: 4x4，把模型自身坐标变换到统一局部坐标系（ENU/NED）或 ECEF。
                        如果模型已经是对齐坐标，传 None。
        """
        if isinstance(mesh, str) and os.path.isfile(mesh):
            m = o3d.io.read_triangle_mesh(mesh)
        else:
            m = mesh
        if T_model_to_ref is not None:
            m.transform(np.asarray(T_model_to_ref, dtype=float))

        t_mesh = o3d.t.geometry.TriangleMesh.from_legacy(m)
        scene = o3d.t.geometry.RaycastingScene()
        scene.add_triangles(t_mesh)

        return scene

    def localize_pipeline(
            self, 
            id: int,                  # 帧序号
            bboxes: list[BBox],       # 跟踪框
            pose: Pose,               # 帧位姿
            image: np.ndarray = None, # 帧图像，标注用
            save: bool = False,       # 是否保存标注帧
        ) -> dict[int, Location]: # list[Location]: 模拟没有跟踪
        """数据处理管线"""
        self.trajectory[id] = pose
        locations = {}
        # locations = [] # 模拟没有跟踪

        for box in bboxes:
            track_id, x, y, w, h = box.id, box.x, box.y, box.w, box.h
            track = self.track_history[track_id]
            track.append((id, x, y, w, h))
            if len(track) > self.N_FRAME:
                track.pop(0)

            if self.use_raycast:
                # ------------------ 单像定位 ------------------
                if id not in self.trajectory:
                    # locations.append(None)
                    continue

                loc = self.localize_target_by_ray_casting(
                    (x, y), self.K, self.dist, self.trajectory[id], self.R_GB_CAM, self.scene, self.ref
                )
                if loc is None:
                    print("No intersection!")
                    # locations.append(None) # 模拟没有跟踪
                    continue
            else:
                # ------------------ 多像定位 ------------------
                if len(track) < 2:
                    continue

                pts, poses = [], []
                for t in reversed(track):
                    if t[0] not in self.trajectory:
                        continue
                    pts.append((t[1], t[2]))
                    poses.append(self.trajectory[t[0]])

                loc = self.localize_target_by_multiview_triangulation(
                    pts, self.K, self.dist, poses, self.R_GB_CAM
                )

                # # ------------------ 双像定位 ------------------
                # if len(track) < 2 \
                #         or (track[-1][0] not in self.trajectory) \
                #         or (track[0][0] not in self.trajectory):
                #     continue

                # pts1 = track[-1][1:3]
                # pts2 = track[0][1:3]
                # pose1 = self.trajectory[track[-1][0]]
                # pose2 = self.trajectory[track[0][0]]

                # loc = self.localize_target_by_triangulation(
                #     pts1, pts2, self.K, self.dist, pose1, pose2, self.R_GB_CAM
                # )[0]

            print(f"track: id={track_id} lat={loc.lat:.8f}, lon={loc.lon:.8f}, alt={loc.alt:.3f}, "
                  f"depth={np.all(loc.depths > 0)}, rperr={loc.rperrs[0]}")
            locations[track_id] = loc
            # locations.append(loc) # 模拟没有跟踪

            if image is not None:
                # 标注位置
                text = f"({loc.lat:.8f} {loc.lon:.8f} {loc.alt:.3f} {np.all(loc.depths > 0)})"
                org = (int(x + w / 2), int(y))
                cv2.circle(image, (int(x), int(y)), 2, (0, 0, 255), 2)
                cv2.putText(image, text, org, cv2.FONT_HERSHEY_SIMPLEX, 1.5,(0,0,0), 5, cv2.LINE_AA)
                cv2.putText(image, text, org, cv2.FONT_HERSHEY_SIMPLEX, 1.5, (255,255,255), 3, cv2.LINE_AA)

                # 画轨迹线
                points = [(t[1], t[2]) for t in track]
                points = np.hstack(points).astype(np.int32).reshape((-1, 1, 2))
                cv2.polylines(image, [points], isClosed=False, color=(230, 230, 230), thickness=10)

        # # ------------------ 双像定位（批量） ------------------
        # self.frame_history[id] = [box.id for box in bboxes]
        # if len(self.frame_history) > self.N_FRAME:
        #     self.frame_history.popitem(last=False)
        
        # cnts = sorted(self.frame_history.keys())
        # start = -1
        # for i in range(len(cnts) - 1):
        #     trackids = list(set(self.frame_history[cnts[-1]]) & 
        #                     set(self.frame_history[cnts[i]]))
        #     if 0 < len(trackids):
        #         start = i
        #         break

        # if -1 != start \
        #         and cnts[-1] in self.trajectory \
        #         and cnts[start] in self.trajectory:
        #     pts1, pts2 = [], []
        #     for trackid in trackids:
        #         for track in self.track_history[trackid]:
        #             if track[0] == cnts[-1]:
        #                 pts1.append(track[1:3])
        #             elif track[0] == cnts[start]:
        #                 pts2.append(track[1:3])
        #     pose1 = self.trajectory[cnts[-1]]
        #     pose2 = self.trajectory[cnts[start]]

        #     locs = self.localize_target_by_triangulation(
        #         pts1, pts2, self.K, self.dist, pose1, pose2, self.R_GB_CAM
        #     )

        #     for loc, trackid in zip(locs, trackids):
        #         print(f"track: id={trackid} lat={loc.lat:.8f}, lon={loc.lon:.8f}, alt={loc.alt:.3f}, "
        #               f"depth={np.all(loc.depths > 0)}, rperr={loc.rperrs[0]}")
        #         locations[trackid] = loc

        #         if image is not None:
        #             # 标注位置
        #             text = f"({loc.lat:.8f} {loc.lon:.8f} {loc.alt:.3f} {np.all(loc.depths > 0)})"
        #             org = (int(self.track_history[trackid][-1][1] + self.track_history[trackid][-1][3] / 2), 
        #                 int(self.track_history[trackid][-1][2]))
        #             cv2.circle(image, (int(self.track_history[trackid][-1][1]), 
        #                             int(self.track_history[trackid][-1][2])), 2, (0, 0, 255), 2)
        #             cv2.putText(image, text, org, cv2.FONT_HERSHEY_SIMPLEX, 1.5,(0,0,0), 5, cv2.LINE_AA)
        #             cv2.putText(image, text, org, cv2.FONT_HERSHEY_SIMPLEX, 1.5, (255,255,255), 3, cv2.LINE_AA)

        #             # 画轨迹线
        #             points = [(t[1], t[2]) for t in self.track_history[trackid]]
        #             points = np.hstack(points).astype(np.int32).reshape((-1, 1, 2))
        #             cv2.polylines(image, [points], isClosed=False, color=(230, 230, 230), thickness=10)

        if save:
            # 保存标注
            cv2.imwrite(f"{self.output_dir}/frame_{id}.jpg", image)

        return locations


    # =========================================================
    # 三角测量
    # =========================================================
    def localize_target_by_triangulation(
            self, pts1, pts2, K, dist, pose1, pose2, R_gb_cam
        ) -> list[Location]:
        """
        pts1, pts2        : 两帧中的同名像素点 (N, 2)
        pose1, pose2      : lat, lon, alt, yaw, pitch, roll
        K, dist, R_gb_cam : 相机内参、畸变、相机→机体系旋转
        返回               : [locations]
        """
        # 1. 去畸变到归一化坐标
        pts1 = np.array(pts1)
        pts2 = np.array(pts2)

        pts1_norm = cv2.undistortPoints(pts1.reshape(-1, 1, 2), K, dist).reshape(-1, 2)
        pts2_norm = cv2.undistortPoints(pts2.reshape(-1, 1, 2), K, dist).reshape(-1, 2)

        # 2. 构造投影矩阵，第一帧相机光心为原点的NED作为世界坐标系
        # 第一帧外参
        # R_ned_gb = Rotation.from_euler('ZYX', [pose1.yaw, pose1.pitch, pose1.roll], degrees=True).as_matrix()
        R_ned_gb = euler_to_R_ned_gb(pose1.yaw, pose1.pitch, pose1.roll)
        R_ned_cam = R_ned_gb @ R_gb_cam
        R1 = R_ned_cam.T
        t1 = np.zeros(3)

        # 第二帧外参
        # R_ned_gb = Rotation.from_euler('ZYX', [pose2.yaw, pose2.pitch, pose2.roll], degrees=True).as_matrix()
        R_ned_gb = euler_to_R_ned_gb(pose2.yaw, pose2.pitch, pose2.roll)
        R_ned_cam = R_ned_gb @ R_gb_cam
        ecef = lla_to_ecef(pose2.lat, pose2.lon, pose2.alt)
        C_ned = ecef_to_ned(*ecef, pose1.lat, pose1.lon, pose1.alt)
        R2 = R_ned_cam.T
        t2 = -R_ned_cam.T @ C_ned

        # 投影矩阵
        T1 = np.hstack((R1, t1.reshape(3,1)))
        T2 = np.hstack((R2, t2.reshape(3,1)))

        # 3. 三角测量，输入投影矩阵 3x4，点 2xN，输出 4xN
        points4D = cv2.triangulatePoints(T1, T2, pts1_norm.T, pts2_norm.T)
        points3D = (points4D[:3] / points4D[3]).T

        # 检查正深度
        P = (R1 @ points3D.T + t1.reshape(3,1)).T
        depths1 = P[:, 2] 
        P = (R2 @ points3D.T + t2.reshape(3,1)).T
        depths2 = P[:, 2]
        depths = np.stack((depths1, depths2), axis=1)

        # 计算重投影误差
        rvec = Rotation.from_matrix(R1).as_rotvec()
        pts_pred, _ = cv2.projectPoints(points3D, rvec, t1, K, dist)
        pts_pred = pts_pred.reshape(-1, 2)
        # err1 = np.sqrt(np.mean(np.sum((pts_pred - pts1) ** 2, axis=1)))
        errs1 = np.sqrt(np.sum((pts_pred - pts1) ** 2, axis=1))

        rvec = Rotation.from_matrix(R2).as_rotvec()
        pts_pred, _ = cv2.projectPoints(points3D, rvec, t2, K, dist)
        pts_pred = pts_pred.reshape(-1, 2)
        # err2 = np.sqrt(np.mean(np.sum((pts_pred - pts2) ** 2, axis=1)))
        errs2 = np.sqrt(np.sum((pts_pred - pts2) ** 2, axis=1))

        errs = np.stack((errs1, errs2), axis=1)

        # 4. 转为地理坐标
        locs = []
        for pt, depth, err in zip(points3D, depths, errs):
            ecef = ned_to_ecef(*pt, pose1.lat, pose1.lon, pose1.alt)
            lat, lon, alt = ecef_to_lla(*ecef)
            loc = Location(lat=lat, lon=lon, alt=alt, depths=depth, rperrs=err)
            locs.append(loc)

        return locs


    # =========================================================
    # 多视角三角测量
    # =========================================================
    def localize_target_by_multiview_triangulation(
            self, pts, K, dist, poses, R_gb_cam, ref=None,
        ) -> Location:
        """
        多视角三角测量目标经纬高。
        核心思路：
        1. 像素点 → 相机坐标系射线
        2. 相机射线 → NED → ECEF
        3. 相机经纬高 → ECEF
        4. 转到局部 ENU 做最小二乘射线交汇
        5. 交点 ECEF → 经纬高

        参数
        ----
        pts: 同一目标所有帧的像素坐标
        K: 3x3 相机内参 np.ndarray
        dist: 畸变系数 (list / np.ndarray)，可省略/为 None
        poses: list[Pose]，每帧字段：
            lat, lon, alt: 相机位置 (度, 度, 米)
            yaw, pitch, roll: 姿态角 (度)，默认表示 云台 -> NED

        R_gb_cam: 3x3
            相机 -> 云台 旋转矩阵。
            例如 OpenCV 相机坐标 -> 云台坐标，云台为 x前, y右, z下。

        ref: (lat, lon, alt)
            局部 ENU 参考原点，默认使用第一帧相机位置。

        返回
        ----
        Location
        """
        if len(poses) < 2:
            raise ValueError("多视角三角测量至少需要 2 帧图像。")

        C_ecef_list = []
        D_ecef_list = []
        R_ned_cam_list = []
        uv_list = []

        for pt, pose in zip(pts, poses):
            u, v = pt
            uv_list.append((u, v))

            # 1) 像素 -> 相机射线
            d_cam = pixel_to_camera_ray(u, v, K, dist)

            # 2) 相机 -> NED
            R_ned_gb = euler_to_R_ned_gb(pose.yaw, pose.pitch, pose.roll)
            R_gb_cam = np.asarray(R_gb_cam, dtype=float)
            R_ned_cam = R_ned_gb @ R_gb_cam
            R_ned_cam_list.append(R_ned_cam)

            d_ned = R_ned_cam @ d_cam

            # 3) NED -> ECEF
            R_ecef_ned = R_ned_to_ecef(pose.lat, pose.lon)
            d_ecef = R_ecef_ned @ d_ned
            d_ecef /= np.linalg.norm(d_ecef)

            # 4) 相机位置 -> ECEF
            C_ecef = lla_to_ecef(pose.lat, pose.lon, pose.alt)

            C_ecef_list.append(C_ecef)
            D_ecef_list.append(d_ecef)

        C_ecef = np.asarray(C_ecef_list)
        D_ecef = np.asarray(D_ecef_list)
        R_ned_cam_list = np.asarray(R_ned_cam_list)

        # 5) 局部 ENU 参考原点
        if ref is None:
            ref_lat, ref_lon, ref_alt = (
                poses[0].lat, poses[0].lon, poses[0].alt
            )
        else:
            ref_lat, ref_lon, ref_alt = ref

        Ref_ecef = lla_to_ecef(ref_lat, ref_lon, ref_alt)
        R_ecef_enu = R_enu_to_ecef(ref_lat, ref_lon)

        # 6) 转到统一原点的局部 ENU
        C_enu = np.array([R_ecef_enu.T @ (C - Ref_ecef) for C in C_ecef])
        D_enu = np.array([R_ecef_enu.T @ d for d in D_ecef])
        D_enu /= np.linalg.norm(D_enu, axis=1, keepdims=True)

        # 7) 最小二乘射线交汇
        # 最小化 sum || (I - d_i d_i^T)(X - C_i) ||^2
        A_mat = np.zeros((3, 3))
        b_vec = np.zeros(3)
        for C, d in zip(C_enu, D_enu):
            P = np.eye(3) - np.outer(d, d) # P 只有在 d 是单位向量时，才是正交投影矩阵
            A_mat += P
            b_vec += P @ C # 三角测量交点

        X_enu = np.linalg.lstsq(A_mat, b_vec, rcond=None)[0]

        # 检查射线参数
        ts, rs = check_ray_parameters(X_enu, C_enu, D_enu)

        # 计算重投影误差
        # 命中点 X_enu 反算回像素，应与 (u, v) 相差 1–2 px
        # 这一步同时验证：EPSG、ref_utm、ENU 构建、畸变模型、相机→机体→NED 旋转链全部正确。
        # ENU → NED（东部=北，北=东，上=-下）
        R_ned_enu = np.array([[0., 1., 0.],
                            [1., 0., 0.],
                            [0., 0., -1.]])
        errs = []
        for C, R_ned_cam, uv in zip(C_enu, R_ned_cam_list, uv_list):
            R = R_ned_cam.T @ R_ned_enu
            e = reproject_error(X_enu, C, R, K, dist, uv)
            errs.append(e)

        # 8) ENU -> ECEF -> 经纬高
        X_ecef = Ref_ecef + R_ecef_enu @ X_enu
        lat, lon, alt = ecef_to_lla(*X_ecef)

        return Location(lat=lat, lon=lon, alt=alt, depths=ts, rperrs=errs)


    # =========================================================
    # 射线投射
    # =========================================================
    def localize_target_by_ray_casting(
            self, pt, K, dist, pose, R_gb_cam, scene, ref,
        ) -> Location:
        """
        pt: 带畸变的像素
        pose: lat, lon, alt, yaw, pitch, roll
        scene: open3d RaycastingScene
        ref: (lat, lon, alt) —— 统一局部原点（建议取模型原点的经纬高）
        """
        # 1. 像素 → 相机单位射线
        u, v = pt
        d_cam = pixel_to_camera_ray(u, v, K, dist)

        # 2. 相机 → NED
        R_ned_gb = euler_to_R_ned_gb(pose.yaw, pose.pitch, pose.roll)
        R_ned_cam = R_ned_gb @ R_gb_cam
        d_ned = R_ned_cam @ d_cam

        # 3. NED → ENU（东部=北，北=东，上=-下）
        R_enu_ned = np.array([
            [0., 1., 0.],
            [1., 0., 0.],
            [0., 0., -1.],
        ])

        # 4. 相机位置 → ENU
        C_ecef = lla_to_ecef(pose.lat, pose.lon, pose.alt)
        Ref_ecef  = lla_to_ecef(*ref)
        R_ecef_enu = R_enu_to_ecef(ref[0], ref[1])
        C_enu = R_ecef_enu.T @ (C_ecef - Ref_ecef)

        # 5. 若模型在 ECEF，射线也要在 ECEF；若在统一 ENU，就用 ENU
        # 下面示例假设"模型已在统一 ENU 中"
        d_enu = R_enu_ned @ d_ned

        # 6. 射线 vs 模型
        hit = self.ray_mesh_hit(scene, C_enu, d_enu)
        X_enu = None if hit is None else hit[0]
        if X_enu is None:
            return None

        # 检查射线参数
        ts, rs = check_ray_parameters(X_enu, C_enu, d_enu)

        # 计算重投影误差
        # 命中点 X_enu 反算回像素，应与 (u, v) 相差 1–2 px
        # 这一步同时验证：EPSG、ref_utm、ENU 构建、畸变模型、相机→机体→NED 旋转链全部正确。
        R_cam_enu = R_ned_cam.T @ R_enu_ned.T
        err = reproject_error(X_enu, C_enu, R_cam_enu, K, dist, (u, v))

        # 7. ENU → ECEF → 经纬高
        X_ecef = Ref_ecef + R_ecef_enu @ X_enu
        lat, lon, alt = ecef_to_lla(*X_ecef)

        return Location(lat=lat, lon=lon, alt=alt, depths=ts, rperrs=[err])


    def ray_mesh_hit(self, scene, origin, direction, t_min=1e-3, t_max=1e7):
        """返回射线与 mesh 的第一个有效交点，无交返回 None。"""
        o = np.asarray(origin, dtype=float)
        d = np.asarray(direction, dtype=float)
        d /= np.linalg.norm(d)

        rays = o3d.core.Tensor(
            [[o[0], o[1], o[2], d[0], d[1], d[2]]],
            dtype=o3d.core.Dtype.Float32,
        )
        ans = scene.cast_rays(rays)
        t = float(ans['t_hit'].numpy()[0])

        if not np.isfinite(t) or t < t_min or t > t_max:
            return None

        return o + t * d, t
    
    def reset(self):
        """清理缓存数据"""
        self.track_history = defaultdict(lambda: [])
        self.frame_history = OrderedDict()
        self.trajectory = OrderedDict()


# ------------------ 输入数据 ------------------
# 相机内参
K = np.array([
    [2.69898996e+03, 0.00000000e+00, 1.92127304e+03],
    [0.00000000e+00, 2.69898996e+03, 1.09346439e+03],
    [0.00000000e+00, 0.00000000e+00, 1.00000000e+00],
], dtype=float)

# 畸变系数
dist = np.array([0.01722439, -0.04689341, 0.00188623, -0.0002545, 0.08088182], dtype=float)


def parser_agrs(argv: Sequence[str] | None = None):
    parser = argparse.ArgumentParser(description='目标定位')
    parser.add_argument("--video_path", type=str,help='视频路径')
    parser.add_argument("--srt_path", type=str, help='轨迹文件路径')
    parser.add_argument("--data_path", type=str, help='3D 数据路径')
    parser.add_argument("--data_format", choices=["ply", "osgb", "glb"], 
                        default="ply", help='3D 数据格式 ply, osgb, glb)')
    parser.add_argument("--ref", nargs=3, type=float, default=None, 
                        help='3D 数据参考点纬度, 经度, 高度')
    parser.add_argument("--model_path", type=str, help='模型路径')
    parser.add_argument("--output_dir", type=str, help='输出路径')
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parser_agrs(argv)

    # 跟踪器
    tracker = UltraTracker()

    # 定位器
    localizer = TargetLocalizer(K, dist, args.data_path, args.data_format, args.ref, args.output_dir)

    print('解析 SRT ...')
    srt_data = parse_srt(args.srt_path)
    print(f'解析到 {len(srt_data)} 条轨迹记录')

    model = YOLO(args.model_path)
    cap = cv2.VideoCapture(args.video_path)
    video_name = os.path.basename(args.video_path)
    count = 0
    track_times = deque(maxlen=30)
    tracker.reset()
    localizer.reset()

    while cap.isOpened():
        success, frame = cap.read()

        if success:
            # 轨迹记录
            if count in srt_data:
                print(f"\n{count}\n{srt_data[count]}")
                pose = Pose(
                    lat=srt_data[count]["info"]["latitude"],
                    lon=srt_data[count]["info"]["longitude"],
                    alt=srt_data[count]["info"]["abs_alt"],
                    yaw=srt_data[count]["info"]["gb_yaw"],
                    pitch=srt_data[count]["info"]["gb_pitch"],
                    roll=srt_data[count]["info"]["gb_roll"],
                )

            # # 检测 + 跟踪
            # result = model.track(frame, persist=True)[0]
            # if result.boxes and result.boxes.is_track:
            #     boxes = result.boxes.xywh.cpu()
            #     track_ids = result.boxes.id.int().cpu().tolist()
            #     frame = result.plot(line_width=5)

            #     # 跟踪结果转换为定位器输入形式
            #     bboxes = []
            #     for box, track_id in zip(boxes, track_ids):
            #         x, y, w, h = box
            #         # track_id = -1 # 模拟没有跟踪
            #         bboxes.append(BBox(track_id, x, y, w, h))

            #     # 定位
            #     locs = localizer.localize_pipeline(count, bboxes, pose, frame, True)

            # 检测
            result = model([frame])[0]

            # 检测结果转换为跟踪器输入的形式
            xyxy = result.boxes.xyxy.cpu().numpy()
            conf = result.boxes.conf.cpu().numpy()
            cls = result.boxes.cls.cpu().numpy()

            # 跟踪
            s_time = time.time()
            tracks = tracker.update(xyxy, conf, cls, frame)
            track_times.append(time.time() - s_time)
            print(f"track speed {(len(track_times) / sum(track_times)):.2f} fps")

            # 跟踪结果转换为定位器输入形式
            bboxes = []
            for x1, y1, x2, y2, id, s, c, _ in tracks:
                x, y, w, h = xyxy_to_xywh([x1, y1, x2, y2])
                bboxes.append(BBox(int(id), x, y, w, h))

                # 标注跟踪结果
                text = f"id:{int(id)} {result.names[c]} {s:.2f}"
                org = (int(x1), int(y1) - 5)
                cv2.rectangle(frame, (int(x1), int(y1)), (int(x2), int(y2)), (178, 255, 102), 5)
                cv2.putText(frame, text, org, cv2.FONT_HERSHEY_SIMPLEX, 1.5, (178, 255, 102), 5, cv2.LINE_AA)
                cv2.putText(frame, text, org, cv2.FONT_HERSHEY_SIMPLEX, 1.5, (102, 0, 0), 3, cv2.LINE_AA)

            # 定位
            locs = localizer.localize_pipeline(count, bboxes, pose, frame, True)

            # # 显示标注帧
            # cv2.imshow("YOLO11 Tracking", frame)

            count += 1

            if cv2.waitKey(1) & 0xFF == ord("q"):
                break
        else:
            break

    cap.release()
    cv2.destroyAllWindows()

    return 0


if __name__ == "__main__":
    argv = [
        "--video_path", "/ext/data/3d_model/DJI_20260720114022_0001_V.MP4",
        "--srt_path", "/ext/data/3d_model/DJI_20260720114022_0001_V.srt",
        "--model_path", "yolo11s_visdrone.pt",
        # "--data_path", "/ext/data/3d_model/fk-jichang/merged.ply",
        # "--data_format", "ply",
        # "--ref", "42.39253328", "123.37061096", "205.272",
        # "--data_path", "/ext/data/3d_model/fk-jichang/terra_osgbs",
        # "--data_format", "osgb",
        # "--data_path", "/ext/data/3d_model/fk-jichang/3D_Tiles/tileset.json",
        # "--data_format", "glb",
        "--output_dir", "output/DJI_20260720114022_0001_V"
    ]
    sys.exit(main(argv))
    # raise SystemExit(main())
