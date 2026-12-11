import json
from extra import ROOT
from audit22 import stats,DAYS
data=json.loads((ROOT/'replay.json').read_bytes())
data['stats']['all']=stats(data['cases'])
data['days']=DAYS
view=(ROOT/'view.html').read_text(encoding='utf-8-sig')
(ROOT/'report.html').write_text(view.replace('__DATA__',json.dumps(data,ensure_ascii=False,separators=(',',':'),allow_nan=False).replace('</','<\\/')),encoding='utf8')
print(data['stats']['all'])
