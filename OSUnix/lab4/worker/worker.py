import gzip, hashlib, json, os, signal, socket, sys, time
from pathlib import Path

import pika

RABBIT_HOST = os.getenv("RABBIT_HOST", "rabbitmq")
DATA = Path(os.getenv("STORAGE_DIR", "/data")) / "jobs"
QUEUE = "archive_tasks"
WORKER = socket.gethostname()
stop_sig = 0


def on_signal(signum, _frame):
    global stop_sig
    stop_sig = signum


def process(task: dict) -> dict:
    job_id, fid = task["job_id"], task["file_id"]
    if not (isinstance(job_id, str) and isinstance(fid, str) and job_id.isalnum() and fid.replace("_", "").isalnum()):
        raise ValueError("Invalid job_id or file_id")
    job_dir = DATA / job_id
    src, out = job_dir / "in" / fid, job_dir / "out"
    tmp_gz, tmp_js = out / f"{fid}.{WORKER}.gz.tmp", out / f"{fid}.{WORKER}.json.tmp"
    t0, h_orig, orig_sz = time.monotonic(), hashlib.sha256(), 0
    try:
        with src.open("rb") as fin, tmp_gz.open("wb") as fout:
            with gzip.GzipFile(task["name"], "wb", int(task["level"]), fileobj=fout) as gz:
                while chunk := fin.read(65536):
                    orig_sz += len(chunk)
                    h_orig.update(chunk)
                    gz.write(chunk)
        with tmp_gz.open("rb") as f:
            h_gz = hashlib.file_digest(f, "sha256").hexdigest()
        comp_sz = tmp_gz.stat().st_size
        res = {
            "file_id": fid, "name": task["name"], "worker": WORKER,
            "original_bytes": orig_sz, "compressed_bytes": comp_sz,
            "sha256_original": h_orig.hexdigest(), "sha256_gzip": h_gz,
            "duration_ms": round((time.monotonic() - t0) * 1000, 1), "finished_at": time.time(),
        }
        tmp_js.write_text(json.dumps(res))
        os.replace(tmp_gz, out / f"{fid}.gz")
        os.replace(tmp_js, out / f"{fid}.json")
        return res
    except Exception:
        tmp_gz.unlink(missing_ok=True)
        tmp_js.unlink(missing_ok=True)
        raise


def main():
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    while not stop_sig:
        try:
            conn = pika.BlockingConnection(pika.ConnectionParameters(RABBIT_HOST, heartbeat=300))
            break
        except pika.exceptions.AMQPConnectionError:
            time.sleep(2)
    else:
        sys.exit(0)

    ch = conn.channel()
    ch.queue_declare(queue=QUEUE, durable=True)
    ch.basic_qos(prefetch_count=1)
    print(f"[{WORKER}] started (PID={os.getpid()})", flush=True)
    try:
        for method, _props, body in ch.consume(QUEUE, auto_ack=False, inactivity_timeout=1.0):
            if stop_sig and method is None:
                ch.cancel()
                break
            if method is None:
                continue
            try:
                res = process(json.loads(body))
            except Exception as e:
                bad_msg = isinstance(e, (json.JSONDecodeError, KeyError, ValueError, TypeError))
                requeue = not method.redelivered and not bad_msg
                print(f"[{WORKER}] error (requeue={requeue}): {e}", flush=True)
                if ch.is_open:
                    ch.basic_nack(method.delivery_tag, requeue=requeue)
            else:
                ch.basic_ack(method.delivery_tag)
                print(f"[{WORKER}] {res['name']} -> {res['compressed_bytes']}B ({res['duration_ms']}ms)", flush=True)
            if stop_sig and ch.is_open:
                ch.cancel()
                break
    finally:
        sig = signal.Signals(stop_sig).name if stop_sig else "EXIT"
        print(f"[{WORKER}] shutdown on {sig}", flush=True)
        if conn.is_open:
            conn.close()


if __name__ == "__main__":
    main()