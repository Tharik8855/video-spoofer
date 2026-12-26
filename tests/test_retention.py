import time,os
from spoofer import jobs
def test_retention(tmp_path,monkeypatch):
    monkeypatch.setattr(jobs,'JOB_ROOT',str(tmp_path))
    monkeypatch.setattr(jobs,'_JOBS',{})
    monkeypatch.setattr(jobs,'LOCAL_SESSION',True)
    jid='a'*32
    p=tmp_path/jid
    p.mkdir()
    t=time.time()-14400
    jobs._JOBS[jid]=dict(state='done',created=t)
    os.utime(p,(t,t))
    jobs.cleanup_old_jobs()
    assert p.exists() and jid in jobs._JOBS
    monkeypatch.setattr(jobs,'LOCAL_SESSION',False)
    jobs.cleanup_old_jobs()
    assert not p.exists() and jid not in jobs._JOBS
def test_batches(tmp_path,monkeypatch):
    monkeypatch.setattr(jobs,'BATCH_ROOT',str(tmp_path))
    monkeypatch.setattr(jobs,'LOCAL_SESSION',True)
    monkeypatch.setattr(jobs,'SESSION_START',time.time()-20000)
    for i in range(10):
        p=tmp_path/str(i)
        p.mkdir()
        t=time.time()-14400
        os.utime(p,(t,t))
    jobs.cleanup_old_batches()
    assert len(list(tmp_path.iterdir()))==10
