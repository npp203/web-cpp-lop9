```python
# -*- coding: utf-8 -*-
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from functools import wraps
from flask import Flask, g, jsonify, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash
from problems_data import CATEGORIES, PROBLEMS, PROBLEMS_MAP

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "cpp9_secret_key_change_in_prod_2026")
DB_PATH = os.environ.get("DB_PATH", "database.db")

# Định nghĩa 8 danh hiệu thành tích
ACHIEVEMENTS = [
    {"key": "first_ac", "name": "Khởi đầu C++", "desc": "Giải đúng bài tập đầu tiên", "icon": "🌱"},
    {"key": "ten_ac", "name": "Học trò chăm chỉ", "desc": "Giải đúng 10 bài tập", "icon": "📘"},
    {"key": "thirty_ac", "name": "Thành thạo cơ bản", "desc": "Giải đúng 30 bài tập", "icon": "⚡"},
    {"key": "sixty_ac", "name": "Bậc thầy Lớp 9", "desc": "Giải đúng 60 bài tập", "icon": "🔥"},
    {"key": "hundred_ac", "name": "Huyền thoại 100/100", "desc": "Hoàn thành toàn bộ 100 bài tập", "icon": "👑"},
    {"key": "persistent", "name": "Không bỏ cuộc", "desc": "Sửa lỗi thành công ở bài từng bị sai", "icon": "💪"},
    {"key": "hsg_master", "name": "Chinh phục HSG", "desc": "Giải đúng ít nhất 5 bài mức độ HSG", "icon": "🏅"},
    {"key": "score_300", "name": "Cao thủ điểm số", "desc": "Đạt tổng điểm từ 300 trở lên", "icon": "💎"},
]


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            full_name TEXT NOT NULL,
            class_name TEXT DEFAULT '9A',
            role TEXT DEFAULT 'student',
            status TEXT DEFAULT 'pending',
            score INTEGER DEFAULT 0,
            solved_count INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_solved_at TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            problem_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            status TEXT NOT NULL,
            passed_tests INTEGER DEFAULT 0,
            total_tests INTEGER DEFAULT 0,
            error_detail TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS user_solved (
            user_id INTEGER NOT NULL,
            problem_id INTEGER NOT NULL,
            points_earned INTEGER NOT NULL,
            solved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, problem_id)
        );

        CREATE TABLE IF NOT EXISTS user_achievements (
            user_id INTEGER NOT NULL,
            achievement_key TEXT NOT NULL,
            unlocked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, achievement_key)
        );
        """
    )
    # Tạo tài khoản Admin mặc định nếu chưa có
    cur = db.execute("SELECT id FROM users WHERE username = 'admin'")
    if cur.fetchone() is None:
        db.execute(
            """
            INSERT INTO users (username, password_hash, full_name, class_name, role, status)
            VALUES (?, ?, ?, ?, 'admin', 'approved')
            """,
            ("admin", generate_password_hash("Admin@123"), "Quản Trị Viên", "GV"),
        )
    db.commit()
    db.close()


init_db()


def get_current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not user or user["status"] != "approved":
        session.clear()
        return None
    return user


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Vui lòng đăng nhập bằng tài khoản đã được Admin duyệt!"}), 401
        return f(user, *args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user or user["role"] != "admin":
            return jsonify({"error": "Chỉ Admin mới có quyền thực hiện thao tác này!"}), 403
        return f(user, *args, **kwargs)
    return decorated


# ================= XỬ LÝ LỖI & CHẤM BÀI C++ =================
def explain_cpp_compile_error(raw_err):
    hints = []
    if "expected ';'" in raw_err:
        hints.append("Thiếu dấu chấm phẩy `;` ở cuối câu lệnh (thường nằm ở dòng ngay phía trên).")
    if "was not declared in this scope" in raw_err:
        hints.append("Có biến hoặc hàm chưa được khai báo, gõ sai tên biến, hoặc thiếu thư viện `#include`.")
    if "expected '}'" in raw_err:
        hints.append("Thiếu dấu đóng ngoặc nhọn `}`.")
    if "no match for 'operator>>'" in raw_err or "no match for 'operator<<'" in raw_err:
        hints.append("Kiểm tra lại chiều mũi tên của `cin >>` và `cout <<`.")
    if "stray" in raw_err:
        hints.append("Có ký tự lạ (ví dụ gõ nhầm dấu tiếng Việt có dấu) nằm ngoài chuỗi.")
    if "ld returned 1 exit status" in raw_err or "undefined reference to `main'" in raw_err:
        hints.append("Chương trình bị thiếu hàm `int main()`.")
    return hints


def normalize_output(text):
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def grade_cpp_code(code, tests):
    # Chặn các lệnh hệ thống nguy hiểm khi chạy web công khai
    dangerous_patterns = [
        r"\bsystem\s*\(", r"\bpopen\s*\(", r"\bfork\s*\(",
        r"\bexec[lv]", r"<windows\.h>", r"<filesystem>", r"\bunlink\s*\("
    ]
    for pat in dangerous_patterns:
        if re.search(pat, code):
            return {
                "status": "CE",
                "passed": 0,
                "total": len(tests),
                "message": "Mã nguồn chứa lệnh hệ thống không được phép trên hệ thống chấm bài trực tuyến.",
                "hints": ["Chỉ sử dụng các thư viện chuẩn C++ như <iostream>, <cmath>, <algorithm>, <string>, <vector>..."],
                "detail": None,
            }

    if not shutil.which("g++"):
        return {
            "status": "CE",
            "passed": 0,
            "total": len(tests),
            "message": "Máy chủ chưa cài đặt trình biên dịch g++. Vui lòng cài g++ hoặc chạy bằng Docker!",
            "hints": [],
            "detail": None,
        }

    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = os.path.join(tmpdir, "main.cpp")
        exe_name = "main.exe" if os.name == "nt" else "main"
        exe_path = os.path.join(tmpdir, exe_name)

        with open(src_path, "w", encoding="utf-8") as f:
            f.write(code)

        # 1. Biên dịch code C++
        try:
            comp = subprocess.run(
                ["g++", "-O2", "-std=c++17", src_path, "-o", exe_path],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            return {
                "status": "CE",
                "passed": 0,
                "total": len(tests),
                "message": "Quá thời gian biên dịch.",
                "hints": [],
                "detail": None,
            }

        if comp.returncode != 0:
            raw_err = comp.stderr.replace(src_path, "main.cpp")
            return {
                "status": "CE",
                "passed": 0,
                "total": len(tests),
                "message": "Lỗi biên dịch (Compile Error) - Code C++ bị sai cú pháp!",
                "raw_error": raw_err[:2000],
                "hints": explain_cpp_compile_error(raw_err),
                "detail": None,
            }

        # 2. Chạy từng Test Case
        passed = 0
        total = len(tests)
        for idx, (inp, expected) in enumerate(tests, start=1):
            try:
                run = subprocess.run(
                    [exe_path],
                    input=inp,
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                )
            except subprocess.TimeoutExpired:
                return {
                    "status": "TLE",
                    "passed": passed,
                    "total": total,
                    "message": f"Quá thời gian ở Test #{idx} (Time Limit Exceeded > 2 giây).",
                    "hints": [
                        "Kiểm tra xem có vòng lặp vô tận (ví dụ quên tăng biến đếm trong while) không.",
                        "Nếu dữ liệu lớn (n = 10^5 - 10^12), hãy tối ưu thuật toán thay vì dùng vòng lặp lồng nhau."
                    ],
                    "detail": {"test_index": idx, "input": inp},
                }

            if run.returncode != 0:
                return {
                    "status": "RE",
                    "passed": passed,
                    "total": total,
                    "message": f"Lỗi khi chạy chương trình ở Test #{idx} (Runtime Error).",
                    "hints": [
                        "Nguyên nhân phổ biến: chia cho 0, truy cập vượt quá kích thước mảng, hoặc tràn bộ nhớ đệ quy."
                    ],
                    "detail": {"test_index": idx, "input": inp, "stderr": run.stderr[:500]},
                }

            actual_norm = normalize_output(run.stdout[:65536])
            expected_norm = normalize_output(expected)

            if actual_norm != expected_norm:
                hints = []
                if actual_norm.lower() == expected_norm.lower():
                    hints.append("Chú ý phân biệt chữ HOA và chữ thường (ví dụ YES khác yes).")
                elif actual_norm.replace(" ", "") == expected_norm.replace(" ", ""):
                    hints.append("Kết quả số giống nhau nhưng bị dư/thiếu khoảng trắng hoặc xuống dòng.")
                else:
                    hints.append("Kiểm tra lại công thức, điều kiện rẽ nhánh, hoặc thử dùng kiểu `long long` nếu số lớn.")

                return {
                    "status": "WA",
                    "passed": passed,
                    "total": total,
                    "message": f"Sai kết quả ở Test #{idx} (Wrong Answer).",
                    "hints": hints,
                    "detail": {
                        "test_index": idx,
                        "input": inp if inp else "(Không có input)",
                        "expected": expected_norm,
                        "actual": actual_norm if actual_norm else "(Không in ra gì)",
                    },
                }
            passed += 1

        return {
            "status": "AC",
            "passed": total,
            "total": total,
            "message": f"Chính xác tuyệt đối! Đã vượt qua {total}/{total} test case.",
            "hints": [],
            "detail": None,
        }


def check_and_unlock_achievements(db, user_id, problem_id):
    user = db.execute("SELECT score, solved_count FROM users WHERE id = ?", (user_id,)).fetchone()
    solved_count = user["solved_count"]
    score = user["score"]

    existing = {
        row["achievement_key"]
        for row in db.execute("SELECT achievement_key FROM user_achievements WHERE user_id = ?", (user_id,)).fetchall()
    }

    to_unlock = []
    if solved_count >= 1 and "first_ac" not in existing:
        to_unlock.append("first_ac")
    if solved_count >= 10 and "ten_ac" not in existing:
        to_unlock.append("ten_ac")
    if solved_count >= 30 and "thirty_ac" not in existing:
        to_unlock.append("thirty_ac")
    if solved_count >= 60 and "sixty_ac" not in existing:
        to_unlock.append("sixty_ac")
    if solved_count >= 100 and "hundred_ac" not in existing:
        to_unlock.append("hundred_ac")
    if score >= 300 and "score_300" not in existing:
        to_unlock.append("score_300")

    if "persistent" not in existing:
        had_fail = db.execute(
            "SELECT 1 FROM submissions WHERE user_id = ? AND problem_id = ? AND status != 'AC' LIMIT 1",
            (user_id, problem_id),
        ).fetchone()
        if had_fail:
            to_unlock.append("persistent")

    if "hsg_master" not in existing:
        solved_ids = [
            r["problem_id"]
            for r in db.execute("SELECT problem_id FROM user_solved WHERE user_id = ?", (user_id,)).fetchall()
        ]
        hsg_count = sum(1 for pid in solved_ids if PROBLEMS_MAP.get(pid, {}).get("difficulty") == "HSG")
        if hsg_count >= 5:
            to_unlock.append("hsg_master")

    unlocked_objs = []
    ach_map = {a["key"]: a for a in ACHIEVEMENTS}
    for key in to_unlock:
        db.execute("INSERT OR IGNORE INTO user_achievements (user_id, achievement_key) VALUES (?, ?)", (user_id, key))
        unlocked_objs.append(ach_map[key])
    return unlocked_objs


# ================= ROUTES GIAO DIỆN & API =================
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/me")
def api_me():
    user = get_current_user()
    if not user:
        return jsonify({"user": None})
    db = get_db()
    solved_ids = [
        r["problem_id"]
        for r in db.execute("SELECT problem_id FROM user_solved WHERE user_id = ?", (user["id"],)).fetchall()
    ]
    return jsonify({
        "user": {
            "id": user["id"],
            "username": user["username"],
            "full_name": user["full_name"],
            "class_name": user["class_name"],
            "role": user["role"],
            "score": user["score"],
            "solved_count": user["solved_count"],
            "solved_ids": solved_ids,
        }
    })


@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.get_json() or {}
    username = (data.get("username") or "").strip().lower()
    password = data.get("password") or ""
    full_name = (data.get("full_name") or "").strip()
    class_name = (data.get("class_name") or "9A").strip()

    if not re.match(r"^[a-z0-9_]{3,20}$", username):
        return jsonify({"error": "Tên đăng nhập phải dài 3-20 ký tự, chỉ gồm chữ thường, số hoặc gạch dưới `_`."}), 400
    if len(password) < 4:
        return jsonify({"error": "Mật khẩu phải có ít nhất 4 ký tự."}), 400
    if not full_name:
        return jsonify({"error": "Vui lòng nhập họ và tên."}), 400

    db = get_db()
    if db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone():
        return jsonify({"error": "Tên đăng nhập này đã tồn tại!"}), 400

    db.execute(
        """
        INSERT INTO users (username, password_hash, full_name, class_name, role, status)
        VALUES (?, ?, ?, ?, 'student', 'pending')
        """,
        (username, generate_password_hash(password), full_name, class_name),
    )
    db.commit()
    return jsonify({
        "message": "Đăng ký thành công! Tài khoản đang chờ Admin phê duyệt mới có thể đăng nhập."
    })


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json() or {}
    username = (data.get("username") or "").strip().lower()
    password = data.get("password") or ""

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if not user or not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "Sai tên đăng nhập hoặc mật khẩu!"}), 401

    if user["status"] == "pending":
        return jsonify({"error": "Tài khoản của bạn CHƯA ĐƯỢC DUYỆT. Vui lòng liên hệ Admin để duyệt tài khoản!"}), 403
    if user["status"] != "approved":
        return jsonify({"error": "Tài khoản của bạn đã bị từ chối hoặc bị khóa bởi Admin."}), 403

    session["user_id"] = user["id"]
    return jsonify({"message": "Đăng nhập thành công!"})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"message": "Đã đăng xuất."})


@app.route("/api/problems")
def api_problems():
    user = get_current_user()
    solved_set = set()
    if user:
        db = get_db()
        solved_set = {
            r["problem_id"]
            for r in db.execute("SELECT problem_id FROM user_solved WHERE user_id = ?", (user["id"],)).fetchall()
        }

    items = []
    for item in PROBLEMS:
        items.append({
            "id": item["id"],
            "category": item["category"],
            "title": item["title"],
            "difficulty": item["difficulty"],
            "points": item["points"],
            "solved": item["id"] in solved_set,
        })
    return jsonify({"categories": CATEGORIES, "problems": items})


@app.route("/api/problems/<int:pid>")
def api_problem_detail(pid):
    prob = PROBLEMS_MAP.get(pid)
    if not prob:
        return jsonify({"error": "Không tìm thấy bài tập!"}), 404

    user = get_current_user()
    solved = False
    history = []
    if user:
        db = get_db()
        solved = db.execute(
            "SELECT 1 FROM user_solved WHERE user_id = ? AND problem_id = ?",
            (user["id"], pid),
        ).fetchone() is not None
        rows = db.execute(
            """
            SELECT id, status, passed_tests, total_tests, created_at
            FROM submissions WHERE user_id = ? AND problem_id = ?
            ORDER BY id DESC LIMIT 5
            """,
            (user["id"], pid),
        ).fetchall()
        history = [dict(r) for r in rows]

    sample_in, sample_out = prob["tests"][0]
    return jsonify({
        "problem": {
            "id": prob["id"],
            "category": prob["category"],
            "title": prob["title"],
            "difficulty": prob["difficulty"],
            "points": prob["points"],
            "description": prob["description"],
            "input_desc": prob["input_desc"],
            "output_desc": prob["output_desc"],
            "hint": prob["hint"],
            "sample_input": sample_in if sample_in else "(Không có input)",
            "sample_output": sample_out,
            "total_tests": len(prob["tests"]),
            "solved": solved,
            "history": history,
        }
    })


@app.route("/api/submit", methods=["POST"])
@login_required
def api_submit(user):
    data = request.get_json() or {}
    pid = data.get("problem_id")
    code = data.get("code") or ""

    prob = PROBLEMS_MAP.get(pid)
    if not prob:
        return jsonify({"error": "Bài tập không hợp lệ!"}), 404
    if not code.strip():
        return jsonify({"error": "Bạn chưa nhập code C++!"}), 400

    result = grade_cpp_code(code, prob["tests"])
    db = get_db()

    db.execute(
        """
        INSERT INTO submissions (user_id, problem_id, code, status, passed_tests, total_tests, error_detail)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (user["id"], pid, code, result["status"], result["passed"], result["total"], result["message"]),
    )

    points_added = 0
    new_achievements = []
    if result["status"] == "AC":
        already_solved = db.execute(
            "SELECT 1 FROM user_solved WHERE user_id = ? AND problem_id = ?",
            (user["id"], pid),
        ).fetchone()
        if not already_solved:
            points_added = prob["points"]
            db.execute(
                "INSERT INTO user_solved (user_id, problem_id, points_earned) VALUES (?, ?, ?)",
                (user["id"], pid, points_added),
            )
            db.execute(
                """
                UPDATE users
                SET score = score + ?, solved_count = solved_count + 1, last_solved_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (points_added, user["id"]),
            )
        new_achievements = check_and_unlock_achievements(db, user["id"], pid)

    db.commit()
    result["points_added"] = points_added
    result["new_achievements"] = new_achievements
    return jsonify(result)


@app.route("/api/leaderboard")
def api_leaderboard():
    db = get_db()
    rows = db.execute(
        """
        SELECT u.id, u.username, u.full_name, u.class_name, u.score, u.solved_count,
               (SELECT COUNT(*) FROM user_achievements ua WHERE ua.user_id = u.id) AS ach_count
        FROM users u
        WHERE u.status = 'approved' AND u.role = 'student'
        ORDER BY u.score DESC, u.solved_count DESC, u.last_solved_at ASC, u.id ASC
        LIMIT 50
        """
    ).fetchall()
    return jsonify({"leaderboard": [dict(r) for r in rows]})


@app.route("/api/achievements")
def api_achievements():
    user = get_current_user()
    unlocked_map = {}
    if user:
        db = get_db()
        rows = db.execute(
            "SELECT achievement_key, unlocked_at FROM user_achievements WHERE user_id = ?",
            (user["id"],),
        ).fetchall()
        unlocked_map = {r["achievement_key"]: r["unlocked_at"] for r in rows}

    data = []
    for a in ACHIEVEMENTS:
        data.append({
            **a,
            "unlocked": a["key"] in unlocked_map,
            "unlocked_at": unlocked_map.get(a["key"]),
        })
    return jsonify({"achievements": data})


# ================= API QUẢN TRỊ ADMIN =================
@app.route("/api/admin/users")
@admin_required
def api_admin_users(admin):
    db = get_db()
    users = db.execute(
        """
        SELECT id, username, full_name, class_name, role, status, score, solved_count, created_at
        FROM users
        ORDER BY
            CASE status WHEN 'pending' THEN 1 WHEN 'approved' THEN 2 ELSE 3 END,
            created_at DESC
        """
    ).fetchall()
    total_subs = db.execute("SELECT COUNT(*) AS c FROM submissions").fetchone()["c"]
    return jsonify({
        "users": [dict(u) for u in users],
        "total_submissions": total_subs,
    })


@app.route("/api/admin/users/<int:uid>/status", methods=["POST"])
@admin_required
def api_admin_update_status(admin, uid):
    data = request.get_json() or {}
    new_status = data.get("status")
    if new_status not in ("approved", "rejected", "pending"):
        return jsonify({"error": "Trạng thái không hợp lệ!"}), 400

    db = get_db()
    target = db.execute("SELECT role FROM users WHERE id = ?", (uid,)).fetchone()
    if not target:
        return jsonify({"error": "Không tìm thấy người dùng!"}), 404
    if target["role"] == "admin":
        return jsonify({"error": "Không thể khóa tài khoản Admin!"}), 400

    db.execute("UPDATE users SET status = ? WHERE id = ?", (new_status, uid))
    db.commit()
    return jsonify({"message": "Đã cập nhật trạng thái tài khoản!"})


@app.route("/api/admin/users/<int:uid>", methods=["DELETE"])
@admin_required
def api_admin_delete_user(admin, uid):
    db = get_db()
    target = db.execute("SELECT role FROM users WHERE id = ?", (uid,)).fetchone()
    if not target:
        return jsonify({"error": "Không tìm thấy người dùng!"}), 404
    if target["role"] == "admin":
        return jsonify({"error": "Không thể xóa tài khoản Admin!"}), 400

    db.execute("DELETE FROM user_solved WHERE user_id = ?", (uid,))
    db.execute("DELETE FROM user_achievements WHERE user_id = ?", (uid,))
    db.execute("DELETE FROM submissions WHERE user_id = ?", (uid,))
    db.execute("DELETE FROM users WHERE id = ?", (uid,))
    db.commit()
    return jsonify({"message": "Đã xóa tài khoản!"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
```

---
