"""Local mesh prototype. No model or external endpoint required."""
import json, secrets, sqlite3, subprocess, sys, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import urlopen, Request, build_opener, ProxyHandler
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

HOME = Path(__file__).resolve().parent
STATE = HOME / "state"
NODES = {"alpha": (18741, 3), "beta": (18742, 2), "audit": (18743, 1)}
HTTP = build_opener(ProxyHandler({}))

def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False).encode()

def sign(key, body):
    return {"body": body, "signature": key.sign(encode(body)).hex()}

def verify(public, packet):
    body = packet["body"]
    Ed25519PublicKey.from_public_bytes(public).verify(bytes.fromhex(packet["signature"]), encode(body))
    return body

def key_for(name):
    path = STATE / (name + ".key")
    if not path.exists():
        with path.open("xb") as file:
            file.write(Ed25519PrivateKey.generate().private_bytes_raw())
    return Ed25519PrivateKey.from_private_bytes(path.read_bytes())

def compute(skill, value, audit=False):
    if skill == "sum":
        nums = list(map(int, value.split()))
        if not nums:
            raise ValueError("Нет чисел")
        if audit:
            total = 0
            for n in nums:
                total += n
            return total
        return sum(nums)
    if skill == "words":
        if audit:
            import re
            return len(re.findall(r"\S+", value))
        return len(value.split())
    raise ValueError("Неизвестный навык")

def serve(name):
    key = key_for(name)
    owner = (STATE / "buyer.pub").read_bytes()
    port, price = NODES[name]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 32768 or self.path != "/rpc":
                    raise ValueError()
                q = verify(owner, json.loads(self.rfile.read(size)))
                if q["to"] != name or abs(time.time()-q["time"]) > 30:
                    raise ValueError()
                if q["action"] == "offer":
                    result = {"skills": ["sum","words"], "price": price, "audit": name == "audit"}
                elif q["action"] == "check" and name == "audit":
                    result = compute(q["skill"], q["value"], True) == q["answer"]
                elif q["action"] == "run" and name != "audit":
                    result = compute(q["skill"], q["value"])
                else:
                    raise ValueError()
                data = encode(sign(key, {"id": q["id"], "result": result}))
            except Exception:
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.end_headers()
            self.wfile.write(data)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()

def rpc(name, action, **args):
    uid = secrets.token_hex(16)
    q = dict(args, id=uid, action=action, to=name, time=time.time())
    request = Request(f"http://127.0.0.1:{NODES[name][0]}/rpc", encode(sign(buyer,q)))
    with HTTP.open(request, timeout=3) as response:
        body = verify(keys[name], json.loads(response.read(32768)))
    if body["id"] != uid:
        raise ValueError("Ответ от другой задачи")
    return body["result"]

def job(db, skill, value):
    compute(skill, value)
    offers = {}
    for name in NODES:
        try:
            offer = rpc(name, "offer")
            if skill in offer["skills"] and offer["price"] == NODES[name][1]:
                offers[name] = offer
        except Exception as error:
            print(name, "недоступен", type(error).__name__)
    if "audit" not in offers:
        raise RuntimeError("Нет аудитора")
    scores = dict(db.execute("SELECT name, score FROM accounts"))
    workers = sorted((n for n in offers if not offers[n]["audit"]),
                     key=lambda n: (offers[n]["price"] - min(3,scores[n])*.5,n))
    print("Ставки", {n:offers[n]["price"] for n in workers})
    for worker in workers:
        fee = offers[worker]["price"]
        try:
            with db:
                if not db.execute("UPDATE accounts SET credits=credits-? WHERE name='buyer' AND credits>=?", (fee+1,fee+1)).rowcount:
                    raise RuntimeError("Мало кредитов")
                answer = rpc(worker,"run",skill=skill,value=value)
                if rpc("audit","check",skill=skill,value=value,answer=answer) is not True:
                    raise ValueError("Отклонено")
                db.execute("UPDATE accounts SET credits=credits+?, score=score+1 WHERE name=?", (fee,worker))
                db.execute("UPDATE accounts SET credits=credits+1 WHERE name='audit'")
                db.execute("INSERT INTO jobs VALUES (datetime('now'),?,?,?,?)",(skill,worker,str(answer),fee+1))
            print("Результат",answer,"Исполнитель",worker,"Всего с проверкой",fee+1)
            return
        except Exception as error:
            print(worker, "расчёт отменён",error)
    raise RuntimeError("Нет подтверждённого результата")

if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        serve(sys.argv[2])
        sys.exit()
    if len(sys.argv)<3:
        sys.exit('python mesh.py sum 5 10 15 | python mesh.py words "пример текста"')
    STATE.mkdir(exist_ok=True)
    buyer = key_for("buyer")
    (STATE/"buyer.pub").write_bytes(buyer.public_key().public_bytes_raw())
    keys = {n:key_for(n).public_key().public_bytes_raw() for n in NODES}
    db = sqlite3.connect(STATE/"ledger.sqlite")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS accounts(name TEXT PRIMARY KEY,credits INTEGER,score INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS jobs(created TEXT,skill TEXT,worker TEXT,result TEXT,cost INTEGER)")
        for n in ["buyer",*NODES]:
            db.execute("INSERT OR IGNORE INTO accounts VALUES(?,?,0)",(n,100 if n=="buyer" else 0))
    children = []
    try:
        for n in NODES:
            children.append(subprocess.Popen([sys.executable,__file__,"serve",n]))
        for n in NODES:
            for attempt in range(50):
                try:
                    rpc(n,"offer")
                    break
                except OSError:
                    time.sleep(.1)
        job(db,sys.argv[1]," ".join(sys.argv[2:]))
        print("Балансы",dict(db.execute("SELECT name,credits FROM accounts")))
    finally:
        for child in children:
            child.terminate()
            child.wait()
        db.close()
