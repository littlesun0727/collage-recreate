import base64
import os
import json as jsonlib
import threading
import time
from uuid import uuid4
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request
from .concurrency import service_slot
from .timings import log, urlopen
from PIL import Image
from .reveal_download import download_layers
from .api_config import reveal_steps
from .storage import read, save, now, fingerprint, sha

BASE = 'https://api.research.360.cn/v1'
_submission_budget_lock=threading.Lock()
SUBMIT_RETRY_CODES={502,503,504}
QUERY_RETRY_CODES={408,429,500,502,503,504}


def reserve_submission(task, budget_root, limit=None):
    """Reserve each new submission durably, including retries and interrupted submits."""
    MAX_REQUESTS = 32
    task=Path(task);budget_root=Path(budget_root)
    if limit is None:
        budget_file=budget_root/'submission-budget.json'
        limit=read(budget_file)['limit'] if budget_file.exists() else MAX_REQUESTS
    if type(limit) is not int or limit < 1:raise ValueError('Reveal submission limit must be a positive integer')
    with _submission_budget_lock:
        marker=task/'budget-reserved.json'
        if marker.exists():
            reservation=read(marker)
            if 'budget_root' not in reservation:
                save(marker,{**reservation,'budget_root':str(budget_root.resolve())})
            return
        used={p.parent for name in ['budget-reserved.json','submission_started.json','submit_response.json'] for p in budget_root.rglob(name)}
        if task not in used and len(used)>=limit:raise ValueError(f'Hard limit: at most {limit} Reveal submissions per run')
        save(marker,{'reserved_at':now(),'limit':limit,'budget_root':str(budget_root.resolve())})


def http(url, json=None, headers=None, timeout=120):
    """Small standard-library transport, shared with injectable HTTP test doubles."""
    payload=jsonlib.dumps(json).encode('utf-8') if json is not None else None
    request=Request(url,data=payload,headers={**(headers or {}),**({'Content-Type':'application/json'} if payload else {})})
    with urlopen(request,timeout=max(timeout) if isinstance(timeout,tuple) else timeout) as response:
        content=response.read()
    class Response:
        def raise_for_status(self):pass
        def json(self):return jsonlib.loads(self.content)
    result=Response();result.content=content;return result


@service_slot("reveal", "COLLAGE_REVEAL_CONCURRENCY")
def fetch_batch(task, reference, objects, key, timeout=360, post=None, get=None, sleep=time.sleep):
    """Retry explicit gateway failures within the run budget; retain uncertain submits."""
    post=post or http;get=get or http
    task=Path(task);task.mkdir(parents=True,exist_ok=True)
    base = os.getenv("COLLAGE_REVEAL_URL", BASE).rstrip("/")
    model = os.getenv("COLLAGE_REVEAL_MODEL", "ecommerce_layer")
    steps = reveal_steps(model, os.getenv("COLLAGE_REVEAL_STEPS"))
    version = {} if model == "reveal_layer" else {"version": "v1.1"}
    identity={'reference_sha256':sha(reference),'objects':objects,'model':model,
              **version,'seed':42,'steps':steps}
    if base != BASE:
        identity['base_url'] = base
    digest=fingerprint(identity);mp=task/'request_meta.json'
    meta = read(mp) if mp.exists() else {}
    if meta and meta['sha256']!=digest:raise ValueError('Reveal request changed in an existing task')
    request_fields = dict(version)
    if model == "reveal_layer":
        request_fields["request_id"] = meta.get("request_id") or str(uuid4())
    save(mp,{**identity,**request_fields,'sha256':digest})
    deadline=time.monotonic()+timeout
    timing_file=task/'timing.json';timings=read(timing_file) if timing_file.exists() else {'started_at':now()}
    def elapsed(stage,started):
        timings[stage]=round(timings.get(stage,0)+time.monotonic()-started,3);timings['updated_at']=now();save(timing_file,timings)
    def request(endpoint,payload):
        left=deadline-time.monotonic()
        if left<=0:raise TimeoutError('Reveal task timeout; resume with the same cache')
        started=time.monotonic()
        try:
            response=post(base+'/'+endpoint,json=payload,headers={'Authorization':'Bearer '+key},timeout=(min(30,left),min(120,left)))
            response.raise_for_status();return response.json()
        finally:elapsed('submit_seconds' if endpoint=='submit_task' else 'query_seconds',started)
    def pause_retry(endpoint,attempt,code=None):
        delay=2**attempt
        if deadline-time.monotonic()<=delay:
            raise TimeoutError('Reveal retry deadline reached; resume with the same cache')
        report=task/'http-retries.json'
        records=read(report) if report.exists() else []
        records.append({'endpoint':endpoint,'after_attempt':attempt,'http_status':code,'wait_seconds':delay,'at':now()})
        log(f"{task.name} {endpoint} 第 {attempt} 次失败，HTTP {code}，{delay}s 后重试")
        save(report,records);sleep(delay)
    submitted=task/'submit_response.json'
    if not submitted.exists():
        payload={'model':model,**request_fields,'pipeline_type':'crop',
                 'seed':42,'steps':steps,'image_boxes':[o['bbox'] for o in objects],
                 'input':[{'type':'input_image','image_url':'data:image/png;base64,'+base64.b64encode(Path(reference).read_bytes()).decode()}]}
        if model != "reveal_layer":
            payload['time_out'] = 3600
        marker=task/'submission_started.json'
        reservation=task/'budget-reserved.json'
        budget_root=Path(read(reservation).get('budget_root',task)) if reservation.exists() else task
        while not submitted.exists():
            previous=read(marker) if marker.exists() else None
            attempt=1
            if previous:
                code=previous.get('http_status')
                if code not in SUBMIT_RETRY_CODES:
                    raise ValueError('Reveal submit outcome unknown or non-retryable; do not resubmit automatically')
                attempt=previous.get('attempt',1)+1
                if attempt>3:raise ValueError('Reveal gateway retries exhausted; at most 3 submission attempts')
                # Each new HTTP submit consumes a durable slot, including gateway failures.
                retry_slot=task/'submit-retries'/f'attempt-{attempt:02d}'
                pause_retry('submit_task',attempt-1,code)
                try:reserve_submission(retry_slot,budget_root)
                except ValueError as exc:
                    raise ValueError(f'Reveal submit HTTP {code}; retry stopped: {exc}') from exc
            else:reserve_submission(task,budget_root)
            started={'request_sha256':digest,'attempt':attempt,'started_at':now()}
            save(marker,started)
            history=task/'submit-history'/f'attempt-{attempt:02d}.json'
            save(history,started)
            try:
                log(f"{task.name} 提交 360 任务，第 {attempt}/3 次")
                response=request('submit_task',payload)
                save(submitted,response)
                save(history,{**started,'finished_at':now(),'task_id':response.get('task_id'),
                              'response_status':response.get('response_status')})
            except (OSError,ValueError) as exc:
                code=getattr(exc,'code',None) if isinstance(exc,HTTPError) else None
                failure={**started,'finished_at':now(),'http_status':code,'error_type':type(exc).__name__}
                save(marker,failure);save(history,failure)
                if code not in SUBMIT_RETRY_CODES or attempt>=3:raise
    result=read(submitted)
    if result.get('response_status')!=0 or not result.get('task_id'):raise ValueError('Reveal submission rejected; inspect saved response')
    query={'model':model,**request_fields,'task_id':result['task_id']}
    log(f"{task.name} 360 任务编号 {result['task_id']}")
    qp=task/'query_response.json';result=read(qp) if qp.exists() else {}
    while result.get('status')!='done':
        if result.get('status') in ['failed','not_found','timeout'] or result.get('response_status')==-1:
            raise ValueError('Reveal task failed; saved task will not be resubmitted')
        for attempt in range(1,4):
            try:
                result=request('query_task',query);save(qp,result)
                log(f"{task.name} 360 轮询状态 {result.get('status')}")
                break
            except (OSError,ValueError) as exc:
                code=getattr(exc,'code',None)
                transient=(isinstance(exc,HTTPError) and code in QUERY_RETRY_CODES) or (
                    isinstance(exc,(URLError,TimeoutError,ConnectionError)) and not isinstance(exc,HTTPError))
                if not transient or attempt>=3:raise
                pause_retry('query_task',attempt,code)
        if result.get('status')!='done':
            started=time.monotonic();sleep(min(5,max(0,deadline-time.monotonic())));elapsed('poll_wait_seconds',started)
    started = time.monotonic()
    with Image.open(reference) as image:
        size = image.size
    report = download_layers(task, result["output"], size, get, deadline, sleep)
    elapsed("download_seconds", started)
    save(task/"download-report.json", {**report, "at": now()})
    return report["skipped_indices"]
