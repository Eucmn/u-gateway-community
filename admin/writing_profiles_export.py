
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json,sqlite3,tempfile,os
from pathlib import Path
from contextlib import closing
root=Path((_data_home() + '/school'))
dest=Path((_data_home() + '/writing-profiles'))
with closing(sqlite3.connect(('file:' + _data_home() + '/registry/registry.sqlite3?mode=ro'),uri=True)) as c:
 tenants=c.execute('SELECT school,circle,legacy FROM tenants WHERE circle IS NOT NULL').fetchall()
for sid,circle,legacy in tenants:
 db=(root if legacy else root/'tenants'/sid)/'personas.sqlite3'
 if not db.is_file():continue
 data={'school':sid,'circle':str(circle)}
 try:
  with closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True,timeout=3)) as c:
   for key in ('post','comment'):
    table='local_'+key+'_style_runs'
    if not c.execute('SELECT 1 FROM sqlite_master WHERE name=?',(table,)).fetchone():continue
    row=c.execute("SELECT result FROM "+table+" WHERE circle=? AND json_valid(result) AND json_type(result,'$.profile')='object' ORDER BY end_ms DESC LIMIT 1",(str(circle),)).fetchone()
    if row:data[key]=json.loads(row[0])['profile']
 except (sqlite3.Error,ValueError) as e:
  print('profile export failed',sid,type(e).__name__,flush=True);continue
 with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=dest,delete=False) as f:json.dump(data,f,ensure_ascii=False)
 os.chmod(f.name,0o640);os.replace(f.name,dest/(sid+'.json'))
