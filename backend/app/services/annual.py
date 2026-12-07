"""年检证书领域服务：按批收件、逐证补正、交监察核查与按批号查询。

年检登记过去只支持逐条录入，机构按整批送交证书材料时没有入口。本服务在通用
年检记录之上增加证书维度：

* 一批多证，按批号收件，受理合格的证书，缺件的证书逐证补正；
* 同一电梯同一天的另一检验号是另一张证书，按证号区分，绝不合并；
* 重复送交整批材料时按证号识别，已受理/已办结的证书不再重复受理；
* 交监察核查后，以监察投递队列的持久状态判断「仅入队」还是「已被核查员领走」，
     重启后可以重开核对；已领走的工作必须由原核查员看到更正并交回结论。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

MATERIAL_FIELDS = ["证号", "电梯编号", "检验日期", "检验结论", "检验机构"]
CONDITIONAL_FIELDS = ["不合格项", "整改期限"]

STATUS_DRAFT = "草稿"
STATUS_PENDING = "待补正"
STATUS_ACCEPTED = "已受理"
STATUS_REVIEW = "核查中"
STATUS_DONE = "已办结"
STATUS_REJECTED = "已退回"

MATERIAL_COMPLETE = "齐全"
MATERIAL_MISSING = "缺件"
MATERIAL_CORRECTED = "已补正"

CHECK_QUEUED = "入队"
CHECK_CLAIMED = "已领"
CHECK_RETURNED = "已交回"
CHECK_WITHDRAWN = "已撤回"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _material(values: dict[str, Any]) -> dict[str, Any]:
    """只摘证书材料字段，避免把办理状态混进材料快照。"""
    material = {
        field: values.get(field)
        for field in MATERIAL_FIELDS + CONDITIONAL_FIELDS + ["下次年检", "原件", "检验号"]
    }
    if not _text(material.get("证号")) and _text(material.get("检验号")):
        # 检验号即证书编号，机构材料两种写法都收。
        material["证号"] = _text(material["检验号"])
    return {key: value for key, value in material.items() if value not in (None, "")}


def missing_material(material: dict[str, Any]) -> list[str]:
    """证书能否受理：基础材料齐全；结论不合格时还须有不合格项和整改截止日。"""
    missing = [field for field in MATERIAL_FIELDS if not _text(material.get(field))]
    conclusion = _text(material.get("检验结论"))
    if conclusion and conclusion != "合格":
        missing.extend(
            field for field in CONDITIONAL_FIELDS if not _text(material.get(field))
        )
    return missing


def check_reference(batch: str, certificate: str, round_no: int = 1) -> str:
    raw = f"SUP-{batch}-{certificate}"
    if round_no > 1:
        raw = f"{raw}-R{round_no}"
    safe = "".join(char if char.isalnum() or char in "-_." else "-" for char in raw)
    return safe[:95]


class AnnualService(BaseModuleService):
    MODULE = "annual"
    ENTITY = "年检证书"
    OPERATION_TERM = "受理"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "批号", "证号", "电梯编号", "检验日期", "检验机构", "检验结论",
        "不合格项", "整改期限", "材料状态", "受理时间", "下次年检",
    ]
    REQUIRED_FIELDS = ["证号", "电梯编号", "检验日期", "检验结论", "检验机构"]
    STATUS_ORDER = [
        STATUS_DRAFT, "待确认", "已确认", "已撤回",
        STATUS_ACCEPTED, STATUS_PENDING, STATUS_REVIEW, STATUS_DONE, STATUS_REJECTED,
    ]
    ACTION_RULES = {
        "提交确认": "待确认", "提交年检记录": "已确认", "撤回记录": "已撤回",
        "交监察核查": STATUS_REVIEW, "办结": STATUS_DONE, "退回": STATUS_REJECTED,
    }
    NEGATIVE_ACTIONS = ["撤回记录", "退回"]

    # ------------------------------------------------------------------ 查询
    def get_certificate(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        return self._present(entry) if entry is not None else None

    def batch(self, batch_no: str) -> dict[str, Any]:
        rows = [row for row in store.rows(self.MODULE) if row.get("批号") == batch_no]
        certificates = [self._present(row) for row in rows]
        summary = {
            "总数": len(certificates),
            "已受理": sum(1 for row in certificates if row.get("status") == STATUS_ACCEPTED),
            "待补正": sum(1 for row in certificates if row.get("status") == STATUS_PENDING),
            "核查中": sum(1 for row in certificates if row.get("status") == STATUS_REVIEW),
            "已办结": sum(1 for row in certificates if row.get("status") == STATUS_DONE),
            "已退回": sum(1 for row in certificates if row.get("status") == STATUS_REJECTED),
        }
        return {"批号": batch_no, "汇总": summary, "证书": certificates}

    def _present(self, entry: dict[str, Any]) -> dict[str, Any]:
        """逐证回证号、截至当时的材料和实际责任人。"""
        check = entry.get("核查") or {}
        review = check.get("复核") or {}
        history = []
        if entry.get("受理材料"):
            history.append({
                "阶段": "受理", "时间": entry.get("受理时间"),
                "材料": entry["受理材料"], "责任人": entry.get("受理人"),
            })
        for record in entry.get("补正记录") or []:
            history.append({
                "阶段": "补正", "时间": record.get("时间"),
                "材料": record.get("材料"), "责任人": record.get("签出人"),
                "说明": record.get("说明", ""),
            })
        if check.get("送审材料"):
            history.append({
                "阶段": "送审", "时间": check.get("送达时间"),
                "材料": check["送审材料"], "责任人": check.get("领取人"),
            })
        if review.get("送审材料"):
            history.append({
                "阶段": "复核送审", "时间": review.get("送达时间"),
                "材料": review["送审材料"], "责任人": review.get("领取人"),
            })
        last_correction = (entry.get("补正记录") or [{}])[-1]
        return {
            **entry,
            "材料履历": history,
            "责任人": {
                "机构签出": last_correction.get("签出人") or entry.get("签出人"),
                "监察核查": review.get("领取人") or check.get("领取人"),
                "回执人": review.get("回执人") or check.get("回执人"),
            },
        }

    # ------------------------------------------------------------------ 按批收件
    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """单证登记入口：填写证号时按证书收件，旧字段仍可逐条登记。"""
        certificate = _text(values.get("证号"))
        if not certificate:
            return super()._create_entry(values)
        batch_no = _text(values.get("批号")) or "未分批"
        agency = _text(values.get("检验机构"))
        material = _material(values)
        rows = store.rows(self.MODULE)
        outcome = self._receive_one(rows, batch_no, agency, material, values)
        entry = next((row for row in rows if row.get("id") == outcome.get("id")), None)
        return entry, []

    def create_batch(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._create_batch_locked(values)

    def _create_batch_locked(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        batch_no = _text(values.get("批号"))
        agency = _text(values.get("检验机构"))
        if not batch_no:
            return None, "缺少批号，无法按批收件"
        if not agency:
            return None, "缺少检验机构，无法按批收件"
        certificates = values.get("证书") or []
        if not certificates:
            return None, "整批材料中没有证书"

        results: list[dict[str, Any]] = []
        rows = store.rows(self.MODULE)
        for raw in certificates:
            material = _material(raw)
            material.setdefault("检验机构", agency)
            result = self._receive_one(rows, batch_no, agency, material, values)
            results.append(result)
        accepted = sum(1 for item in results if item["结果"] == STATUS_ACCEPTED)
        pending = sum(1 for item in results if item["结果"] == STATUS_PENDING)
        corrected = sum(1 for item in results if item["结果"] == MATERIAL_CORRECTED)
        skipped = sum(1 for item in results if item["结果"] == "已存在")
        message = (
            f"批号{batch_no}收件完成：受理{accepted}证，待补正{pending}证，"
            f"补正{corrected}证，既有证书{skipped}证未重复受理"
        )
        return {
            "批号": batch_no,
            "检验机构": agency,
            "总数": len(results),
            "汇总": {"已受理": accepted, "待补正": pending,
                     "已补正": corrected, "已存在": skipped},
            "证书": results,
        }, message

    def _receive_one(
        self, rows: list[dict[str, Any]], batch_no: str, agency: str,
        material: dict[str, Any], values: dict[str, Any],
    ) -> dict[str, Any]:
        certificate = _text(material.get("证号"))
        if not certificate:
            return {"证号": None, "结果": "缺证号", "说明": "证书材料缺少证号，无法建档"}
        # 证号即检验号，全局唯一：换批号重发同一证也不另立一张。
        existing = next(
            (row for row in rows if row.get("证号") == certificate), None
        )
        if existing is not None:
            # 重发整批：已办/已受理的证书不重复受理；缺件证只在材料补齐时补正。
            if existing.get("status") == STATUS_PENDING:
                merged = {**(existing.get("原始材料") or {}), **material}
                if not missing_material(merged):
                    self._apply_correction(
                        existing, merged, _text(values.get("签出人")) or agency,
                        "机构重发整批时补齐",
                    )
                    return {"id": existing["id"], "证号": certificate,
                            "结果": MATERIAL_CORRECTED, "缺失材料": [],
                            "status": existing.get("status"),
                            "材料状态": existing.get("材料状态")}
                existing["原始材料"] = merged
                existing["缺失材料"] = missing_material(merged)
            return {"id": existing["id"], "证号": certificate, "结果": "已存在",
                    "status": existing.get("status"), "批号": existing.get("批号")}
        missing = missing_material(material)
        entry = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            "status": STATUS_PENDING if missing else STATUS_ACCEPTED,
            "pending": bool(missing),
            "abnormal": False,
            "批号": batch_no,
            "证号": certificate,
            "签出人": _text(values.get("签出人")) or agency,
            "受理人": _text(values.get("收件人")) or agency,
            "受理时间": _now(),
            "材料状态": MATERIAL_MISSING if missing else MATERIAL_COMPLETE,
            "缺失材料": missing,
            "原件": bool(material.get("原件")),
            "原始材料": material,
            "受理材料": dict(material),
            "补正记录": [],
            "核查": {},
        }
        for field in self.LIST_FIELDS:
            entry.setdefault(field, material.get(field))
        entry["受理时间"] = _now()
        rows.append(entry)
        return {"id": entry["id"], "证号": certificate,
                "结果": entry["status"], "status": entry["status"],
                "缺失材料": missing, "材料状态": entry["材料状态"]}

    # ------------------------------------------------------------------ 逐证补正
    def correct(self, entry_id: int, values: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._correct_locked(entry_id, values)

    def _correct_locked(self, entry_id: int, values: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        correction = _material(values.get("材料") or values)
        issuer = _text(values.get("签出人"))
        note = _text(values.get("说明"))
        if not correction and not issuer:
            return None, "补正材料为空"
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if entry.get("status") == STATUS_DONE:
            return None, f"证书{entry.get('证号')}已办结，不再补正"
        if entry.get("status") not in (STATUS_PENDING, STATUS_REJECTED,
                                       STATUS_ACCEPTED, STATUS_REVIEW):
            return None, f"证书{entry.get('证号')}当前为{entry.get('status')}，不接受补正"
        merged = {**(entry.get("原始材料") or {}), **correction}
        issuer = issuer or entry.get("签出人") or ""
        if not issuer:
            return None, "缺少签出人，无法确认更正材料来源"
        missing = missing_material(merged)
        entry.setdefault("补正记录", []).append({
            "时间": _now(), "材料": dict(correction),
            "签出人": issuer, "说明": note,
        })
        entry["原始材料"] = merged
        entry["签出人"] = issuer
        entry["缺失材料"] = missing
        for field in MATERIAL_FIELDS + CONDITIONAL_FIELDS + ["下次年检"]:
            entry[field] = merged.get(field)
        if missing:
            entry["status"] = STATUS_PENDING
            entry["pending"] = True
            entry["材料状态"] = MATERIAL_MISSING
            return self._present(entry), f"补正已收，仍缺{'、'.join(missing)}"
        self._apply_correction(entry, merged, issuer, note)
        return self._present(entry), self._correction_message(entry)

    def _apply_correction(
        self, entry: dict[str, Any], material: dict[str, Any], issuer: str, note: str
    ) -> None:
        """补正获验：未领走的核查撤回办结；已领走的核查留给原核查员复核。"""
        entry["原始材料"] = material
        entry["材料状态"] = MATERIAL_CORRECTED
        entry["缺失材料"] = []
        for field in MATERIAL_FIELDS + CONDITIONAL_FIELDS + ["下次年检"]:
            entry[field] = material.get(field)
        self._reconcile(entry)
        check = entry.setdefault("核查", {})
        review = check.get("复核") or {}
        check_stage = check.get("阶段")
        if review.get("阶段") in (CHECK_CLAIMED, CHECK_QUEUED):
            # 更正复核已送出：再次补正不改变复核在办状态。
            entry["status"] = STATUS_REVIEW
            entry["pending"] = True
            return
        if check_stage == CHECK_CLAIMED:
            entry["status"] = STATUS_REVIEW
            entry["pending"] = True
            if not review:
                self._send_review(entry, issuer, note)
            return
        if (review.get("阶段") == CHECK_RETURNED and not self._returned_ok(review)) or (
            check_stage == CHECK_RETURNED and not self._returned_ok(check)
        ):
            # 上一轮核查结论不合格：补正后重新交监察核查，不能自行办结。
            self._send_check(entry, note)
            entry["status"] = STATUS_REVIEW
            entry["pending"] = True
            return
        # 核查只在队列里、没有人实际领走：办理可以凭补正直接办完。
        if check_stage == CHECK_QUEUED:
            self._retire_check(check.get("任务编号"))
            check["阶段"] = CHECK_WITHDRAWN
            check["撤回原因"] = "补正获验，无需核查"
        elif not check.get("任务编号"):
            check["阶段"] = CHECK_WITHDRAWN
            check["撤回原因"] = "补正获验，未送核查"
        entry["status"] = STATUS_DONE
        entry["pending"] = False
        entry["办结时间"] = entry.get("办结时间") or _now()
        entry["办结原因"] = "补正获验"

    @staticmethod
    def _returned_ok(check: dict[str, Any]) -> bool:
        result = _text(check.get("回执结果"))
        return bool(result) and not any(
            word in result for word in ("不合格", "不符合", "不通过", "退回", "驳回")
        )

    def _correction_message(self, entry: dict[str, Any]) -> str:
        check = entry.get("核查") or {}
        review = check.get("复核") or {}
        if entry.get("status") == STATUS_DONE:
            previous = (entry.get("核查历史") or [{}])[-1]
            if previous.get("阶段") == CHECK_WITHDRAWN:
                return f"证书{entry.get('证号')}补正获验，核查未被领走，已直接办结"
            if previous.get("阶段") == CHECK_RETURNED:
                return f"证书{entry.get('证号')}补正获验，上一轮核查结论不合格，已办结"
            return f"证书{entry.get('证号')}补正获验，办理已办结"
        if review.get("任务编号"):
            return (
                f"证书{entry.get('证号')}补正获验；原核查员{review.get('原核查员') or '未记录'}"
                f"已领走核查{review.get('原任务')}，更正送复核任务{review['任务编号']}，须交回结论"
            )
        return f"证书{entry.get('证号')}补正获验，待交监察核查"

    @staticmethod
    def _retire_check(reference: str | None) -> bool:
        if not reference:
            return False
        from app.dispatch_feature import retire_delivery
        return retire_delivery(reference, "已撤回：补正获验，无需核查")

    # ------------------------------------------------------------------ 交监察核查
    def issue_check(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._issue_check_locked(entry_id)

    def _issue_check_locked(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        material = entry.get("原始材料") or entry
        missing = [field for field in MATERIAL_FIELDS if not _text(material.get(field))]
        if missing:
            return None, f"证书{entry.get('证号')}缺{'、'.join(missing)}，不能交监察核查"
        if entry.get("status") in (STATUS_DONE, STATUS_REJECTED):
            return None, f"证书{entry.get('证号')}当前为{entry.get('status')}，不再交核查"
        check = entry.setdefault("核查", {})
        self._reconcile(entry)
        if check.get("阶段") in (CHECK_QUEUED, CHECK_CLAIMED):
            return self._present(entry), f"核查{check.get('任务编号')}已在{check.get('阶段')}"
        if check.get("阶段") == CHECK_RETURNED and self._returned_ok(check):
            return None, f"证书{entry.get('证号')}核查已交回结论，无需重送"
        self._send_check(entry)
        entry["status"] = STATUS_REVIEW
        entry["pending"] = True
        return self._present(entry), f"证书{entry.get('证号')}已交监察核查，任务{entry['核查']['任务编号']}入队"

    def _send_check(self, entry: dict[str, Any], note: str = "") -> None:
        from app.dispatch_feature import Delivery, enqueue

        check = entry.setdefault("核查", {})
        rounds = entry.setdefault("核查轮次", 0)
        if check.get("任务编号"):
            # 上一轮已有结论或已撤回才归档；仍在办的核查不能被新一轮覆盖。
            if check.get("阶段") in (CHECK_RETURNED, CHECK_WITHDRAWN):
                entry.setdefault("核查历史", []).append(dict(check))
                check.clear()
            else:
                return
        rounds += 1
        entry["核查轮次"] = rounds
        reference = check_reference(entry.get("批号") or "未分批",
                                    entry.get("证号") or str(entry.get("id")),
                                    rounds)
        enqueue(Delivery(reference=reference, message=self._check_message(entry, "初次核查")))
        check.update({
            "任务编号": reference,
            "阶段": CHECK_QUEUED,
            "责任机构": entry.get("检验机构"),
            "送审材料": dict(entry.get("原始材料") or {}),
            "送达时间": _now(),
            "领取人": None,
            "说明": note,
        })

    def _send_review(self, entry: dict[str, Any], issuer: str, note: str) -> None:
        from app.dispatch_feature import Delivery, enqueue

        check = entry.setdefault("核查", {})
        checker = check.get("领取人")
        review = {
            "任务编号": check_reference(entry.get("批号") or "未分批",
                                        entry.get("证号") or str(entry.get("id")), 2),
            "阶段": CHECK_QUEUED,
            "原核查员": checker,
            "原任务": check.get("任务编号"),
            "更正签出人": issuer,
            "说明": note,
            "送审材料": dict(entry.get("原始材料") or {}),
            "送达时间": _now(),
            "领取人": None,
        }
        message = self._check_message(entry, "补正复核")
        message += f"｜原核查员：{checker or '未领取'}｜更正由{issuer}签出"
        enqueue(Delivery(reference=review["任务编号"], message=message))
        check["复核"] = review

    @staticmethod
    def _check_message(entry: dict[str, Any], kind: str) -> str:
        return (
            f"{kind}｜批号{entry.get('批号')}｜证号{entry.get('证号')}｜"
            f"电梯{entry.get('电梯编号')}｜检验日期{entry.get('检验日期')}｜"
            f"结论{entry.get('检验结论')}｜整改期限{entry.get('整改期限') or '—'}"
        )

    # ------------------------------------------------------------------ 办结/退回/重开
    def complete(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._complete_locked(entry_id)

    def _complete_locked(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        missing = missing_material(entry.get("原始材料") or entry)
        if missing:
            return None, f"证书{entry.get('证号')}缺{'、'.join(missing)}，不能办结"
        check = entry.setdefault("核查", {})
        self._reconcile(entry)
        if check.get("阶段") == CHECK_CLAIMED:
            return None, f"证书{entry.get('证号')}的核查{check.get('任务编号')}仍由核查员执行，须交回结论后才能办结"
        review = check.get("复核") or {}
        if review.get("阶段") == CHECK_CLAIMED:
            return None, f"证书{entry.get('证号')}的复核{review.get('任务编号')}仍由核查员执行，须交回结论后才能办结"
        if check.get("阶段") == CHECK_RETURNED:
            self._settle(entry)
            if entry.get("status") != STATUS_DONE:
                return self._present(entry), f"证书{entry.get('证号')}核查结论不合格，已退回"
            return self._present(entry), f"证书{entry.get('证号')}核查已交回结论，办结"
        if check.get("阶段") == CHECK_QUEUED:
            # 只在队列里、没人领走的核查不阻塞办结，但必须在队列里撤回。
            self._retire_check(check.get("任务编号"))
            check["阶段"] = CHECK_WITHDRAWN
            check["撤回原因"] = "证书办结，核查无需领取"
        entry["status"] = STATUS_DONE
        entry["pending"] = False
        entry["办结时间"] = entry.get("办结时间") or _now()
        entry["办结原因"] = entry.get("办结原因") or "人工办结"
        return self._present(entry), f"证书{entry.get('证号')}已办结"

    def reject(self, entry_id: int, reason: str = "") -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._reject_locked(entry_id, reason)

    def _reject_locked(self, entry_id: int, reason: str = "") -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        entry["status"] = STATUS_REJECTED
        entry["pending"] = True
        entry["abnormal"] = True
        entry["退回原因"] = reason
        return self._present(entry), f"证书{entry.get('证号')}已退回"

    def reconcile(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._reconcile_locked(entry_id)

    def _reconcile_locked(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        self._reconcile(entry)
        check = entry.get("核查") or {}
        review = check.get("复核") or {}
        if review.get("阶段") == CHECK_CLAIMED or check.get("阶段") == CHECK_CLAIMED:
            entry["status"] = STATUS_REVIEW
            entry["pending"] = True
        elif review.get("阶段") == CHECK_RETURNED or check.get("阶段") == CHECK_RETURNED:
            self._settle(entry)
        elif entry.get("材料状态") == MATERIAL_CORRECTED:
            # 补正已获验且核查只在队列里（或从未送审）：直接办结。
            if check.get("阶段") == CHECK_QUEUED:
                self._retire_check(check.get("任务编号"))
                check["阶段"] = CHECK_WITHDRAWN
                check["撤回原因"] = "补正获验，无需核查"
            entry["status"] = STATUS_DONE
            entry["pending"] = False
            entry["办结时间"] = entry.get("办结时间") or _now()
            entry["办结原因"] = "补正获验"
        elif entry.get("status") == STATUS_REVIEW:
            entry["pending"] = True
        entry["重启核对时间"] = _now()
        return self._present(entry), f"证书{entry.get('证号')}已重开核对"

    def _reconcile(self, entry: dict[str, Any]) -> None:
        """以监察投递的持久状态为准，恢复重启前未回传的领取情况。"""
        check = entry.get("核查") or {}
        self._sync_stage(check)
        review = check.get("复核") or {}
        self._sync_stage(review)

    @staticmethod
    def _sync_stage(stage: dict[str, Any]) -> None:
        reference = stage.get("任务编号")
        if not reference:
            return
        from app.dispatch_feature import inspect_delivery
        state = inspect_delivery(reference)
        if state is None:
            return
        if state["returned"]:
            stage["阶段"] = CHECK_RETURNED
            stage["回执结果"] = state["result"]
            stage["回执时间"] = state["returned_at"]
            stage["回执人"] = state["worker"]
            stage["领取人"] = stage.get("领取人") or state["worker"]
        elif state["claimed"]:
            stage["阶段"] = CHECK_CLAIMED
            stage["领取人"] = state["worker"]
            stage["领取时间"] = state.get("claimed_at")
        elif stage.get("阶段") not in (CHECK_WITHDRAWN, CHECK_RETURNED):
            stage["阶段"] = CHECK_QUEUED

    def record_check_return(self, reference: str, worker: str, result: str) -> list[int]:
        """监察端交回回执后把结论落到对应证书；重复回送回单幂等。"""
        changed: list[int] = []
        with store.edit(self.MODULE):
            for entry in store.rows(self.MODULE):
                check = entry.get("核查") or {}
                review = check.get("复核") or {}
                matched = False
                for stage in (*entry.get("核查历史", []), check, review):
                    if stage.get("任务编号") == reference:
                        if stage.get("阶段") == CHECK_WITHDRAWN:
                            continue
                        stage["阶段"] = CHECK_RETURNED
                        stage["回执结果"] = result
                        stage["回执人"] = worker
                        stage["领取人"] = stage.get("领取人") or worker
                        stage["回执时间"] = _now()
                        matched = True
                if matched:
                    if not any(
                        stage.get("任务编号") == reference
                        for stage in (check, review)
                    ):
                        # 历史轮次的重复回单：幂等确认，不改动当前办理状态。
                        changed.append(entry["id"])
                        continue
                    self._settle(entry)
                    changed.append(entry["id"])
        return changed

    def _settle(self, entry: dict[str, Any]) -> None:
        check = entry.get("核查") or {}
        review = check.get("复核") or {}
        if review.get("阶段") == CHECK_RETURNED:
            returned = review
        elif check.get("阶段") == CHECK_RETURNED:
            returned = check
        else:
            return
        if not self._returned_ok(returned):
            entry["status"] = STATUS_REJECTED
            entry["pending"] = True
            entry["abnormal"] = True
            entry["退回原因"] = returned.get("回执结果")
            return
        entry["status"] = STATUS_DONE
        entry["pending"] = False
        entry["办结时间"] = entry.get("办结时间") or _now()
        entry["办结原因"] = "监察核查交回结论"

    # ------------------------------------------------------------------ 通用入口
    def _missing(self, entry: dict[str, Any]) -> list[str]:
        return missing_material(entry.get("原始材料") or entry)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "交监察核查":
            return self._issue_check_locked(entry_id)
        if action == "办结":
            return self._complete_locked(entry_id)
        if action == "退回":
            entry = store.find(self.MODULE, entry_id)
            return self._reject_locked(entry_id, (entry or {}).get("退回原因") or "")
        if action == "重开核对":
            return self._reconcile_locked(entry_id)
        return super()._run_action(entry_id, action)
