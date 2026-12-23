import math
from typing import List
from pyproj import Transformer

import numpy as np
from scipy.spatial.transform import Rotation

# =========================================================
# WGS84（经纬高） / end / enu <-> ECEF
# =========================================================
WGS84_A = 6378137.0                     # 长半轴
WGS84_F = 1.0 / 298.257223563           # 扁率
WGS84_E2 = WGS84_F * (2.0 - WGS84_F)    # 第一偏心率平方
WGS84_B = WGS84_A * (1.0 - WGS84_F)     # 短半轴


def lla_to_ecef(lat, lon, h):
    """经纬高 -> ECEF

    参数:
        lat, lon: 纬度、经度 (deg)
        h: 椭球高 (m)

    返回:
        X, Y, Z: ECEF 坐标 (m)
    """
    lat_rad = np.deg2rad(lat)
    lon_rad = np.deg2rad(lon)
    sin_lat = np.sin(lat_rad)
    cos_lat = np.cos(lat_rad)
    N = WGS84_A / np.sqrt(1.0 - WGS84_E2 * sin_lat**2)

    X = (N + h) * cos_lat * np.cos(lon_rad)
    Y = (N + h) * cos_lat * np.sin(lon_rad)
    Z = (N * (1.0 - WGS84_E2) + h) * sin_lat
    return np.array([X, Y, Z])


def ecef_to_lla(X, Y, Z, max_iter=10, tol=1e-12):
    """ECEF -> 经纬高

    参数:
        X, Y, Z: ECEF 坐标 (m)
        max_iter: 纬度迭代最大次数
        tol: 纬度迭代收敛阈值 (rad)

    返回:
        lat, lon: 纬度、经度 (deg)
        h: 椭球高 (m)
    """
    lon = np.arctan2(Y, X)
    p = np.hypot(X, Y)

    # 极点附近特殊处理
    if p < 1e-12:
        lat = np.pi / 2 if Z >= 0 else -np.pi / 2
        h = abs(Z) - WGS84_B
        return lat, lon, h

    lat = np.arctan2(Z, p * (1.0 - WGS84_E2))  # 初值

    for _ in range(max_iter):
        sin_lat = np.sin(lat)
        N = WGS84_A / np.sqrt(1.0 - WGS84_E2 * sin_lat**2)
        h = p / np.cos(lat) - N
        lat_new = np.arctan2(Z, p * (1.0 - WGS84_E2 * N / (N + h)))

        if abs(lat_new - lat) < tol:
            lat = lat_new
            break
        lat = lat_new

    sin_lat = np.sin(lat)
    N = WGS84_A / np.sqrt(1.0 - WGS84_E2 * sin_lat**2)
    h = p / np.cos(lat) - N
    return np.rad2deg(lat), np.rad2deg(lon), h


def enu_to_ecef(e, n, u, lat0, lon0, h0):
    """ENU -> ECEF

    参数:
        e, n, u: ENU 坐标 (m)，分别为东、北、天
        lat0, lon0, h0: 参考点经纬高 (deg, deg, m)

    返回:
        X, Y, Z: ECEF 坐标 (m)
    """
    origin = lla_to_ecef(lat0, lon0, h0)

    lat0_rad = np.deg2rad(lat0)
    lon0_rad = np.deg2rad(lon0)
    sin_lat = np.sin(lat0_rad)
    cos_lat = np.cos(lat0_rad)
    sin_lon = np.sin(lon0_rad)
    cos_lon = np.cos(lon0_rad)

    # ENU 三个轴在 ECEF 中的方向
    east  = np.array([-sin_lon,                cos_lon,                0.0])
    north = np.array([-sin_lat * cos_lon,     -sin_lat * sin_lon,      cos_lat])
    up    = np.array([ cos_lat * cos_lon,      cos_lat * sin_lon,      sin_lat])

    R = np.column_stack((east, north, up))   # ENU -> ECEF
    enu = np.array([e, n, u])
    return origin + R @ enu


def ecef_to_enu(X, Y, Z, lat0, lon0, h0):
    """ECEF -> ENU

    参数:
        X, Y, Z: ECEF 坐标 (m)
        lat0, lon0, h0: 参考点经纬高 (deg, deg, m)

    返回:
        e, n, u: ENU 坐标 (m)
    """
    origin = lla_to_ecef(lat0, lon0, h0)
    diff = np.array([X, Y, Z]) - origin

    lat0_rad = np.deg2rad(lat0)
    lon0_rad = np.deg2rad(lon0)
    sin_lat = np.sin(lat0_rad)
    cos_lat = np.cos(lat0_rad)
    sin_lon = np.sin(lon0_rad)
    cos_lon = np.cos(lon0_rad)

    # ENU 三个轴在 ECEF 中的方向
    east  = np.array([-sin_lon,                cos_lon,                0.0])
    north = np.array([-sin_lat * cos_lon,     -sin_lat * sin_lon,      cos_lat])
    up    = np.array([ cos_lat * cos_lon,      cos_lat * sin_lon,      sin_lat])

    e = diff @ east
    n = diff @ north
    u = diff @ up
    return np.array([e, n, u])


def ned_to_ecef(n, e, d, lat0, lon0, h0):
    """NED -> ECEF

    参数:
        n, e, d: NED 坐标 (m)，分别为北、东、地
        lat0, lon0, h0: 参考点经纬高 (deg, deg, m)

    返回:
        X, Y, Z: ECEF 坐标 (m)
    """
    origin = lla_to_ecef(lat0, lon0, h0)

    lat0_rad = np.deg2rad(lat0)
    lon0_rad = np.deg2rad(lon0)
    sin_lat = np.sin(lat0_rad)
    cos_lat = np.cos(lat0_rad)
    sin_lon = np.sin(lon0_rad)
    cos_lon = np.cos(lon0_rad)

    # NED 三个轴在 ECEF 中的方向
    north = np.array([-sin_lat * cos_lon,     -sin_lat * sin_lon,      cos_lat])
    east  = np.array([-sin_lon,                cos_lon,                0.0])
    down  = np.array([-cos_lat * cos_lon,     -cos_lat * sin_lon,     -sin_lat])

    R = np.column_stack((north, east, down))   # NED -> ECEF
    ned = np.array([n, e, d])
    return origin + R @ ned


def ecef_to_ned(X, Y, Z, lat0, lon0, h0):
    """ECEF -> NED

    参数:
        X, Y, Z: ECEF 坐标 (m)
        lat0, lon0, h0: 参考点经纬高 (deg, deg, m)

    返回:
        n, e, d: NED 坐标 (m)，分别为北、东、地
    """
    origin = lla_to_ecef(lat0, lon0, h0)
    diff = np.array([X, Y, Z]) - origin

    lat0_rad = np.deg2rad(lat0)
    lon0_rad = np.deg2rad(lon0)
    sin_lat = np.sin(lat0_rad)
    cos_lat = np.cos(lat0_rad)
    sin_lon = np.sin(lon0_rad)
    cos_lon = np.cos(lon0_rad)

    # NED 三个轴在 ECEF 中的方向
    north = np.array([-sin_lat * cos_lon,     -sin_lat * sin_lon,      cos_lat])
    east  = np.array([-sin_lon,                cos_lon,                0.0])
    down  = np.array([-cos_lat * cos_lon,     -cos_lat * sin_lon,     -sin_lat])

    n = diff @ north
    e = diff @ east
    d = diff @ down
    return np.array([n, e, d])


def enu_to_lla(e, n, u, lat0, lon0, h0=0.0):
    """
    ENU(东,北,天) -> WGS84(纬度°, 经度°, 大地高 m)

    参数
    ----
    e, n, u : float
        ENU 坐标，单位米
    lat0_deg, lon0_deg : float
        ENU 原点的 WGS84 纬度、经度，单位度
    h0 : float
        ENU 原点的大地高，单位米。若未知可设 0。

    返回
    ----
    lat_deg, lon_deg, h : float
        WGS84 纬度、经度（度）与大地高（米）
    """

    X, Y, Z = enu_to_ecef(e, n, u, lat0, lon0, h0)
    lat, lon, h = ecef_to_lla(X, Y, Z)

    return lat, lon, h


def R_ned_to_ecef(lat_deg, lon_deg):
    """NED -> ECEF 旋转矩阵，列向量为 N,E,D 在 ECEF 下的表示"""
    lat = np.deg2rad(lat_deg)
    lon = np.deg2rad(lon_deg)

    sin_lat, cos_lat = np.sin(lat), np.cos(lat)
    sin_lon, cos_lon = np.sin(lon), np.cos(lon)

    north = np.array([-sin_lat * cos_lon, -sin_lat * sin_lon, cos_lat])
    east  = np.array([-sin_lon, cos_lon, 0.0])
    down  = np.array([-cos_lat * cos_lon, -cos_lat * sin_lon, -sin_lat])

    return np.column_stack((north, east, down))


def R_enu_to_ecef(lat_deg, lon_deg):
    """ENU -> ECEF 旋转矩阵，列向量为 E,N,U 在 ECEF 下的表示"""
    lat = np.deg2rad(lat_deg)
    lon = np.deg2rad(lon_deg)

    sin_lat, cos_lat = np.sin(lat), np.cos(lat)
    sin_lon, cos_lon = np.sin(lon), np.cos(lon)

    east  = np.array([-sin_lon, cos_lon, 0.0])
    north = np.array([-sin_lat * cos_lon, -sin_lat * sin_lon, cos_lat])
    up    = np.array([cos_lat * cos_lon, cos_lat * sin_lon, sin_lat])

    return np.column_stack((east, north, up))


# =========================================================
# 旋转矩阵 <-> 欧拉角
# =========================================================
def R_ned_gb_to_euler(R_ned_gb):
    """
    从 云台 (X前, Y右, Z下) -> NED 的旋转矩阵提取 Roll, Pitch, Yaw。
    旋转顺序：Yaw(Z) -> Pitch(Y) -> Roll(X)
    """
    R = np.asarray(R_ned_gb)
    # R = R_z(yaw) @ R_y(pitch) @ R_x(roll)
    pitch = -np.arcsin(np.clip(R[2, 0], -1.0, 1.0))
    if np.abs(np.cos(pitch)) > 1e-6:
        roll = np.arctan2(R[2, 1], R[2, 2])
        yaw  = np.arctan2(R[1, 0], R[0, 0])
    else:
        # 万向节死锁（Pitch = ±90°）
        roll = 0.0
        yaw = np.arctan2(-R[0, 1], R[1, 1])

    yaw_deg   = np.degrees(yaw) % 360
    pitch_deg = np.degrees(pitch)
    roll_deg  = np.degrees(roll)

    return yaw_deg, pitch_deg, roll_deg


def euler_to_R_ned_gb(yaw, pitch, roll):
    """
    云台 -> NED 旋转矩阵。
    约定：
        NED: x=North, y=East, z=Down
        roll 绕 x，pitch 绕 y，yaw 绕 z
        R = Rz(yaw) @ Ry(pitch) @ Rx(roll)
    """
    # 角度转弧度
    yaw, pitch, roll = np.deg2rad([yaw, pitch, roll])
    
    R_x = np.array([
        [1, 0, 0],
        [0, np.cos(roll), -np.sin(roll)],
        [0, np.sin(roll),  np.cos(roll)]
    ])
    R_y = np.array([
        [ np.cos(pitch), 0, np.sin(pitch)],
        [0, 1, 0],
        [-np.sin(pitch), 0, np.cos(pitch)]
    ])
    R_z = np.array([
        [np.cos(yaw), -np.sin(yaw), 0],
        [np.sin(yaw),  np.cos(yaw), 0],
        [0, 0, 1]
    ])

    return R_z @ R_y @ R_x


def camera_origin_in_enu(rvec, t):
    """
    已知 ENU->相机 的旋转向量和平移向量，求相机原点在 ENU 下的坐标。

    参数:
        rvec: (3,) 旋转向量（弧度）
        t: (3,) 平移向量，满足 p_cam = R @ p_enu + t

    返回:
        C_enu: (3,) 相机坐标系原点在 ENU 下的坐标
    """
    rvec = np.asarray(rvec, dtype=float).reshape(3)
    t = np.asarray(t, dtype=float).reshape(3)

    # 旋转向量 -> 旋转矩阵
    R = Rotation.from_rotvec(rvec).as_matrix()   # (3,3)

    # 相机原点在 ENU 下: C = -R^T @ t
    C_enu = -R.T @ t
    return C_enu


# 地表距离
def haversine(lat1, lon1, lat2, lon2, R=6371008.8):
    """输入度，返回米。R 为平均地球半径"""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi  = math.radians(lat2 - lat1)
    dlam  = math.radians(lon2 - lon1)

    a = math.sin(dphi/2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dlam/2)**2
    return 2 * R * math.asin(math.sqrt(a))


# 直线距离
def dist_ecef(lat1, lon1, h1, lat2, lon2, h2):
    return np.linalg.norm(lla_to_ecef(lat1, lon1, h1)
                        - lla_to_ecef(lat2, lon2, h2))


"""
https://juejin.cn/post/7248480842022977597
这里需要注意: 这里都是在全局坐标系下, Web墨卡托的公式与标准球面墨卡托的公式基本相同, “世界坐标”调整为左上角为(0,0), 右下角为(256,256)
"""
class GeoConverter():
    # -------------- 国测局加偏和逆加偏处理功能 start --------------
    pi = 3.1415926535897932384626  # π
    a = 6378245.0  # 长半轴
    ee = 0.00669342162296594323  # 扁率

    @staticmethod
    def transformlat(lng, lat):
        ret = -100.0 + 2.0 * lng + 3.0 * lat + 0.2 * lat * lat + \
            0.1 * lng * lat + 0.2 * math.sqrt(math.fabs(lng))
        ret += (20.0 * math.sin(6.0 * lng * GeoConverter.pi) + 20.0 *
                math.sin(2.0 * lng * GeoConverter.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(lat * GeoConverter.pi) + 40.0 *
                math.sin(lat / 3.0 * GeoConverter.pi)) * 2.0 / 3.0
        ret += (160.0 * math.sin(lat / 12.0 * GeoConverter.pi) + 320 *
                math.sin(lat * GeoConverter.pi / 30.0)) * 2.0 / 3.0
        return ret

    @staticmethod
    def transformlng(lng, lat):
        ret = 300.0 + lng + 2.0 * lat + 0.1 * lng * lng + \
            0.1 * lng * lat + 0.1 * math.sqrt(math.fabs(lng))
        ret += (20.0 * math.sin(6.0 * lng * GeoConverter.pi) + 20.0 *
                math.sin(2.0 * lng * GeoConverter.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(lng * GeoConverter.pi) + 40.0 *
                math.sin(lng / 3.0 * GeoConverter.pi)) * 2.0 / 3.0
        ret += (150.0 * math.sin(lng / 12.0 * GeoConverter.pi) + 300.0 *
                math.sin(lng / 30.0 * GeoConverter.pi)) * 2.0 / 3.0
        return ret

    @staticmethod
    def gcj02_to_wgs84(lng, lat):
        """
        GCJ02(火星坐标系)转GPS84。

        :param lng: 火星坐标系经度
        :param lat: 火星坐标系纬度
        :return:
        """
        dlat = GeoConverter.transformlat(lng - 105.0, lat - 35.0)
        dlng = GeoConverter.transformlng(lng - 105.0, lat - 35.0)
        radlat = lat / 180.0 * GeoConverter.pi
        magic = math.sin(radlat)
        magic = 1 - GeoConverter.ee * magic * magic
        sqrtmagic = math.sqrt(magic)
        dlat = (dlat * 180.0) / ((GeoConverter.a * (1 - GeoConverter.ee)) / (magic * sqrtmagic) * GeoConverter.pi)
        dlng = (dlng * 180.0) / (GeoConverter.a / sqrtmagic * math.cos(radlat) * GeoConverter.pi)
        mglat = lat + dlat
        mglng = lng + dlng
        return lng * 2 - mglng, lat * 2 - mglat

    @staticmethod
    def wgs84_to_gcj02(lon, lat):
        """
        WGS84坐标系转换为GCJ02坐标系。

        :return: GCJ02坐标系的(lon,lat）
        """
        dlat = GeoConverter.transformlat(lon - 105.0, lat - 35.0)
        dlon = GeoConverter.transformlng(lon - 105.0, lat - 35.0)
        rad_lat = lat / 180.0 * GeoConverter.pi
        magic = math.sin(rad_lat)
        magic = 1 - GeoConverter.ee * magic * magic
        sqrt_magic = math.sqrt(magic)
        dlat = (dlat * 180.0) / ((GeoConverter.a * (1 - GeoConverter.ee)) / (magic * sqrt_magic) * GeoConverter.pi)
        dlon = (dlon * 180.0) / (GeoConverter.a / sqrt_magic * math.cos(rad_lat) * GeoConverter.pi)
        mg_lat = lat + dlat
        mg_lon = lon + dlon
        return mg_lon, mg_lat
    # -------------- 国测局加偏和逆加偏处理功能 end --------------

    # -------------- 坐标系转换功能 start --------------
    epsg_cache = {}
    epsg_code = 'epsg:4326'

    @staticmethod
    def find_epsg(lon: float):
        """
        通过给定经纬度坐标找到对应坐标系号
        Args:
            lon: 经度
        Returns:坐标系号字符串
        """
        cn_start_epsg = 32643
        int_lon = math.floor(lon)
        epsg_count = (int_lon - 72) // 6
        current_epsg = cn_start_epsg + epsg_count
        epsg = 'epsg:' + str(current_epsg)
        return epsg

    @staticmethod
    def find_transform(epsg: str):
        if epsg in GeoConverter.epsg_cache:
            wgs84_2_utm, utm_2_wgs84 = GeoConverter.epsg_cache[epsg]
        else:
            wgs84_2_utm = Transformer.from_crs(GeoConverter.epsg_code, epsg, always_xy=True)
            utm_2_wgs84 = Transformer.from_crs(epsg, GeoConverter.epsg_code, always_xy=True)
            GeoConverter.epsg_cache[epsg] = (wgs84_2_utm, utm_2_wgs84)
        return wgs84_2_utm, utm_2_wgs84

    @staticmethod
    def convert_wgs84_utm_point(lon: float, lat: float, epsg: str):
        wgs84_2_utm, _ = GeoConverter.find_transform(epsg)
        x, y = wgs84_2_utm.transform(lon, lat)
        return x, y

    @staticmethod
    def convert_utm_wgs84_point(x: float, y: float, epsg: str):
        _, utm_2_wgs84 = GeoConverter.find_transform(epsg)
        lon, lat = utm_2_wgs84.transform(x, y)
        return lon, lat

    @staticmethod
    def convert_wgs84_utm(lonlats: List[float], epsg: str):
        wgs84_2_utm, _ = GeoConverter.find_transform(epsg)

        lon_list, lat_list = zip(*lonlats)
        lon_list = list(lon_list)
        lat_list = list(lat_list)

        x_list, y_list = wgs84_2_utm.transform(lon_list, lat_list)
        return [(x, y) for x, y in zip(x_list, y_list)]

    @staticmethod
    def convert_utm_wgs84(xys, epsg: str):
        _, utm_2_wgs84 = GeoConverter.find_transform(epsg)

        x_list, y_list = zip(*xys)
        x_list = list(x_list)
        y_list = list(y_list)

        lon_list, lat_list = utm_2_wgs84.transform(x_list, y_list)
        return [(lon, lat) for lon, lat in zip(lon_list, lat_list)]
    # -------------- 坐标系转换功能 start --------------

    # -------------- nds计算功能 start --------------
    @staticmethod
    def wgs84_to_nds_double2int_new(dvalue):
        """
        将double类型转化为int类型。

        :param dvalue: double类型数值
        :return: int类型数值
        """
        ret = math.floor((dvalue * 4294967296) / 360)
        return ret

    @staticmethod
    def nds_to_wgs84_int2double_new(ivalue):
        """
        将int类型转化为double类型。

        :param ivalue: int类型数值
        :return: double类型数值
        """
        ret = ((ivalue * 360) / 4294967296)
        return ret

    @staticmethod
    def calc_morton_code(lon, lat):
        """
        计算莫顿码。

        :param lon: 经度
        :param lat: 纬度
        :return: 莫顿码
        """

        morton_code = 0
        x = lon
        y = lat & 0x7FFFFFFF

        i = 0
        while i < 64:
            lon = x & 0x01
            lat = y & 0x01
            x >>= 1
            y >>= 1

            morton_code |= lon << i
            i += 1
            morton_code |= lat << i
            i += 1

        return morton_code

    @staticmethod
    def calc_tile_id_by_morton(morton_code, level):
        """
        通过莫顿码计算tile id。

        :param morton_code: 莫顿码
        :param level: tile 层级
        :return: 图幅号
        """
        tile_id = (0x1 << (16 + level)) + (morton_code >> (64 - ((level + 1) * 2)))
        return tile_id

    @staticmethod
    def get_tile_id_by_coord(lon, lat, level):
        """
        根据经纬度的坐标信息，获取tile id。

        :param lon:  经度
        :param lat: 纬度
        :return:
        """
        lon_nds = GeoConverter.wgs84_to_nds_double2int_new(lon)
        lat_nds = GeoConverter.wgs84_to_nds_double2int_new(lat)
        morton = GeoConverter.calc_morton_code(lon_nds, lat_nds)  # zdm 0804
        return GeoConverter.calc_tile_id_by_morton(morton, level)
    # -------------- nds计算功能 end --------------
    
    # -------------- 卫片瓦片计算功能 start --------------
    @staticmethod
    def xyz2lonlat(x, y, z):
        """
        瓦片转经纬度。
        """
        n = math.pow(2, z)
        lon = x / n * 360.0 - 180.0
        lat = math.atan(math.sinh(math.pi * (1 - 2 * y / n)))
        lat = lat * 180.0 / math.pi
        return lon, lat

    @staticmethod
    def lonlat2xyz(lon, lat, level):
        """
        经纬度转瓦片。
        """
        n = math.pow(2, level)
        x = ((lon + 180) / 360) * n
        y = (1 - (math.log(math.tan(math.radians(lat)) + (1 / math.cos(math.radians(lat)))) / math.pi)) / 2 * n
        return int(x), int(y)

    def __init__(self, tile_size: int=256) -> None:
        self.R = 6378137 # 地球半径
        self.tile_size = tile_size #瓦片大小

        # 原点偏移量：指地图的原点(左上角)相对于地球的原点(左下角)的偏移量
        self.origin_shift = 2 * math.pi * self.R / 2.0

        # 地图瓦片分辨率
        self.initial_resolution = (2 * math.pi * self.R) / self.tile_size    # 初始分辨率
        self.resolutions = [self.initial_resolution / math.pow(2, level) for level in range(0, 22)] # 所有层级分辨率

    def __del__(self) -> None:
        pass

    # 像素坐标指的是某个局部瓦片图像中的像素坐标，非全局!!!
    def lonlat2pixelxy(self, lon, lat, level):
        """
        经纬度转瓦片图像的像素坐标。
        """
        n = math.pow(2, level)
        pixelx = (lon + 180) / 360 * n * self.tile_size % self.tile_size
        pixely = (1 - math.log(math.tan(math.radians(lat)) + (1 / math.cos(math.radians(lat)))) / 2 / math.pi) * n * self.tile_size % self.tile_size
        return int(pixelx+0.5), int(pixely+0.5)

    # 像素坐标指的是某个局部瓦片图像中的像素坐标，非全局!!!
    def pixelxy2lonlat(self, pixelx, pixely, tilex, tiley, level):
        """
        瓦片图像的像素坐标转经纬度。
        """
        n = math.pow(2, level)
        lon = (tilex + pixelx / self.tile_size) / n * 360 - 180
        lat = math.atan(math.sinh(math.pi - 2 * math.pi * (tiley + pixely / self.tile_size) / n)) * 180 / math.pi
        return lon, lat

    def pixels2meters(self, px, py, level):
        res = self.resolutions[level]
        mx = px * res - self.origin_shift
        my = (math.pow(2, level) * self.tile_size - py) * res - self.origin_shift
        return mx,my

    def meters2pixels(self, mx, my, level):
        res = self.resolutions[level]
        px = (mx + self.origin_shift) / res
        py = (my + self.origin_shift) / res
        py = math.pow(2, level) * self.tile_size - py
        return px, py

    def lonlat2meters(self, lon, lat):
        mx = (lon * self.origin_shift) / 180.0
        my = math.log(math.tan(((90 + lat) * math.pi) / 360.0)) / (math.pi / 180.0)
        my = (my * self.origin_shift) / 180.0
        return mx, my

    def meters2lonlat(self, mx, my):
        lon = (mx / self.origin_shift) * 180.0
        lat = (my / self.origin_shift) * 180.0
        lat = (180 / math.pi) * (2 * math.atan(math.exp((lat * math.pi) / 180.0)) - math.pi / 2.0)
        return lon, lat

    def meters2tile(self, mx, my, level):
        """
        meter --> pixel --> tile
        """
        px, py = self.meters2pixels(mx, my, level)
        return self.pixels2tile(px, py)

    def tile2meters(self, tx, ty, level):
        """
        tile --> pixel --> meter
        """
        px = tx * self.tile_size
        py = ty * self.tile_size
        return self.pixels2meters(px, py, level)

    def tile2pixels(self, tx, ty):
        return tx * self.tile_size, ty * self.tile_size

    def pixels2tile(self, px, py):
        tx = math.floor(math.ceil(px / self.tile_size) - 1)
        ty = math.floor(math.ceil(py / self.tile_size) - 1)
        return tx, ty

    def lonlat2tile(self, lon, lat, level):
        """
        lonlat --> pixel --> tile
        """
        px, py = self.lonlat2pixels(lon, lat, level)
        return self.pixels2tile(px, py)

    def tile2lonlat(self, tx, ty, level):
        """
        tile --> meter --> lonlat
        """
        minX, minY = self.tile2meters(tx, ty, level)
        return self.meters2lonlat(minX, minY)

    def lonlat2pixels(self, lon, lat, level):
        """
        lonlat --> meter --> pixel
        """
        mx, my = self.lonlat2meters(lon, lat)
        return self.meters2pixels(mx, my, level)

    def pixels2lonlat(self, px, py, level):
        """
        pixel --> meter --> lonlat
        """
        meters = self.pixels2meters(px, py, level)
        return self.meters2lonlat(meters[0], meters[1])

    def meters2localpixels(self, mx, my, level):
        """
        全局的米转为局部的像素。
        """
        px, py = self.meters2pixels(mx, my, level)
        px = int(px % self.tile_size + 0.5)
        py = int(py % self.tile_size + 0.5)
        return px, py

    def meters_in_tile(self, mx, my, tile_xyz):
        tile_x, tile_y = self.meters2tile(mx, my, tile_xyz[2])
        if (tile_x == tile_xyz[0]) and (tile_y == tile_xyz[1]):
            return True
        else:
            return False
    # -------------- 卫片瓦片计算功能 end --------------
