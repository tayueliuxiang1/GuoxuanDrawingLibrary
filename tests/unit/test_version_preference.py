"""同源同图号新旧版择优单元测试。

覆盖：
1. 新旧版明确（旧版日期早、新版唯一带 ▲）→ 选新版，旧版 suspected_void；
2. 日期缺失 → 不触发；
3. 日期相同/旧版反而更新 → 不触发；
4. 无变更符号 / 多单元都带变更符号 → 不触发；
5. 内容相同（同源孪生）→ 不触发；
6. 跨源（不同 sha256）→ 不触发；
7. 不同图号 → 不触发；
8. extract_version_info 对多种日期写法的解析。
"""

from __future__ import annotations

from modules.split_models import DrawingNoCandidate, SplitDrawingUnit
from core.agent.version_preference import (
    apply_version_preference,
    extract_version_info,
)


def _unit(
    uid: str,
    no: str,
    sha: str,
    texts: list[str],
    *,
    review_status: str = "auto_confirmed",
    fmt: str = "dwg",
) -> SplitDrawingUnit:
    return SplitDrawingUnit(
        unit_id=uid,
        original_filename="DJ2231型材图纸20230404.dwg",
        source_file=f"/fake/DJ2231型材图纸20230404.{fmt}",
        source_sha256=sha,
        split_location=f"ModelSpace#FramelessCluster{uid}",
        file_format=fmt,
        candidates=[
            DrawingNoCandidate(
                raw_value=no,
                normalized_value=no,
                source_type="title_block",
                confidence=0.92,
            )
        ],
        confirmed_drawing_no=no,
        review_status=review_status,
        recognition_evidence={"raw_native_texts": [{"text": t} for t in texts]},
    )


def test_newer_with_change_marker_wins_older_becomes_suspected_void() -> None:
    old = _unit(
        "u_old",
        "XL-DJ2231-01",
        "sha_same",
        ["XL-DJ2231-01", "2022-11-23", "底板", "尺寸 A", "尺寸 B"],
    )
    new = _unit(
        "u_new",
        "XL-DJ2231-01",
        "sha_same",
        ["XL-DJ2231-01", "2023-4-12", "▲：变更尺寸", "底板", "尺寸 C", "尺寸 D", "尺寸 E"],
    )

    stats = apply_version_preference([old, new])

    assert stats["preferred_groups"] == 1
    assert stats["superseded_units"] == 1
    assert new.confirmed_drawing_no == "XL-DJ2231-01"
    assert new.review_status == "auto_confirmed"
    assert new.recognition_evidence["version_preference"]["role"] == "preferred_newer"
    assert old.is_void is True
    assert old.void_status == "suspected_void"
    assert old.review_status == "void"
    assert "void_drawing" in old.anomaly_flags
    assert "superseded_old_version" in old.anomaly_flags
    assert old.void_evidence["winner_unit_id"] == "u_new"
    assert old.recognition_evidence["version_preference"]["role"] == "superseded_old"


def test_missing_date_does_not_trigger() -> None:
    old = _unit("u_old", "XL-DJ2231-01", "sha_same", ["XL-DJ2231-01", "底板", "尺寸 A"])
    new = _unit(
        "u_new",
        "XL-DJ2231-01",
        "sha_same",
        ["XL-DJ2231-01", "2023-4-12", "▲变更", "尺寸 B", "尺寸 C", "尺寸 D"],
    )
    stats = apply_version_preference([old, new])
    assert stats["preferred_groups"] == 0
    assert stats["skipped_missing_date"] == 1
    assert old.is_void is False


def test_same_or_reversed_date_does_not_trigger() -> None:
    old = _unit(
        "u_old",
        "XL-DJ2231-01",
        "sha_same",
        ["2023-04-12", "底板", "尺寸 A", "尺寸 B", "尺寸 C"],
    )
    new = _unit(
        "u_new",
        "XL-DJ2231-01",
        "sha_same",
        ["2023-04-12", "▲变更", "底板", "尺寸 D", "尺寸 E", "尺寸 F"],
    )
    stats = apply_version_preference([old, new])
    assert stats["preferred_groups"] == 0
    assert stats["skipped_date_not_newer"] == 1

    # 旧版日期反而更晚：带变更符号者不是最新 → 不触发
    old2 = _unit(
        "u_old2",
        "XL-DJ2231-01",
        "sha_same",
        ["2024-01-01", "尺寸 A", "尺寸 B", "尺寸 C"],
    )
    new2 = _unit(
        "u_new2",
        "XL-DJ2231-01",
        "sha_same",
        ["2023-04-12", "▲变更", "尺寸 D", "尺寸 E", "尺寸 F"],
    )
    stats2 = apply_version_preference([old2, new2])
    assert stats2["preferred_groups"] == 0
    assert stats2["skipped_date_not_newer"] == 1


def test_change_marker_ambiguous_does_not_trigger() -> None:
    # 都带变更符号 → 无法唯一选出新版
    a = _unit(
        "u_a",
        "XL-DJ2231-01",
        "sha_same",
        ["2022-01-01", "▲", "尺寸 A", "尺寸 B", "尺寸 C"],
    )
    b = _unit(
        "u_b",
        "XL-DJ2231-01",
        "sha_same",
        ["2023-01-01", "▲", "尺寸 D", "尺寸 E", "尺寸 F"],
    )
    stats = apply_version_preference([a, b])
    assert stats["preferred_groups"] == 0
    assert stats["skipped_change_ambiguous"] == 1

    # 都不带变更符号
    a2 = _unit(
        "u_a2", "XL-DJ2231-01", "sha_same",
        ["2022-01-01", "尺寸 A", "尺寸 B", "尺寸 C"],
    )
    b2 = _unit(
        "u_b2", "XL-DJ2231-01", "sha_same",
        ["2023-01-01", "尺寸 D", "尺寸 E", "尺寸 F"],
    )
    stats2 = apply_version_preference([a2, b2])
    assert stats2["preferred_groups"] == 0
    assert stats2["skipped_change_ambiguous"] == 1


def test_identical_content_twin_does_not_trigger() -> None:
    texts = ["2022-11-23", "▲变更", "底板", "尺寸 A", "尺寸 B", "尺寸 C", "尺寸 D"]
    a = _unit("u_a", "XL-DJ2231-01", "sha_same", texts)
    b = _unit("u_b", "XL-DJ2231-01", "sha_same", texts)
    stats = apply_version_preference([a, b])
    assert stats["preferred_groups"] == 0
    assert a.is_void is False
    assert b.is_void is False


def test_cross_source_does_not_trigger() -> None:
    old = _unit(
        "u_old", "XL-DJ2231-01", "sha_A",
        ["2022-11-23", "尺寸 A", "尺寸 B", "尺寸 C"],
    )
    new = _unit(
        "u_new", "XL-DJ2231-01", "sha_B",
        ["2023-04-12", "▲变更", "尺寸 D", "尺寸 E", "尺寸 F"],
    )
    stats = apply_version_preference([old, new])
    assert stats["preferred_groups"] == 0
    assert old.is_void is False


def test_different_drawing_no_does_not_trigger() -> None:
    a = _unit(
        "u_a", "XL-DJ2231-01", "sha_same",
        ["2022-11-23", "尺寸 A", "尺寸 B", "尺寸 C"],
    )
    b = _unit(
        "u_b", "XL-DJ2231-02", "sha_same",
        ["2023-04-12", "▲变更", "尺寸 D", "尺寸 E", "尺寸 F"],
    )
    stats = apply_version_preference([a, b])
    assert stats["preferred_groups"] == 0
    assert a.is_void is False


def test_extract_version_info_date_formats() -> None:
    u = _unit(
        "u_x", "X", "sha",
        [
            "2023年4月12日",
            "2024.08.09",
            "2025/6/7",
            "▲：变更尺寸",
        ],
    )
    info = extract_version_info(u)
    assert info["latest_date"] == "2025-06-07"
    assert info["has_change_marker"] is True
    assert "2023-04-12" in info["signature_dates"]
    assert "2024-08-09" in info["signature_dates"]
