"""勾选批量入库的后台执行体。

**为什么单独抽出来**：原先这段循环写在 ``review_page.batch_confirm_checked`` 里，
直接在 GUI 主线程逐条调用 ``approve_drawing_admission``（每条都要移文件、算哈希、
提交事务）。11 条就能把界面冻住十几秒，期间整个软件点不动——用户反馈"入库像一条一条入的、
软件整个用不了"，说的就是这里。

抽出到独立服务后：
- 由后台线程调用，主线程只负责显示进度；
- 失败原因不再统一压成「输入内容格式不正确」，改为保留业务原文（见 ``describe_failure``）。

不改任何入库判定逻辑：门槛、版本校验、图组校验、恢复保护全部原样保留。
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Optional

from core.admission import AdmissionRecoveryError
from core.database import LOCKED_REVIEW_STATUSES
from modules.void_detector import VOID_STATUS_VALID, normalize_void_status


def describe_failure(exc: BaseException) -> str:
    """把入库异常转成可展示的原因，优先保留业务中文原文。

    业务层抛的 ValueError 消息本身就是给人看的中文（"图号不能为空，无法通过审核正式入库"
    "正式库与暂存区必须是独立目录" 等），此前被 ``friendly_exception`` 统一映射成
    "输入内容格式不正确，请检查后重试"，把唯一可行动的信息丢掉了。
    这里规则很简单：含中文就直接展示原文；纯英文才退回"类型名: 内容"，
    至少也能看出是 FileNotFoundError 还是 PermissionError。
    """
    text = str(exc or "").strip()
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def _parse_meta(raw: Any) -> Dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


class BatchAdmissionService:
    """把「勾选确认」的候选逐组入库；结果集中返回，供界面一次性汇总。"""

    def __init__(
        self,
        db,
        *,
        official_library_dir: Any,
        pending_review_dir: Any,
        safety_guard: Any = None,
    ) -> None:
        self.db = db
        self.official_library_dir = official_library_dir
        self.pending_review_dir = pending_review_dir
        self.safety_guard = safety_guard

    def approve(
        self,
        ready_ids: Iterable[int],
        versions: Dict[int, int],
        *,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
    ) -> Dict[str, Any]:
        """逐组入库。

        ``progress_cb(done, total, text)`` 仅用于界面进度，不参与业务判断。
        返回 ``{confirmed, failures, stopped, last_approved_id}``；
        ``failures`` 为可直接展示的中文原因列表（含图纸 id）。
        """
        ready = [int(i) for i in ready_ids]
        total = len(ready)
        confirmed_cnt = 0
        failures: List[str] = []
        failure_details: List[Dict[str, Any]] = []
        stopped = False
        last_approved_id: Optional[int] = None
        seen: set[int] = set()

        for index, drawing_id in enumerate(ready, start=1):
            if progress_cb:
                try:
                    progress_cb(index - 1, total, f"正在入库第 {index}/{total} 组…")
                except Exception:
                    pass
            if drawing_id in seen:
                continue
            try:
                item = self.db.get_drawing(drawing_id)
                if not item:
                    raise ValueError("确认的记录已被删除")

                # 图号为空是最常见的失败原因，而且信息量最大：
                # 被 S2 阻断的单元按设计不写"确认图号"（放行前严禁写入），
                # 所以「阻断退回待审」放回来之后，图号仍然是空的。
                # 上游 approve_drawing_admission 会抛"图号不能为空"，
                # 但那是逐条撞墙；这里提前判定，给出能直接照做的说明。
                if not str(item.get("drawing_no") or "").strip():
                    raise ValueError("图号为空——请先在右侧填写图号并保存，再入库")

                members = self.db.get_drawing_group(drawing_id)
                seen.update(int(m["id"]) for m in members)

                if any(
                    m["id"] not in versions or m["version"] != versions[m["id"]]
                    for m in members
                ):
                    raise ValueError("图组在确认后发生变化，请重新检查")

                for member in members:
                    meta = _parse_meta(member.get("metadata_json", "{}"))
                    if (
                        member["review_status"] in LOCKED_REVIEW_STATUSES
                        or normalize_void_status(member.get("void_status")) != VOID_STATUS_VALID
                        or not meta.get("integrity_ok", True)
                        or "duplicate_no" in meta.get("anomaly_flags", [])
                    ):
                        raise ValueError("图组包含需单独核对的成员")

                self.db.approve_drawing_admission(
                    drawing_id,
                    new_drawing_no=str(item.get("drawing_no") or ""),
                    official_library_dir=self.official_library_dir,
                    pending_review_dir=self.pending_review_dir,
                    safety_guard=self.safety_guard,
                    action="batch_confirm",
                    comment="工作台批量确认并整组入库",
                    expected_version=int(item["version"]),
                    expected_group_versions={
                        int(m["id"]): int(m["version"]) for m in members
                    },
                    allow_cross_volume=True,
                )
                last_approved_id = drawing_id
                confirmed_cnt += len(members)
            except Exception as exc:  # noqa: BLE001 - 逐组隔离，单组失败不中断整批
                reason = describe_failure(exc)
                failures.append(f"#{drawing_id}：{reason}")
                failure_details.append({"id": int(drawing_id), "reason": reason})
                if isinstance(exc, AdmissionRecoveryError):
                    # 恢复未完成时必须停下，避免在文件状态不确定时继续写入
                    stopped = True
                    break

        if progress_cb:
            try:
                progress_cb(total, total, "入库处理完毕")
            except Exception:
                pass

        return {
            "confirmed": confirmed_cnt,
            "failures": failures,
            "failure_details": failure_details,
            "stopped": stopped,
            "last_approved_id": last_approved_id,
        }
