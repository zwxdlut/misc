import os
import glob
import subprocess
from pathlib import Path

import numpy as np
import open3d as o3d
import xmltodict
from pyproj import Transformer, CRS


def osgb_tiles_to_objs(
        root_dir, out_dir, pattern="**/*.osgb",
        skip_root_lod=True, verbose=True,
    ):
    """
    递归转换 root_dir 下所有 .osgb 为 .obj，保持相对目录层级。

    root_dir : 输入根目录，例如 .../terra_osgbs
    out_dir  : 输出根目录，内部会镜像 root_dir 的子目录结构
    pattern  : 递归匹配模式，默认 "**/*.osgb"
    skip_root_lod : 跳过根目录下直接存放的 osgb（如 Block.osgb 这类 PagedLOD 索引）
    """
    root_dir = os.path.abspath(root_dir)
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    tiles = sorted(glob.glob(os.path.join(root_dir, pattern), recursive=True))
    if not tiles:
        raise FileNotFoundError(f"未找到 osgb：{root_dir}/{pattern}")

    if skip_root_lod:
        tiles = [t for t in tiles
                 if os.path.relpath(t, root_dir) != os.path.basename(t)]

    objs = []
    n = len(tiles)
    for i, t in enumerate(tiles, 1):
        rel = os.path.relpath(t, root_dir)             # 例如 BlockA/Tile_xxx.osgb
        rel_dir = os.path.dirname(rel)                 # 例如 BlockA
        name = os.path.splitext(os.path.basename(t))[0]

        target_dir = os.path.join(out_dir, rel_dir) if rel_dir else out_dir
        os.makedirs(target_dir, exist_ok=True)

        out = os.path.join(target_dir, f"{name}.obj")
        if verbose:
            print(f"[{i}/{n}] {rel} -> {os.path.relpath(out, out_dir)}")

        if not os.path.exists(out):
            try:
                subprocess.run(["osgconv", t, out], check=True)
            except subprocess.CalledProcessError as e:
                print(f"  [WARN] 转换失败：{t} ({e})")
                continue            # 不中断整体流程
        objs.append(out)

    if verbose:
        print(f"完成：{len(objs)}/{n} 个 tile")
    return objs


def count_degenerate(M, area_eps=1e-12):
    """数零面积（退化）三角形。"""
    V = np.asarray(M.vertices)
    F = np.asarray(M.triangles)
    a, b, c = V[F[:, 0]], V[F[:, 1]], V[F[:, 2]]
    area2 = np.linalg.norm(np.cross(b - a, c - a), axis=1)   # 2 × 面积
    return int((area2 <= area_eps).sum())


def read_geometry_only(obj_path):
    """
    只读几何，剥离纹理/UV。
    enable_post_processing=False 避免 Open3D 自动做合并/去重（我们统一在最后做）。
    """
    m = o3d.io.read_triangle_mesh(obj_path, enable_post_processing=False)
    if len(m.triangles) == 0:
        return None
    m.triangle_uvs = o3d.utility.Vector2dVector()   # 关键：剥掉 UV
    m.textures = []                                 # 关键：丢掉贴图引用
    n_deg = count_degenerate(m)
    if n_deg > 0:
        print(f"[read] {obj_path}: {n_deg} 个退化面（源数据自带）")
    return m


def merge_objs(
        objs,
        simplify_ratio=1.0,
        merge_eps=1e-4,
        out_path=None,
        overwrite=True,
        verbose=True,
    ):
    """把所有 OBJ 的几何拼成一个无 UV 的 TriangleMesh。"""
    verts, tris, offset = [], [], 0
    n_total = len(objs)     # 输入总数
    n_used  = 0             # 实际有几何、被计入的数量

    for p in objs:
        m = read_geometry_only(p)
        if m is None:                       # 空 OBJ 或读取失败
            if verbose:
                print(f"[merge] 跳过（无几何）：{p}")
            continue
        v = np.asarray(m.vertices,  dtype=np.float64)
        f = np.asarray(m.triangles, dtype=np.int64) + offset
        verts.append(v); tris.append(f)
        offset += len(v)
        n_used += 1

    if not tris:
        raise RuntimeError(
            f"没有任何有效几何（输入 {n_total} 个 obj），"
            "检查 osgconv 是否真的展开了 PagedLOD"
        )

    V = np.ascontiguousarray(np.vstack(verts))
    F = np.ascontiguousarray(np.vstack(tris))

    M = o3d.geometry.TriangleMesh(
        o3d.utility.Vector3dVector(V),
        o3d.utility.Vector3iVector(F),
    )
    # 顶点合并（跨 tile 边界的近乎重合点）
    M.merge_close_vertices(merge_eps)      # 塌陷（可能产生退化）
    # M 无 UV → 下面三个函数不会报警
    M.remove_degenerate_triangles()        # 去退化
    M.remove_duplicated_triangles()        # 去重复（塌陷还可能让两个三角形变成同三个索引）
    M.remove_duplicated_vertices()         # 去孤立
    print(f"[merge] 退化面剩余：{count_degenerate(M)}")   # 期望 = 0

    n_raw_verts = len(M.vertices)
    n_raw_tris  = len(M.triangles)

    if simplify_ratio < 1.0:
        target = max(int(n_raw_tris * simplify_ratio), 1000)
        M = M.simplify_quadric_decimation(target)

    M.compute_vertex_normals()

    if verbose:
        msg = (
            f"[merge] {n_used}/{n_total} obj 合并完成  "
            f"raw={n_raw_verts} verts / {n_raw_tris} tris → "
            f"final={len(M.vertices)} verts / {len(M.triangles)} tris  "
            f"(simplify_ratio={simplify_ratio})"
        )
        if n_used < n_total:
            msg += f"  [警告] {n_total - n_used} 个 obj 无几何，已跳过"
        print(msg)

    if out_path is not None:
        out_path = Path(out_path)
        if out_path.exists() and not overwrite:
            raise FileExistsError(f"成果物已存在：{out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)

        if not o3d.io.write_triangle_mesh(str(out_path), M):
            raise IOError(f"写盘失败：{out_path}")

        if verbose:
            print(f"[merge] 已保存 → {out_path}")

    return M


def parser_metadata(path):
    """解析 metadata.xml """
    with open(path, encoding="utf-8") as f:
        d = xmltodict.parse(f.read())

    srs = d["ModelMetadata"]["SRS"]                                 # "EPSG:32651"
    x, y, z = map(float, d["ModelMetadata"]["SRSOrigin"].split(","))
    color = d["ModelMetadata"]["Texture"]["ColorSource"]            # "Visible"

    return srs, (x, y, z), color


def bake_osgbs(root_dir, out_dir):
    """
    转换 root_dir 下所有 .osgb 为 .obj，合并为一个 TriangleMesh，并保存为 .ply。

    参数:
        root_dir: 输入根目录
        out_dir : 输出根目录

    返回:
        TriangleMesh, 参考点经纬度 (lat, lon, alt)
    """
    objs = osgb_tiles_to_objs(root_dir, f"{out_dir}/objs")
    mesh = merge_objs(objs, out_path=f"{out_dir}/merged.ply")

    # 解析 metadata
    path = f"{root_dir}/metadata.xml"
    if not os.path.isfile(path):
        raise RuntimeError(f"{root_dir} 下不存在 metadata.xml!")

    srs, ref_utm, _ = parser_metadata(path)
    epsg = int(srs.split(':')[-1])
    crs_utm = CRS.from_epsg(epsg)
    crs_wgs = CRS.from_epsg(4979) # WGS84 3D → 返回 (lon, lat, h)
    print(f"[bake] ref {crs_utm.name}: {ref_utm}")
    transformer = Transformer.from_crs(crs_utm, crs_wgs, always_xy=True)
    lon, lat, alt = transformer.transform(*ref_utm)
    print(f"[bake] ref WGS84: lat={lat:.8f}, lon={lon:.8f}, alt={alt:.3f}")

    return mesh, (lat, lon, alt)


if __name__ == "__main__":
    # 转换 osgb 为 obj
    objs = osgb_tiles_to_objs(
        root_dir="/ext/data/3d_model/fk-jichang/terra_osgbs",
        out_dir="/ext/data/3d_model/fk-jichang/objs",
    )

    # 合并 + 清理 + 简化
    M = merge_objs(objs, out_path="/ext/data/3d_model/fk-jichang/merged.ply")
    # 坐标量级 UTM 应该 ~1e5，SfM 局部应该 ~1e2
    print("bbox:", M.get_min_bound(), M.get_max_bound())
