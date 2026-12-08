"""Batch reconciliation of old rubbing transcripts against the river ledger.

登记口收来的旧拓抄本，卡面测网 / 石号 / 拓号常有错位。本模块按“相近编号常指同一
洪水”把抄本聚成事件簇，再用卡面证据裁决：

* 证据一致的簇 -> 一条对外主记录（ledger_main_records），其余抄本的原号进别名表；
* 证据冲突（测网基准、洪水年份、拓号 / 石号互不相容）的簇 -> 待核组
  （ledger_pending_groups），既不硬合，也不拆成多个新事件；
* 每次核册按批次生成不可变版本（ledger_versions）。输入集合不变的重试返回同一
  版本，不重复出版本或主记录；晚到更正改变输入后另成新版本，旧版本快照保留；
* 已签迁刻 / 签卡通过 ledger_pins 锚定签字时的原版，复核永远走锚定版本。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any

from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.river_index import Code

YEAR_RE = re.compile(r"(?:19|20)\d{2}")
CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CN_YEAR_RE = re.compile(r"([零〇一二三四五六七八九]{4})\s*年")

# 相近编号阈值：字符串相似度，以及数字尾号的邻近容差
FUZZY_RATIO = 0.75
YEAR_TAIL_TOL = 1      # 四位年份号相差 <=1 视为相近（如 1971/1972）
SERIAL_TAIL_TOL = 2    # 石号 / 序号尾号相差 <=2 视为相近（如 STONE-14/15）


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------

class BatchCreate(BaseModel):
    code: str = Field(pattern=Code)
    title: str = Field(min_length=2, max_length=120)
    group_label: str | None = Field(default=None, max_length=40)
    note: str | None = Field(default=None, max_length=200)


class CopyIn(BaseModel):
    copy_code: str = Field(pattern=Code)
    survey: str = Field(pattern=Code)
    stone: str = Field(pattern=Code)
    impression: str = Field(pattern=Code)
    event_label: str = Field(min_length=2, max_length=120)
    event_year: int | None = Field(default=None, ge=1800, le=2100)
    kind: str = Field(default="initial", pattern=r"^(initial|correction)$")
    correction_of: str | None = Field(default=None, pattern=Code)
    arrived_at: datetime | None = None


class PinIn(BaseModel):
    version_no: int | None = Field(default=None, ge=1)
    relocation: str | None = Field(default=None, pattern=Code)
    card: str | None = Field(default=None, pattern=Code)
    main_code: str | None = Field(default=None, pattern=Code)
    note: str | None = Field(default=None, max_length=200)


# ---------------------------------------------------------------------------
# Pure normalization / similarity helpers
# ---------------------------------------------------------------------------

def norm(value: str) -> str:
    """Uppercase alphanumeric core: WAX-1954b -> WAX1954B."""
    return re.sub(r"[^0-9A-Z]", "", (value or "").upper())


def parse_year(value: str | None, explicit: int | None = None) -> int | None:
    if explicit is not None:
        return explicit
    text = value or ""
    match = YEAR_RE.search(text)
    if match:
        return int(match.group(0))
    cn = CN_YEAR_RE.search(text)
    if cn:
        digits = "".join(str(CN_DIGITS[ch]) for ch in cn.group(1))
        year = int(digits)
        if 1800 <= year <= 2100:
            return year
    return None


def numeric_tokens(value: str) -> list[int]:
    return [int(t) for t in re.findall(r"\d+", norm(value))]


def skeleton(value: str) -> str:
    """Letter skeleton with digits removed: STONE-14 -> STONE."""
    return re.sub(r"[0-9]+", "", norm(value))


def codes_near(left: str, right: str) -> bool:
    """True when two card numbers are 'close' (相近编号)."""
    a, b = norm(left), norm(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if SequenceMatcher(None, a, b).ratio() >= FUZZY_RATIO:
        return True
    da, db = re.findall(r"\d+", a), re.findall(r"\d+", b)
    if len(da) == len(db) and da:
        tolerances = [(YEAR_TAIL_TOL if len(tok) == 4 else SERIAL_TAIL_TOL)
                      for tok in da]
        if all(abs(int(x) - int(y)) <= tol
               for x, y, tol in zip(da, db, tolerances)) and skeleton(left) == skeleton(right):
            return True
    return False


# ---------------------------------------------------------------------------
# Reconciliation engine (pure over copy dicts + survey/mark reference maps)
# ---------------------------------------------------------------------------

@dataclass
class Cluster:
    members: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, str]] = field(default_factory=list)
    main_code: str | None = None
    linked_mark: str | None = None
    canonical: dict[str, Any] | None = None
    group_code: str | None = None


def _survey_resolution(survey_token: str, survey_lookup: dict[str, str]) -> str | None:
    return survey_lookup.get(survey_token) or survey_lookup.get(norm(survey_token))


def _union_clusters(copies: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    parent = list(range(len(copies)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[max(ri, rj)] = min(ri, rj)

    def linked(a: dict[str, Any], b: dict[str, Any]) -> bool:
        # 拓号完全相同是最强的同一事件信号（卡面其它字段可能记错）。
        if norm(a["impression"]) == norm(b["impression"]):
            return True
        # 拓号相近（WAX-1954 / WAX-1954B / WAX-1971 / WAX-1972）。
        if codes_near(a["impression"], b["impression"]):
            return True
        # 石号相近且年份一致：STONE-14/STONE-15 配合同一年洪水。
        if codes_near(a["stone"], b["stone"]) and a.get("event_year") and b.get("event_year") \
                and a["event_year"] == b["event_year"]:
            return True
        return False

    for i in range(len(copies)):
        for j in range(i + 1, len(copies)):
            if linked(copies[i], copies[j]):
                union(i, j)

    groups: dict[int, list[dict[str, Any]]] = {}
    for idx, copy in enumerate(copies):
        groups.setdefault(find(idx), []).append(copy)
    return list(groups.values())


def _authority_score(copy: dict[str, Any], mark_impressions: dict[str, str],
                     survey_lookup: dict[str, str]) -> int:
    score = 0
    if copy["impression"] in mark_impressions:
        score += 100  # 与底册已登记原拓印完全对上
    if _survey_resolution(copy["survey"], survey_lookup) is not None:
        score += 50   # 测网可解析到在册测网 / 基准
    if copy.get("event_year") is not None:
        score += 20
    if copy.get("kind") == "initial":
        score += 10
    return score


def adjudicate(cluster: list[dict[str, Any]], survey_lookup: dict[str, str],
               mark_impressions: dict[str, str]) -> Cluster:
    result = Cluster(members=sorted(cluster, key=lambda c: c["id"]))
    if len(cluster) == 1:
        result.canonical = cluster[0]
        result.main_code = _resolve_main_code(cluster, mark_impressions)
        result.linked_mark = mark_impressions.get(cluster[0]["impression"])
        return result

    survey_codes: dict[str, list[str]] = {}
    years: set[int] = set()
    for copy in cluster:
        resolved = _survey_resolution(copy["survey"], survey_lookup)
        if resolved:
            survey_codes.setdefault(resolved, []).append(copy["copy_code"])
        if copy.get("event_year"):
            years.add(copy["event_year"])

    # 1) 测网基准冲突：卡面分别指向不同在册测网（DAT-1985/SUR-NORTH vs DAT-1963/SUR-SOUTH）
    if len(survey_codes) > 1:
        detail = "；".join(f"{code}（{', '.join(cards)}）" for code, cards in sorted(survey_codes.items()))
        result.conflicts.append({
            "code": "DATUM_CONFLICT",
            "message": f"卡面测网分属不同水准基准：{detail}",
        })

    # 2) 洪水年份冲突：相近编号挂出了不同年份
    if len(years) > 1:
        result.conflicts.append({
            "code": "YEAR_CONFLICT",
            "message": f"抄本所记洪水年份不一致：{sorted(years)}",
        })

    # 3) 拓号互不相容（既不同号也不相近）
    impressions = cluster
    hard_impression_clash = any(
        not codes_near(a["impression"], b["impression"])
        for i, a in enumerate(impressions) for b in impressions[i + 1:]
    )
    if hard_impression_clash and len({norm(c["impression"]) for c in cluster}) > 1:
        result.conflicts.append({
            "code": "IMPRESSION_CONFLICT",
            "message": "拓号编号无法对应：" + " / ".join(sorted({c["impression"] for c in cluster})),
        })

    # 4) 石号互不相容（尾号差超出相近容差）
    hard_stone_clash = any(
        not codes_near(a["stone"], b["stone"])
        for i, a in enumerate(cluster) for b in cluster[i + 1:]
    )
    if hard_stone_clash and len({norm(c["stone"]) for c in cluster}) > 1:
        result.conflicts.append({
            "code": "STONE_CONFLICT",
            "message": "石号编号无法对应：" + " / ".join(sorted({c["stone"] for c in cluster})),
        })

    if result.conflicts:
        return result

    # 证据一致 -> 合并为一条主记录，选最权威抄本为核定依据
    result.canonical = max(
        cluster,
        key=lambda c: (_authority_score(c, mark_impressions, survey_lookup), -c["id"]),
    )
    result.main_code = _resolve_main_code(cluster, mark_impressions)
    result.linked_mark = mark_impressions.get(result.canonical["impression"]) \
        or next((mark_impressions[c["impression"]] for c in cluster
                 if c["impression"] in mark_impressions), None)
    return result


def _resolve_main_code(cluster: list[dict[str, Any]],
                       mark_impressions: dict[str, str]) -> str:
    # 与底册已登记原拓印对上 -> 沿用底册石号事件主号（如 FM-1954）
    for copy in sorted(cluster, key=lambda c: c["id"]):
        if copy["impression"] in mark_impressions:
            return mark_impressions[copy["impression"]]
    # 卡面自带 FM-YYYY 式事件主号
    for copy in sorted(cluster, key=lambda c: c["id"]):
        for token in (copy["copy_code"], copy["impression"]):
            match = re.search(r"FM-(\d{4})", token.upper())
            if match:
                return f"FM-{match.group(1)}"
    years = {c["event_year"] for c in cluster if c.get("event_year")}
    if len(years) == 1:
        return f"FM-{next(iter(years))}"
    return f"FM-UNKNOWN-{cluster[0]['id']}"


def reconcile_copies(copies: list[dict[str, Any]], survey_rows: list[dict[str, Any]],
                     mark_rows: list[dict[str, Any]], batch_code: str) -> dict[str, Any]:
    """Pure reconciliation: copies (with id/year resolved) -> ledger result tree."""
    survey_lookup: dict[str, str] = {}
    for row in survey_rows:
        survey_lookup[row["code"]] = row["code"]
        survey_lookup[row["vertical_datum"]] = row["code"]
        survey_lookup[norm(row["code"])] = row["code"]
        survey_lookup[norm(row["vertical_datum"])] = row["code"]
    mark_impressions = {row["impression"]: row["code"] for row in mark_rows}

    slug = batch_code.removeprefix("BATCH-").replace("-", "") or "BATCH"
    clusters = _union_clusters(copies)
    main_records: list[dict[str, Any]] = []
    pending_groups: list[dict[str, Any]] = []

    for cluster in clusters:
        adj = adjudicate(cluster, survey_lookup, mark_impressions)
        if adj.conflicts:
            group_code = f"PEND-{slug}-{len(pending_groups) + 1:02d}"
            pending_groups.append({
                "group_code": group_code,
                "reason_codes": [item["code"] for item in adj.conflicts],
                "reason": "；".join(item["message"] for item in adj.conflicts),
                "conflicts": adj.conflicts,
                "members": [_copy_snapshot(c) for c in adj.members],
            })
            continue

        canonical = adj.canonical
        survey_code = _survey_resolution(canonical["survey"], survey_lookup)
        datum = next((r["vertical_datum"] for r in survey_rows if r["code"] == survey_code), None)
        member_codes = [c["copy_code"] for c in sorted(cluster, key=lambda c: c["id"])]
        aliases: list[dict[str, Any]] = []
        for copy in sorted(cluster, key=lambda c: c["id"]):
            if copy["id"] == canonical["id"]:
                continue
            aliases.append({
                "copy_id": copy["id"],
                "copy_code": copy["copy_code"],
                "kind": copy.get("kind", "initial"),
                "survey": copy["survey"],
                "stone": copy["stone"],
                "impression": copy["impression"],
                "event_year": copy.get("event_year"),
                "event_label": copy["event_label"],
                "numbers": sorted({copy["copy_code"], copy["survey"], copy["stone"],
                                  copy["impression"]}),
            })
        signals = ["exact_impression" if any(
            norm(c["impression"]) == norm(canonical["impression"]) and c["id"] != canonical["id"]
            for c in cluster) else "near_number"]
        main_records.append({
            "main_code": adj.main_code,
            "event_title": canonical["event_label"],
            "event_year": canonical.get("event_year"),
            "linked_mark": adj.linked_mark,
            "canonical_copy": canonical["copy_code"],
            "survey_ref": canonical["survey"],
            "survey_code": survey_code,
            "vertical_datum": datum,
            "stone": canonical["stone"],
            "impression": canonical["impression"],
            "member_copies": member_codes,
            "aliases": aliases,
            "evidence": {
                "signals": signals,
                "authority_copy": canonical["copy_code"],
                "cluster_size": len(cluster),
                "note": "证据一致，按同一洪水事件归并为唯一对外主记录",
            },
        })

    aliases_flat = [
        {"main_code": m["main_code"], **alias}
        for m in main_records for alias in m["aliases"]
    ]
    return {
        "main_records": main_records,
        "aliases": aliases_flat,
        "pending_groups": pending_groups,
        "counts": {
            "copies": len(copies),
            "main_records": len(main_records),
            "alias_copies": len(aliases_flat),
            "pending_groups": len(pending_groups),
            "pending_members": sum(len(g["members"]) for g in pending_groups),
        },
    }


def _copy_snapshot(copy: dict[str, Any]) -> dict[str, Any]:
    arrived = copy.get("arrived_at")
    if isinstance(arrived, datetime):
        arrived = arrived.isoformat()
    return {
        "copy_id": copy["id"],
        "copy_code": copy["copy_code"],
        "kind": copy.get("kind", "initial"),
        "correction_of": copy.get("correction_of"),
        "survey": copy["survey"],
        "stone": copy["stone"],
        "impression": copy["impression"],
        "event_year": copy.get("event_year"),
        "event_label": copy["event_label"],
        "arrived_at": arrived,
    }


def input_hash(copies: list[dict[str, Any]]) -> str:
    payload = json.dumps(
        [{k: c.get(k) for k in ("id", "copy_code", "survey", "stone", "impression",
                                "event_label", "event_year", "kind", "correction_of")}
         for c in sorted(copies, key=lambda c: c["id"])],
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Database access
# ---------------------------------------------------------------------------

def get_batch(conn, code: str, *, lock: bool = False) -> dict[str, Any]:
    sql = "SELECT * FROM ledger_batches WHERE code=%s"
    row = conn.execute(sql + (" FOR UPDATE" if lock else ""), (code,)).fetchone()
    if row is None:
        raise DomainError(404, "核底册批次不存在")
    return row


def list_batches(conn) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT b.*, "
        "(SELECT count(*) FROM ledger_copies c WHERE c.batch=b.code) AS copy_count, "
        "(SELECT count(*) FROM ledger_versions v WHERE v.batch=b.code) AS version_count "
        "FROM ledger_batches b ORDER BY b.created_at, b.code"
    ).fetchall()


def add_batch(conn, body: BatchCreate, actor: str) -> dict[str, Any]:
    return conn.execute(
        "INSERT INTO ledger_batches(code,title,group_label,note,created_by) "
        "VALUES(%s,%s,%s,%s,%s) RETURNING *",
        (body.code, body.title, body.group_label, body.note, actor),
    ).fetchone()


def add_copy(conn, batch_code: str, body: CopyIn, actor: str, *, force_correction: bool = False) -> dict[str, Any]:
    get_batch(conn, batch_code)
    kind = "correction" if force_correction else body.kind
    year = parse_year(body.event_label, body.event_year)
    try:
        row = conn.execute(
            "INSERT INTO ledger_copies(batch,copy_code,survey,stone,impression,event_label,"
            "event_year,kind,correction_of,arrived_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now())) "
            "RETURNING *",
            (batch_code, body.copy_code, body.survey, body.stone, body.impression,
             body.event_label, year, kind, body.correction_of, body.arrived_at),
        ).fetchone()
    except Exception as exc:
        from psycopg.errors import UniqueViolation
        if isinstance(exc, UniqueViolation):
            raise DomainError(409, "该批次内抄本原号已登记") from None
        raise
    return row


def list_copies(conn, batch_code: str) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT * FROM ledger_copies WHERE batch=%s ORDER BY id", (batch_code,)
    ).fetchall()


def list_versions(conn, batch_code: str) -> list[dict[str, Any]]:
    get_batch(conn, batch_code)
    return conn.execute(
        "SELECT id,batch,version_no,trigger,input_hash,summary,created_by,created_at "
        "FROM ledger_versions WHERE batch=%s ORDER BY version_no", (batch_code,)
    ).fetchall()


def _load_snapshot_rows(conn, batch_code: str, version_no: int) -> dict[str, Any]:
    version = conn.execute(
        "SELECT * FROM ledger_versions WHERE batch=%s AND version_no=%s",
        (batch_code, version_no),
    ).fetchone()
    if version is None:
        raise DomainError(404, "底册版本不存在")
    batch = get_batch(conn, batch_code)
    mains = conn.execute(
        "SELECT * FROM ledger_main_records WHERE version_id=%s ORDER BY id", (version["id"],)
    ).fetchall()
    main_records = []
    for m in mains:
        aliases = conn.execute(
            "SELECT copy_id,copy_code,alias_code,alias_role FROM ledger_aliases "
            "WHERE main_record_id=%s ORDER BY id", (m["id"],)
        ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for a in aliases:
            entry = grouped.setdefault(a["copy_code"], {
                "copy_code": a["copy_code"], "copy_id": a["copy_id"], "numbers": []})
            entry["numbers"].append(a["alias_code"])
        main_records.append({
            "main_code": m["main_code"],
            "event_title": m["event_title"],
            "event_year": m["event_year"],
            "linked_mark": m["linked_mark"],
            "canonical_copy": m["canonical_copy"],
            "survey_ref": m["survey_ref"],
            "survey_code": m["survey_code"],
            "vertical_datum": m["vertical_datum"],
            "stone": m["stone"],
            "impression": m["impression"],
            "member_copies": m["member_copies"],
            "aliases": list(grouped.values()),
            "evidence": m["evidence"],
        })
    pending = conn.execute(
        "SELECT * FROM ledger_pending_groups WHERE version_id=%s ORDER BY id", (version["id"],)
    ).fetchall()
    pending_groups = []
    for g in pending:
        members = conn.execute(
            "SELECT copy_code,snapshot FROM ledger_pending_members WHERE group_id=%s ORDER BY copy_id",
            (g["id"],),
        ).fetchall()
        pending_groups.append({
            "group_code": g["group_code"],
            "status": g["status"],
            "reason_codes": g["reason_codes"],
            "reason": g["reason"],
            "conflicts": g["conflicts"],
            "members": [m["snapshot"] for m in members],
        })
    alias_flat = [
        {"main_code": m["main_code"], "copy_code": a["copy_code"], "numbers": a["numbers"]}
        for m in main_records for a in m["aliases"]
    ]
    return {
        "batch": dict(batch),
        "version": version["version_no"],
        "version_id": version["id"],
        "trigger": version["trigger"],
        "input_hash": version["input_hash"],
        "summary": version["summary"],
        "created_by": version["created_by"],
        "created_at": version["created_at"],
        "main_records": main_records,
        "aliases": alias_flat,
        "pending_groups": pending_groups,
        "counts": version["summary"].get("counts", {}),
        "reused": False,
    }


def snapshot_current(conn, batch_code: str) -> dict[str, Any]:
    batch = get_batch(conn, batch_code)
    if batch["current_version_no"] == 0:
        raise DomainError(409, "批次尚未核册，请先执行 reconcile")
    return _load_snapshot_rows(conn, batch_code, batch["current_version_no"])


def snapshot_version(conn, batch_code: str, version_no: int) -> dict[str, Any]:
    return _load_snapshot_rows(conn, batch_code, version_no)


def reconcile(conn, batch_code: str, actor: str) -> dict[str, Any]:
    """Run (or idempotently reuse) batch reconciliation and persist a version."""
    batch = get_batch(conn, batch_code, lock=True)
    copies = list_copies(conn, batch_code)
    if not copies:
        raise DomainError(409, "批次没有旧拓抄本，无法核底册")

    digest = input_hash(copies)
    existing = conn.execute(
        "SELECT version_no FROM ledger_versions WHERE batch=%s AND input_hash=%s",
        (batch_code, digest),
    ).fetchone()
    if existing is not None:
        snap = _load_snapshot_rows(conn, batch_code, existing["version_no"])
        snap["reused"] = True
        return snap

    survey_rows = conn.execute("SELECT code,vertical_datum FROM surveys ORDER BY code").fetchall()
    mark_rows = conn.execute("SELECT code,impression FROM flood_marks ORDER BY code").fetchall()
    tree = reconcile_copies([dict(c) for c in copies], survey_rows, mark_rows, batch_code)

    version_no = batch["current_version_no"] + 1
    trigger = "initial" if version_no == 1 else "revision"
    summary = {"counts": tree["counts"],
               "correction_copies": [c["copy_code"] for c in copies if c["kind"] == "correction"]}
    version = conn.execute(
        "INSERT INTO ledger_versions(batch,version_no,trigger,input_hash,summary,created_by) "
        "VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT (batch,input_hash) DO NOTHING RETURNING *",
        (batch_code, version_no, trigger, digest, Jsonb(summary), actor),
    ).fetchone()
    if version is None:
        # 并发或重复重试已由唯一约束落了同一输入的版本：直接复用，不重复主记录。
        existing_row = conn.execute(
            "SELECT version_no FROM ledger_versions WHERE batch=%s AND input_hash=%s",
            (batch_code, digest),
        ).fetchone()
        snap = _load_snapshot_rows(conn, batch_code, existing_row["version_no"])
        snap["reused"] = True
        return snap

    copy_by_code = {c["copy_code"]: c for c in copies}
    for main in tree["main_records"]:
        row = conn.execute(
            "INSERT INTO ledger_main_records(version_id,batch,version_no,main_code,event_title,"
            "event_year,linked_mark,canonical_copy,survey_ref,survey_code,vertical_datum,"
            "stone,impression,member_copies,evidence) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (version["id"], batch_code, version_no, main["main_code"], main["event_title"],
             main["event_year"], main["linked_mark"], main["canonical_copy"], main["survey_ref"],
             main["survey_code"], main["vertical_datum"], main["stone"], main["impression"],
             Jsonb(main["member_copies"]), Jsonb(main["evidence"])),
        ).fetchone()
        main_id = row["id"]
        # 主记录核定号自身的测网 / 石号 / 拓号保存在主记录列上；
        # 其余抄本按原号逐条进别名表（含卡号与卡面三项原记编号）。
        for alias in main["aliases"]:
            copy = copy_by_code[alias["copy_code"]]
            for role, value in (("card", alias["copy_code"]), ("survey", alias["survey"]),
                                ("stone", alias["stone"]), ("impression", alias["impression"])):
                _insert_alias_term(conn, version["id"], main_id, batch_code, version_no,
                                   main["main_code"], copy, alias["copy_code"], value, role)

    for group in tree["pending_groups"]:
        grows = conn.execute(
            "INSERT INTO ledger_pending_groups(version_id,batch,version_no,group_code,status,"
            "reason_codes,reason,conflicts) VALUES(%s,%s,%s,%s,'pending',%s,%s,%s) RETURNING id",
            (version["id"], batch_code, version_no, group["group_code"],
             Jsonb(group["reason_codes"]), group["reason"], Jsonb(group["conflicts"])),
        ).fetchone()
        for member in group["members"]:
            conn.execute(
                "INSERT INTO ledger_pending_members(group_id,copy_id,copy_code,snapshot) "
                "VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (grows["id"], member["copy_id"], member["copy_code"], Jsonb(member)),
            )

    conn.execute("UPDATE ledger_batches SET current_version_no=%s WHERE code=%s",
                 (version_no, batch_code))
    snap = _load_snapshot_rows(conn, batch_code, version_no)
    snap["reused"] = False
    return snap


def _insert_alias_term(conn, version_id, main_id, batch, version_no, main_code,
                       copy, copy_code, alias_code, role):
    if not alias_code:
        return
    conn.execute(
        "INSERT INTO ledger_aliases(version_id,main_record_id,batch,version_no,main_code,"
        "copy_id,copy_code,alias_code,alias_role) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT DO NOTHING",
        (version_id, main_id, batch, version_no, main_code, copy["id"], copy_code,
         alias_code, role),
    )


# ---------------------------------------------------------------------------
# Lookup / resolve for morning stone selection
# ---------------------------------------------------------------------------

def resolve_code(conn, code: str, batch_code: str | None = None) -> dict[str, Any]:
    """Resolve any original number to its current ledger disposition.

    Returns the unique main record it belongs to (published external record)
    or a pending group (evidence conflict), never silently creating an event.
    """
    batch_rows = [get_batch(conn, batch_code)] if batch_code else list_batches(conn)
    candidates = []
    for batch in batch_rows:
        bcode = batch["code"]
        current = batch["current_version_no"]
        if current == 0:
            continue
        main = conn.execute(
            "SELECT * FROM ledger_main_records WHERE batch=%s AND version_no=%s "
            "AND (main_code=%s OR linked_mark=%s OR stone=%s OR impression=%s "
            "OR EXISTS (SELECT 1 FROM ledger_aliases a WHERE a.main_record_id=ledger_main_records.id "
            "AND a.alias_code=%s)) LIMIT 1",
            (bcode, current, code, code, code, code, code),
        ).fetchone()
        if main is not None:
            candidates.append({"disposition": "main", "batch": bcode, "version": current,
                               "main_code": main["main_code"],
                               "linked_mark": main["linked_mark"],
                               "event_title": main["event_title"],
                               "stone": main["stone"], "impression": main["impression"],
                               "canonical_copy": main["canonical_copy"]})
            continue
        alias = conn.execute(
            "SELECT m.main_code,m.id FROM ledger_aliases a JOIN ledger_main_records m "
            "ON m.id=a.main_record_id WHERE a.batch=%s AND a.version_no=%s AND a.alias_code=%s LIMIT 1",
            (bcode, current, code),
        ).fetchone()
        if alias is not None:
            main = conn.execute("SELECT * FROM ledger_main_records WHERE id=%s", (alias["id"],)).fetchone()
            candidates.append({"disposition": "main", "batch": bcode, "version": current,
                               "main_code": main["main_code"],
                               "linked_mark": main["linked_mark"],
                               "event_title": main["event_title"],
                               "stone": main["stone"], "impression": main["impression"],
                               "canonical_copy": main["canonical_copy"],
                               "matched_alias": code})
            continue
        pending = conn.execute(
            "SELECT g.group_code,g.reason FROM ledger_pending_groups g "
            "JOIN ledger_pending_members m ON m.group_id=g.id "
            "WHERE g.batch=%s AND g.version_no=%s AND (m.copy_code=%s OR m.snapshot->>'stone'=%s "
            "OR m.snapshot->>'impression'=%s OR m.snapshot->>'survey'=%s) LIMIT 1",
            (bcode, current, code, code, code, code),
        ).fetchone()
        if pending is not None:
            candidates.append({"disposition": "pending", "batch": bcode, "version": current,
                               "group_code": pending["group_code"], "reason": pending["reason"]})
    if not candidates:
        raise DomainError(404, "底册中查无此编号对应的主记录或待核组")
    if batch_code:
        return candidates[0]
    return {"query": code, "matches": candidates}


# ---------------------------------------------------------------------------
# Pins: signed relocation / card anchored to the original ledger version
# ---------------------------------------------------------------------------

def create_pin(conn, batch_code: str, body: PinIn, actor: str) -> dict[str, Any]:
    batch = get_batch(conn, batch_code)
    version_no = body.version_no or batch["current_version_no"]
    if version_no == 0:
        raise DomainError(409, "批次尚未核册，无可锚定的底册版本")
    version = conn.execute(
        "SELECT version_no FROM ledger_versions WHERE batch=%s AND version_no=%s",
        (batch_code, version_no),
    ).fetchone()
    if version is None:
        raise DomainError(404, "锚定的底册版本不存在")
    if not body.relocation and not body.card:
        raise DomainError(422, "锚定需要指定已签迁刻编号或签卡号")

    relocation = None
    card = None
    if body.relocation:
        relocation = conn.execute("SELECT * FROM relocations WHERE code=%s", (body.relocation,)).fetchone()
        if relocation is None:
            raise DomainError(404, "迁刻工单不存在")
    if body.card:
        card = conn.execute("SELECT * FROM inscription_cards WHERE card=%s", (body.card,)).fetchone()
        if card is None:
            raise DomainError(404, "签卡不存在")
        if relocation is None:
            relocation = conn.execute("SELECT * FROM relocations WHERE code=%s",
                                      (card["relocation"],)).fetchone()
            body.relocation = card["relocation"]
    if relocation is not None and relocation["state"] != "certified" and card is None:
        raise DomainError(409, "仅已签迁刻（certified）或已有签卡的记录可锚定原版底册")

    main_code = body.main_code
    snapshot = _load_snapshot_rows(conn, batch_code, version_no)
    if main_code is None:
        origin = relocation["origin"] if relocation else None
        main = _find_main_for_origin(snapshot, origin, card)
        if main is None:
            raise DomainError(409, "原版底册中找不到该迁刻事件对应的主记录，不能锚定")
        main_code = main["main_code"]
    elif not any(m["main_code"] == main_code for m in snapshot["main_records"]):
        raise DomainError(422, "指定主记录不在所锚定版本中")

    if body.relocation and conn.execute(
            "SELECT 1 FROM ledger_pins WHERE relocation=%s", (body.relocation,)).fetchone():
        raise DomainError(409, "该迁刻已锚定底册原版，不能改锚新版本")
    if body.card and conn.execute(
            "SELECT 1 FROM ledger_pins WHERE card=%s", (body.card,)).fetchone():
        raise DomainError(409, "该签卡已锚定底册原版，不能改锚新版本")

    return conn.execute(
        "INSERT INTO ledger_pins(batch,version_no,main_code,relocation,card,note,pinned_by) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (batch_code, version_no, main_code, body.relocation, body.card, body.note, actor),
    ).fetchone()


def list_pins(conn, batch_code: str) -> list[dict[str, Any]]:
    get_batch(conn, batch_code)
    return conn.execute(
        "SELECT * FROM ledger_pins WHERE batch=%s ORDER BY id", (batch_code,)
    ).fetchall()


def _find_main_for_origin(snapshot: dict[str, Any], origin: str | None,
                         card: dict[str, Any] | None) -> dict[str, Any] | None:
    if origin:
        for main in snapshot["main_records"]:
            if main["main_code"] == origin or main["linked_mark"] == origin:
                return main
            if main["impression"] == origin or main["stone"] == origin:
                return main
            if any(origin in a["numbers"] for a in main["aliases"]):
                return main
    if card:
        for main in snapshot["main_records"]:
            if main["impression"] == card["reference_datum"] or main["main_code"] == card["card"]:
                return main
    return None


def review_signed(conn, *, relocation_code: str | None = None, card_code: str | None = None) -> dict[str, Any]:
    """Re-check a signed relocation/card against the PINNED original version."""
    pin = None
    relocation = None
    card = None
    if relocation_code:
        relocation = conn.execute("SELECT * FROM relocations WHERE code=%s",
                                  (relocation_code,)).fetchone()
        if relocation is None:
            raise DomainError(404, "迁刻工单不存在")
        pin = conn.execute("SELECT * FROM ledger_pins WHERE relocation=%s ORDER BY id LIMIT 1",
                           (relocation_code,)).fetchone()
        card = conn.execute("SELECT * FROM inscription_cards WHERE relocation=%s",
                             (relocation_code,)).fetchone()
    if card_code:
        card = conn.execute("SELECT * FROM inscription_cards WHERE card=%s", (card_code,)).fetchone()
        if card is None:
            raise DomainError(404, "签卡不存在")
        relocation = conn.execute("SELECT * FROM relocations WHERE code=%s",
                                   (card["relocation"],)).fetchone()
        pin = conn.execute("SELECT * FROM ledger_pins WHERE card=%s ORDER BY id LIMIT 1",
                           (card_code,)).fetchone()
        if pin is None and relocation is not None:
            pin = conn.execute("SELECT * FROM ledger_pins WHERE relocation=%s ORDER BY id LIMIT 1",
                               (relocation["code"],)).fetchone()
    if pin is None:
        raise DomainError(404, "该已签记录尚未锚定底册版本，请先登记 pin")

    snapshot = _load_snapshot_rows(conn, pin["batch"], pin["version_no"])
    main = next((m for m in snapshot["main_records"] if m["main_code"] == pin["main_code"]), None)
    if main is None:
        raise DomainError(500, "锚定版本快照缺失主记录")
    current = get_batch(conn, pin["batch"])["current_version_no"]
    origin = relocation["origin"] if relocation else None
    origin_main = _find_main_for_origin(snapshot, origin, card)
    consistent = origin_main is not None and origin_main["main_code"] == pin["main_code"]
    return {
        "relocation": relocation["code"] if relocation else (card["relocation"] if card else None),
        "state": relocation["state"] if relocation else None,
        "origin_mark": origin,
        "card": dict(card) if card else None,
        "pinned": True,
        "batch": pin["batch"],
        "pinned_version": pin["version_no"],
        "current_version": current,
        "version_revised": current > pin["version_no"],
        "pin": dict(pin),
        "basis_version": snapshot,
        "basis_main_record": main,
        "recheck": {
            "status": "consistent" if consistent else "mismatch",
            "detail": ("已签迁刻 / 签卡按锚定的原版底册复核：事件仍归属同一条主记录"
                       if consistent else "原版映射与签卡事件不一致，需人工复核"),
            "origin_resolves_to": origin_main["main_code"] if origin_main else None,
        },
    }

