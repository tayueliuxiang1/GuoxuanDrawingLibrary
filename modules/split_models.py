"""工程图纸智能拆分通用数据模型（Milestone 1 沙箱版本）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class FrameBox:
    """图纸外图框与标题栏 ROI 区域坐标。"""

    x1: float
    y1: float
    x2: float
    y2: float
    source_space: str = "Model"  # Model | Layout:<name> | PDF:Page<n>
    detection_method: str = "polyline_rect"
    title_block_roi: Optional[List[float]] = None  # [tx1, ty1, tx2, ty2]

    @property
    def width(self) -> float:
        return abs(self.x2 - self.x1)

    @property
    def height(self) -> float:
        return abs(self.y2 - self.y1)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "x1": round(self.x1, 3),
            "y1": round(self.y1, 3),
            "x2": round(self.x2, 3),
            "y2": round(self.y2, 3),
            "width": round(self.width, 3),
            "height": round(self.height, 3),
            "source_space": self.source_space,
            "detection_method": self.detection_method,
            "title_block_roi": [round(v, 3) for v in self.title_block_roi]
            if self.title_block_roi
            else None,
        }


@dataclass
class DrawingNoCandidate:
    """多来源图号候选及证据明细（支持结构化 Track A 与语义 Track B）。"""

    raw_value: str
    normalized_value: str
    source_type: str  # cad_attribute | cad_attdef | cad_text | cad_block_text | cad_mleader | title_block | pdf_text | ocr | filename | ai_deepseek | manual
    confidence: float
    evidence_text: str = ""
    bbox: Optional[List[float]] = None
    track: str = "structured"  # structured | semantic
    code_level: str = "full_drawing_no"  # full_drawing_no | project_plus_part_name | project_prefix_only | chinese_prefix_code
    project_code: str = ""
    part_name: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SplitDrawingUnit:
    """单张拆分后的图纸记录与完整性元数据。"""

    unit_id: str
    original_filename: str
    source_file: str
    source_sha256: str
    split_location: str
    file_format: str  # dwg | dxf | pdf
    output_file_path: str = ""
    output_sha256: str = ""
    thumbnail_path: str = ""
    drawing_title: str = ""
    revision: str = ""
    frame_bbox: Optional[FrameBox] = None
    title_block_bbox: Optional[List[float]] = None
    preview_size: Optional[List[int]] = None
    frame_norm_bbox: Optional[List[float]] = None
    title_norm_bbox: Optional[List[float]] = None
    candidates: List[DrawingNoCandidate] = field(default_factory=list)
    recognition_evidence: Dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    recognition_method: str = "deterministic"
    confirmed_drawing_no: str = ""
    is_void: bool = False
    is_frameless: bool = False
    is_duplicate: bool = False
    anomaly_flags: List[str] = field(default_factory=list)
    review_status: str = "pending_review"  # auto_confirmed | pending_review | confirmed | rejected | void
    integrity_ok: bool = True
    error_message: str = ""
    void_status: str = "valid"  # valid | suspected_void | void
    void_evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "unit_id": self.unit_id,
            "original_filename": self.original_filename,
            "source_file": self.source_file,
            "source_sha256": self.source_sha256,
            "split_location": self.split_location,
            "file_format": self.file_format,
            "output_file_path": self.output_file_path,
            "output_sha256": self.output_sha256,
            "thumbnail_path": self.thumbnail_path,
            "drawing_title": self.drawing_title,
            "revision": self.revision,
            "frame_bbox": self.frame_bbox.to_dict() if self.frame_bbox else None,
            "title_block_bbox": self.title_block_bbox,
            "preview_size": self.preview_size,
            "frame_norm_bbox": self.frame_norm_bbox,
            "title_norm_bbox": self.title_norm_bbox,
            "candidates": [c.to_dict() for c in self.candidates],
            "recognition_evidence": self.recognition_evidence,
            "confidence": round(self.confidence, 4),
            "recognition_method": self.recognition_method,
            "confirmed_drawing_no": self.confirmed_drawing_no,
            "is_void": self.is_void,
            "void_status": self.void_status,
            "void_evidence": self.void_evidence,
            "is_frameless": self.is_frameless,
            "is_duplicate": self.is_duplicate,
            "anomaly_flags": list(self.anomaly_flags),
            "review_status": self.review_status,
            "integrity_ok": self.integrity_ok,
            "error_message": self.error_message,
        }


@dataclass
class SplitBatchResult:
    """一次批量拆分任务的聚合输出报告。"""

    task_id: str
    run_dir: str
    units: List[SplitDrawingUnit] = field(default_factory=list)
    anomalies: List[Dict[str, Any]] = field(default_factory=list)
    filtered_pages_or_layouts: List[Dict[str, Any]] = field(default_factory=list)
    manifest_csv_path: str = ""
    recognition_json_path: str = ""
    anomaly_report_path: str = ""
    sha256_manifest_path: str = ""
    db_drawing_ids: List[int] = field(default_factory=list)
