"""Two incompatible historic vertical surveys and a local anchor cluster."""


def seed(conn):
    with conn.cursor() as cursor:
        cursor.executemany("INSERT INTO surveys VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",[
            ("SUR-NORTH","High ravine section","DAT-1985","1985-09"),
            ("SUR-SOUTH","Lower chute section","DAT-1963","1963-06"),
        ])
        cursor.executemany(
            "INSERT INTO benchmarks(code,survey,mark,east_m,north_m,height_m) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            [("BEN-A","SUR-NORTH","SILL-A",0,0,13.04),("BEN-B","SUR-NORTH","SILL-B",0,30,13.08),
             ("BEN-C","SUR-NORTH","SILL-C",40,0,13.02),("BEN-D","SUR-NORTH","SILL-D",40,30,13.06),
             ("BEN-X","SUR-SOUTH","SILL-X",15,15,13.05)],
        )
        cursor.execute("INSERT INTO flood_marks VALUES('FM-1954','SUR-NORTH','STONE-14',14,14,'WAX-1954','1954 autumn event') "
                       "ON CONFLICT DO NOTHING")
    seed_ledger(conn)


# ---------------------------------------------------------------------------
# 石刻登记口收来的两组旧拓抄本 -> 批次核底册
# ---------------------------------------------------------------------------

LEDGER_BATCHES = [
    ("BATCH-GRP-01", "第一组 · 北岫1954洪水旧拓抄本", "第一组",
     "登记口首批收来；卡面测网、石号、拓号互有错位，明早迁刻选石核底册用"),
    ("BATCH-GRP-02", "第二组 · 南槽旧拓抄本", "第二组",
     "含1963年南槽洪水、1988年北山洪水各一份，以及1971/1972相近编号证据冲突三份"),
]

# 字段：抄本号、卡面测网（原样）、卡面石号、卡面拓号、事件描述、显式年份、类型、更正对象
GROUP_01_INITIAL = [
    ("CARD-5401", "SUR-NORTH", "STONE-14", "WAX-1954", "1954年秋北岫洪水刻线", 1954, "initial", None),
    ("CARD-5402", "DAT-1985", "STONE-14", "WAX-1954", "一九五四年秋大水", None, "initial", None),
    ("CARD-5403", "SUR-NORTH", "STONE-15", "WAX-1954B", "54年秋崖壁刻痕（拓号尾注B）", 1954, "initial", None),
    ("CARD-5404", "SUR-NORTH", "STONE-14", "WAX-1954", "1954 autumn flood mark", 1954, "initial", None),
]

GROUP_01_CORRECTION = [
    ("CARD-5405", "SUR-NORTH", "STONE-14", "WAX-1954",
     "1954年秋洪水（晚到更正卡：STONE-15、WAX-1954B 系旧卡抄录之误）", 1954,
     "correction", "CARD-5403"),
]

GROUP_02_COPIES = [
    ("CARD-6301", "SUR-SOUTH", "STONE-31", "WAX-1963", "1963年夏南槽洪水刻线", 1963, "initial", None),
    ("CARD-6302", "DAT-1963", "STONE-31", "WAX-1963", "一九六三年夏南槽水痕", None, "initial", None),
    ("CARD-8801", "SUR-NORTH", "STONE-88", "WAX-1988", "1988年秋北山洪水", 1988, "initial", None),
    # 相近编号（STONE-71/72、WAX-1971/1972、CARD-7101/7102）但年份与测网基准冲突
    ("CARD-7101", "SUR-NORTH", "STONE-71", "WAX-1971", "1971年秋洪水", 1971, "initial", None),
    ("CARD-7102", "SUR-SOUTH", "STONE-72", "WAX-1972", "1972年夏洪水", 1972, "initial", None),
    ("CARD-7103", "GRID-OLD", "STONE-71", "WAX-1971", "1971年秋刻线（旧测网注记，无法对应在册基准）", 1971, "initial", None),
]


def _insert_copies(conn, batch, rows):
    from domain import ledger
    for code, survey, stone, impression, label, year, kind, correction_of in rows:
        resolved_year = ledger.parse_year(label, year)
        conn.execute(
            "INSERT INTO ledger_copies(batch,copy_code,survey,stone,impression,event_label,"
            "event_year,kind,correction_of) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (batch,copy_code) DO NOTHING",
            (batch, code, survey, stone, impression, label, resolved_year, kind, correction_of),
        )


def seed_ledger(conn):
    from domain import ledger

    for code, title, group_label, note in LEDGER_BATCHES:
        conn.execute(
            "INSERT INTO ledger_batches(code,title,group_label,note,created_by) "
            "VALUES(%s,%s,%s,%s,'seed') ON CONFLICT (code) DO NOTHING",
            (code, title, group_label, note),
        )

    # 第一组：先核初始四份 -> v1（一条 FM-1954 主记录 + 三个原号别名）；
    # 晚到更正卡补录后再核 -> 另成 v2，v1 快照保持不变。
    _insert_copies(conn, "BATCH-GRP-01", GROUP_01_INITIAL)
    ledger.reconcile(conn, "BATCH-GRP-01", "seed")
    _insert_copies(conn, "BATCH-GRP-01", GROUP_01_CORRECTION)
    ledger.reconcile(conn, "BATCH-GRP-01", "seed")

    # 第二组：一次核册 -> FM-1963、FM-1988 两条主记录，1971/1972 三份进待核组。
    _insert_copies(conn, "BATCH-GRP-02", GROUP_02_COPIES)
    ledger.reconcile(conn, "BATCH-GRP-02", "seed")
