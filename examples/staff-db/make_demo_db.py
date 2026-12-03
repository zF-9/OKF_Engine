#!/usr/bin/env python3
"""Generate a synthetic staff.db with the same schema as OKF-SM2.

100 staff + child rows, all fake. Seeded for reproducibility.

    python make_demo_db.py [--seed 42] [--out demo_staff.db]
"""
from __future__ import annotations

import argparse
import random
import sqlite3
import string
from pathlib import Path

HERE = Path(__file__).parent

# ---------------------------------------------------------------- schema
# Exact DDL shape from OKF-SM2/etl.py (same columns, types, PKs).
SCHEMA = """
CREATE TABLE IF NOT EXISTS staff (
    ic_new TEXT PRIMARY KEY,
    ic_old TEXT,
    name TEXT,
    honorific_title TEXT,
    place_of_birth TEXT,
    date_of_birth TEXT,
    date_of_birth_raw TEXT,
    dob_year INTEGER,
    gender TEXT,
    citizenship TEXT,
    race TEXT,
    bumiputera TEXT,
    religion TEXT,
    marital_status TEXT,
    email TEXT,
    employee_no TEXT,
    mobile_phone TEXT,
    home_address TEXT,
    home_phone TEXT,
    mailing_address TEXT,
    office_phone TEXT,
    status TEXT,
    photo_file TEXT,
    agency_folder TEXT,
    agency TEXT,
    ministry TEXT,
    station_unit TEXT,
    span_file_no TEXT,
    jkm_file_no TEXT,
    personal_file_no TEXT,
    kwsp_no TEXT,
    tax_no TEXT,
    tambang_percuma_ref TEXT,
    tambang_percuma_date TEXT,
    first_appointment_post TEXT,
    first_appointment_date TEXT,
    first_confirmation_date TEXT,
    berpencen_date TEXT,
    retirement_age TEXT,
    retirement_date TEXT,
    pension_benefit TEXT,
    harta_ref TEXT,
    harta_date TEXT,
    appointing_authority TEXT,
    service_scheme TEXT,
    job_title TEXT,
    grade TEXT,
    position_appointment_date TEXT,
    appointment_tenure TEXT,
    position_tenure TEXT,
    is_kup TEXT,
    probation_start TEXT,
    probation_end TEXT,
    confirmation_date TEXT,
    shared_service TEXT
);
CREATE INDEX IF NOT EXISTS idx_staff_agency   ON staff(agency);
CREATE INDEX IF NOT EXISTS idx_staff_ministry ON staff(ministry);
CREATE INDEX IF NOT EXISTS idx_staff_grade    ON staff(grade);
CREATE INDEX IF NOT EXISTS idx_staff_name     ON staff(name);

CREATE TABLE IF NOT EXISTS appointments (
    ic TEXT,
    seq INTEGER,
    post TEXT,
    grade_scale TEXT,
    tenure TEXT,
    date_start TEXT,
    date_end TEXT,
    basis TEXT,
    ref_no_date TEXT,
    confirmation_date TEXT,
    PRIMARY KEY (ic, seq)
);
CREATE TABLE IF NOT EXISTS examinations (
    ic TEXT,
    seq INTEGER,
    exam_title TEXT,
    subject_series TEXT,
    result TEXT,
    date_end TEXT,
    mandatory TEXT,
    ref_date TEXT,
    PRIMARY KEY (ic, seq)
);
CREATE TABLE IF NOT EXISTS trainings (
    ic TEXT,
    seq INTEGER,
    course_type TEXT,
    course_name TEXT,
    field TEXT,
    venue TEXT,
    date_start TEXT,
    date_end TEXT,
    days INTEGER,
    organizer TEXT,
    ref_no_date TEXT,
    PRIMARY KEY (ic, seq)
);
CREATE TABLE IF NOT EXISTS performance (
    ic TEXT,
    seq INTEGER,
    year INTEGER,
    score REAL,
    PRIMARY KEY (ic, seq)
);
CREATE TABLE IF NOT EXISTS salary (
    ic TEXT,
    seq INTEGER,
    year INTEGER,
    movement_type TEXT,
    month TEXT,
    grade_scale TEXT,
    scale_type TEXT,
    pay_scale TEXT,
    basic_pay REAL,
    prior_year_score TEXT,
    reference TEXT,
    notes TEXT,
    PRIMARY KEY (ic, seq)
);
CREATE TABLE IF NOT EXISTS skt (
    ic TEXT,
    year INTEGER,
    name TEXT,
    panel_tot REAL,
    department_code TEXT,
    station_desc TEXT,
    report_pyd TEXT,
    report_ppp TEXT,
    done TEXT,
    done_1 TEXT,
    done_2 TEXT,
    ppp_confirm TEXT,
    ppp_confirm2 TEXT,
    PRIMARY KEY (ic, year)
);
CREATE TABLE IF NOT EXISTS skt_activities (
    ic TEXT,
    year INTEGER,
    seq INTEGER,
    activity TEXT,
    quantity TEXT,
    ext_activity TEXT,
    ext_quantity TEXT,
    other_activity TEXT,
    PRIMARY KEY (ic, year, seq)
);
CREATE INDEX IF NOT EXISTS idx_appointments_ic ON appointments(ic);
CREATE INDEX IF NOT EXISTS idx_examinations_ic ON examinations(ic);
CREATE INDEX IF NOT EXISTS idx_trainings_ic    ON trainings(ic);
CREATE INDEX IF NOT EXISTS idx_performance_ic  ON performance(ic);
CREATE INDEX IF NOT EXISTS idx_salary_ic       ON salary(ic);
CREATE INDEX IF NOT EXISTS idx_skt_ic          ON skt(ic);
CREATE INDEX IF NOT EXISTS idx_skt_act_ic      ON skt_activities(ic);
"""

# ---------------------------------------------------------------- vocab
FIRST_M = ["AHMAD", "MUHAMMAD", "SITI", "NURUL", "MOHD", "ABDUL",
           "FARIDAH", "JAMAL", "KHAIRUL", "NORAINI", "IZWAN", "ZULKIFLI",
           "AMIRAH", "HAFIZ", "SOFIA", "RIDZUAN", "NADIA", "FAIZAL",
           "LAYLA", "SYAFIQ"]
FIRST_F = ["NURUL", "SITI", "FARIDAH", "NORAINI", "AMIRAH", "SOFIA",
           "NADIA", "LAYLA", "AISHAH", "ZALEHA", "ROSA", "MARIA"]
LAST = ["BIN", "BINTI", "APING", "GONDING", "SULAIMAN", "ABDUL RAHMAN",
        "KASSIM", "OMAR", "IBRAHIM", "AHMAD", "MOHD NOOR", "HASSAN",
        "DAUD", "SALLEH", "TARIP", "GUNTING", "MINANG", "SIMPANG"]
PLACE = ["KOTA KINABALU", "SANDAKAN", "TAWAU", "LAHAD DATU", "KUDAT",
         "PENAMPANG", "TAMPARULI", "RANAU", "KUNAK", "BEAUFORT"]
RACES = ["Kadazan/Dusun", "Bajau", "Brunei", "Chinese", "Indian",
         "Other"]
RELIGIONS = ["Islam", "Kristian", "Buddhisme", "Hinduisme", "Lain-lain"]
MARITAL = ["Bujang", "Kahwin", "Duda", "Janda"]
GRADES = ["N1 (SSPA)", "N2 (SSPA)", "N3 (SSPA)", "N4 (SSPA)",
          "W1 (SSPA)", "W2 (SSPA)", "H1 (SSPA)", "H2 (SSPA)",
          "G5 (SSPA)", "G4 (SSPA)", "GA19 (SSM) — SSM GA19"]
UNITS = ["Bhgn Khidmat Pengurusan", "Bhgn Kerajaan Digital", "INSAN",
         "Bahagian Perkhidmatan Awam", "Bhgn Kewangan",
         "Bhgn Pembangunan Modal Insan", "Bhgn Hal Ehwal Undang-undang",
         "Unit Perancangan", "Bhgn Pengurusan Aset"]
SCHEMES = ["Pembantu Tadbir (Perkeranian/ Operasi)",
           "Pembantu Penguat Kuasa", "Pegawai Tadbir",
           "Pembantu Pentadbir", "Pegawai Khidmat Pelanggan"]
POSTS = ["Pembantu Tadbir", "Pegawai Tadbir", "Pembantu Penguat Kuasa",
         "Pegawai Perkhidmatan Pendidikan", "Pembantu Pegawai"]
COURSES = ["Kursus Pengurusan Prestasi", "Bengkel Digitalisasi",
           "Taklimat Keselamatan Siber", "Kursus Kepimpinan",
           "Bengkel Pengurusan Data", "Kursus Perkhidmatan Pelanggan",
           "Taklimat Akauntabiliti", "Kursus Pembelajaran Kendiri"]
COURSE_TYPES = ["Bengkel", "Kursus", "Taklimat"]
MONTHS = ["Januari", "Februari", "Mac", "April", "Mei", "Jun",
          "Julai", "Ogos", "September", "Oktober", "November",
          "Disember"]
EXAMS = ["Pentaksiran Kelayakan", "Peperiksaan Dalaman",
         "Kelayakan Profesional"]
ACTIVITIES = [
    "Menyiapkan laporan prestasi suku tahun",
    "Memantau pelaksanaan KPI bahagian",
    "Menyedia cadangan penambahbaikan proses",
    "Mengendalikan sesi taklimat staf",
    "Mengemas kini pangkalan data unit",
]


def make_ic(rng: random.Random) -> str:
    # synthetic 12-digit IC-like string (not a real MyKad)
    y = rng.randint(70, 99)
    m = rng.randint(1, 12)
    d = rng.randint(1, 28)
    return f"{y:02d}{m:02d}{d:02d}{rng.randint(0, 999999):06d}"


def make_name(rng: random.Random) -> tuple[str, str]:
    gender = rng.choice(["Lelaki", "Perempuan"])
    if gender == "Lelaki":
        first = rng.choice(FIRST_M)
        name = f"{first} BIN {rng.choice(['AHMAD', 'SALLEH', 'OMAR', 'IBRAHIM', 'KASSIM'])}"
        if rng.random() < 0.3:
            name = f"{first} BIN HAJI {rng.choice(['AHMAD', 'SALLEH', 'OMAR'])}"
    else:
        first = rng.choice(FIRST_F)
        name = f"{first} BINTI {rng.choice(['AHMAD', 'SALLEH', 'OMAR', 'IBRAHIM', 'KASSIM'])}"
        if rng.random() < 0.3:
            name = f"{first} BINTI HAJI {rng.choice(['AHMAD', 'SALLEH', 'OMAR'])}"
    return name, gender


def ymd(rng: random.Random, y0: int = 1970, y1: int = 1995) -> str:
    return f"{rng.randint(y0, y1):04d}-{rng.randint(1,12):02d}-{rng.randint(1,28):02d}"


def generate(out_path: Path, n: int = 100, seed: int = 42) -> None:
    rng = random.Random(seed)
    if out_path.exists():
        out_path.unlink()
    con = sqlite3.connect(out_path)
    con.executescript(SCHEMA)
    cur = con.cursor()

    # shared course instances so cohorts (same course + date) exist
    instances = []
    for _ in range(60):
        course = rng.choice(COURSES)
        sy = rng.randint(2019, 2025)
        sm = rng.randint(1, 12)
        sd = rng.randint(1, 28)
        days = rng.randint(1, 5)
        instances.append({
            "course": course,
            "type": rng.choice(COURSE_TYPES),
            "date_start": f"{sy}-{sm:02d}-{sd:02d}",
            "date_end": f"{sy}-{sm:02d}-{min(28, sd + days):02d}",
            "days": days,
            "venue": rng.choice(PLACE),
            "organizer": rng.choice(["INTAN", "JPA", "Kementerian"]),
            "field": rng.choice(["Pengurusan", "Teknologi", "Kepimpinan"]),
        })

    for i in range(n):
        ic = make_ic(rng)
        name, gender = make_name(rng)
        dob = ymd(rng, 1968, 1998)
        unit = rng.choice(UNITS)
        grade = rng.choice(GRADES)
        scheme = rng.choice(SCHEMES)
        agency = "Jabatan Perkhidmatan Awam Negeri"
        ministry = "Jabatan Ketua Menteri Sabah"
        tenure = rng.choice(["Tetap & Berpencen", "Kontrak", "Sementara"])
        pension = rng.choice(["Pencen", "KWSP"])
        cols = [
            "ic_new", "ic_old", "name", "honorific_title",
            "place_of_birth", "date_of_birth", "dob_year", "gender",
            "citizenship", "race", "bumiputera", "religion",
            "marital_status", "email", "employee_no", "mobile_phone",
            "home_address", "status", "agency", "ministry",
            "station_unit", "kwsp_no", "tax_no",
            "first_appointment_post", "first_appointment_date",
            "retirement_age", "pension_benefit", "appointing_authority",
            "service_scheme", "job_title", "grade",
            "position_appointment_date", "appointment_tenure", "is_kup",
        ]
        vals = [
            ic, None, name, rng.choice(["Encik", "Cik", "Puan"]),
            rng.choice(PLACE), dob, int(dob[:4]), gender, "Malaysia",
            rng.choice(RACES), rng.choice(["Ya", "Tidak"]),
            rng.choice(RELIGIONS), rng.choice(MARITAL),
            f"{name.lower().replace(' ', '.')}@jpan.example",
            f"EMP{10000 + i}",
            f"01{rng.randint(10000000, 99999999)}",
            f"Lot {rng.randint(1, 999)}, {rng.choice(PLACE)}",
            "Aktif", agency, ministry, unit,
            f"KWSP{rng.randint(1000000000, 9999999999)}",
            f"TAX{rng.randint(10000000, 99999999)}",
            rng.choice(POSTS), ymd(rng, 1990, 2015), "60",
            pension, "Jabatan", scheme, rng.choice(POSTS), grade,
            ymd(rng, 2015, 2024), tenure, rng.choice(["Ya", "Tidak"]),
        ]
        assert len(cols) == len(vals), (len(cols), len(vals))
        cur.execute(
            f"INSERT INTO staff ({','.join(cols)})"
            f" VALUES ({','.join('?' * len(cols))})", vals)

        # appointments 2-6
        for seq in range(1, rng.randint(2, 7)):
            start = f"{rng.randint(2005, 2023)}-{rng.randint(1,12):02d}-01"
            end = f"{rng.randint(2024, 2025)}-{rng.randint(1,12):02d}-01" \
                if seq < 3 else None
            cur.execute(
                "INSERT INTO appointments (ic, seq, post, grade_scale,"
                " tenure, date_start, date_end, basis) VALUES (?,?,?,?,?,?,?,?)",
                (ic, seq, rng.choice(POSTS), grade,
                 rng.choice(["Tetap", "Kontrak", "Sementara"]),
                 start, end, "Pelantikan Tetap"))

        # examinations 0-5
        for seq in range(1, rng.randint(0, 6)):
            cur.execute(
                "INSERT INTO examinations (ic, seq, exam_title,"
                " subject_series, result, date_end, mandatory)"
                " VALUES (?,?,?,?,?,?,?)",
                (ic, seq, rng.choice(EXAMS),
                 rng.choice(["Siri A", "Siri B", "Siri C"]),
                 rng.choice(["Lulus", "Tidak Lulus", "Cemerlang"]),
                 f"{rng.randint(2015, 2025)}-{rng.randint(1,12):02d}-15",
                 rng.choice(["Ya", "Tidak"])))

        # trainings 5-20 — drawn from shared instances so cohorts match
        for seq in range(1, rng.randint(5, 21)):
            inst = rng.choice(instances)
            cur.execute(
                "INSERT INTO trainings (ic, seq, course_type, course_name,"
                " field, venue, date_start, date_end, days, organizer)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (ic, seq, inst["type"], inst["course"], inst["field"],
                 inst["venue"], inst["date_start"], inst["date_end"],
                 inst["days"], inst["organizer"]))

        # performance: one per year 2021-2025 for ~80%
        if rng.random() < 0.8:
            for seq, yr in enumerate(range(2021, 2026), 1):
                cur.execute(
                    "INSERT INTO performance (ic, seq, year, score)"
                    " VALUES (?,?,?,?)",
                    (ic, seq, yr, round(rng.uniform(65, 98), 1)))

        # salary: subset of months for 2023-2025
        base = rng.uniform(1800, 5500)
        for seq in range(1, rng.randint(6, 18)):
            yr = rng.choice([2023, 2024, 2025])
            mo = rng.choice(MONTHS)
            pay = round(base * rng.uniform(0.95, 1.15), 0)
            cur.execute(
                "INSERT INTO salary (ic, seq, year, movement_type, month,"
                " grade_scale, scale_type, pay_scale, basic_pay)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (ic, seq, yr, rng.choice(["Kenaikan Gaji", "Biasa"]),
                 mo, grade, "SSPA", grade.split(" ")[0], pay))

        # skt ~60% of staff, 2023-2025
        if rng.random() < 0.6:
            for yr in (2023, 2024, 2025):
                if rng.random() < 0.85:
                    panel = round(rng.uniform(60, 95), 1)
                    cur.execute(
                        "INSERT OR REPLACE INTO skt (ic, year, name,"
                        " panel_tot, department_code, station_desc,"
                        " report_pyd, report_ppp, done, ppp_confirm)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (ic, yr, name, panel, "11D", unit,
                         f"Laporan prestasi {yr} untuk {name[:30]}…",
                         f"Pengesahan PPP {yr}…",
                         rng.choice(["Y", "B", None]),
                         rng.choice(["Y", "B", None])))
                    for aseq in range(1, rng.randint(4, 9)):
                        cur.execute(
                            "INSERT OR REPLACE INTO skt_activities"
                            " (ic, year, seq, activity, quantity,"
                            " ext_activity, ext_quantity, other_activity)"
                            " VALUES (?,?,?,?,?,?,?,?)",
                            (ic, yr, aseq, rng.choice(ACTIVITIES),
                             f"{rng.randint(1, 10)} unit",
                             rng.choice(["Capai", "Sebahagian", None]),
                             f"{rng.randint(1, 10)} unit", None))

    con.commit()
    counts = {}
    for t in ("staff", "appointments", "examinations", "trainings",
              "performance", "salary", "skt", "skt_activities"):
        counts[t] = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    con.close()
    print(f"wrote {out_path} ({out_path.stat().st_size:,} bytes)")
    for t, c in counts.items():
        print(f"  {t:16} {c:,}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--rows", type=int, default=100,
                    help="number of staff rows (default 100)")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    out = Path(args.out) if args.out else (HERE / "demo_staff.db")
    generate(out, n=args.rows, seed=args.seed)
