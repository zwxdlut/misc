#!/usr/bin/env python3
"""
3D Tiles 1.1 → 单一 (vertices, faces)，坐标在 ECEF。

适配场景（GISBox / LOD Tree Builder 生成）：
  - 顶层 tileset.json 的 root 无 content，children 直接挂 glb（平铺目录）
  - 多 LOD 用 REPLACE 语义，只取叶子
  - asset.gltfUpAxis = "Y"
  - GLB 里常带 KHR_draco_mesh_compression，需要 `pip install DracoPy`

关键约定：
  - 同一层 LOD 的多个分片是**互补的**（各覆盖一块），全取
  - 不同层 LOD 是**替代的**（REPLACE），只取叶子
  - transform 3D Tiles 规范是**列主序**，必须 .T
"""
import io
import json
import struct
from pathlib import Path

import numpy as np
import trimesh
import open3d as o3d
from pyproj import Transformer, CRS

# glTF Y-up → 3D Tiles Z-up（规范 (x, y, z) → (x, -z, y)）
Y_UP_TO_Z_UP = np.array([
    [1, 0, 0, 0],
    [0, 0, -1, 0],
    [0, 1, 0, 0],
    [0, 0, 0, 1],
], dtype=float)


# =========================================================
# DracoPy 探测（用于提前给出友好提示）
# =========================================================
_DRACO_OK = None
def _draco_ok():
    global _DRACO_OK
    if _DRACO_OK is None:
        try:
            import DracoPy  # noqa: F401
            _DRACO_OK = True
        except ImportError:
            _DRACO_OK = False
    return _DRACO_OK


# =========================================================
# 读取
# =========================================================
def glb_to_mesh(glb_bytes):
    """glb → (verts Nx3, faces Mx3)，烘焙 glTF 内部 node transform。

    注：必须走 scene.dump(concatenate=True)，否则各 node 的 transform 会丢失，
    GISBox 输出的 block 结构基本都会踩这个坑。
    """
    scene = trimesh.load(io.BytesIO(glb_bytes), file_type='glb', force='scene')
    if isinstance(scene, trimesh.Trimesh):
        return np.asarray(scene.vertices, float), np.asarray(scene.faces, np.int64)

    # 优先 dump（bake 各 node transform 后合并）；警告静音
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            merged = scene.dump(concatenate=True)
        if merged is not None and len(merged.vertices):
            return (np.asarray(merged.vertices, float),
                    np.asarray(merged.faces, np.int64))
    except Exception:
        pass

    # 退路：手动 bake 每个 node 的 world transform
    meshes = []
    for node_name in scene.graph.nodes_geometry:
        transform, geom_name = scene.graph[node_name]
        g = scene.geometry.get(geom_name)
        if isinstance(g, trimesh.Trimesh):
            m = g.copy()
            m.apply_transform(transform)
            meshes.append(m)
    if not meshes:
        return np.zeros((0, 3)), np.zeros((0, 3), np.int64)
    merged = trimesh.util.concatenate(meshes)
    return (np.asarray(merged.vertices, float),
            np.asarray(merged.faces, np.int64))


def ref_from_tileset(tileset_path):
    """从 tileset.root.transform 提取 ECEF 参考原点；无 transform 返回 None。"""
    tileset = json.loads(Path(tileset_path).read_text())
    root = tileset.get('root', {})
    if 'transform' not in root:
        return None
    T = np.array(root['transform'], dtype=float).reshape(4, 4).T   # 列主序 → 行主序
    return T[:3, 3]


def ecef_to_enu(P, ref, up_absolute=False):
    """
    ECEF Nx3 (米) → ENU Nx3 (米)，参考点经纬高 ref=(lat, lon, alt) 。

    参数:
        up_absolute=False: U 相对参考点（原点处 U=0），推荐；
        up_absolute=True : U = 椭球高（绝对高程），等价于 P_enu[:,2] += alt0

    返回:
        P_enu      (N,3)  [E, N, U]
    """
    P = np.ascontiguousarray(P, dtype=np.float64)
    lat0, lon0, alt0 = ref

    # 椭球 lla → ECEF（注意是椭球高，不是地心高）
    transformer = Transformer.from_crs(CRS.from_epsg(4979), 
                                       CRS.from_epsg(4978), 
                                       always_xy=True)
    P0 = transformer.transform(lon0, lat0, alt0)

    lam, phi = np.deg2rad(lon0), np.deg2rad(lat0)
    sl, cl = np.sin(lam), np.cos(lam)
    sp, cp = np.sin(phi), np.cos(phi)

    # 行 = 各 ENU 基向量在 ECEF 里的分量
    R = np.array([
        [-sl,        cl,        0.0],
        [-sp * cl,  -sp * sl,   cp ],
        [ cp * cl,   cp * sl,   sp ],
    ])  # 3x3 正交阵

    P_enu = (P - P0) @ R.T      # = R @ (P - P0) 逐点
    if up_absolute:
        P_enu[..., 2] += alt0

    return P_enu


def enu_to_ecef(P, ref, up_absolute=False):
    """ecef_to_enu 的逆。ref=(lat, lon, alt)，单位度/度/米。P: Nx3 或 3.0"""
    P = np.asarray(P, dtype=np.float64)
    lat0, lon0, alt0 = ref

    transformer = Transformer.from_crs(CRS.from_epsg(4979), 
                                       CRS.from_epsg(4978), 
                                       always_xy=True)
    P0 = transformer.transform(lon0, lat0, alt0)

    lam, phi = np.deg2rad(lon0), np.deg2rad(lat0)
    sl, cl, sp, cp = np.sin(lam), np.cos(lam), np.sin(phi), np.cos(phi)
    R = np.array([
        [-sl,        cl,        0.0],
        [-sp * cl,  -sp * sl,   cp ],
        [ cp * cl,   cp * sl,   sp ],
    ])

    P_enu = P.copy()
    if up_absolute:
        P_enu[..., 2] -= alt0

    return P_enu @ R + P0


def lla_to_enu(lla, ref):
    """
    (lat, lon, alt) → ENU 坐标（原点 = ref，U 相对 ref 高度）。
    """
    lat, lon, alt = lla
    transformer = Transformer.from_crs(CRS.from_epsg(4979), 
                                    CRS.from_epsg(4978), 
                                    always_xy=True)
    ecef = transformer.transform(lon, lat, alt)
    enu = ecef_to_enu(ecef, ref)

    return enu


_LLA2ECEF = Transformer.from_crs(CRS.from_epsg(4979),
                                 CRS.from_epsg(4978), always_xy=True)


def crop_by_center_radius(
        mesh,
        ref,
        center,
        radius,
        u_range=None,           # None → U 用 [cu - r, cu + r]；否则给 (u_min, u_max)
        crop_by_vertex=False,   # False: Open3D 原生 crop（保面完整，边界锯齿）
                                # True : 严格筛选（边界干净，可能丢下贴着边的三角）
        verbose=False,
    ):
    """
    保留 center 附近的 mesh。

    参数
    ----
    mesh : open3d.geometry.TriangleMesh
        整块 mesh。坐标必须与 bake_3dtiles 的输出一致：**ENU，原点 = ref，
        U 相对 ref 高度**（即 ref 处 U=0）。
    ref : (lat, lon, alt)
        mesh 的 ENU 原点（= bake_3dtiles 返回的 ref）。
    center : (lat, lon, alt)
        裁剪中心，通常是曝光点或兴趣点。
    radius : float
        外切正方形半径（单位 m）：梯形边长 = 2*radius。
        圆的外切正方形 → 角点到中心距离 = radius * sqrt(2)。
    u_range : None 或 (u_min, u_max)
        U（高度）方向裁剪范围。默认与水平一致用 ±radius，
        对 DEM 类数据通常 ±radius 内能覆盖绝大部分高程起伏。
        更严谨：由调用方给 [cu - 50, cu + 50]。
    crop_by_vertex : bool
        边界取舍策略，见下方注释。

    返回
    ----
    cropped : open3d.geometry.TriangleMesh
    info    : dict，含 center_enu / bbox_lo / bbox_hi / n_in / n_out
    """
    center_enu = lla_to_enu(center, ref)

    lo = np.array(center_enu, dtype=np.float64) - radius
    hi = np.array(center_enu, dtype=np.float64) + radius
    if u_range is not None:
        lo[2], hi[2] = u_range

    aabb = o3d.geometry.AxisAlignedBoundingBox(lo, hi)

    # ── 严格顶点筛选 ──
    if crop_by_vertex:
        V = np.asarray(mesh.vertices)
        F = np.asarray(mesh.triangles)
        inside = np.all((V >= lo) & (V <= hi), axis=1)
        keep   = np.all(inside[F], axis=1)           # 三个顶点都在框内
        new_F  = F[keep]

        used = np.unique(new_F)                       # 只重排用到的顶点
        remap = -np.ones(len(V), dtype=np.int64)
        remap[used] = np.arange(len(used))

        out = o3d.geometry.TriangleMesh(
            o3d.utility.Vector3dVector(V[used]),
            o3d.utility.Vector3iVector(remap[new_F]),
        )
        if mesh.has_vertex_colors():
            C = np.asarray(mesh.vertex_colors)
            out.vertex_colors = o3d.utility.Vector3dVector(C[used])
        if mesh.has_vertex_normals():
            N = np.asarray(mesh.vertex_normals)
            out.vertex_normals = o3d.utility.Vector3dVector(N[used])
    # ── Open3D 原生 crop ──
    else:
        out = mesh.crop(aabb)

    info = dict(
        center_enu = center_enu,
        bbox_lo    = lo,
        bbox_hi    = hi,
        n_vertices_in  = len(mesh.vertices),
        n_triangles_in = len(mesh.triangles),
        n_vertices_out = len(out.vertices),
        n_triangles_out= len(out.triangles),
    )

    if verbose:
        print(f"[crop] center_enu = {center_enu.round(2)}")
        print(f"[crop] bbox = {lo.round(2)} ~ {hi.round(2)}")
        print(f"[crop] in : {info['n_vertices_in']:>10,} v / {info['n_triangles_in']:>10,} f")
        print(f"[crop] out: {info['n_vertices_out']:>10,} v / {info['n_triangles_out']:>10,} f")
        print(f"[crop] {out.get_axis_aligned_bounding_box()}")

    return out, info


# =========================================================
# 变换
# =========================================================
def _mat4_colmajor(arr):
    """3D Tiles transform 是列主序 → 转成 numpy 行主序 4x4。"""
    return np.array(arr, dtype=float).reshape(4, 4).T


# =========================================================
# Y-up 判定
# =========================================================
def _first_leaf_glb(tileset_path):
    """从 tileset 树里找一个叶子 content 的 .glb 绝对路径。"""
    tileset = json.loads(Path(tileset_path).read_text())
    base = Path(tileset_path).parent

    def walk(tile):
        children = tile.get('children') or []
        content = tile.get('content')
        contents = []
        if isinstance(content, dict):
            contents = [content]
        elif isinstance(content, list):
            contents = content
        for c in contents:
            uri = c.get('uri', '')
            if uri.endswith('.glb') and not children:
                return base / uri
        for ch in children:
            r = walk(ch)
            if r is not None:
                return r
        return None

    return walk(tileset['root'])


def _detect_yup(tileset_path):
    """读一个最精细的叶子 glb，看顶点 bbox 的最小轴：
      - 最小轴 = Y → glTF 原生 Y-up（需 Y→Z）
      - 最小轴 = Z → 工具已把顶点烘焙成 Z-up（不需旋转）
    """
    tileset = json.loads(Path(tileset_path).read_text())
    up_axis = (tileset.get('asset', {}) or {}).get('gltfUpAxis', 'Y')
    if up_axis == 'Z':
        return False

    glb = _first_leaf_glb(tileset_path)
    if glb is None or not glb.exists():
        return True
    try:
        V, _ = glb_to_mesh(glb.read_bytes())
    except Exception:
        return True
    if len(V) < 8:
        return True
    ext = V.max(0) - V.min(0)
    idx = int(np.argmin(ext))
    horiz = float(max(ext[(idx + 1) % 3], ext[(idx + 2) % 3]))
    if ext[idx] < 0.3 * horiz:
        return idx == 1
    return True


# =========================================================
# 遍历 tileset 树
# =========================================================
def _walk_tile(
        tile, T_parent, root_dir, R_yup, lod_mode,
        out_v, out_f, stats, verbose=True, max_tiles=None,
    ):
    if max_tiles is not None and stats['n_tiles'] >= max_tiles:
        return

    T = T_parent.copy()
    if 'transform' in tile:
        T = T @ _mat4_colmajor(tile['transform'])

    if np.linalg.norm(T[:3, 3]) > 1e6:
        stats['ecef_applied'] = True

    children = tile.get('children') or []

    # content 可能是 dict，也可能是 list（3D Tiles 1.1 允许）
    content = tile.get('content')
    contents = []
    if isinstance(content, dict):
        contents = [content]
    elif isinstance(content, list):
        contents = content

    # ── LOD 决策 ──
    want = True
    if lod_mode == 'leaf' and children:
        # 默认 REPLACE：有 children 就跳过本层 content
        # 例外：refine=ADD 表示本层是基础层，必须保留
        want = (tile.get('refine') == 'ADD')

    if contents and want:
        for c in contents:
            uri = c.get('uri')
            if not uri:
                continue
            full = (root_dir / uri).resolve()

            if uri.endswith('.json'):
                _walk_tileset(full, T, R_yup, lod_mode,
                              out_v, out_f, stats, verbose, max_tiles)

            elif uri.endswith('.glb'):
                try:
                    V, F = glb_to_mesh(full.read_bytes())
                except Exception as e:
                    if verbose:
                        print(f"[warn] 读 glb 失败 {full.name}: {e}")
                    continue
                if len(V):
                    vh = np.hstack([V, np.ones((len(V), 1))])
                    V_world = (T @ R_yup @ vh.T).T[:, :3]
                    out_v.append(V_world)
                    out_f.append(F + stats['v_offset'])
                    stats['v_offset'] += len(V)
                    stats['n_tiles'] += 1

            elif uri.endswith('.b3dm'):
                # 兼容路线，当前场景用不到
                data = full.read_bytes()
                ft_len, ft_bin, bt_len, bt_bin = struct.unpack('<4I', data[12:28])
                off = 28
                ft = json.loads(data[off:off + ft_len]) if ft_len else {}
                off += ft_len + ft_bin + bt_len + bt_bin
                V, F = glb_to_mesh(data[off:])
                if len(V):
                    T_rtc = np.eye(4)
                    T_rtc[:3, 3] = ft.get('RTC_CENTER', [0., 0., 0.])
                    vh = np.hstack([V, np.ones((len(V), 1))])
                    V_world = (T @ T_rtc @ R_yup @ vh.T).T[:, :3]
                    out_v.append(V_world)
                    out_f.append(F + stats['v_offset'])
                    stats['v_offset'] += len(V)
                    stats['n_tiles'] += 1

    for c in children:
        if max_tiles is not None and stats['n_tiles'] >= max_tiles:
            break
        _walk_tile(c, T, root_dir, R_yup, lod_mode,
                   out_v, out_f, stats, verbose, max_tiles)


def _walk_tileset(
        tileset_path, T_parent, R_yup, lod_mode,
        out_v, out_f, stats, verbose=True, max_tiles=None,
    ):
    if verbose:
        print(f"[walk] {Path(tileset_path).parent.name:24s} "
              f"|T_parent|={np.linalg.norm(T_parent[:3, 3])/1e3:9.2f} km")

    tileset = json.loads(Path(tileset_path).read_text())
    root_dir = Path(tileset_path).parent

    _walk_tile(tileset['root'], T_parent, root_dir, R_yup, lod_mode,
               out_v, out_f, stats, verbose, max_tiles)


# =========================================================
# 主入口
# =========================================================
def bake_3dtiles(
        tileset_path,
        yup_mode='auto',      # 'auto' | 'apply' | 'skip'
        lod_mode='leaf',      # 'leaf' | 'all'
        roi_ecef=None,        # (min_xyz, max_xyz) 或 None
        max_tiles=None,       # 冒烟测试用：只加载前 N 个 glb
        verbose=True,
        out_path=None,
        overwrite=True
    ):
    tileset_path = Path(tileset_path).resolve()

    if verbose and not _draco_ok():
        print("[warn] 未检测到 DracoPy；若 GLB 用了 KHR_draco_mesh_compression，"
              "顶点会是占位 0。请 `pip install DracoPy` 后重跑。")

    # 1) Y-up 判断
    if yup_mode == 'auto':
        apply = _detect_yup(tileset_path)
    else:
        apply = (yup_mode == 'apply')
    R_yup = Y_UP_TO_Z_UP if apply else np.eye(4)
    if verbose:
        print(f"[yup] {'apply' if apply else 'skip'}")

    if roi_ecef is not None and verbose:
        print(f"[warn] roi_ecef 已记录但未在 _walk_tile 中启用")

    # 2) 遍历
    out_v, out_f = [], []
    stats = {'v_offset': 0, 'n_tiles': 0, 'ecef_applied': False}
    _walk_tileset(tileset_path, np.eye(4), R_yup, lod_mode,
                  out_v, out_f, stats, verbose, max_tiles)

    if not out_v:
        raise RuntimeError(f"no meshes found in {tileset_path}")

    V = np.vstack(out_v)
    F = np.vstack(out_f)

    # ==== 世界坐标 sanity check ====
    R_earth = 6.371e6
    r = float(np.linalg.norm(V.mean(0)))

    # 反 Draco 检查：顶点不能在原点堆着
    zero_mask = np.all(V == 0, axis=1)
    n_zero = int(zero_mask.sum())
    zero_ratio = n_zero / max(len(V), 1)

    if verbose:
        bb0, bb1 = V.min(0), V.max(0)
        print(f"[bake] tiles={stats['n_tiles']}  "
              f"verts={len(V):,}  faces={len(F):,}")
        print(f"[bake] ecef bbox  min={bb0.round(2)}  max={bb1.round(2)}")
        # ECEF 的 AABB extent 仅供参考，不能直接判水平/垂直
        print(f"[bake] ecef extent={((bb1 - bb0).round(2))}")
        print(f"[bake] |center| = {r/1e3:.1f} km")
        if n_zero:
            print(f"[warn] {n_zero:,} ({zero_ratio:.1%}) 个顶点是 (0,0,0)，"
                  f"极可能是 Draco 未解码")

    # ★ 硬门槛：超过一半顶点在原点 ⇒ 解码失败，别往下走了
    if zero_ratio > 0.5:
        raise RuntimeError(
            f"超过一半顶点是 (0,0,0)（{n_zero:,}/{len(V):,}）。"
            f"极可能是 GLB 用了 KHR_draco_mesh_compression 而 trimesh 无法解码。\n"
            f"  修复：pip install DracoPy\n"
            f"  验证：python -c 'import DracoPy; print(DracoPy.__version__)'"
        )

    if stats.get('ecef_applied'):
        # 有 ECEF 变换，必须落到地表半径附近
        if not (0.95 * R_earth < r < R_earth + 5e4):
            raise RuntimeError(
                f"已应用 ECEF 变换但 |p|={r/1e3:.0f} km，"
                f"通常意味着 transform 层级重复或 RTC_CENTER 缺位"
            )

        # ---- 几何尺寸 sanity check：投影回 root 的本地 ENU 帧 ----
        if verbose:
            try:
                root_json = json.loads(Path(tileset_path).read_text())['root']
            except Exception as e:
                root_json = {}
                print(f"[warn] 读回 tileset 失败，跳过 local-frame 检查: {e}")

            if 'transform' in root_json:
                T_root = _mat4_colmajor(root_json['transform'])
                R = T_root[:3, :3]          # 列 = 本地 E/N/U 轴在 ECEF 的方向
                t = T_root[:3, 3]           # 本地原点（ECEF）
                V_local = (V - t) @ R       # ECEF → 本地 ENU
                ext_local = V_local.max(0) - V_local.min(0)
                print(f"[bake] local-frame extent = {ext_local.round(1)}   "
                      f"(expect 水平>>垂直)")

                bv = root_json.get('boundingVolume', {})
                if 'box' in bv:
                    b = np.array(bv['box'])
                    half = np.array([
                        np.linalg.norm(b[3:6]),
                        np.linalg.norm(b[6:9]),
                        np.linalg.norm(b[9:12]),
                    ])
                    bv_full = 2 * half
                    print(f"[bake] bv full-axes      = {bv_full.round(1)}")

                    ratio = ext_local / bv_full
                    # 规范只要求 bv 覆盖几何：几何不得显著超出 bv
                    ok = (ext_local <= 1.5 * bv_full).all()
                    print(f"[info] local/bv ratio = {ratio.round(3)}")
                    if not ok:
                        print(f"[warn] 几何超出 bv（ratio={ratio.round(2)}），检查 transform 链条")
                    else:
                        print(f"[info] 几何落在 bv 内，bake 通过")
    else:
        if verbose:
            print(f"[info] 输入是局部 tileset（无 ECEF transform），"
                  f"输出为工程局部坐标；要 ECEF 请从顶层 tileset.json 跑。")
    
    # return V, F

    # ------------------ 转 ENU ------------------
    ref = ref_from_tileset(tileset_path)
    if ref is None:
        raise RuntimeError(
            f"{tileset_path} 无 root.transform，请用 ref_lla= 显式指定 ENU 原点"
        )

    transformer = Transformer.from_crs(CRS.from_epsg(4978), 
                                       CRS.from_epsg(4979), 
                                       always_xy=True)
    lon, lat, alt = transformer.transform(*ref)

    V = ecef_to_enu(V, (lat, lon, alt))
    if verbose:
        ext = V.max(0) - V.min(0)
        mine = np.linalg.norm(V, axis=1).min()
        print(f"[bake] ref: lat={lat:.8f}, lon={lon:.8f}, alt={alt:.3f}")
        print(f"[bake] V extent = {(ext).round(1)}")
        print(f"[bake] 原点最近顶点 = {mine:.1f} m")
        print(f"[bake] E-N 平面投影面积（近似）= {ext[0]*ext[1]/1e6:.2f} km²")
        # 期望：E/N extent 与场景尺寸相当（~2.2 km 量级），U extent 只有几十米

    # ------------------ 合成 mesh ------------------
    V = np.ascontiguousarray(V)
    F = np.ascontiguousarray(F)

    M = o3d.geometry.TriangleMesh(
        o3d.utility.Vector3dVector(V),
        o3d.utility.Vector3iVector(F),
    )
    M.compute_vertex_normals()

    if out_path is not None:
        out_path = Path(out_path)
        if out_path.exists() and not overwrite:
            raise FileExistsError(f"成果物已存在：{out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)

        # trimesh.Trimesh(V, F).export(str(out_path)):
        if not o3d.io.write_triangle_mesh(str(out_path), M):
            raise IOError(f"写盘失败：{out_path}")
        
        if verbose:
            print(f"[bake] 已保存 → {out_path}: {len(M.vertices):,} v / {len(M.triangles):,} f")

    return M, (lat, lon, alt)

# =========================================================

if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('tileset')
    parser.add_argument('--yup', choices=['auto', 'apply', 'skip'], default='auto')
    parser.add_argument('--lod', choices=['leaf', 'all'], default='leaf')
    parser.add_argument('--max-tiles', type=int, default=None,
                    help='冒烟测试：只加载前 N 个 glb')
    parser.add_argument('--out_path', default='baked.ply')
    parser.add_argument('--verbose', action='store_true', default=True)
    argv = ["/ext/data/3d_model/fk-jichang/3D_Tiles/tileset.json",
            "--out_path", "/ext/data/3d_model/fk-jichang/baked.ply"
    ] # 调试用
    args = parser.parse_args(argv)

    M, ref = bake_3dtiles(
        args.tileset,
        yup_mode=args.yup,
        lod_mode=args.lod,
        max_tiles=args.max_tiles,
        verbose=args.verbose,
        out_path=args.out_path
    )

    # 首顶点 ECEF → ENU → ECEF 闭合
    _test = enu_to_ecef(ecef_to_enu(M.vertices[:1], ref), ref)
    assert np.allclose(_test, M.vertices[:1], atol=1e-3), "ENU 变换未闭合"

    # # 可视化
    # M.paint_uniform_color([0.72, 0.74, 0.78])
    # o3d.visualization.draw_geometries(
    #     [M],
    #     window_name='FK-Jichang',
    #     width=1280, height=800,
    # )

    # ------------------ 采样点验证 ------------------
    # 采样点（曝光中心）
    sampling = (123.376100, 42.388720, 196.116)
    print(f"采样点: {sampling}")

    # WGS84 经纬高 <-> ECEF
    lla2ecef = Transformer.from_crs(CRS.from_epsg(4979), CRS.from_epsg(4978), always_xy=True)
    ecef2lla = Transformer.from_crs(CRS.from_epsg(4978), CRS.from_epsg(4979), always_xy=True)

    P = lla2ecef.transform(*sampling)
    P = ecef_to_enu(P, ref)

    # 全 3D 距离
    d3 = np.linalg.norm(M.vertices - P, axis=1)
    # 平面距离（常用来验 GCP / 曝光点是否落在视野内）
    d2 = np.linalg.norm((M.vertices - P)[:, :2], axis=1)
    i = int(d3.argmin())
    print(f"最近顶点: 3D={d3[i]:.2f} m  水平={d2[i]:.2f} m  "
          f"高差={(M.vertices[i][2]-P[2]):.2f} m")
    # 期望：3D ≈ 航高（~115），水平 ≈ 十几~几十米

    # 载入烘焙后的单 mesh
    scene = o3d.t.geometry.RaycastingScene()
    scene.add_triangles(o3d.t.geometry.TriangleMesh.from_legacy(M))

    def ground_height(lon, lat, alt=500.0, max_len=1000.0):
        """给定经纬度，从 start_alt 竖直向下打射线，返回命中点的椭球高（米）；未命中 → None。"""
        xyz = lla2ecef.transform(lon, lat, alt)
        p0 = ecef_to_enu(xyz, ref)
        down = np.array([0.0, 0.0, -1.0], dtype=np.float64)   # ENU 的“椭球法向向下”
        # down = -p0 / np.linalg.norm(p0)                     # ECEF 的“地心向下”

        ray = np.hstack([p0, down]).reshape(1, 6).astype(np.float32)
        out = scene.cast_rays(o3d.core.Tensor(ray))
        t = float(out['t_hit'].numpy()[0])
        if not np.isfinite(t) or t > max_len:
            return None

        p_hit_enu  = p0 + down * t
        p_hit_ecef = enu_to_ecef(p_hit_enu, ref)
    
        return float(ecef2lla.transform(*p_hit_ecef)[2])

    # 该处的真实地面椭球高
    g = ground_height(*sampling[:2])
    print(f"采样点地面高 = {g:.2f} m  (真实地面椭球高; 不是采样高度)")
    print(f"相机航高     ≈ {sampling[2] - g:.2f} m  (期望与采样航高/最近顶点距离一致)")

    # ------------------ 裁剪 ------------------
    center = (sampling[1], sampling[0], sampling[2])
    radius = 300.0

    M_crop, info = crop_by_center_radius(
        M, ref, center, radius,
        u_range=(len_range := (-200.0, 200.0)),  # 高程范围（相对 ref）
        crop_by_vertex=False,
        verbose=True,
    )

    V = np.asarray(M_crop.vertices)
    # 用 enu_to_ecef + ecef2lla 反算经纬高
    ecef2lla = Transformer.from_crs(CRS.from_epsg(4978), CRS.from_epsg(4979), always_xy=True)
    lla = ecef2lla.transform(*enu_to_ecef(V, ref).T)
    print('lat range:', np.min(lla[1]), np.max(lla[1]))
    print('lon range:', np.min(lla[0]), np.max(lla[0]))
