import asyncio, json, os, shutil, time, uuid
from collections import Counter
from pathlib import Path

import pika
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

RABBIT_HOST = os.getenv("RABBIT_HOST", "rabbitmq")
DATA = Path(os.getenv("STORAGE_DIR", "/data")) / "jobs"
QUEUE = "archive_tasks"
app = FastAPI(title="Gzip & SHA-256 Service")


def publish(tasks: list[dict]):
    for _ in range(10):
        try:
            conn = pika.BlockingConnection(pika.ConnectionParameters(RABBIT_HOST))
            break
        except pika.exceptions.AMQPConnectionError:
            time.sleep(1)
    else:
        raise HTTPException(503, "RabbitMQ unavailable")
    try:
        ch = conn.channel()
        ch.queue_declare(queue=QUEUE, durable=True)
        ch.confirm_delivery()
        for t in tasks:
            ch.basic_publish("", QUEUE, json.dumps(t).encode(), pika.BasicProperties(delivery_mode=2))
    except pika.exceptions.AMQPError:
        raise HTTPException(503, "RabbitMQ publish failed")
    finally:
        if conn.is_open:
            conn.close()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/jobs", status_code=202)
async def create_job(files: list[UploadFile] = File(...), level: int = Query(6, ge=1, le=9)):
    job_id = uuid.uuid4().hex[:8]
    job_dir = DATA / job_id
    in_dir, out_dir = job_dir / "in", job_dir / "out"
    in_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        tasks = []
        for i, f in enumerate(files, 1):
            fid = f"{i:03d}_{uuid.uuid4().hex[:6]}"
            with (in_dir / fid).open("wb") as dst:
                while chunk := await f.read(65536):
                    dst.write(chunk)
            safe_name = Path(f.filename or "").name or f"f{i}"
            tasks.append({"job_id": job_id, "file_id": fid, "name": safe_name, "level": level})
        tmp = job_dir / "meta.tmp"
        tmp.write_text(json.dumps({"total": len(tasks), "level": level, "created_at": time.time()}))
        os.replace(tmp, job_dir / "meta.json")
        await asyncio.to_thread(publish, tasks)
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    return {"job_id": job_id, "total_files": len(tasks)}


@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    job_dir = DATA / job_id
    if not job_id.isalnum() or not (job_dir / "meta.json").is_file():
        raise HTTPException(404, "Job not found")
    meta = json.loads((job_dir / "meta.json").read_text())
    rows = [json.loads(p.read_text()) for p in sorted((job_dir / "out").glob("*.json"))]
    done = len(rows) == meta["total"]
    elapsed = (max(r["finished_at"] for r in rows) if done and rows else time.time()) - meta["created_at"]
    return {
        "job_id": job_id, "done": done, "processed": len(rows), "total": meta["total"],
        "elapsed_sec": round(elapsed, 2),
        "load_by_worker": dict(sorted(Counter(r["worker"] for r in rows).items())),
        "files": rows,
    }


@app.get("/jobs/{job_id}/files/{file_id}")
def download(job_id: str, file_id: str):
    gz, meta = DATA / job_id / "out" / f"{file_id}.gz", DATA / job_id / "out" / f"{file_id}.json"
    if not (job_id.isalnum() and file_id.replace("_", "").isalnum() and gz.is_file() and meta.is_file()):
        raise HTTPException(404, "File not ready")
    return FileResponse(gz, media_type="application/gzip", filename=f"{json.loads(meta.read_text())['name']}.gz")