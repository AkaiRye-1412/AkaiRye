"""品牌按「数据库索引位置」文件夹判定（2026-12-09 用户口径）。

口径：`D:\\BaiduNetdiskDownload\\ACS资料` 下的所有文档都算 ACS，问 ACS 只在这批里搜。
设置页的品牌枚举已删除，品牌不再手工维护。
"""

from __future__ import annotations

from app.services import branding


def test_brand_from_cjk_adjacent_folder():
    """`ACS资料` → ACS；同时锁住真因：扫描时 rel 剥掉了根名，不是 detect_brand 认不出。"""
    assert branding.brand_from_dir_name("D:/BaiduNetdiskDownload/ACS资料") == "ACS"
    assert branding.detect_brand("acs资料") == "ACS"          # 别名正则吃 CJK，能判
    rel = "【2】程序编写资料/【2-7-PEG触发】PEG配置及示例说明.pdf"
    assert branding.detect_brand(rel) is None                 # 根名被剥 → 只剩这条兜底


def test_brand_from_aliases_and_suffixes():
    assert branding.brand_from_dir_name("D:/资料/高创手册") == "高创"
    assert branding.brand_from_dir_name("D:/资料/Agito文档") == "Agito"
    assert branding.brand_from_dir_name("D:/资料/正运动知识库") == "正运动"
    assert branding.brand_from_dir_name("D:/资料/SPiiPlus教程") == "ACS"


def test_brand_from_path_prefers_deepest_match():
    """越靠近文件的目录优先：子目录点了品牌就用子目录的。"""
    path = "D:/BaiduNetdiskDownload/ACS资料/【2】程序编写资料/【2-7-PEG触发】PEG配置.pdf"
    assert branding.brand_from_path_dirs(path) == "ACS"
    mixed = "D:/资料/Agito/ACS资料/manual.pdf"
    assert branding.brand_from_path_dirs(mixed) == "ACS"


def test_brand_from_path_ignores_filename():
    """只看目录：文件名里的品牌交给 detect_brand（型号/系列更准）。"""
    assert branding.brand_from_path_dirs("D:/资料/无品牌目录/ACSPL手册.pdf") is None


def test_plain_suffix_folder_has_no_brand():
    assert branding.brand_from_dir_name("D:/资料") is None
    assert branding.brand_from_dir_name("D:/资料/文档") is None
    assert branding.brand_from_dir_name("") is None
