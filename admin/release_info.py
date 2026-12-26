"""单校线上版本：由 root 定时任务采集，总后台只读，不碰单校任何文件。

采集来源：releases/.../index.html 里写死的版本号 + 文件修改时间 + 指纹。
单校改版本号或改页面，一分钟内这里就能看到，不需要任何人手动同步。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json, time

PATH = (_data_home() + '/registry/school_release.json')
STALE = 3600  # 超过一小时没刷新，说明采集任务挂了，页面要标出来


def snapshot():
    try:
        with open(PATH, encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError
    except Exception:
        return {'version': '', 'updated': 0, 'updated_text': '', 'sha256': '',
                'stale': True, 'missing': True}
    checked = int(data.get('checked') or 0)
    data['stale'] = (int(time.time()) - checked) > STALE if checked else True
    data.setdefault('version', '')
    data.setdefault('updated_text', '')
    data.setdefault('sha256', '')
    return data
