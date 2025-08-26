from utils.db import get_db_conn

def test():
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            print("DB CONNECTED:", cur.fetchone())

if __name__ == "__main__":
    test()
