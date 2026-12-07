"""年检证书按批收件、逐证补正、交监察核查与重启重开的业务测试。"""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

BATCH = "YC-2026-1207-A"
AGENCY = "市特种设备检验院"


class AnnualBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.enterClassContext(
            patch.dict(os.environ, {
                "WORKBENCH_DB": str(Path(cls.temp.name) / "workbench.sqlite3"),
                "DISPATCH_DB": str(Path(cls.temp.name) / "dispatch.sqlite3"),
            })
        )

        import app.store as store_module
        from app.store import Store
        from app.seed import SEED_ROWS
        with sqlite3.connect(store_module.store.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False))
                 for name, rows in SEED_ROWS.items()],
            )
        from app.main import app
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        """每个用例恢复示例数据，避免证书在批号下累积。"""
        import app.store as store_module
        from app.seed import SEED_ROWS
        with sqlite3.connect(store_module.store.path) as db:
            db.execute("DELETE FROM modules")
            db.executemany(
                "INSERT INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False))
                 for name, rows in SEED_ROWS.items()],
            )
        import app.dispatch_feature as dispatch_module
        dispatch_module.reset_deliveries()

    def post(self, path, **body):
        return self.client.post(path, json=body or None)

    def receive_full_batch(self):
        """一批三证：目录中原件、缺整改截止日、合格证各一张。"""
        certificates = [
            {
                "证号": "ZJ-2026-0001",
                "电梯编号": "TJ-20260001",
                "检验日期": "2026-12-07",
                "检验结论": "合格",
                "检验机构": AGENCY,
                "原件": True,
            },
            {
                "证号": "ZJ-2026-0002",
                "电梯编号": "TJ-20260002",
                "检验日期": "2026-12-07",
                "检验结论": "不合格",
                "检验机构": AGENCY,
                "不合格项": "限速器动作速度偏差",
                # 缺整改截止日
            },
            {
                "证号": "ZJ-2026-0003",
                "电梯编号": "TJ-20260003",
                "检验日期": "2026-12-07",
                "检验结论": "合格",
                "检验机构": AGENCY,
            },
        ]
        response = self.post(
            "/api/annual/batches",
            批号=BATCH, 检验机构=AGENCY, 签出人="机构送件员周敏",
            收件人="年检窗口李静", 证书=certificates,
        )
        self.assertEqual(response.status_code, 201, response.text)
        return self.client.get(f"/api/annual/batches/{BATCH}").json()

    @staticmethod
    def entries(batch):
        return {item["证号"]: item for item in batch["证书"]}

    # ---------------------------------------------------------------- 收件
    def test_01_batch_intake_separates_certificates(self):
        batch = self.receive_full_batch()
        certs = self.entries(batch)
        self.assertEqual(batch["汇总"]["已受理"], 2)
        self.assertEqual(batch["汇总"]["待补正"], 1)
        self.assertEqual(certs["ZJ-2026-0001"]["status"], "已受理")
        self.assertTrue(certs["ZJ-2026-0001"]["原件"])
        self.assertEqual(certs["ZJ-2026-0003"]["status"], "已受理")
        self.assertEqual(certs["ZJ-2026-0002"]["status"], "待补正")
        self.assertEqual(certs["ZJ-2026-0002"]["缺失材料"], ["整改期限"])
        # 合格证先受理，机构可以沿原批号查到其余两证
        self.assertEqual(len(batch["证书"]), 3)
        self.assertEqual(batch["批号"], BATCH)

    def test_02_resend_full_batch_does_not_double_accept(self):
        batch = self.receive_full_batch()
        ids = {item["证号"]: item["id"] for item in batch["证书"]}
        response = self.post(
            "/api/annual/batches",
            批号=BATCH, 检验机构=AGENCY, 签出人="机构送件员周敏",
            证书=[
                {"证号": "ZJ-2026-0001", "电梯编号": "TJ-20260001",
                 "检验日期": "2026-12-07", "检验结论": "合格"},
                {"证号": "ZJ-2026-0002", "电梯编号": "TJ-20260002",
                 "检验日期": "2026-12-07", "检验结论": "不合格",
                 "不合格项": "限速器动作速度偏差", "整改期限": "2026-12-21"},
                {"证号": "ZJ-2026-0003", "电梯编号": "TJ-20260003",
                 "检验日期": "2026-12-07", "检验结论": "合格"},
            ],
        )
        self.assertEqual(response.status_code, 201, response.text)
        entry = response.json()["entry"]
        self.assertEqual(entry["汇总"]["已受理"], 0)
        self.assertEqual(entry["汇总"]["已补正"], 1)
        self.assertEqual(entry["汇总"]["已存在"], 2)
        after = self.client.get(f"/api/annual/batches/{BATCH}").json()
        self.assertEqual({i["证号"]: i["id"] for i in after["证书"]}, ids)
        self.assertEqual(len(after["证书"]), 3)

    # ---------------------------------------------------------------- 补正
    def test_03_correction_queued_check_can_complete(self):
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0002"]

        response = self.post(f"/api/annual/certificates/{target['id']}/check")
        self.assertEqual(response.status_code, 200, response.text)
        reference = response.json()["entry"]["核查"]["任务编号"]
        self.assertIn("入队", response.json()["message"])

        # 机构签出更正材料；监察端还没人领取，年检端重启。
        response = self.post(
            f"/api/annual/certificates/{target['id']}/corrections",
            材料={"整改期限": "2026-12-21"}, 签出人="机构送件员周敏",
            说明="补齐整改截止日",
        )
        self.assertEqual(response.status_code, 200, response.text)
        reopened = self.post(f"/api/annual/certificates/{target['id']}/reconcile").json()
        self.assertEqual(reopened["entry"]["status"], "已办结")
        self.assertEqual(reopened["entry"]["核查"]["阶段"], "已撤回")
        self.assertFalse(reopened["entry"]["pending"])

        jobs = {job["reference"]: job for job in self.client.get("/api/dispatch/jobs").json()}
        self.assertEqual(jobs[reference]["state"], "已完成")

    def test_04_correction_after_real_claim_keeps_original_checker(self):
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0002"]

        response = self.post(f"/api/annual/certificates/{target['id']}/check")
        reference = response.json()["entry"]["核查"]["任务编号"]

        # 监察端在年检端重启前已实际领取。
        claimed = self.client.post("/api/dispatch/claim", json={"worker": "监察员陈刚"})
        self.assertEqual(claimed.status_code, 200, claimed.text)

        response = self.post(
            f"/api/annual/certificates/{target['id']}/corrections",
            材料={"整改期限": "2026-12-21"}, 签出人="机构送件员周敏",
        )
        self.assertEqual(response.status_code, 200, response.text)
        entry = response.json()["entry"]
        self.assertEqual(entry["status"], "核查中")
        self.assertIn("须交回结论", response.json()["message"])
        self.assertEqual(entry["核查"]["阶段"], "已领")
        self.assertEqual(entry["核查"]["领取人"], "监察员陈刚")
        self.assertEqual(entry["责任人"]["监察核查"], "监察员陈刚")
        review_ref = entry["核查"]["复核"]["任务编号"]
        self.assertNotEqual(review_ref, reference)

        # 补正不能直接让已领工作消失
        response = self.post(f"/api/annual/certificates/{target['id']}/complete")
        self.assertEqual(response.status_code, 409, response.text)

        # 原核查员交回复核结论
        claimed = self.client.post("/api/dispatch/claim", json={"worker": "监察员陈刚"})
        ack = self.client.post(
            f"/api/dispatch/jobs/{claimed.json()['id']}/ack",
            json={"token": claimed.json()["token"], "result": "补正符合要求"},
        )
        self.assertEqual(ack.status_code, 200, ack.text)
        response = self.post(
            "/api/annual/check-returns",
            任务编号=review_ref, 回执人="监察员陈刚", 回执结果="补正符合要求",
        )
        self.assertEqual(response.status_code, 200, response.text)
        certificate = self.client.get(f"/api/annual/certificates/{target['id']}").json()
        self.assertEqual(certificate["status"], "已办结")
        self.assertEqual(certificate["核查"]["复核"]["阶段"], "已交回")
        self.assertEqual(certificate["责任人"]["回执人"], "监察员陈刚")
        # 原核查任务仍是陈刚领走的记录，没有被补正抹掉
        self.assertEqual(certificate["核查"]["阶段"], "已领")

    def test_04b_reconcile_sees_claim_not_relayed(self):
        """重启前领取未回传：重开时以监察队列为准恢复领取人。"""
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0003"]
        self.post(f"/api/annual/certificates/{target['id']}/check")
        claimed = self.client.post("/api/dispatch/claim", json={"worker": "监察员陈刚"})
        self.assertEqual(claimed.status_code, 200)
        self.client.post("/api/dispatch/jobs/%d/ack" % claimed.json()["id"],
                         json={"token": claimed.json()["token"], "result": "符合要求"})
        # 回执只落在监察端，年检端没有收到回传就重启了
        reopened = self.post(f"/api/annual/certificates/{target['id']}/reconcile").json()
        self.assertEqual(reopened["entry"]["核查"]["阶段"], "已交回")
        self.assertEqual(reopened["entry"]["核查"]["领取人"], "监察员陈刚")
        self.assertEqual(reopened["entry"]["status"], "已办结")

    def test_05_failed_return_reopens_as_rejected(self):
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0001"]
        self.post(f"/api/annual/certificates/{target['id']}/check")
        reference = self.client.get(
            f"/api/annual/certificates/{target['id']}").json()["核查"]["任务编号"]
        response = self.post(
            "/api/annual/check-returns",
            任务编号=reference, 回执人="监察员陈刚", 回执结果="整改不合格",
        )
        self.assertEqual(response.status_code, 200, response.text)
        certificate = self.client.get(f"/api/annual/certificates/{target['id']}").json()
        self.assertEqual(certificate["status"], "已退回")

    # ---------------------------------------------------------------- 幂等/区分
    def test_06_same_elevator_same_day_other_certificate_not_merged(self):
        batch = self.receive_full_batch()
        response = self.post(
            "/api/annual/batches",
            批号=BATCH, 检验机构=AGENCY,
            证书=[{
                "证号": "ZJ-2026-0004", "电梯编号": "TJ-20260003",
                "检验日期": "2026-12-07", "检验结论": "合格",
            }],
        )
        self.assertEqual(response.status_code, 201, response.text)
        batch = self.client.get(f"/api/annual/batches/{BATCH}").json()
        self.assertEqual(len([c for c in batch["证书"] if c["电梯编号"] == "TJ-20260003"]), 2)
        self.assertEqual(batch["汇总"]["已受理"], 3)

    def test_07_check_return_is_idempotent_by_reference(self):
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0001"]
        self.post(f"/api/annual/certificates/{target['id']}/check")
        reference = self.client.get(
            f"/api/annual/certificates/{target['id']}").json()["核查"]["任务编号"]
        first = self.post("/api/annual/check-returns",
                          任务编号=reference, 回执人="监察员赵强", 回执结果="符合要求")
        self.assertEqual(first.status_code, 200)
        certificate = self.client.get(f"/api/annual/certificates/{target['id']}").json()
        self.assertEqual(certificate["status"], "已办结")
        second = self.post("/api/annual/check-returns",
                           任务编号=reference, 回执人="监察员赵强", 回执结果="符合要求")
        self.assertEqual(second.status_code, 200)
        certificate = self.client.get(f"/api/annual/certificates/{target['id']}").json()
        self.assertEqual(certificate["status"], "已办结")
        self.assertEqual(certificate["责任人"]["回执人"], "监察员赵强")

    def test_08_certificate_query_returns_snapshot_and_owner(self):
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0002"]
        self.post(f"/api/annual/certificates/{target['id']}/corrections",
                  材料={"整改期限": "2026-12-21"}, 签出人="机构送件员周敏",
                  说明="补齐整改截止日")
        certificate = self.client.get(
            f"/api/annual/certificates/{target['id']}").json()
        stages = [record["阶段"] for record in certificate["材料履历"]]
        self.assertEqual(stages[0], "受理")
        self.assertIn("补正", stages)
        self.assertEqual(certificate["责任人"]["机构签出"], "机构送件员周敏")
        self.assertEqual(certificate["受理人"], "年检窗口李静")
        self.assertEqual(certificate["证号"], "ZJ-2026-0002")

    def test_09_reconcile_queued_check_without_correction_keeps_status(self):
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0003"]
        self.post(f"/api/annual/certificates/{target['id']}/check")
        reopened = self.post(f"/api/annual/certificates/{target['id']}/reconcile").json()
        self.assertEqual(reopened["entry"]["核查"]["阶段"], "入队")
        self.assertEqual(reopened["entry"]["status"], "核查中")

    def test_10_correction_reuses_registered_issuer(self):
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0002"]
        response = self.post(f"/api/annual/certificates/{target['id']}/corrections",
                             材料={"整改期限": "2026-12-21"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["entry"]["责任人"]["机构签出"], "机构送件员周敏")

    def test_11_correcting_rejected_certificate_resubmits_check(self):
        """退回后补正：不能自行办结，重新交监察核查。"""
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0001"]
        self.post(f"/api/annual/certificates/{target['id']}/check")
        reference = self.client.get(
            f"/api/annual/certificates/{target['id']}").json()["核查"]["任务编号"]
        self.post("/api/annual/check-returns",
                  任务编号=reference, 回执人="监察员陈刚", 回执结果="整改不合格")
        certificate = self.client.get(f"/api/annual/certificates/{target['id']}").json()
        self.assertEqual(certificate["status"], "已退回")

        response = self.post(f"/api/annual/certificates/{target['id']}/corrections",
                             材料={"整改期限": "2026-12-21"}, 签出人="机构送件员周敏")
        self.assertEqual(response.status_code, 200, response.text)
        certificate = response.json()["entry"]
        self.assertEqual(certificate["status"], "核查中")
        self.assertEqual(certificate["核查"]["阶段"], "入队")
        self.assertEqual(len(certificate["核查历史"]), 1)
        self.assertEqual(certificate["核查历史"][0]["回执结果"], "整改不合格")

    def test_12_check_cannot_preempt_missing_material_but_can_hold(self):
        """缺件证可以先行交监察核查占位，但不能凭缺件材料受理。"""
        batch = self.receive_full_batch()
        target = self.entries(batch)["ZJ-2026-0002"]
        response = self.post(f"/api/annual/certificates/{target['id']}/check")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["entry"]["status"], "核查中")
        response = self.post(f"/api/annual/certificates/{target['id']}/complete")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("整改期限", response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
