"""Cold refused opens preserve source bytes before legacy upgrades."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mempalace.backends import chroma

SOURCE = Path(chroma.__file__).resolve().parents[2]

BUILD = r"""import sys,os
from pathlib import Path
fixture=Path(sys.argv[1]);Path.home=classmethod(lambda cls:fixture.parent/'home')
null_device=Path(os.devnull).resolve()
def guard(event,args):
 if event in ('socket.connect','socket.getaddrinfo','os.system'):raise RuntimeError('No network/shell in fixture')
 if event=='open':
  p,mode,flags=args
  writing=(isinstance(mode,str) and any(c in mode for c in 'wax+')) or (isinstance(flags,int) and flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC))
  if writing and isinstance(p,(str,bytes)):
   dest=Path(os.fsdecode(p)).resolve();assert dest==null_device or dest.is_relative_to(fixture.parent),str(dest)
sys.addaudithook(guard)
sys.path.insert(0,sys.argv[2])
from mempalace import paths
paths.state_home=lambda home=None:fixture.parent/'home/.mempalace'
paths.state_str=lambda *p:str((fixture.parent/'home/.mempalace').joinpath(*p))

import json,sqlite3
from pathlib import Path
import mempalace
assert Path(mempalace.__file__).resolve()==Path(sys.argv[2])/'mempalace/__init__.py'
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.base import PalaceRef
p,mode=sys.argv[1],sys.argv[3]
b=ChromaBackend()
def collection(name):
 return b.get_collection(palace=PalaceRef(id=p,local_path=p),collection_name=name,create=True,options={'caller_vectors':True,'hnsw_space':'l2','batch_size':10,'sync_threshold':10})
def foreign():
 f=collection('side_collection');f.add(ids=['foreign-only'],documents=['Public foreign fixture.'],embeddings=[[0.,0.,1.,1.]])
try:
 c=collection('mempalace_drawers')
 with sqlite3.connect(Path(p)/'chroma.sqlite3') as db:
  db.execute('UPDATE embeddings_queue_config SET config_json_str=?',(json.dumps({'automatically_purge':False,'_type':'EmbeddingsQueueConfigurationInternal'}),))
 if mode=='foreign-prefix':foreign()
 ids=[f'd{i}' for i in range(10)]
 docs=[f'Public exact document {i}: cafe\u0301 / \u732b\nsecond line' for i in range(10)]
 c.add(ids=ids,documents=docs,metadatas=[{'ordinal':i,'stage':'initial'} for i in range(10)],embeddings=[[float(i),1.,0.,1.] for i in range(10)])
 if mode.startswith('update') or mode=='upsert':
  kwargs={'documents':docs} if mode=='upsert' else {}
  getattr(c,'upsert' if mode=='upsert' else 'update')(ids=ids,embeddings=[[100.+i,1.,0.,1.] for i in range(10)],**kwargs)
 elif mode.startswith('duplicate'):
  c.add(ids=ids,documents=[f'Ignored duplicate {i}' for i in range(10)],metadatas=[{'ignored':True}]*10,embeddings=[[100.+i,1.,0.,1.] for i in range(10)])
 elif mode=='delete-recreate':
  c.delete(ids=ids)
  c.add(ids=ids,documents=[f'Recreated {i}' for i in range(10)],metadatas=[{'stage':'recreated','ordinal':i} for i in range(10)],embeddings=[[200.+i,1.,0.,1.] for i in range(10)])
 if mode=='foreign-middle':foreign()
 if 'metadata' in mode or mode.startswith('foreign'):
  c.update(ids=ids,metadatas=[{'metadata_only':True,'ordinal':i} for i in range(10)])
 rows=c.get(include=['embeddings','documents','metadatas'])
 expected={key:{'vector':list(map(float,rows.embeddings[i])),'document':rows.documents[i],'metadata':rows.metadatas[i]} for i,key in enumerate(rows.ids)}
 print(json.dumps({'origin':mempalace.__file__,'data':expected}))
finally:b.close()
"""
READ = r"""import sys,os
from pathlib import Path
fixture=Path(sys.argv[1]);Path.home=classmethod(lambda cls:fixture.parent/'home')
null_device=Path(os.devnull).resolve()
def guard(event,args):
 if event in ('socket.connect','socket.getaddrinfo','os.system'):raise RuntimeError('No network/shell in fixture')
 if event=='open':
  p,mode,flags=args
  writing=(isinstance(mode,str) and any(c in mode for c in 'wax+')) or (isinstance(flags,int) and flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC))
  if writing and isinstance(p,(str,bytes)):
   dest=Path(os.fsdecode(p)).resolve();assert dest==null_device or dest.is_relative_to(fixture.parent),str(dest)
sys.addaudithook(guard)
sys.path.insert(0,sys.argv[2])
from mempalace import paths
paths.state_home=lambda home=None:fixture.parent/'home/.mempalace'
paths.state_str=lambda *p:str((fixture.parent/'home/.mempalace').joinpath(*p))

import json
from pathlib import Path
import mempalace
assert Path(mempalace.__file__).resolve()==Path(sys.argv[2])/'mempalace/__init__.py'
from mempalace.backends.chroma import ChromaBackend
from mempalace.backends.base import PalaceRef
b=ChromaBackend()
try:
 c=b.get_collection(palace=PalaceRef(id=sys.argv[1],local_path=sys.argv[1]),collection_name='mempalace_drawers',options={'caller_vectors':True,'read_only':True})
 rows=c.get(include=['embeddings','documents','metadatas'])
 data={key:{'vector':list(map(float,rows.embeddings[i])),'document':rows.documents[i],'metadata':rows.metadatas[i]} for i,key in enumerate(rows.ids)}
 print(json.dumps({'origin':mempalace.__file__,'data':data}))
finally:b.close()
"""


def fresh(script, palace, *args):
    return subprocess.run(
        [sys.executable, "-B", "-c", script, str(palace), str(SOURCE), *args],
        cwd=palace.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )


def decoded(run):
    assert run.returncode == 0, run.stderr
    value = json.loads(run.stdout.strip().splitlines()[-1])
    assert Path(value["origin"]).resolve() == SOURCE / "mempalace/__init__.py"
    return value["data"]


def snap(path):
    return {
        str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in path.rglob("*")
        if p.is_file()
    }


@pytest.mark.parametrize("mode", ["update", "upsert", "duplicate-add"])
def test_first_refused_read_only_open_preserves_all_source_bytes(tmp_path, mode):
    palace = tmp_path / "native"
    decoded(fresh(BUILD, palace, mode))
    with sqlite3.connect(palace / "chroma.sqlite3") as db:
        cid = db.execute("SELECT id FROM collections WHERE name='mempalace_drawers'").fetchone()[0]
        segment = db.execute(
            "SELECT id FROM segments WHERE scope='VECTOR' AND collection=?", (cid,)
        ).fetchone()[0]
        assert db.execute("SELECT count(*) FROM embeddings_queue").fetchone()[0] == 20
        if mode == "duplicate-add":
            db.execute("DELETE FROM embeddings_queue WHERE seq_id<=10")
        else:
            db.execute("DELETE FROM embeddings_queue WHERE seq_id>10")
    assert chroma._unreplayable_embedding_count(str(palace), segment) is None
    (palace / segment / "index_metadata.pickle").write_bytes(b"\x80")
    before = snap(palace)
    assert ".collection_type_fixed" not in before
    assert ".blob_seq_ids_migrated" not in before
    for _ in range(2):
        run = fresh(READ, palace)
        assert run.returncode != 0 and "HNSWReplayIncompleteError" in run.stderr, run.stderr
        assert snap(palace) == before


def test_accepted_legacy_open_still_upgrades_without_changing_records(tmp_path):
    palace = tmp_path / "native"
    expected = decoded(fresh(BUILD, palace, "update-metadata"))
    assert not (palace / ".collection_type_fixed").exists()
    assert not (palace / ".blob_seq_ids_migrated").exists()
    with sqlite3.connect(palace / "chroma.sqlite3") as db:
        sequences = db.execute("SELECT rowid, seq_id FROM embeddings ORDER BY rowid").fetchall()
        assert sequences and all(isinstance(value, int) for _, value in sequences)
        max_sequences = db.execute("SELECT * FROM max_seq_id ORDER BY segment_id").fetchall()
        db.executemany(
            "UPDATE embeddings SET seq_id=? WHERE rowid=?",
            [(value.to_bytes(8, "big"), rowid) for rowid, value in sequences],
        )
    assert decoded(fresh(READ, palace)) == expected
    assert (palace / ".collection_type_fixed").exists()
    assert (palace / ".blob_seq_ids_migrated").exists()
    with sqlite3.connect(palace / "chroma.sqlite3") as db:
        configs = [json.loads(x[0]) for x in db.execute("SELECT config_json_str FROM collections")]
        assert all(c["_type"] == "CollectionConfigurationInternal" for c in configs)
        assert (
            db.execute("SELECT rowid, seq_id FROM embeddings ORDER BY rowid").fetchall()
            == sequences
        )
        assert (
            db.execute("SELECT * FROM max_seq_id ORDER BY segment_id").fetchall() == max_sequences
        )


@pytest.mark.parametrize("script", [BUILD, READ], ids=["build", "read"])
def test_fixture_audit_guard_allows_only_null_device_or_owned_writes(tmp_path, script):
    # Exercise the actual installed hook without importing the backend.
    prefix = script.split("\nsys.path.insert", 1)[0]
    probe = r"""
with open(os.devnull, 'wb') as handle:
 handle.write(b'null')
fd=os.open(os.devnull, os.O_RDWR);os.close(fd)
(fixture.parent/'owned.txt').write_text('owned')
outside=fixture.parent.parent/'outside-audit-probe.txt'
try:
 outside.write_text('must not be written')
except AssertionError:
 pass
else:
 raise AssertionError('outside write allowed')
if os.name=='nt':
 for device in (r'\\.\CON', r'\\.\COM1', r'\\.\PhysicalDrive0'):
  try:
   guard('open', (device, 'w', os.O_WRONLY))
  except AssertionError:
   pass
  else:
   raise AssertionError('non-null device allowed: '+device)
for event in ('socket.connect', 'socket.getaddrinfo', 'os.system'):
 try:
  guard(event, ())
 except RuntimeError:
  pass
 else:
  raise AssertionError('forbidden event allowed: '+event)
print('audit guard checks passed')
"""
    run = fresh(prefix + probe, tmp_path / "native")
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "audit guard checks passed"
    assert (tmp_path / "owned.txt").read_text() == "owned"
    assert not (tmp_path.parent / "outside-audit-probe.txt").exists()
