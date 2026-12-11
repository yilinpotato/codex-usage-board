"""Issue the first administrator's device invitation from the server terminal."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import server


def first_invite(name, recover):
    if not 1 <= len(name) <= 64 or any(ord(c) < 32 for c in name):
        raise ValueError("管理员名称需要 1 到 64 个可见字符")
    with server.app.app_context(), server.db():
        db = server.db()
        db.execute("BEGIN IMMEDIATE")
        admin = db.execute("SELECT id FROM users WHERE name=? AND admin=1", (name,)).fetchone()
        if recover:
            if admin is None:
                raise ValueError("找不到此管理员")
            uid = admin["id"]
        elif db.execute("SELECT 1 FROM users WHERE admin=1").fetchone():
            return
        else:
            uid = db.execute("INSERT INTO users(name,password,admin) VALUES (?,'',1)", (name,)).lastrowid
        code, _ = server.store_code("pair", uid, 86400)
    print(f"管理员 {name} 的首次设备邀请码（24 小时内使用一次）：{code}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--recover", action="store_true", help="给已有管理员的新电脑签发一次邀请")
    args = parser.parse_args()
    first_invite(args.name.strip(), args.recover)
