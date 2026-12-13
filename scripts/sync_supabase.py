import json
import os
import re
import sys
import urllib.parse
import urllib.request
import urllib.error

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"]
DATA_FILE = os.environ.get("SYNC_DATA_FILE", "dashboard-sync.json")

BASE_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
}


def request(method, path, payload=None, extra_headers=None):
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    headers = dict(BASE_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
            if not body:
                return None
            try:
                return json.loads(body)
            except json.JSONDecodeError:
                return body
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"HTTP {e.code} {method} {url}: {body}", file=sys.stderr)
        raise


def fetch_all(table):
    return request("GET", f"{table}?select=*") or []


def date_base(value):
    """Return the date portion so rows remain matchable after display time is appended."""
    text = str(value or "").strip()
    return text.split(" ", 1)[0]


def same(record, match):
    for key, expected in match.items():
        actual = record.get(key, "")
        if key == "match_date":
            if date_base(actual) != date_base(expected):
                return False
        elif str(actual).strip() != str(expected).strip():
            return False
    return True


def is_range_date(value):
    text = str(value or "")
    if any(mark in text for mark in ("～", "~", "至")):
        return True
    # Also treat 10/26-10/28, 115/10/26 - 115/10/28, etc. as ranges.
    return bool(re.search(r"\d{1,4}[/.\-]\d{1,2}(?:[/.\-]\d{1,2})?\s*[-–—]\s*\d{1,4}[/.\-]\d{1,2}", text))


def is_placeholder_time(value):
    text = str(value or "").strip()
    if not text:
        return True
    return any(word in text for word in ("待公告", "待大會", "待抽籤", "待排定", "待確認"))


def canonical_tournament_name(value):
    """Normalize equivalent tournament labels used by old summary rows and new detailed rows.

    Example:
      '115學年度 教育盃錦標賽'
      '115學年度教育盃排球賽'
      '臺北市115學年度教育盃中等學校排球錦標賽'
    all map to the same practical key: '115學年度教育盃'.
    """
    text = str(value or "").strip().lower()
    text = re.sub(r"\s+", "", text)
    for token in (
        "臺北市", "台北市", "中等學校", "中小學", "高級中學", "國民中學",
        "籃球", "排球", "羽球", "足球", "擊劍", "空手道", "高爾夫",
        "錦標賽", "競賽", "比賽", "賽",
    ):
        text = text.replace(token, "")
    return text


def sanitize_for_table(table, payload):
    cleaned = dict(payload or {})
    if table == "schedules":
        cleaned.pop("doc_url", None)

        match_date = str(cleaned.get("match_date", "")).strip()
        match_time = str(cleaned.get("match_time", "")).strip()
        if match_date and match_time and not is_range_date(match_date) and not is_placeholder_time(match_time):
            base = date_base(match_date)
            cleaned["match_date"] = f"{base} {match_time}"
    return cleaned


def sync_table(table, operations):
    existing = fetch_all(table)
    print(f"{table}: existing {len(existing)} rows")

    for op in operations:
        match = op.get("match", {})
        values = sanitize_for_table(table, op.get("values", {}))
        default_create = dict(match)
        default_create.update(values)
        create = sanitize_for_table(table, op.get("create", default_create))
        found = next((row for row in existing if same(row, match)), None)

        if found is not None:
            row_id = found.get("id")
            if row_id is None:
                raise RuntimeError(f"Matched {table} row has no id: {found}")
            encoded = urllib.parse.quote(str(row_id), safe="")

            if table == "schedules" and create:
                for key in ("match_date", "match_time"):
                    if key in create:
                        values[key] = create[key]

            # Preserve manually entered match results against later official-sheet re-syncs.
            # Only schedule metadata from source documents may change; result remains authoritative.
            if table == "schedules" and "已完賽" in str(found.get("status", "")):
                values.pop("status", None)

            if values:
                request(
                    "PATCH",
                    f"{table}?id=eq.{encoded}",
                    values,
                    {"Prefer": "return=minimal"},
                )
                found.update(values)
            print(f"UPDATED {table} id={row_id}: {match}")
        else:
            inserted = request(
                "POST",
                table,
                [create],
                {"Prefer": "return=representation"},
            )
            if isinstance(inserted, list) and inserted:
                existing.append(inserted[0])
                print(f"INSERTED {table} id={inserted[0].get('id')}: {match}")
            else:
                existing.append(create)
                print(f"INSERTED {table}: {match}")


def cleanup_superseded_schedule_ranges():
    """Delete old range-summary rows once precise rows for the same tournament exist.

    Tournament names in legacy rows are not always identical to the newer official name,
    so comparison is done with canonical_tournament_name(), not raw text equality.
    """
    rows = fetch_all("schedules")

    precise_keys = {
        canonical_tournament_name(r.get("tournament_name", ""))
        for r in rows
        if canonical_tournament_name(r.get("tournament_name", ""))
        and not is_range_date(r.get("match_date", ""))
        and not is_placeholder_time(r.get("match_time", ""))
    }

    deleted = 0
    for row in rows:
        tournament = str(row.get("tournament_name", "")).strip()
        tournament_key = canonical_tournament_name(tournament)
        if tournament_key in precise_keys and is_range_date(row.get("match_date", "")):
            row_id = row.get("id")
            if row_id is None:
                continue
            encoded = urllib.parse.quote(str(row_id), safe="")
            request(
                "DELETE",
                f"schedules?id=eq.{encoded}",
                None,
                {"Prefer": "return=minimal"},
            )
            deleted += 1
            print(
                "DELETED superseded range schedule "
                f"id={row_id}: {tournament} / {row.get('match_date')} / key={tournament_key}"
            )

    print(f"cleanup: deleted {deleted} superseded range schedule rows")


def cleanup_known_basketball_division_error():
    """Force the 115/10/28 09:00 Dazhi vs Jingmei game to 國女乙B組 and delete duplicates."""
    rows = fetch_all("schedules")
    targets = []
    for row in rows:
        tournament = str(row.get("tournament_name", ""))
        date = date_base(row.get("match_date", ""))
        time = str(row.get("match_time", "")).strip()
        opponents = str(row.get("opponents_draw", ""))
        if (
            "籃球" in tournament
            and date == "115/10/28"
            and time == "09:00"
            and "大直高中" in opponents
            and "景美國中" in opponents
        ):
            targets.append(row)

    if not targets:
        print("basketball correction: no matching row found")
        return

    # Keep one canonical row; patch it to the correct division.
    targets.sort(key=lambda r: int(r.get("id", 0)) if str(r.get("id", "")).isdigit() else 0)
    keep = targets[0]
    keep_id = urllib.parse.quote(str(keep.get("id")), safe="")
    request(
        "PATCH",
        f"schedules?id=eq.{keep_id}",
        {"division": "國女乙B組"},
        {"Prefer": "return=minimal"},
    )
    print(f"basketball correction: patched id={keep.get('id')} to 國女乙B組")

    # Remove any duplicate rows for the same game, regardless of their old division label.
    for row in targets[1:]:
        row_id = row.get("id")
        if row_id is None:
            continue
        encoded = urllib.parse.quote(str(row_id), safe="")
        request(
            "DELETE",
            f"schedules?id=eq.{encoded}",
            None,
            {"Prefer": "return=minimal"},
        )
        print(f"basketball correction: deleted duplicate id={row_id} division={row.get('division')}")



def correct_high_school_soft_baseball_division():
    """Preserve original rows, correct the displayed division without creating duplicates."""
    for row in fetch_all("schedules"):
        name = str(row.get("tournament_name") or "")
        sport = str(row.get("sport") or "")
        division = str(row.get("division") or "")
        if "棒球" in (name + sport) and "全國" in name and "軟式" in division and "國中" in division:
            rid = urllib.parse.quote(str(row["id"]), safe="")
            request("PATCH", f"schedules?id=eq.{rid}", {"division": "高中軟式組"}, {"Prefer": "return=minimal"})
            print(f"Corrected high school soft baseball schedule id={row['id']}")
    for row in fetch_all("tournaments"):
        name = str(row.get("name") or "")
        sport = str(row.get("sport") or "")
        division = str(row.get("divisions") or "")
        if "棒球" in (name + sport) and "軟式" in (name + division) and "國中軟式組" in division:
            rid = urllib.parse.quote(str(row["id"]), safe="")
            updated = division.replace("國中軟式組、高中軟式組", "高中軟式組").replace("國中軟式組", "高中軟式組")
            request("PATCH", f"tournaments?id=eq.{rid}", {"divisions": updated}, {"Prefer": "return=minimal"})
            print(f"Corrected high school soft baseball tournament id={row['id']}")


def cleanup_obsolete_tennis_records():
    """Remove archived Chungh Cheng Cup tennis and obsolete Education Cup range rows.

    Education Cup registration and the seven confirmed single-day group schedules stay.
    """
    removed = {"tournaments": 0, "schedules": 0}
    for row in fetch_all("tournaments"):
        name = str(row.get("name") or "")
        sport = str(row.get("sport") or "")
        if "中正盃" in name and "網球" in (name + sport):
            rid = urllib.parse.quote(str(row["id"]), safe="")
            request("DELETE", f"tournaments?id=eq.{rid}", None, {"Prefer": "return=minimal"})
            removed["tournaments"] += 1
            print(f"REMOVED obsolete Chung Cheng Cup tennis tournament id={row['id']}")
    for row in fetch_all("schedules"):
        name = str(row.get("tournament_name") or "")
        sport = str(row.get("sport") or "")
        if "中正盃" in name and "網球" in (name + sport):
            rid = urllib.parse.quote(str(row["id"]), safe="")
            request("DELETE", f"schedules?id=eq.{rid}", None, {"Prefer": "return=minimal"})
            removed["schedules"] += 1
            print(f"REMOVED obsolete Chung Cheng Cup tennis schedule id={row['id']}")
        elif "教育盃" in name and "網球" in (name + sport) and is_range_date(row.get("match_date")):
            rid = urllib.parse.quote(str(row["id"]), safe="")
            request("DELETE", f"schedules?id=eq.{rid}", None, {"Prefer": "return=minimal"})
            removed["schedules"] += 1
            print(f"REMOVED Education Cup tennis date-range summary id={row['id']}")
    print(f"tennis cleanup completed: {removed}")



def cleanup_old_badminton_range():
    """Remove obsolete Education Cup badminton range, keeping current Dec 21-25 schedule."""
    rows = fetch_all("schedules")
    current = [
        row for row in rows
        if "教育盃" in str(row.get("tournament_name", ""))
        and "羽球" in (str(row.get("sport", "")) + str(row.get("tournament_name", "")))
        and "115/12/21" in str(row.get("match_date", ""))
    ]
    if not current:
        print("badminton old-range cleanup skipped: current range not yet synchronized")
        return
    for row in rows:
        name = str(row.get("tournament_name", ""))
        sport = str(row.get("sport", ""))
        date = str(row.get("match_date", ""))
        if "教育盃" in name and "羽球" in (sport + name) and is_range_date(date) and "115/12/21" not in date:
            rid = urllib.parse.quote(str(row["id"]), safe="")
            request("DELETE", f"schedules?id=eq.{rid}", None, {"Prefer": "return=minimal"})
            print(f"Deleted obsolete badminton range: {row['id']} {date}")



def deduplicate_badminton_range_summary():
    """Keep one current badminton range summary; do not touch exact-date fixtures/results."""
    rows = [
        row for row in fetch_all("schedules")
        if "教育盃" in str(row.get("tournament_name", ""))
        and "羽球" in (str(row.get("sport", "")) + str(row.get("tournament_name", "")))
        and is_range_date(row.get("match_date", ""))
        and "115/12/21" in str(row.get("match_date", ""))
    ]
    if len(rows) <= 1:
        return
    rows.sort(key=lambda r: (
        "高中男子乙組團體" in str(r.get("division", "")),
        "已報名" in str(r.get("status", "")),
        str(r.get("id", ""))
    ), reverse=True)
    for row in rows[1:]:
        rid = urllib.parse.quote(str(row["id"]), safe="")
        request("DELETE", f"schedules?id=eq.{rid}", None, {"Prefer": "return=minimal"})
        print(f"Deleted duplicate badminton range summary id={row['id']}")


def deduplicate_kong_chungcheng_result():
    """Retain the updated original record; remove only duplicate Kong silver-result summary."""
    rows = [
        row for row in fetch_all("schedules")
        if "中正盃" in str(row.get("tournament_name", ""))
        and "空手道" in (str(row.get("sport", "")) + str(row.get("tournament_name", "")))
        and "孔○誠" in (str(row.get("division", "")) + str(row.get("opponents_draw", "")))
        and "115/11/06" in str(row.get("match_date", ""))
        and "第二名" in str(row.get("status", "") + row.get("opponents_draw", ""))
    ]
    if len(rows) <= 1:
        return
    # Keep earliest original ID after it was updated to the silver medal.
    rows.sort(key=lambda r: int(r["id"]) if str(r["id"]).isdigit() else str(r["id"]))
    for row in rows[1:]:
        rid = urllib.parse.quote(str(row["id"]), safe="")
        request("DELETE", f"schedules?id=eq.{rid}", None, {"Prefer": "return=minimal"})
        print(f"Removed duplicated Kong silver karate record id={row['id']}")


def cleanup_old_table_tennis_range():
    """Remove only the superseded 12/12-12/17 Education Cup table tennis interval row.
    Never delete individual match rows or any other tournament.
    """
    rows = fetch_all("schedules")
    has_new = any(
        "教育盃" in str(r.get("tournament_name", ""))
        and "桌球" in str(r.get("tournament_name", ""))
        and str(r.get("match_date", "")).startswith("115/12/12")
        and "國中男子乙組團體賽" in str(r.get("division", ""))
        for r in rows
    )
    if not has_new:
        return
    for row in rows:
        name = str(row.get("tournament_name", ""))
        date = str(row.get("match_date", ""))
        if "教育盃" not in name or "桌球" not in name:
            continue
        if date != "115/12/12～12/17":
            continue
        if "國男乙" not in str(row.get("division", "")):
            continue
        rid = urllib.parse.quote(str(row["id"]), safe="")
        request("DELETE", f"schedules?id=eq.{rid}", None, {"Prefer": "return=minimal"})
        print(f"Removed superseded Education Cup table tennis range id={row['id']}")


def reconcile_education_cup_hard_tennis_schedule_and_results():
    """Align Education Cup hard-court tennis dates to the revised 11/10-11/13 schedule PDF and deduplicate rows."""
    tournament = "臺北市115學年度教育盃中學網球錦標賽"
    rows = [r for r in fetch_all("schedules") if str(r.get("tournament_name", "")).strip() == tournament]

    # 1) Remove superseded 11/09 summary row (all hard-court team ties ran on 11/10 per revised schedule PDF).
    for row in rows:
        if date_base(row.get("match_date", "")) == "115/11/09" and "硬式" in str(row.get("division", "")):
            rid = urllib.parse.quote(str(row["id"]), safe="")
            request("DELETE", f"schedules?id=eq.{rid}", None, {"Prefer": "return=minimal"})
            print(f"Removed superseded 115/11/09 hard-court tennis summary id={row['id']}")

    # 2) Align 11/10, 11/11, 11/12 daily summary divisions to the revised schedule PDF.
    summary_division_by_date = {
        "115/11/10": "硬式｜國男甲、國女甲、高男甲、高女甲｜團體賽",
        "115/11/11": "硬式｜國男甲、國女甲、高男甲、高女甲｜單打",
        "115/11/12": "硬式｜國男甲、國女甲、高男甲、高女甲｜雙打",
    }
    for row in rows:
        base = date_base(row.get("match_date", ""))
        div = str(row.get("division", "")).strip()
        if base in summary_division_by_date and div.startswith("硬式｜"):
            target_div = summary_division_by_date[base]
            if div != target_div:
                rid = urllib.parse.quote(str(row["id"]), safe="")
                request("PATCH", f"schedules?id=eq.{rid}", {"division": target_div}, {"Prefer": "return=minimal"})
                print(f"Updated hard-court summary division id={row['id']} ({base}) -> {target_div}")

    # 3) Match exact competition dates onto existing hard-court result records and deduplicate.
    target_dates = {
        "硬式網球｜高中男子甲組團體賽": "115/11/10",
        "硬式網球｜高中女子甲組團體賽": "115/11/10",
        "硬式網球｜高中男子甲組個人單打（曾○謙）": "115/11/11",
        "硬式網球｜國中女子甲組個人單打（李○瑾）": "115/11/11",
        "硬式網球｜高中男子甲組個人單打（王○元）": "115/11/11",
        "硬式網球｜高中男子甲組雙打（陳○宇／藍○翔）": "115/11/12",
        "硬式網球｜高中男子甲組雙打（呂○霆／徐○原）": "115/11/12",
    }
    for division, target_date in target_dates.items():
        matches = [r for r in rows if str(r.get("division", "")).strip() == division]
        if not matches:
            continue
        matches.sort(key=lambda r: (
            "並列第五" in str(r.get("opponents_draw", "")),
            "並列第五" in str(r.get("status", "")),
            date_base(r.get("match_date", "")) == target_date,
            -(int(r["id"]) if str(r.get("id", "")).isdigit() else 0),
        ), reverse=True)
        keep = matches[0]
        if date_base(keep.get("match_date", "")) != target_date:
            rid = urllib.parse.quote(str(keep["id"]), safe="")
            request("PATCH", f"schedules?id=eq.{rid}", {"match_date": target_date}, {"Prefer": "return=minimal"})
            print(f"Matched date for {division} id={keep['id']} -> {target_date}")
        for dup in matches[1:]:
            rid = urllib.parse.quote(str(dup["id"]), safe="")
            request("DELETE", f"schedules?id=eq.{rid}", None, {"Prefer": "return=minimal"})
            print(f"Deleted duplicate hard-court tennis row id={dup['id']} ({division})")


def reconcile_soft_tennis_dates_and_wushu_name():
    """Set undated Education Cup tennis matches to 115/11/13 and standardize Wushu athlete name to 黃○菡."""
    rows = fetch_all("schedules")

    # 1) Update undated Education Cup tennis schedule rows ("確切日期待核對") to 115/11/13.
    tennis_name = "臺北市115學年度教育盃中學網球錦標賽"
    for row in rows:
        if str(row.get("tournament_name", "")).strip() != tennis_name:
            continue
        if str(row.get("match_date", "")).strip() == "確切日期待核對":
            rid = urllib.parse.quote(str(row["id"]), safe="")
            adv = str(row.get("advancement_rule", "")).replace(
                "個別出賽日期、對戰及比分待正式成績單核對",
                "比賽日期登記為115/11/13；個別對戰及比分待正式成績單核對",
            )
            request(
                "PATCH",
                f"schedules?id=eq.{rid}",
                {"match_date": "115/11/13", "advancement_rule": adv},
                {"Prefer": "return=minimal"},
            )
            print(f"Updated undated tennis match id={row['id']} ({row.get('division')}) -> 115/11/13")

    # 2) Force-update completed Wushu schedule rows (sync_table skips status updates on 已完賽 rows).
    wushu_name = "臺北市115學年度教育盃中等學校武術錦標賽"
    for row in rows:
        if str(row.get("tournament_name", "")).strip() != wushu_name:
            continue
        div = str(row.get("division", "")).strip()
        rid = urllib.parse.quote(str(row["id"]), safe="")
        if div == "高中女子組｜傳統短兵器（刀劍含雙手把）、傳統南拳第二類（閩粵長橋大馬類）；2人4項":
            request(
                "PATCH",
                f"schedules?id=eq.{rid}",
                {
                    "opponents_draw": "黃○菡、鍾○帆各報2項；個別出賽時間及籤位待公告",
                    "status": "已完賽｜成績：大直高中高中女子組傳統南拳第二類第二名（黃○菡）｜晉級：不適用",
                },
                {"Prefer": "return=minimal"},
            )
            print(f"Updated Wushu summary schedule id={row['id']} to 黃○菡")
        elif div == "個人｜傳統南拳第二類（高中女子組）":
            request(
                "PATCH",
                f"schedules?id=eq.{rid}",
                {
                    "opponents_draw": "黃○菡（大直高中）",
                    "advancement_rule": "正式總成績表第3頁序號37：高中女子組傳統南拳第二類第二名（依官方總成績表公告姓名黃○菡為準）。",
                },
                {"Prefer": "return=minimal"},
            )
            print(f"Updated Wushu result schedule id={row['id']} to 黃○菡")


with open(DATA_FILE, "r", encoding="utf-8") as f:
    data = json.load(f)

reconcile_education_cup_hard_tennis_schedule_and_results()
reconcile_soft_tennis_dates_and_wushu_name()
sync_table("tournaments", data.get("tournaments", []))
sync_table("schedules", data.get("schedules", []))
cleanup_known_basketball_division_error()
cleanup_superseded_schedule_ranges()
correct_high_school_soft_baseball_division()
cleanup_obsolete_tennis_records()
cleanup_old_badminton_range()
deduplicate_badminton_range_summary()
deduplicate_kong_chungcheng_result()
cleanup_old_table_tennis_range()
print("Dashboard sync completed.")
