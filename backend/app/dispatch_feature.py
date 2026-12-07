"""Durable handoff queue. Each acquisition and acknowledgement is a single transaction."""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/dispatch", tags=["投递"])


class Delivery(BaseModel):
    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class Lease(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class Receipt(BaseModel):
    token: str = Field(min_length=1, max_length=100)
    result: str = Field(default="已完成", max_length=2000)


@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS deliveries (id INTEGER PRIMARY KEY, reference TEXT UNIQUE NOT NULL, message TEXT NOT NULL, worker TEXT, token TEXT, expires REAL, done INTEGER NOT NULL DEFAULT 0, result TEXT)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS delivery_returned (reference TEXT PRIMARY KEY, worker TEXT NOT NULL, result TEXT NOT NULL, returned_at REAL NOT NULL)"
            )
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def public(row):
    state = (
        "已完成"
        if row["done"]
        else "执行中"
        if (row["expires"] or 0) > time.time()
        else "待领取"
    )
    return dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        state=state,
        worker=row["worker"],
        result=row["result"],
    )


@router.post("/jobs")
def enqueue(item: Delivery):
    with database() as conn:
        conn.execute(
            "INSERT INTO deliveries(reference,message) VALUES (?,?) ON CONFLICT(reference) DO NOTHING",
            (item.reference, item.message),
        )
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (item.reference,)
        ).fetchone()
        if row["message"] != item.message:
            raise HTTPException(409, "该业务编号已用于另一条消息")
        return public(row)


@router.get("/jobs")
def jobs():
    with database() as conn:
        return [
            {
                **public(row),
                "returned_by": returned["worker"] if returned else None,
                "return_result": returned["result"] if returned else None,
            }
            for row in conn.execute(
                "SELECT * FROM deliveries ORDER BY id DESC LIMIT 100"
            )
            for returned in [
                conn.execute(
                    "SELECT worker, result FROM delivery_returned WHERE reference=?",
                    (row["reference"],),
                ).fetchone()
            ]
        ]


@router.post("/claim")
def claim(item: Lease):
    with database() as conn:
        now = time.time()
        row = conn.execute(
            "SELECT id FROM deliveries WHERE done=0 AND COALESCE(expires,0)<=? ORDER BY id LIMIT 1",
            (now,),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "暂时没有可领取的投递")
        token = uuid4().hex
        conn.execute(
            "UPDATE deliveries SET worker=?,token=?,expires=? WHERE id=?",
            (item.worker, token, now + 60, row["id"]),
        )
        return dict(id=row["id"], token=token, expires=now + 60)


@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        returned = conn.execute(
            "SELECT * FROM delivery_returned WHERE reference=?", (row["reference"],)
        ).fetchone()
        if returned is not None:
            if returned["result"] != receipt.result:
                raise HTTPException(
                    409, f"该回单已由{returned['worker']}交回「{returned['result']}」，不能改写"
                )
            return {
                "id": job_id,
                "reference": row["reference"],
                "state": "已完成",
                "result": returned["result"],
                "worker": returned["worker"],
                "returned_at": returned["returned_at"],
                "replayed": True,
            }
        if row["token"] != receipt.token or row["expires"] <= time.time():
            raise HTTPException(409, "租约已失效，重新领取后确认")
        now = time.time()
        conn.execute("UPDATE deliveries SET done=1,result=? WHERE id=?", (receipt.result, job_id))
        conn.execute(
            "INSERT INTO delivery_returned(reference,worker,result,returned_at) VALUES (?,?,?,?)",
            (row["reference"], row["worker"], receipt.result, now),
        )
        return {
            "id": job_id,
            "reference": row["reference"],
            "state": "已完成",
            "result": receipt.result,
            "worker": row["worker"],
            "returned_at": now,
            "replayed": False,
        }


def inspect_delivery(reference: str) -> dict | None:
    """读取一条投递的权威状态：仅入队、已被谁领走、是否已交回结论。"""
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (reference,)
        ).fetchone()
        if row is None:
            return None
        returned = conn.execute(
            "SELECT * FROM delivery_returned WHERE reference=?", (reference,)
        ).fetchone()
        if returned is not None:
            return {
                "reference": reference,
                "claimed": True,
                "worker": returned["worker"],
                "claimed_at": None,
                "returned": True,
                "result": returned["result"],
                "returned_at": returned["returned_at"],
            }
        claimed = not row["done"] and (row["expires"] or 0) > time.time()
        return {
            "reference": reference,
            "claimed": claimed,
            "worker": row["worker"] if claimed else None,
            "claimed_at": (row["expires"] - 60) if claimed else None,
            "returned": False,
            "result": None,
            "returned_at": None,
        }


def retire_delivery(reference: str, reason: str) -> bool:
    """撤回只在队列里的核查：释放租约并标记完成，不再出现在待领取队列。"""
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (reference,)
        ).fetchone()
        if row is None:
            return False
        if conn.execute(
            "SELECT 1 FROM delivery_returned WHERE reference=?", (reference,)
        ).fetchone():
            return False
        conn.execute(
            "UPDATE deliveries SET done=1,result=?,token=NULL,expires=NULL WHERE reference=?",
            (reason, reference),
        )
        return True


def reset_deliveries() -> None:
    """清空投递队列（仅用于测试隔离）。"""
    with database() as conn:
        conn.execute("DELETE FROM deliveries")
        conn.execute("DELETE FROM delivery_returned")
